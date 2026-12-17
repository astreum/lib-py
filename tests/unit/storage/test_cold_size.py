import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, "src")

from astreum.expression import bytes_
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.storage.cold import put_expr_in_cold_storage
from astreum.storage.records import put_record_in_cold_storage
from astreum.storage.setup import setup_storage
from astreum.utils.config import config_setup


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


def _disk_size(cold_path: str) -> int:
    total = 0
    for table in ("exprs", "records"):
        for level_path in (Path(cold_path) / table).glob("level_*"):
            for entry in level_path.iterdir():
                if entry.is_file():
                    total += entry.stat().st_size
    return total


class TestColdStorageSize(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_store_starts_at_zero(self) -> None:
        node = _make_node(self.cold_path)
        self.assertEqual(node.cold_storage_size, 0)

    def test_expr_put_adds_size(self) -> None:
        node = _make_node(self.cold_path)
        expr = bytes_(b"hello")
        self.assertTrue(put_expr_in_cold_storage(node, expr))
        self.assertEqual(node.cold_storage_size, len(encode_expr_to_bytes(expr)))

    def test_record_put_adds_size(self) -> None:
        node = _make_node(self.cold_path)
        slot_ids = [b"\x01" * 32, b"\x02" * 32]
        self.assertTrue(put_record_in_cold_storage(node, b"\xaa" * 32, slot_ids))
        stored = bytes_(b"".join(slot_ids))
        self.assertEqual(node.cold_storage_size, len(encode_expr_to_bytes(stored)))

    def test_startup_counts_all_levels_of_both_tables(self) -> None:
        node = _make_node(self.cold_path)
        for value in range(64):
            put_expr_in_cold_storage(node, bytes_(value.to_bytes(64, "big")))
        put_record_in_cold_storage(node, b"\xbb" * 32, [b"\x03" * 32])
        self.assertTrue(
            any((Path(self.cold_path) / "exprs" / "level_1").glob("*_data"))
            or any((Path(self.cold_path) / "exprs" / "level_2").glob("*_data")),
            "expected collated levels on disk",
        )

        restarted = _make_node(self.cold_path)
        self.assertEqual(restarted.cold_storage_size, _disk_size(self.cold_path))

    def test_startup_removes_orphan_tmp_files(self) -> None:
        exprs = Path(self.cold_path) / "exprs"
        records = Path(self.cold_path) / "records"
        exprs_level_0 = exprs / "level_0"
        exprs_level_2 = exprs / "level_2"
        records_level_1 = records / "level_1"
        for path in (exprs_level_0, exprs_level_2, records_level_1):
            path.mkdir(parents=True, exist_ok=True)
        tmp_files = [
            exprs_level_0 / "AB.tmp",
            exprs_level_2 / "3_index.tmp",
            exprs_level_2 / "3_data.tmp",
            records_level_1 / "1_data.tmp",
        ]
        for path in tmp_files:
            path.write_bytes(b"tmp")
        keep = exprs_level_2 / "2_index"
        keep.write_bytes(b"keep")

        _make_node(self.cold_path)

        for path in tmp_files:
            self.assertFalse(path.exists(), f"{path} should be removed at startup")
        self.assertTrue(keep.exists(), "non-temp files must be kept")

    def test_startup_reports_quarantined_cells_once(self) -> None:
        quarantine = Path(self.cold_path) / "exprs" / "level_0" / "quarantine"
        quarantine.mkdir(parents=True, exist_ok=True)
        for name in ("AB" * 32, "CD" * 32):
            (quarantine / f"{name}.bin").write_bytes(b"")
        warnings = []

        def warning(*args, **kwargs):
            warnings.append(args)

        config = config_setup(
            {
                "default_seed": None,
                "cold_storage_path": self.cold_path,
                "cold_storage_scale": "KB",
            }
        )
        node = SimpleNamespace(
            logger=SimpleNamespace(
                info=lambda *a, **k: None,
                error=lambda *a, **k: None,
                warning=warning,
                debug=lambda *a, **k: None,
                exception=lambda *a, **k: None,
            ),
            config=config,
        )
        setup_storage(node, config)
        quarantine_warnings = [
            entry for entry in warnings if "quarantined" in str(entry[0])
        ]
        self.assertEqual(len(quarantine_warnings), 1)


if __name__ == "__main__":
    unittest.main()
