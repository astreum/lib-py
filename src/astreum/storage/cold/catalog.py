"""In-memory catalog of the cold-storage table layout.

The cold store is an on-disk layout (``level_0/*.bin`` plus
``level_N/<number>_index`` and ``level_N/<number>_data`` files).  Rebuilding
that layout from directory scans on every get is expensive, so this module
keeps a per-table, per-node cache: per level, the directory mtime, its sorted
segments, its total byte size, and the next collated file number; plus a small
LRU of open index handles and their cached entry counts.

The catalog is a pure cache: no on-disk format changes and no semantic
changes.  Callers guard it with the existing ``node.cold_storage_lock``.  On
any ``OSError`` building or refreshing it, callers fall back to the direct
glob/stat path for that call.  Level validity is checked with one ``stat()``
of the level directory (a publish into the directory bumps its mtime).  On
filesystems with coarse directory mtime granularity (e.g. FAT), the cache is
no better than the legacy path; NTFS/ext4 are the target platforms.
"""

from __future__ import annotations

import os
import stat
import threading
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple, Optional

DEFAULT_HANDLE_LIMIT = 64
_INDEX_HEADER_BYTES = 64


class Segment(NamedTuple):
    """One cold-storage segment in a level directory."""

    file_number: int
    index_path: Path
    data_path: Path
    entry_count: Optional[int] = None


class LevelState:
    """Cached snapshot of one level directory."""

    __slots__ = ("exists", "mtime_ns", "segments", "total_bytes", "next_number")

    def __init__(
        self,
        exists: bool,
        mtime_ns: Optional[int],
        segments: list[Segment],
        total_bytes: int,
        next_number: int,
    ) -> None:
        self.exists = exists
        self.mtime_ns = mtime_ns
        self.segments = segments
        self.total_bytes = total_bytes
        self.next_number = next_number


def _store_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _close_quietly(handle: BinaryIO) -> None:
    try:
        handle.close()
    except OSError:
        pass


_WIN_CREATE_FILE = None
_WIN_CLOSE_HANDLE = None
_WIN_INVALID_HANDLE_VALUE = None


def _open_windows_shared_read(path: Path) -> BinaryIO:
    """Open a file for reading with FILE_SHARE_DELETE on Windows.

    Cached index handles are long-lived.  Allowing delete sharing means an
    unrelated cleanup (or a racing unlink) is not blocked by an idle cache
    entry, while compaction still explicitly closes cached handles before it
    unlinks segment files.
    """
    global _WIN_CREATE_FILE, _WIN_CLOSE_HANDLE, _WIN_INVALID_HANDLE_VALUE
    if _WIN_CREATE_FILE is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        _WIN_CREATE_FILE = create_file
        _WIN_CLOSE_HANDLE = close_handle
        _WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    import ctypes
    import msvcrt

    generic_read = 0x80000000
    share_read = 0x00000001
    share_write = 0x00000002
    share_delete = 0x00000004
    open_existing = 3
    file_attribute_normal = 0x80

    handle = _WIN_CREATE_FILE(
        str(path),
        generic_read,
        share_read | share_write | share_delete,
        None,
        open_existing,
        file_attribute_normal,
        None,
    )
    if handle == _WIN_INVALID_HANDLE_VALUE or handle is None:
        error = ctypes.get_last_error()
        raise OSError(error, os.strerror(error), str(path))
    try:
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
    except OSError:
        _WIN_CLOSE_HANDLE(handle)
        raise
    try:
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise


def _open_index_file(path: Path) -> BinaryIO:
    if os.name == "nt":
        try:
            return _open_windows_shared_read(path)
        except (AttributeError, ValueError, OSError):
            pass
    return path.open("rb")


