from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from astreum.storage.cold.catalog import get_catalog
from astreum.storage.cold.collate import collate_exprs
from astreum.storage.cold.merge import merge_exprs
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.expression.helpers import builtin_composite_payload


def _level_size(level_path: Path) -> int | None:
    """Sum the sizes of all files in a level directory.

    Args:
        level_path: Path to the level directory.

    Returns:
        Total size in bytes, or None on error.
    """
    total = 0
    for entry in level_path.iterdir():
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:
            return None
    return total


def _level_limit(node: Any, level: int) -> int:
    """Return the size limit for a given level (base × 10^level).

    Args:
        node: A Node instance providing config.
        level: The level number (>= 0).

    Returns:
        The size limit in bytes for that level.

    Raises:
        ValueError: If cold_storage_base_size is missing or invalid.
    """
    try:
        base_limit = int(node.config.cold_storage_base_size)
    except (TypeError, ValueError) as exc:
        raise ValueError("cold_storage_base_size must be an integer") from exc
    if base_limit <= 0:
        raise ValueError("cold_storage_base_size must be positive")
    return base_limit * (10 ** level)


def put_expr_in_cold_storage(
    node: Any,
    expr: "Expr",
    table: str = "exprs",
    size_attr: str = "cold_storage_level_0_size",
    key: bytes | None = None,
) -> bool:
    """Write an Expr into cold storage with automatic collation and merging.

    Stores the expression bytes to the table's ``level_0`` under its content
    hash. If ``level_0`` exceeds ``cold_storage_base_size``, triggers a
    collation step that packs entries into higher levels. Higher
    levels that exceed their size limit (``base_size × 10^level``)
    are merged recursively.

    Store Link children before their parent to guarantee that
    all dependencies are on disk before the parent reference.

    Args:
        node: A Node instance providing config and storage access.
        expr: The expression to persist.
        table: The cold-storage table to write into (``"exprs"`` or
            ``"records"``). Selects the on-disk subdirectory.
        size_attr: Node attribute tracking the table's current
            ``level_0`` size.
        key: Optional explicit key (file stem id) instead of ``expr.hash()``.

    Returns:
        True on success, False if storage is misconfigured or an
        I/O error occurs.
    """
    # Descend into Link children first so they're stored before the parent
    if expr.base == "link":
        if expr.head is not None and not put_expr_in_cold_storage(
            node, expr.head, table=table, size_attr=size_attr, key=key
        ):
            return False
        if expr.tail is not None and not put_expr_in_cold_storage(
            node, expr.tail, table=table, size_attr=size_attr, key=key
        ):
            return False
        # A builtin composite (int, str, float) needs its encoded value stored
        # as a separate bytes expr so head_hash can be resolved later.
        payload = builtin_composite_payload(expr)
        if payload is not None and not put_expr_in_cold_storage(
            node, payload, table=table, size_attr=size_attr, key=key
        ):
            return False

    expr_id = key if key is not None else expr.hash()
    expr_bytes = encode_expr_to_bytes(expr)
    if not expr_bytes:
        node.logger.error(
            "Cold store refused an empty cell %s (table=%s, expr=%r)",
            expr_id.hex(),
            table,
            expr,
        )
        return False

    from astreum.storage.cold.paths import table_dir

    store_dir = table_dir(node, table)
    if store_dir is None:
        return False
    level_0_path = store_dir / "level_0"

    with node.cold_storage_lock:
        try:
            catalog = get_catalog(node, table)
        except OSError:
            catalog = None
        expr_path = level_0_path / f"{expr_id.hex().upper()}.bin"
        tmp_path = expr_path.with_name(expr_path.name + ".tmp")
        try:
            tmp_path.write_bytes(expr_bytes)
            os.replace(tmp_path, expr_path)
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            return False

        node.cold_storage_size += len(expr_bytes)

        size = getattr(node, size_attr, 0)
        size += len(expr_bytes)
        setattr(node, size_attr, size)

        if size > node.config.cold_storage_base_size:
            if not collate_exprs(store_dir, node.logger):
                return False
            setattr(node, size_attr, 0)

            level = 1
            while True:
                level_path = store_dir / f"level_{level}"
                if catalog is not None:
                    try:
                        state = catalog.get_level(level)
                    except OSError:
                        catalog = None
                        state = None
                    if state is not None:
                        if not state.exists:
                            break
                        level_bytes = state.total_bytes
                    else:
                        if not level_path.exists() or not level_path.is_dir():
                            break
                        level_bytes = _level_size(level_path)
                else:
                    if not level_path.exists() or not level_path.is_dir():
                        break
                    level_bytes = _level_size(level_path)
                if level_bytes is None:
                    return False
                try:
                    level_limit = _level_limit(node, level)
                except ValueError:
                    return False
                if level_bytes > level_limit:
                    if not merge_exprs(store_dir, level):
                        return False

                level += 1

    return True
