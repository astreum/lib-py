"""Transaction signing hash and the shape checks the queue can make."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from astreum.consensus.transaction import Transaction, TransactionCode
from astreum.consensus.validation.worker import _next_signed_transaction


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _signed(key: Ed25519PrivateKey, amount: int = 5, counter: int = 0, base_fee: int = 1) -> Transaction:
    tx = Transaction(
        chain_id=0,
        amount=amount,
        code=TransactionCode.TRANSFER,
        counter=counter,
        base_fee=base_fee,
        recipient=os.urandom(32),
        sender=_public(key),
    )
    tx.sign(key)
    return tx


class TestSigningHash(unittest.TestCase):
    def test_signing_hash_is_the_body_hash(self):
        key = Ed25519PrivateKey.generate()
        tx = _signed(key)
        self.assertEqual(tx.signing_hash(), tx.body_hash)

    def test_signing_hash_changes_with_a_field(self):
        tx = _signed(Ed25519PrivateKey.generate())
        before = tx.signing_hash()
        tx.amount += 1
        self.assertNotEqual(tx.signing_hash(), before)

    def test_a_different_proof_keeps_the_same_signing_hash(self):
        tx = _signed(Ed25519PrivateKey.generate())
        first = tx.signing_hash()
        tx.signature = b"\x00" * 64
        self.assertEqual(tx.signing_hash(), first)

    def test_signature_survives_the_expr_round_trip(self):
        from astreum.consensus.transaction.from_storage import get_transaction_from_storage
        from astreum.expression import resolve_inner_exprs
        from astreum.storage.exprs import put_expr_in_hot_storage
        from tests.unit.consensus.transaction.test_apply import _FakeNode

        node = _FakeNode()
        tx = _signed(Ed25519PrivateKey.generate())
        exprs, missed = resolve_inner_exprs(node, tx.expr())
        self.assertEqual(missed, [])
        for expr in exprs:
            put_expr_in_hot_storage(node, expr)
        loaded = get_transaction_from_storage(node, tx.expr().hash())
        self.assertEqual(loaded.signing_hash(), tx.body_hash)
        self.assertEqual(loaded.signature, tx.signature)


class TestWorkerQueue(unittest.TestCase):
    def _node_with(self, *transactions):
        node = SimpleNamespace(
            _validation_transaction_queue=Queue(),
            logger=mock.Mock(),
        )
        for transaction in transactions:
            node._validation_transaction_queue.put(transaction)
        return node

    def test_a_missing_signature_is_dropped(self):
        forged = _signed(Ed25519PrivateKey.generate())
        forged.signature = None
        with self.assertRaises(Empty):
            _next_signed_transaction(self._node_with(forged))

    def test_a_short_signature_is_dropped(self):
        forged = _signed(Ed25519PrivateKey.generate())
        forged.signature = forged.signature[:63]
        with self.assertRaises(Empty):
            _next_signed_transaction(self._node_with(forged))

    def test_a_short_sender_is_dropped(self):
        forged = _signed(Ed25519PrivateKey.generate())
        forged.sender = forged.sender[:31]
        with self.assertRaises(Empty):
            _next_signed_transaction(self._node_with(forged))

    def test_a_base_fee_below_one_is_dropped(self):
        cheap = _signed(Ed25519PrivateKey.generate(), base_fee=0)
        with self.assertRaises(Empty):
            _next_signed_transaction(self._node_with(cheap))

    def test_a_good_transaction_is_returned(self):
        good = _signed(Ed25519PrivateKey.generate())
        self.assertIs(_next_signed_transaction(self._node_with(good)), good)

    def test_a_proof_of_the_right_shape_is_queued(self):
        """The queue cannot check a proof: only the account verifier can."""
        unverified = _signed(Ed25519PrivateKey.generate())
        unverified.signature = b"\x00" * 64
        self.assertIs(
            _next_signed_transaction(self._node_with(unverified)), unverified
        )


if __name__ == "__main__":
    unittest.main()
