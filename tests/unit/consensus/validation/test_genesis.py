"""Genesis seeds the supply but no fee the chain did not collect."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.constants import STORAGE_ADDRESS, TREASURY_ADDRESS  # noqa: E402
from astreum.consensus.transaction.auth import auth_program_address  # noqa: E402
from astreum.consensus.transaction.storage.model import (  # noqa: E402
    storage_record_from_expr,
)
from astreum.consensus.validation.genesis import create_genesis_block  # noqa: E402
from astreum.consensus.models.statistics import BlockStatistics  # noqa: E402
from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH  # noqa: E402
from astreum.expression import ZERO32  # noqa: E402
from astreum.node import Node  # noqa: E402
from astreum.storage.exprs import get_expr  # noqa: E402
from astreum.storage.radix import get_from_radix_tree  # noqa: E402


class TestGenesisStatistics(unittest.TestCase):
    def test_genesis_has_no_fee_seed(self):
        node = Node()
        block = create_genesis_block(node, b"\x07" * 32)
        self.assertEqual(block.statistics, BlockStatistics(0, 1, 1, 0))
        self.assertEqual(block.statistics.total_fees, 0)


class TestGenesisAuth(unittest.TestCase):
    def setUp(self):
        self.node = Node()
        self.block = create_genesis_block(self.node, b"\x07" * 32)

    def test_the_pre_genesis_record_is_under_zero32(self):
        storage = self.block.accounts.get_account(STORAGE_ADDRESS, self.node)
        self.assertIsNotNone(storage)
        record_expr = get_from_radix_tree(storage.data, self.node, ZERO32)
        self.assertIsNotNone(record_expr)
        record = storage_record_from_expr(self.node, record_expr)
        self.assertIsNotNone(record)
        self.assertGreater(record.new_count, 0)

    def test_the_verifier_resolves_from_zero32(self):
        verifier = get_expr(self.node, ED25519_AUTH_HASH)
        self.assertIsNotNone(verifier)
        self.assertEqual(verifier.hash(), ED25519_AUTH_HASH)

    def test_the_validator_account_uses_the_credential(self):
        address = auth_program_address(ED25519_AUTH_HASH, b"\x07" * 32)
        account = self.block.accounts.get_account(address, self.node)
        self.assertIsNotNone(account)
        self.assertEqual(account.auth_algo, ED25519_AUTH_HASH)
        self.assertEqual(account.auth_algo_block, ZERO32)
        self.assertEqual(account.auth_key, b"\x07" * 32)

    def test_the_treasury_and_storage_accounts_have_no_credential(self):
        for address in (TREASURY_ADDRESS, STORAGE_ADDRESS):
            account = self.block.accounts.get_account(address, self.node)
            self.assertEqual(account.auth_algo, ZERO32)
            self.assertEqual(account.auth_key, b"")

    def test_the_statistics_are_unchanged(self):
        self.assertEqual(self.block.statistics, BlockStatistics(0, 1, 1, 0))


if __name__ == "__main__":
    unittest.main()
