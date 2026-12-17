from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO, Iterator

_INDEX_HEADER_BYTES = 64
_INDEX_ENTRY_BYTES = 32 + 64 + 64
_SCAN_CHUNK_ENTRIES = 4096


def _read_index_header(index_file: BinaryIO) -> int:
    """Read the entry count from an open index file.

    Raises:
        ValueError: If the file is too short for the header.
    """
    count_bytes = index_file.read(_INDEX_HEADER_BYTES)
    if len(count_bytes) != _INDEX_HEADER_BYTES:
        raise ValueError("Invalid index header")
    return int.from_bytes(count_bytes, "big", signed=False)


def _read_index_batch(
    index_file: BinaryIO, start: int, limit: int
) -> list[bytes]:
    """Read up to ``limit`` entry ids from an open index file.

    The file must already have its header consumed (or be seekable); this
    seeks to entry ``start`` and reads ``limit`` entries in one call.

    Returns:
        The 32-byte ids.

    Raises:
        OSError: If the file is unreadable.
        ValueError: If an entry is truncated.
    """
    index_file.seek(_INDEX_HEADER_BYTES + start * _INDEX_ENTRY_BYTES)
    expected = limit * _INDEX_ENTRY_BYTES
    data = index_file.read(expected)
    if len(data) != expected:
        raise ValueError("Invalid index entry")
    return [
        data[offset : offset + 32]
        for offset in range(0, expected, _INDEX_ENTRY_BYTES)
    ]


def iter_exprs_in_cold_storage(
    node: Any,
    table: str = "exprs",
    batch: int | None = None,
) -> Iterator[bytes]:
    """Iterate over the content hashes stored in a cold-storage table.

    Yields ids one at a time from ``level_0/*.bin`` filename stems followed by
    every ``level_N/*_index`` entry (N >= 1). The lock is held only for each
    segment read (never across the whole scan), so collate/merge (which
    delete source files) cannot race the listing while other cold reads are
    happening.

    Each index file is opened once per scan and closed when the generator
    finishes that segment, is closed, or is garbage collected.

    Args:
        node: A Node instance providing ``config`` and ``cold_storage_lock``.
        table: The cold-storage table to iterate (``"exprs"`` or
            ``"records"``). Selects the on-disk subdirectory.
        batch: When set, each index file is read ``batch`` entries at a
            time from a saved offset, with the lock held only for each
            read. A file that is gone at the next read is skipped; a merge
            moved its entries to a higher level, which the scan reaches
            later. When ``None``, entries are streamed in bounded chunks
            (``_SCAN_CHUNK_ENTRIES``) per lock hold.

    Yields:
        The 32-byte content hash of each stored expression.
    """
    from astreum.storage.cold.paths import table_dir

    store_dir = table_dir(node, table)
    if store_dir is None:
        return

    root = Path(store_dir)
    chunk_size = _SCAN_CHUNK_ENTRIES if batch is None else batch

    level_0_path = root / "level_0"
    if level_0_path.exists() and level_0_path.is_dir():
        with node.cold_storage_lock:
            stems = [p.stem for p in level_0_path.glob("*.bin")]
        for stem in stems:
            try:
                expr_id = bytes.fromhex(stem)
            except ValueError:
                continue
            if len(expr_id) == 32:
                yield expr_id

    level = 1
    while True:
        level_path = root / f"level_{level}"
        if not level_path.exists() or not level_path.is_dir():
            break
        with node.cold_storage_lock:
            index_paths = sorted(
                (
                    (int(p.name.split("_", 1)[0]), p)
                    for p in level_path.glob("*_index")
                    if p.name.split("_", 1)[0].isdigit()
                ),
                key=lambda item: item[0],
            )
        for _file_number, index_path in index_paths:
            index_file: BinaryIO | None = None
            try:
                with node.cold_storage_lock:
                    try:
                        index_file = index_path.open("rb")
                        count = _read_index_header(index_file)
                    except (OSError, ValueError, OverflowError):
                        if index_file is not None:
                            try:
                                index_file.close()
                            except OSError:
                                pass
                            index_file = None
                        continue
                if chunk_size <= 0:
                    continue
                offset = 0
                while offset < count:
                    limit = min(chunk_size, count - offset)
                    try:
                        with node.cold_storage_lock:
                            ids = _read_index_batch(index_file, offset, limit)
                    except (OSError, ValueError, OverflowError):
                        break
                    if not ids:
                        break
                    yield from ids
                    offset += len(ids)
            finally:
                if index_file is not None:
                    try:
                        index_file.close()
                    except OSError:
                        pass
        level += 1
