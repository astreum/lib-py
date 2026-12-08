"""Validation tests for the CODE_ACCOUNT_CREATE (0x40) transaction code.

A code-account-create deploys either a keyless code account or a credential
account. A keyless account is addressed by its create transaction hash and
has no credential. A credential account is addressed by the hash of
``(auth_algo auth_key)``. The tx recipient must be empty, and the tx amount
becomes the new account's initial balance.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
HELPERS_DIR = Path(__file__).resolve().parent
if str(HELPERS_DIR) not in sys.path:
    sys.path.insert(0, str(HELPERS_DIR))

from astreum.consensus.account import create_account
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.apply import _apply_tx_effects
from astreum.consensus.transaction.auth import auth_program_address
from astreum.consensus.transaction.code import TransactionCode
from astreum.expression import NIL, ZERO32, Expr, get_referenced_hash, symbol
from astreum.expression.helpers import get_expr_builtin_tag
from astreum.expression.refs import ref_expr
from astreum.machine import parse, tokenize
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS

from _helpers import (
    _FakeNode,
    flush_pending,
    make_block,
    make_previous_block,
    seed_program,
    seed_storage_account,
    seed_sender_account,
    store_expr_tree,
    store_tx,
)

AUTH_KEY = b"\x2a" * 32


def _constant_verifier(node: _FakeNode) -> Expr:
    """Store a one-definition verifier that returns 0x01 and return it."""
    text = "(((drop drop drop 0x01) ed25519_auth def))"
    expr, rest = parse(tokenize(text))
    assert not rest
    store_expr_tree(node, expr)
    return expr


def _sample_program() -> Expr:
    """A trivial valid program expr: a Symbol (no ListExpr in this codebase)."""
    return symbol("hello")


class TestCodeAccountCreate(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block()
        self.block = make_block(self.node, self.prev_block)
        seed_storage_account(self.block)
        self.verifier = _constant_verifier(self.node)
        self.auth_ref = ref_expr(ZERO32, self.verifier.hash())
        self.address = auth_program_address(self.verifier.hash(), AUTH_KEY)
        self.program_hash = seed_program(self.node, _sample_program())

    def _create(self, sender_pk, sender_key, **kwargs):
        return create_transaction(
            chain_id=1,
            counter=0,
            sender=sender_pk,
            recipient=kwargs.pop("recipient", b""),
            amount=kwargs.pop("amount", 5_000),
            code=TransactionCode.CODE_ACCOUNT_CREATE,
            auth_ref=kwargs.pop("auth_ref", self.auth_ref),
            auth_key=kwargs.pop("auth_key", AUTH_KEY),
            secret_key=sender_key,
            **kwargs,
        )

    def _create_keyless(self, sender_pk, sender_key, **kwargs):
        return create_transaction(
            chain_id=1,
            counter=0,
            sender=sender_pk,
            recipient=kwargs.pop("recipient", b""),
            amount=kwargs.pop("amount", 5_000),
            code=TransactionCode.CODE_ACCOUNT_CREATE,
            auth_ref=None,
            auth_key=kwargs.pop("auth_key", None),
            program_hash=kwargs.pop("program_hash", self.program_hash),
            secret_key=sender_key,
            **kwargs,
        )

    # --- success ---

    def test_create_deploys_expression_account(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        program_hash = seed_program(self.node, _sample_program())
        initial_balance = 5_000

        tx = self._create(
            sender_pk, sender_key, amount=initial_balance, program_hash=program_hash
        )
        tx_hash = store_tx(self.node, tx)
        sender_before = self.block.accounts.get_account(sender_pk, self.node).balance

        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        receipt = self.block.receipts[-1]
        sender = self.block.accounts.get_account(sender_pk, self.node)
        expr_account = self.block.accounts.get_account(self.address, self.node)
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertIsNotNone(expr_account)
        self.assertEqual(expr_account.balance, initial_balance)
        self.assertEqual(expr_account.code_hash, program_hash)
        self.assertEqual(expr_account.auth_algo, self.verifier.hash())
        self.assertEqual(expr_account.auth_algo_block, ZERO32)
        self.assertEqual(expr_account.auth_key, AUTH_KEY)
        self.assertEqual(
            sender.balance,
            sender_before - initial_balance - receipt.total_fee,
        )

    def test_keyless_create_builds_the_old_data_shape(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        tx = self._create_keyless(sender_pk, sender_key)
        self.assertEqual(get_expr_builtin_tag(tx.data), "link")
        self.assertEqual(get_referenced_hash(tx.data.head), self.program_hash)
        self.assertIs(tx.data.tail, NIL)

    def test_keyless_create_requires_program_hash(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        with self.assertRaises(ValueError):
            self._create_keyless(sender_pk, sender_key, program_hash=None)

    def test_keyless_create_rejects_auth_key(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        with self.assertRaises(ValueError):
            self._create_keyless(sender_pk, sender_key, auth_key=AUTH_KEY)

    def test_create_keyless_expression_account(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        initial_balance = 5_000
        tx = self._create_keyless(sender_pk, sender_key, amount=initial_balance)
        tx_hash = store_tx(self.node, tx)
        sender_before = self.block.accounts.get_account(sender_pk, self.node).balance

        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        receipt = self.block.receipts[-1]
        sender = self.block.accounts.get_account(sender_pk, self.node)
        account = self.block.accounts.get_account(tx_hash, self.node)
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertIsNotNone(account)
        self.assertEqual(account.balance, initial_balance)
        self.assertEqual(account.code_hash, self.program_hash)
        self.assertEqual(account.counter, 0)
        self.assertEqual(account.auth_algo, ZERO32)
        self.assertIsNone(account.auth_algo_block)
        self.assertIsNone(account.auth_key)
        self.assertEqual(
            sender.balance,
            sender_before - initial_balance - receipt.total_fee,
        )

    def test_keyless_account_already_exists_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        tx = self._create_keyless(sender_pk, sender_key)
        tx_hash = store_tx(self.node, tx)
        self.block.accounts.set_account(tx_hash, create_account(balance=999))
        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_keyless_recipient_not_empty_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        tx = self._create_keyless(
            sender_pk, sender_key, recipient=os.urandom(32)
        )
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_keyless_create_with_no_code_burns_the_address(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        tx = self._create_keyless(sender_pk, sender_key, program_hash=ZERO32)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        account = self.block.accounts.get_account(tx_hash, self.node)
        self.assertIsNotNone(account)
        self.assertEqual(account.code_hash, ZERO32)
        self.assertIsNone(account.auth_key)

    def test_nested_keyless_create_uses_the_inner_hash(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)
        tx = self._create_keyless(sender_pk, sender_key)
        tx_hash = tx.expr().hash()
        receipt_status, *_ = _apply_tx_effects(
            self.node, self.block, tx, tx_hash, nested=True
        )
        self.assertEqual(receipt_status, STATUS_SUCCESS)
        account = self.block.accounts.get_account(tx_hash, self.node)
        self.assertIsNotNone(account)
        self.assertEqual(account.code_hash, self.program_hash)
        self.assertIsNone(account.auth_key)

    # --- failures ---

    def test_recipient_not_empty_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)

        tx = self._create(sender_pk, sender_key, recipient=os.urandom(32))
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_account_already_exists_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1_000_000)

        tx = self._create(sender_pk, sender_key)
        tx_hash = store_tx(self.node, tx)

        # Pre-seed an account at the credential address.
        from astreum.consensus.account import create_account
        self.block.accounts.set_account(self.address, create_account(balance=999))

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_insufficient_balance_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=1)

        tx = self._create(sender_pk, sender_key)
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)


if __name__ == "__main__":
    unittest.main()
