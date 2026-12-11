"""The verification run is part of the execution fee."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.block.reward import validator_reward  # noqa: E402
from astreum.consensus.transaction.apply import apply_transaction_obj  # noqa: E402
from astreum.consensus.transaction.auth import verify_transaction  # noqa: E402
from astreum.consensus.validation.worker import (  # noqa: E402
    _apply_pending_transactions,
)
from tests.unit.consensus.transaction.test_auth import (  # noqa: E402
    KEY,
    constant_verifier,
    make_auth_block,
    make_tx,
    seed_account,
)
from tests.unit.consensus.validation._helpers import (  # noqa: E402
    _FakeNode,
    store_expr_tree,
)

BALANCE = 10_000_000


class _AuthFeeTest(unittest.TestCase):
    """One funded sender, one verifier, one transaction."""

    def setUp(self):
        self.node = _FakeNode()
        self.verifier = constant_verifier(b"\x01")
        store_expr_tree(self.node, self.verifier)
        self.block = make_auth_block(self.node)
        self.address = seed_account(
            self.block, self.verifier.hash(), KEY, balance=BALANCE
        )
        self.transaction = make_tx(self.address)
        self.transaction.hash = self.transaction.expr().hash()


class TestTheAuthRunIsCharged(_AuthFeeTest):
    def test_the_receipt_carries_the_auth_run_as_execution_fee(self):
        valid, auth_eval = verify_transaction(
            self.node, self.block, self.transaction
        )
        self.assertTrue(valid)
        self.assertGreater(auth_eval, 0)

        apply_transaction_obj(
            self.node, self.block, self.transaction, auth_eval=auth_eval
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.base_fee, 1)
        self.assertEqual(receipt.execution_fee, auth_eval)

    def test_the_sender_pays_the_auth_run(self):
        _valid, auth_eval = verify_transaction(
            self.node, self.block, self.transaction
        )
        apply_transaction_obj(
            self.node, self.block, self.transaction, auth_eval=auth_eval
        )

        sender = self.block.accounts.get_account(self.address, self.node)
        receipt = self.block.receipts[-1]
        self.assertEqual(sender.balance, BALANCE - receipt.total_fee)

    def test_the_validator_reward_includes_the_auth_run(self):
        _valid, auth_eval = verify_transaction(
            self.node, self.block, self.transaction
        )
        apply_transaction_obj(
            self.node, self.block, self.transaction, auth_eval=auth_eval
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(
            validator_reward(self.block.receipts),
            receipt.base_fee + receipt.execution_fee + receipt.data_fee,
        )
        self.assertEqual(
            validator_reward(self.block.receipts), 1 + auth_eval + receipt.data_fee
        )


class TestTheBuilderChargesTheAuthRun(_AuthFeeTest):
    def test_the_validation_worker_passes_the_auth_eval_to_apply(self):
        _apply_pending_transactions(self.node, self.block, [self.transaction])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.base_fee, 1)
        self.assertGreater(receipt.execution_fee, 0)


if __name__ == "__main__":
    unittest.main()
