from __future__ import annotations

import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.storage.cold import iter_exprs_in_cold_storage
from astreum.storage.cold import iter as iter_module
from astreum.storage.setup import setup_storage
from astreum.utils.config import (
    DEFAULT_STORAGE_CLAIM_BAND,
    config_setup,
)


def _silent_logger():
    return SimpleNamespace(
        info=lambda *a, **k: None,
        error=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )


def _make_node(cold_path: str) -> SimpleNamespace:
    config = config_setup(
        {
            "default_seed": None,
            "cold_storage_path": cold_path,
            "cold_storage_scale": "KB",
        }
    )
    node = SimpleNamespace(logger=_silent_logger(), config=config)
    setup_storage(node, config)
    return node


def _id(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=False)


def _write_index(level_dir: Path, number: int, ids: list[bytes]) -> Path:
    level_dir.mkdir(parents=True, exist_ok=True)
    path = level_dir / f"{number}_index"
    with path.open("wb") as index_file:
        index_file.write(len(ids).to_bytes(64, "big", signed=False))
        position = 0
        for expr_id in ids:
            if len(expr_id) != 32:
                raise ValueError("ids must be 32 bytes")
            index_file.write(expr_id)
            index_file.write(position.to_bytes(64, "big", signed=False))
            index_file.write((1).to_bytes(64, "big", signed=False))
            position += 1
    return path


class _RecordingLock:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.acquires = 0
        self.depth = 0
        self.held = False

    def __enter__(self):
        self.acquires += 1
        self.depth += 1
        self.held = True
        return self.inner.__enter__()

    def __exit__(self, *exc):
        try:
            return self.inner.__exit__(*exc)
        finally:
            self.depth -= 1
            self.held = self.depth > 0


