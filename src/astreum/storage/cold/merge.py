from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any


_LOGGER = logging.getLogger(__name__)


def _cleanup_temp(*paths: Path) -> None:
    for path in paths:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _fsync_dir(path: Path) -> None:
    try:
        dir_fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)

from astreum.storage.cold.collate import _next_collated_number


def _iter_index_entries(index_path: Path):
    """Iterate over entries in an index file.

    Args:
        index_path: Path to the index file.

    Yields:
        Tuples of (expr_id, position, size) for each entry.

    Raises:
        ValueError: If the index file is malformed.
    """
    with index_path.open("rb") as index_file:
        count_bytes = index_file.read(64)
        if len(count_bytes) != 64:
            raise ValueError("Invalid index header")
        count = int.from_bytes(count_bytes, "big", signed=False)
        for _ in range(count):
            expr_id = index_file.read(32)
            pos_bytes = index_file.read(64)
            size_bytes = index_file.read(64)
            if len(expr_id) != 32 or len(pos_bytes) != 64 or len(size_bytes) != 64:
                raise ValueError("Invalid index entry")
            position = int.from_bytes(pos_bytes, "big", signed=False)
            size = int.from_bytes(size_bytes, "big", signed=False)
            yield expr_id, position, size


def merge_exprs(
    store_dir: str | Path,
    level: int,
    logger: Any | None = None,
) -> bool:
    """Merge all segments at ``level_N`` into a single ``level_{N+1}`` segment.

    Reads the index of every ``*_index`` file in ``level_N`` in ascending
    numeric file order, coalescing duplicate keys (the highest-numbered
    segment wins, matching the cold read order) into a merged map, then
    writes the sorted-by-key entries as one new segment in ``level_{N+1}``.
    Source ``level_N`` files are deleted on success: each segment's index is
    unlinked before its data, and individual unlink errors are logged and
    left for the next compaction.

    Args:
        store_dir: The table directory holding the ``level_0``/``level_N``
            layout (e.g. ``<cold_storage_path>/exprs`` or
            ``<cold_storage_path>/records``).
        level: The level to merge into the next level up (>= 1).
        logger: Optional logger for unlink warnings; falls back to this
            module's logger.

    Returns:
        ``True`` on success (including when source cleanup partially fails
        after publish), ``False`` if the current level is empty/malformed
        or an I/O error occurs before publish (temp files are cleaned up).
    """
    current_level_path = Path(store_dir) / f"level_{level}"
    next_level_path = Path(store_dir) / f"level_{level + 1}"

    from astreum.storage.cold.catalog import (
        close_handles_for_store,
        invalidate_for_store,
    )

    close_handles_for_store(store_dir)

    if not current_level_path.exists() or not current_level_path.is_dir():
        return False

    try:
        next_level_path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    source_segments: list[tuple[int, Path]] = []
    for index_path in current_level_path.glob("*_index"):
        prefix = index_path.name.split("_", 1)[0]
        if not prefix.isdigit():
            return False
        source_segments.append((int(prefix), index_path))

    # Build the dedup map in ascending numeric order so the highest-numbered
    # segment wins, matching the read path's reverse file-number order.
    source_segments.sort(key=lambda item: item[0])
    merged_index: dict[bytes, tuple[int, int, int]] = {}
    for file_number, index_path in source_segments:
        try:
            for expr_id, pos, size in _iter_index_entries(index_path):
                merged_index[expr_id] = (file_number, pos, size)
        except (OSError, ValueError, OverflowError):
            return False

    if not merged_index:
        return False

    sorted_keys = sorted(merged_index.keys())

    new_file_number = _next_collated_number(next_level_path)
    index_path = next_level_path / f"{new_file_number}_index"
    data_path = next_level_path / f"{new_file_number}_data"
    index_tmp_path = next_level_path / f"{new_file_number}_index.tmp"
    data_tmp_path = next_level_path / f"{new_file_number}_data.tmp"

    try:
        with index_tmp_path.open("wb") as index_file:
            index_file.write(len(sorted_keys).to_bytes(64, "big", signed=False))
            new_position = 0
            for expr_id in sorted_keys:
                _, _, size = merged_index[expr_id]
                index_file.write(expr_id)
                index_file.write(new_position.to_bytes(64, "big", signed=False))
                index_file.write(size.to_bytes(64, "big", signed=False))
                new_position += size
            index_file.flush()
            os.fsync(index_file.fileno())
    except (OSError, OverflowError):
        _cleanup_temp(index_tmp_path, data_tmp_path)
        invalidate_for_store(store_dir)
        return False

    source_files: dict[int, object] = {}
    try:
        with data_tmp_path.open("wb") as data_file:
            for expr_id in sorted_keys:
                file_number, pos, size = merged_index[expr_id]
                source_file = source_files.get(file_number)
                if source_file is None:
                    source_path = current_level_path / f"{file_number}_data"
                    source_file = source_path.open("rb")
                    source_files[file_number] = source_file
                source_file.seek(pos)
                chunk = source_file.read(size)
                if len(chunk) != size:
                    raise ValueError("truncated expr data")
                data_file.write(chunk)
            data_file.flush()
            os.fsync(data_file.fileno())
    except (OSError, ValueError):
        _cleanup_temp(index_tmp_path, data_tmp_path)
        invalidate_for_store(store_dir)
        return False
    finally:
        for handle in source_files.values():
            try:
                handle.close()
            except OSError:
                pass
    try:
        os.replace(data_tmp_path, data_path)
        os.replace(index_tmp_path, index_path)
        _fsync_dir(next_level_path)
    except OSError:
        _cleanup_temp(index_tmp_path, data_tmp_path)
        invalidate_for_store(store_dir)
        return False

    log = logger if logger is not None else _LOGGER
    kept_segments: set[int] = set()
    for file_number, source_index_path in source_segments:
        # Unlink the index before its data so a racing reader sees either
        # both files or neither, never an index without its data.
        try:
            source_index_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning(
                "Cold store merge could not unlink %s; leaving segment for the next compaction: %s",
                source_index_path,
                exc,
            )
            # Keep the data file too: deleting it would leave index-without-data
            # in level_N, which makes reads miss keys present in level_{N+1}.
            kept_segments.add(file_number)
            continue

        source_data_path = current_level_path / f"{file_number}_data"
        try:
            source_data_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning(
                "Cold store merge could not unlink %s; leaving file for the next compaction: %s",
                source_data_path,
                exc,
            )

    # Sweep any leftovers (failed data unlinks, orphan data, temp files) that
    # are not part of a segment whose index unlink failed.
    try:
        leftover_entries = list(current_level_path.iterdir())
    except OSError as exc:
        log.warning(
            "Cold store merge could not list %s for cleanup; leaving leftovers for the next compaction: %s",
            current_level_path,
            exc,
        )
        leftover_entries = []
    for entry in leftover_entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        name = entry.name
        if name.endswith(("_index", "_data")):
            prefix = name.split("_", 1)[0]
            if prefix.isdigit() and int(prefix) in kept_segments:
                continue
        try:
            entry.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning(
                "Cold store merge could not unlink %s; leaving file for the next compaction: %s",
                entry,
                exc,
            )

    invalidate_for_store(store_dir)
    return True
