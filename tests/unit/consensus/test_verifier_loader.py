"""The shipped verifier loads from ``ed25519.aex`` and resolves under ZERO32."""

from __future__ import annotations

import pkgutil
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.constants import PROVIDERS_PER_RECORD, STORAGE_ADDRESS  # noqa: E402
from astreum.consensus.transaction.storage.model import (  # noqa: E402
    StorageLane,
    StorageRecord,
    storage_record_to_expr,
)
from astreum.consensus.verification.ed25519 import (  # noqa: E402
    ED25519_AUTH_HASH,
    ED25519_SCRIPT_CELLS,
    ED25519_VERIFIER,
    ed25519_verifier_cells,
)
from astreum.expression import ZERO32, resolve_list_exprs  # noqa: E402
from astreum.expression import get_expr_builtin_tag, symbol  # noqa: E402
from astreum.machine import parse, tokenize  # noqa: E402
from astreum.machine.main import Machine  # noqa: E402
from astreum.storage.radix import put_in_radix_tree  # noqa: E402
from tests.unit.consensus.validation._helpers import (  # noqa: E402
    _FakeNode,
    make_block,
    make_previous_block,
    seed_storage_account,
)

BLOCK = b"\xb1" * 32
UNKNOWN_BLOCK = b"\xb2" * 32
ZERO_HEX = ZERO32.hex()


def _genesis_record_expr() -> "object":
    cells = ed25519_verifier_cells()
    record = StorageRecord(
        creation_block_hash=ZERO32,
        lanes=tuple(
            StorageLane(block_hash=ZERO32, height=0, winner=ZERO32)
            for _ in range(PROVIDERS_PER_RECORD)
        ),
        new_size=len(cells),
        new_count=len(cells),
        slots_root=ZERO32,
    )
    return storage_record_to_expr(record)


def _seed_cells(node):
    node.hot_storage[ED25519_VERIFIER.hash()] = ED25519_VERIFIER
    for cell in ed25519_verifier_cells():
        node.hot_storage[cell.hash()] = cell


def _machine(node, keys, record_expr):
    block = make_block(node, make_previous_block())
    storage = seed_storage_account(block)
    for key in keys:
        put_in_radix_tree(storage.data, node, key, record_expr)
    machine = Machine(node=node, mode="deterministic")
    machine.block = block
    return machine


def _run(machine, block_hex, hash_hex, op="ref"):
    expr, _ = parse(tokenize(f"(0x{block_hex} 0x{hash_hex} {op})"))
    return machine.run(expr=expr)


class TestShippedVerifier(unittest.TestCase):
    def test_the_shipped_verifier_has_no_literal_hash(self):
        self.assertEqual(len(ED25519_AUTH_HASH), 32)
        self.assertEqual(ED25519_AUTH_HASH, ED25519_VERIFIER.hash())

    def test_the_script_parses_to_definitions(self):
        self.assertTrue(ED25519_SCRIPT_CELLS)
        for cell in ED25519_SCRIPT_CELLS:
            items, missed = resolve_list_exprs(None, cell)
            self.assertEqual(missed, [])
            self.assertEqual(len(items), 3)
            self.assertEqual(get_expr_builtin_tag(items[2]), "symbol")
            self.assertEqual(items[2].value, "def")

    def test_the_aex_is_packaged(self):
        data = pkgutil.get_data("astreum.consensus.verification", "ed25519.aex")
        self.assertIsNotNone(data)
        self.assertIn("ed25519_auth", data.decode("utf-8"))


class TestVerifierResolution(unittest.TestCase):
    def test_zero32_resolves_the_genesis_record(self):
        node = _FakeNode()
        _seed_cells(node)
        machine = _machine(node, (ZERO32,), _genesis_record_expr())
        result = _run(machine, ZERO_HEX, ED25519_AUTH_HASH.hex())
        self.assertEqual(get_expr_builtin_tag(result), "link")
        self.assertEqual(result.head.head.value, ZERO32)
        self.assertEqual(result.tail.head.value, ZERO32)
        self.assertEqual(result.head.tail.head.value, ED25519_VERIFIER.head.hash())

    def test_a_normal_block_resolves(self):
        node = _FakeNode()
        _seed_cells(node)
        machine = _machine(node, (BLOCK,), _genesis_record_expr())
        result = _run(machine, BLOCK.hex(), ED25519_AUTH_HASH.hex())
        self.assertEqual(get_expr_builtin_tag(result), "link")
        self.assertEqual(result.head.head.value, BLOCK)
        self.assertEqual(result.head.tail.head.value, ED25519_VERIFIER.head.hash())

    def test_a_missing_block_is_rejected(self):
        node = _FakeNode()
        _seed_cells(node)
        machine = _machine(node, (BLOCK,), _genesis_record_expr())
        result = _run(machine, UNKNOWN_BLOCK.hex(), ED25519_AUTH_HASH.hex(), "ref?")
        self.assertEqual(result.tail.value, "err")
        self.assertEqual(result.head.value, "ref: unknown block")

    def test_a_missing_expression_is_rejected(self):
        node = _FakeNode()
        machine = _machine(node, (ZERO32,), _genesis_record_expr())
        result = _run(machine, ZERO_HEX, (b"\x99" * 32).hex(), "ref?")
        self.assertEqual(result.tail.value, "err")
        self.assertEqual(result.head.value, "ref: expression not found")

    def test_zero32_needs_no_storage_trie_key(self):
        node = _FakeNode()
        _seed_cells(node)
        machine = _machine(node, (), _genesis_record_expr())
        result = _run(machine, ZERO_HEX, ED25519_AUTH_HASH.hex(), "ref?")
        self.assertNotEqual(result.tail.value, "err")

    def test_zero32_fetch_reads_local_storage_first(self):
        node = _FakeNode()
        _seed_cells(node)
        machine = _machine(node, (), _genesis_record_expr())
        with mock.patch(
            "astreum.machine.operators.expression._scoped.get_expr",
            return_value=symbol("cell"),
        ) as get:
            result = _run(machine, ZERO_HEX, ED25519_AUTH_HASH.hex())
        self.assertEqual(result.value, "cell")
        get.assert_called_once_with(node, ED25519_AUTH_HASH, local=True)


if __name__ == "__main__":
    unittest.main()