class TestColdScan(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name
        self.node = _make_node(self.cold_path)
        self.exprs = Path(self.cold_path) / "exprs"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_scan_opens_index_once_per_segment(self) -> None:
        level_1 = self.exprs / "level_1"
        level_2 = self.exprs / "level_2"
        path_2 = _write_index(level_1, 2, [_id(i) for i in range(1, 5)])
        path_10 = _write_index(level_1, 10, [_id(i) for i in range(5, 8)])
        path_l2 = _write_index(level_2, 1, [_id(i) for i in range(8, 10)])
        expected = (
            [_id(i) for i in range(1, 5)]
            + [_id(i) for i in range(5, 8)]
            + [_id(i) for i in range(8, 10)]
        )
        segment_paths = (path_2, path_10, path_l2)

        for band in (1, 100):
            with self.subTest(batch=band):
                opened: list[Path] = []
                real_open = Path.open

                def counting_open(path, *args, **kwargs):
                    opened.append(path)
                    return real_open(path, *args, **kwargs)

                with mock.patch.object(Path, "open", counting_open):
                    result = list(
                        iter_exprs_in_cold_storage(self.node, batch=band)
                    )

                self.assertEqual(result, expected)
                counts = Counter(
                    path for path in opened if path in segment_paths
                )
                for path in segment_paths:
                    self.assertEqual(
                        counts[path],
                        1,
                        f"{path.name} opened {counts[path]} times at batch={band}",
                    )

    def test_batch_none_yields_identical_ids_across_chunk_boundary(self) -> None:
        level_1 = self.exprs / "level_1"
        level_2 = self.exprs / "level_2"
        chunk = iter_module._SCAN_CHUNK_ENTRIES
        big_ids = [_id(i) for i in range(1, chunk + 26)]
        tail_ids = [_id(i) for i in range(chunk + 100, chunk + 110)]
        level_2_ids = [_id(i) for i in range(chunk + 200, chunk + 204)]
        _write_index(level_1, 1, big_ids)
        _write_index(level_1, 2, tail_ids)
        _write_index(level_2, 1, level_2_ids)
        expected = big_ids + tail_ids + level_2_ids

        plain = list(iter_exprs_in_cold_storage(self.node, batch=None))
        batched = list(iter_exprs_in_cold_storage(self.node, batch=3))

        self.assertGreater(len(expected), chunk)
        self.assertEqual(plain, batched)
        self.assertEqual(plain, expected)
        self.assertEqual(len(plain), len(set(plain)))

    def test_batch_none_lock_holds_are_bounded(self) -> None:
        chunk = iter_module._SCAN_CHUNK_ENTRIES
        total = chunk * 2 + 17
        ids = [_id(i) for i in range(1, total + 1)]
        _write_index(self.exprs / "level_1", 1, ids)

        lock = _RecordingLock(self.node.cold_storage_lock)
        self.node.cold_storage_lock = lock
        limits: list[int] = []
        real_batch = iter_module._read_index_batch

        def spy(index_file, start, limit):
            limits.append(limit)
            return real_batch(index_file, start, limit)

        seen: list[bytes] = []
        generator = iter_exprs_in_cold_storage(self.node, batch=None)
        try:
            with mock.patch.object(
                iter_module, "_read_index_batch", side_effect=spy
            ):
                while True:
                    try:
                        seen.append(next(generator))
                    except StopIteration:
                        break
                    self.assertFalse(
                        lock.held, "lock must not stay held across yields"
                    )
        finally:
            generator.close()

        self.assertEqual(seen, ids)
        self.assertEqual(sum(limits), total)
        self.assertEqual(limits, [chunk, chunk, 17])
        self.assertLessEqual(max(limits), chunk)
        self.assertGreaterEqual(lock.acquires, len(limits) + 1)

    def test_closing_half_consumed_generator_releases_handle(self) -> None:
        ids = [_id(i) for i in range(1, 6)]
        index_path = _write_index(self.exprs / "level_1", 1, ids)
        generator = iter_exprs_in_cold_storage(self.node, batch=1)
        try:
            self.assertEqual(next(generator), ids[0])
        finally:
            generator.close()
        index_path.unlink()
        self.assertFalse(index_path.exists())

    def test_vanished_index_is_skipped_mid_scan(self) -> None:
        level_1 = self.exprs / "level_1"
        level_2 = self.exprs / "level_2"
        ids_a = [_id(i) for i in range(1, 4)]
        ids_b = [_id(i) for i in range(11, 14)]
        ids_c = [_id(i) for i in range(21, 23)]
        _write_index(level_1, 1, ids_a)
        path_b = _write_index(level_1, 2, ids_b)
        _write_index(level_2, 1, ids_c)

        for batch in (2, None):
            with self.subTest(batch=batch):
                if not path_b.exists():
                    _write_index(level_1, 2, ids_b)
                generator = iter_exprs_in_cold_storage(self.node, batch=batch)
                try:
                    consumed = [next(generator) for _ in ids_a]
                    self.assertEqual(consumed, ids_a)
                    path_b.unlink()
                    rest = list(generator)
                finally:
                    generator.close()
                self.assertEqual(rest, ids_c)

    def test_default_claim_band_is_1000(self) -> None:
        self.assertEqual(DEFAULT_STORAGE_CLAIM_BAND, 1000)
        self.assertEqual(self.node.storage_claim_band, 1000)
        config = config_setup(
            {
                "default_seed": None,
                "cold_storage_path": self.cold_path,
                "cold_storage_scale": "KB",
                "storage_claim_band": "7",
            }
        )
        self.assertEqual(config.storage_claim_band, 7)
        with self.assertRaises(ValueError):
            config_setup(
                {
                    "default_seed": None,
                    "cold_storage_path": self.cold_path,
                    "cold_storage_scale": "KB",
                    "storage_claim_band": 0,
                }
            )
        for value in (None, 0):
            config.storage_claim_band = value
            node = SimpleNamespace(logger=_silent_logger(), config=config)
            setup_storage(node, config)
            self.assertEqual(node.storage_claim_band, 1000)


if __name__ == "__main__":
    unittest.main()
