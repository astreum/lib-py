from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.storage.cold.collate import collate_exprs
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


class TestColdCollate(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name
        self.node = _make_node(self.cold_path)
        self.store_dir = Path(self.cold_path) / "exprs"
        self.level_0 = self.store_dir / "level_0"
        self.level_1 = self.store_dir / "level_1"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_level_0_collate_returns_true(self) -> None:
        self.assertTrue(self.level_0.is_dir())
        self.assertFalse(list(self.level_0.glob("*.bin")))
        self.assertTrue(collate_exprs(self.store_dir, self.node.logger))
        self.assertFalse(list(self.level_1.glob("*_index")))

    def test_missing_level_0_collate_returns_false(self) -> None:
        missing_store = Path(self.cold_path) / "missing_table"
        missing_store.mkdir(parents=True, exist_ok=True)
        self.assertFalse(collate_exprs(missing_store, self.node.logger))


if __name__ == "__main__":
    unittest.main()
