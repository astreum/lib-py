"""The worker drains the queue highest base fee first."""

import os
import sys
import unittest
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from astreum.consensus.transaction import Transaction, TransactionCode
from astreum.consensus.validation.worker import (
    _apply_pending_transactions,
    _drain_pending_transactions,
    _transaction_claim_count,
)
from astreum.consensus.validation import worker as worker_module
from astreum.consensus.constants import STORAGE_ADDRESS
from astreum.expression import NIL, bytes_, int_, link
from astreum.utils.config import NodeConfig


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _signed(key: Ed25519PrivateKey, *, base_fee: int, amount: int = 5) -> Transaction:
    tx = Transaction(
        chain_id=0,
        amount=amount,
        code=TransactionCode.TRANSFER,
        counter=0,
        base_fee=base_fee,
        recipient=os.urandom(32),
        sender=_public(key),
    )
    tx.sign(key)
    return tx


def _claim_tx(key: Ed25519PrivateKey, *, base_fee: int, claims: int) -> Transaction:
    items = NIL
    for index in range(claims):
        items = link(bytes_(bytes([index]) * 4), items)
    data = link(int_(0), link(items, NIL))
    tx = Transaction(
        chain_id=0,
        amount=0,
        code=TransactionCode.STORAGE_PAYMENT,
        counter=0,
        base_fee=base_fee,
        data=data,
        recipient=STORAGE_ADDRESS,
        sender=_public(key),
    )
    tx.sign(key)
    return tx