class ColdCatalog:
    """Per-table cache of level layout, sizes, and open index handles."""

    def __init__(
        self,
        store_dir: str | Path,
        handle_limit: int = DEFAULT_HANDLE_LIMIT,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.handle_limit = max(1, int(handle_limit))
        self._levels: dict[int, LevelState] = {}
        self._handles: OrderedDict[Path, tuple[BinaryIO, int]] = OrderedDict()
        self._level_0_exists: Optional[bool] = None
        _register(self)

    # -- level 0 existence ------------------------------------------------
    def has_level_0(self) -> bool:
        """Return whether ``level_0`` is a directory, cached once present.

        Raising ``OSError`` (other than a missing directory) tells callers to
        fall back to the legacy stat path for this call.
        """
        if self._level_0_exists is True:
            return True
        level_0_path = self.store_dir / "level_0"
        try:
            st = os.stat(level_0_path)
        except FileNotFoundError:
            self._level_0_exists = False
            return False
        if stat.S_ISDIR(st.st_mode):
            self._level_0_exists = True
            return True
        self._level_0_exists = False
        return False

    # -- level states -----------------------------------------------------
    def _drop_level_handles(self, level_path: Path) -> None:
        stale = [
            index_path
            for index_path in self._handles
            if index_path.parent == level_path
        ]
        for index_path in stale:
            entry = self._handles.pop(index_path, None)
            if entry is not None:
                _close_quietly(entry[0])

    def _rebuild_level(
        self, level: int, level_path: Path, mtime_ns: int
    ) -> LevelState:
        self._drop_level_handles(level_path)
        self._levels.pop(level, None)

        segments: list[Segment] = []
        total_bytes = 0
        with os.scandir(level_path) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                total_bytes += entry.stat().st_size
                name = entry.name
                if not name.endswith("_index"):
                    continue
                prefix = name.split("_", 1)[0]
                if not prefix.isdigit():
                    continue
                file_number = int(prefix)
                segments.append(
                    Segment(
                        file_number,
                        level_path / name,
                        level_path / f"{file_number}_data",
                        None,
                    )
                )

        # Highest file number first, matching the cold read order.
        segments.sort(key=lambda segment: segment.file_number, reverse=True)
        next_number = segments[0].file_number + 1 if segments else 0
        state = LevelState(True, mtime_ns, segments, total_bytes, next_number)
        self._levels[level] = state
        return state

    def get_level(self, level: int) -> LevelState:
        """Return the cached state of ``level``, refreshing on mtime change.

        Raises ``OSError`` if the directory cannot be inspected; callers use
        the legacy path for that call.
        """
        level_path = self.store_dir / f"level_{level}"
        try:
            st = os.stat(level_path)
        except FileNotFoundError:
            existing = self._levels.get(level)
            if existing is not None and not existing.exists:
                return existing
            self._drop_level_handles(level_path)
            state = LevelState(False, None, [], 0, 0)
            self._levels[level] = state
            return state

        if not stat.S_ISDIR(st.st_mode):
            existing = self._levels.get(level)
            if existing is not None and not existing.exists:
                return existing
            self._drop_level_handles(level_path)
            state = LevelState(False, None, [], 0, 0)
            self._levels[level] = state
            return state

        existing = self._levels.get(level)
        if (
            existing is not None
            and existing.exists
            and existing.mtime_ns == st.st_mtime_ns
        ):
            return existing
        return self._rebuild_level(level, level_path, st.st_mtime_ns)

    def level_total(self, level: int) -> int:
        """Return the cached total byte size of every file in ``level``."""
        return self.get_level(level).total_bytes

    def initialize(self) -> None:
        """Prime the catalog from the layout already on disk at startup."""
        try:
            self.has_level_0()
        except OSError:
            pass
        try:
            with os.scandir(self.store_dir) as entries:
                levels: list[int] = []
                for entry in entries:
                    name = entry.name
                    if not name.startswith("level_"):
                        continue
                    suffix = name[6:]
                    if not suffix.isdigit():
                        continue
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                    levels.append(int(suffix))
        except OSError:
            return
        for level in levels:
            try:
                self.get_level(level)
            except OSError:
                continue

    # -- index handles ----------------------------------------------------
    def index_handle(self, segment: Segment) -> tuple[BinaryIO, int]:
        """Return a cached open handle and entry count for ``segment``.

        Raises ``OSError``/``ValueError`` if the index cannot be opened or its
        header is invalid; callers treat that like the legacy find miss.
        """
        index_path = segment.index_path
        cached = self._handles.get(index_path)
        if cached is not None:
            self._handles.move_to_end(index_path)
            return cached

        index_file = _open_index_file(index_path)
        count = segment.entry_count
        if count is None:
            from astreum.storage.cold.find import _read_index_count

            try:
                count = _read_index_count(index_file)
            except BaseException:
                _close_quietly(index_file)
                raise

        self._handles[index_path] = (index_file, count)
        self._trim_handles()

        for state in self._levels.values():
            for position, existing in enumerate(state.segments):
                if existing.index_path == index_path:
                    state.segments[position] = existing._replace(
                        entry_count=count
                    )
                    break
        return index_file, count

    def open_handle_count(self) -> int:
        return len(self._handles)

    def _trim_handles(self) -> None:
        while len(self._handles) > self.handle_limit:
            _, (handle, _count) = self._handles.popitem(last=False)
            _close_quietly(handle)

    def close_all(self) -> None:
        """Close every cached index handle for this table."""
        while self._handles:
            _, (handle, _count) = self._handles.popitem(last=False)
            _close_quietly(handle)

    def invalidate(self) -> None:
        """Close handles and discard cached level snapshots."""
        self.close_all()
        self._levels.clear()

    def __del__(self) -> None:
        try:
            self.close_all()
        except Exception:
            pass


# -- registry keyed by table directory -----------------------------------
_REGISTRY_LOCK = threading.Lock()
_REGISTRY: dict[str, weakref.WeakSet[ColdCatalog]] = {}


def _register(catalog: ColdCatalog) -> None:
    key = _store_key(catalog.store_dir)
    with _REGISTRY_LOCK:
        catalogs = _REGISTRY.get(key)
        if catalogs is None:
            catalogs = weakref.WeakSet()
            _REGISTRY[key] = catalogs
        catalogs.add(catalog)


def catalogs_for_store(store_dir: str | Path) -> list[ColdCatalog]:
    key = _store_key(store_dir)
    with _REGISTRY_LOCK:
        catalogs = _REGISTRY.get(key)
        return list(catalogs) if catalogs is not None else []


def close_handles_for_store(store_dir: str | Path) -> None:
    """Close cached handles for every live catalog of a table directory."""
    for catalog in catalogs_for_store(store_dir):
        catalog.close_all()


def invalidate_for_store(store_dir: str | Path) -> None:
    """Close handles and drop level snapshots for a table directory."""
    for catalog in catalogs_for_store(store_dir):
        catalog.invalidate()


def next_collated_number_for_level(level_path: str | Path) -> Optional[int]:
    """Return the catalog-cached next file number for a level directory."""
    path = Path(level_path)
    name = path.name
    if not name.startswith("level_"):
        return None
    suffix = name[6:]
    if not suffix.isdigit():
        return None
    level = int(suffix)
    for catalog in catalogs_for_store(path.parent):
        try:
            return catalog.get_level(level).next_number
        except OSError:
            continue
    return None


# -- node attachment ------------------------------------------------------
def attach_catalog(node: Any, store_dir: str | Path) -> Optional[ColdCatalog]:
    """Attach (lazily) and return the catalog for ``store_dir`` on ``node``."""
    key = _store_key(store_dir)
    catalogs = getattr(node, "_cold_catalogs", None)
    if not isinstance(catalogs, dict):
        catalogs = {}
        try:
            setattr(node, "_cold_catalogs", catalogs)
        except Exception:
            return None
    catalog = catalogs.get(key)
    if catalog is None:
        catalog = ColdCatalog(store_dir)
        catalogs[key] = catalog
    return catalog


def get_catalog(node: Any, table: str = "exprs") -> Optional[ColdCatalog]:
    """Return the node's catalog for a cold-storage table, or ``None``."""
    from astreum.storage.cold.paths import table_dir

    store_dir = table_dir(node, table)
    if store_dir is None:
        return None
    return attach_catalog(node, store_dir)