def _node(*transactions):
    node = SimpleNamespace(
        _validation_transaction_queue=Queue(),
        config=NodeConfig(max_tx_per_block=0, max_storage_proofs_per_block=0),
        logger=SimpleNamespace(
            debug=lambda *a, **k: None,
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )
    for transaction in transactions:
        node._validation_transaction_queue.put(transaction)
    return node


def _block():
    return SimpleNamespace(contact=None, expr_id=None)


class TestDrainPendingTransactions(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()

    def test_the_highest_bid_comes_first(self):
        txs = [_signed(self.key, base_fee=b) for b in (5, 1, 9, 3)]
        order = _drain_pending_transactions(_node(*txs))
        self.assertEqual([tx.base_fee for tx in order], [9, 5, 3, 1])

    def test_equal_bids_keep_arrival_order(self):
        first = _signed(self.key, base_fee=5, amount=1)
        second = _signed(self.key, base_fee=5, amount=2)
        order = _drain_pending_transactions(_node(first, second))
        self.assertEqual(order, [first, second])

    def test_a_zero_bid_is_dropped(self):
        bad = _signed(self.key, base_fee=0)
        good = _signed(self.key, base_fee=1)
        order = _drain_pending_transactions(_node(bad, good))
        self.assertEqual(order, [good])

    def test_an_empty_queue_drains_empty(self):
        self.assertEqual(_drain_pending_transactions(_node()), [])

    def test_the_tx_cap_keeps_the_rest_queued(self):
        txs = [_signed(self.key, base_fee=b) for b in (5, 1, 9, 3)]
        node = _node(*txs)
        node.config.max_tx_per_block = 2
        order = _drain_pending_transactions(node)
        self.assertEqual([tx.base_fee for tx in order], [9, 5])
        rest = _drain_pending_transactions(node)
        self.assertEqual([tx.base_fee for tx in rest], [3, 1])

    def test_a_zero_tx_cap_takes_everything(self):
        txs = [_signed(self.key, base_fee=b) for b in (5, 1)]
        self.assertEqual(_drain_pending_transactions(_node(*txs)), txs)

    def test_a_claim_transaction_reports_its_claim_count(self):
        tx = _claim_tx(self.key, base_fee=1, claims=3)
        self.assertEqual(_transaction_claim_count(_node(), _block(), tx), 3)

    def test_a_transfer_reports_no_claims(self):
        tx = _signed(self.key, base_fee=1)
        self.assertEqual(_transaction_claim_count(_node(), _block(), tx), 0)

    def test_the_claim_budget_skips_a_transaction_that_does_not_fit(self):
        first = _claim_tx(self.key, base_fee=9, claims=3)
        second = _claim_tx(self.key, base_fee=8, claims=3)
        plain = _signed(self.key, base_fee=5)
        node = _node(first, second, plain)
        node.config.max_storage_proofs_per_block = 5
        order = _drain_pending_transactions(node, _block())
        self.assertEqual(order, [first, plain])
        self.assertEqual(node._validation_transaction_queue.qsize(), 1)

    def test_a_claim_transaction_over_the_whole_budget_is_dropped(self):
        claim_tx = _claim_tx(self.key, base_fee=9, claims=4)
        node = _node(claim_tx)
        node.config.max_storage_proofs_per_block = 3
        self.assertEqual(_drain_pending_transactions(node, _block()), [])
        self.assertEqual(node._validation_transaction_queue.qsize(), 0)


class TestApplyPendingTransactions(unittest.TestCase):
    def test_an_unsupported_transaction_requeues_it_and_the_tail(self):
        first = SimpleNamespace(hash=b"\x01" * 32)
        second = SimpleNamespace(hash=b"\x02" * 32)
        third = SimpleNamespace(hash=b"\x03" * 32)
        applied = []

        def apply(node, block, transaction, *, auth_eval):
            applied.append(transaction)
            if transaction is second:
                raise NotImplementedError

        node = _node()
        with mock.patch.object(
            worker_module, "apply_transaction_obj", side_effect=apply
        ), mock.patch.object(worker_module.time, "sleep"), mock.patch.object(
            worker_module, "verify_transaction", return_value=(True, 0)
        ):
            _apply_pending_transactions(node, None, [first, second, third])

        requeued = []
        while True:
            try:
                requeued.append(node._validation_transaction_queue.get_nowait())
            except Empty:
                break
        self.assertEqual(requeued, [second, third])
        self.assertEqual(applied, [first, second])

    def test_a_deferred_transaction_requeues_it_and_the_tail(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred

        first = SimpleNamespace(hash=b"\x01" * 32)
        second = SimpleNamespace(hash=b"\x02" * 32)
        third = SimpleNamespace(hash=b"\x03" * 32)
        applied = []

        def apply(node, block, transaction, *, auth_eval):
            applied.append(transaction)
            if transaction is second:
                raise TransactionDeferred("cell not found")

        node = _node()
        with mock.patch.object(
            worker_module, "apply_transaction_obj", side_effect=apply
        ), mock.patch.object(worker_module.time, "sleep"), mock.patch.object(
            worker_module, "verify_transaction", return_value=(True, 0)
        ):
            _apply_pending_transactions(node, None, [first, second, third])

        requeued = []
        while True:
            try:
                requeued.append(node._validation_transaction_queue.get_nowait())
            except Empty:
                break
        self.assertEqual(requeued, [second, third])
        self.assertEqual(applied, [first, second])

    def test_a_deferred_authorization_requeues_it_and_the_tail(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred

        first = SimpleNamespace(hash=b"\x01" * 32)
        second = SimpleNamespace(hash=b"\x02" * 32)
        third = SimpleNamespace(hash=b"\x03" * 32)
        applied = []

        def authorize(node, block, transaction):
            if transaction is second:
                raise TransactionDeferred("verifier not readable")
            return True, 0

        def apply(node, block, transaction, *, auth_eval):
            applied.append(transaction)

        node = _node()
        with mock.patch.object(
            worker_module, "apply_transaction_obj", side_effect=apply
        ), mock.patch.object(worker_module.time, "sleep"), mock.patch.object(
            worker_module, "verify_transaction", side_effect=authorize
        ):
            _apply_pending_transactions(node, None, [first, second, third])

        requeued = []
        while True:
            try:
                requeued.append(node._validation_transaction_queue.get_nowait())
            except Empty:
                break
        self.assertEqual(requeued, [second, third])
        self.assertEqual(applied, [first])


if __name__ == "__main__":
    unittest.main()
