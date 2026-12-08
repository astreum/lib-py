"""Validation tests for the TREASURY_COUPON (0x22) transaction code.

A coupon payment applies one or more whole per-block coupons against an open
perpetual bond. The tx data is the 32-byte bond transaction id, and
``tx.amount`` must be a positive multiple of the bond's ``coupon``.

Overdue convention: ``coupon_paid_until`` is the last block whose payment is
settled, so a bond has ``max(0, current_height - coupon_paid_until)`` blocks
of arrears. ``TREASURY_COUPON`` writes those arrears off for an unsecured
bond, then advances the pointer by ``tx.amount // coupon``.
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
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.storage.radix import RadixTree, get_from_radix_tree
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS

from _helpers import (
    _FakeNode,
    flush_pending,
    make_block,
    make_previous_block,
    seed_sender_account,
    seed_storage_account,
    seed_treasury_account,
    seed_user_with_bond,
    store_tx,
)

PAYMENT = 100
PRINCIPAL = 450


class TestTreasuryCoupon(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=1_000_000, cumulative_fee=1000,
            )
        self.block = make_block(self.node, self.prev_block, height=20)
        seed_storage_account(self.block)

    def _make_block(self, height):
        block = make_block(self.node, self.prev_block, height=height)
        seed_storage_account(block)
        return block

    def _seed_bond(
        self,
        block,
        sender_pk,
        *,
        paid_until,
        creation=0,
        bond_type=BondType.SECURED,
        coupon=PAYMENT,
        principal=PRINCIPAL,
        user_balance=10_000,
        treasury_balance=100_000,
    ):
        bond_tx_id = os.urandom(32)
        bond = TreasuryBondRecord(
            issue_block=creation,
            bond_type=bond_type,
            face_value=principal,
            coupon=coupon,
            coupon_paid_until=paid_until,
        )
        treasury = seed_treasury_account(
            self.node, block, treasury_balance=treasury_balance,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=sender_pk, user_balance=user_balance,
            bond_tx_id=bond_tx_id, bond=bond,
        )
        return treasury, bond_tx_id, bond

    def _get_user_and_bond(self, block, sender_pk, bond_tx_id):
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        user_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        user = TreasuryUserRecord.from_storage(self.node, user_head)
        bonds_trie = RadixTree(root_hash=bytes(user.bonds_root_hash))
        bond_head = get_from_radix_tree(bonds_trie, self.node, bond_tx_id)
        bond = TreasuryBondRecord.from_storage(self.node, bond_head)
        return user, bond

    def _pay_coupon(self, block, sender_pk, sender_key, bond_tx_id, amount, *, counter=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_COUPON,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    # --- success: pointer advance and crediting ---

    def test_coupon_payment_advances_pointer_one_block_and_credits_treasury(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = block.accounts.get_account(TREASURY_ADDRESS, self.node).balance

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 6)  # current height + one prepaid block
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(user.total_coupons_paid, PAYMENT)
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        self.assertEqual(treasury.balance, treasury_before + PAYMENT)
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(sender.balance, sender_before - PAYMENT - receipt.total_fee)

    def test_coupon_payment_accepts_a_whole_multiple_and_prepays_past_height(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, 3 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        _, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 8)  # 5 -> 6, 7, 8
        self.assertEqual(bond.missed_coupons, 0)

    def test_coupon_payment_credits_a_non_treasury_owner(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=1_000))
        bond_tx_id = os.urandom(32)
        bond = TreasuryBondRecord(
            issue_block=0,
            bond_type=BondType.SECURED,
            face_value=PRINCIPAL,
            coupon=PAYMENT,
            coupon_paid_until=5,
            holder=holder,
        )
        treasury = seed_treasury_account(self.node, block, treasury_balance=100_000)
        seed_user_with_bond(
            self.node, treasury, sender=sender_pk, user_balance=10_000,
            bond_tx_id=bond_tx_id, bond=bond,
        )
        treasury_before = treasury.balance

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance, 1_000 + PAYMENT,
        )
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before,
        )

    # --- unsecured write-off ---

    def test_coupon_payment_writes_off_overdue_blocks_then_prepays(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, 2 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 3)  # blocks 6, 7, 8
        self.assertEqual(bond.coupon_paid_until, 10)  # 8 + two paid blocks
        self.assertEqual(user.defaulted, 3 * PAYMENT)
        self.assertEqual(block.statistics.total_written_off, 3 * PAYMENT)
        self.assertEqual(user.total_coupons_paid, 2 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + 2 * PAYMENT,
        )

    def test_coupon_payment_many_blocks_overdue_is_charged_and_does_not_redeem(self):
        # The perpetual bond has no final due block, so a coupon payment never redeems it
        # and never refunds. Every overdue block is written off and the payment
        # advances the pointer past the current height.
        block = self._make_block(height=100)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=1, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance
        sender_before = block.accounts.get_account(sender_pk, self.node).balance

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 99)  # blocks 2..100
        self.assertEqual(bond.coupon_paid_until, 101)  # 100 + one paid block
        self.assertEqual(user.defaulted, 99 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + PAYMENT,
        )
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - PAYMENT - receipt.total_fee,
        )

    def test_secured_arrears_are_not_written_off(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=7, bond_type=BondType.SECURED,
        )

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(
            block.statistics.total_written_off if block.statistics else 0, 0
        )
        self.assertEqual(bond.coupon_paid_until, 8)  # one block paid, past the arrears

    # --- overdue boundary: pointer == current_height and both sides ---

    def test_no_write_off_at_exactly_the_current_block(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=8, bond_type=BondType.UNSECURED,
        )
        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(bond.coupon_paid_until, 9)

    def test_one_block_is_written_off_before_the_current_block(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=7, bond_type=BondType.UNSECURED,
        )
        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 1)
        self.assertEqual(user.defaulted, PAYMENT)
        self.assertEqual(bond.coupon_paid_until, 9)  # 8 + one paid block

    def test_a_prepaid_pointer_writes_off_nothing(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=9, bond_type=BondType.UNSECURED,
        )
        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(bond.coupon_paid_until, 10)

    # --- failures ---

    def test_coupon_payment_pointer_before_creation_fails(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=4, creation=5,
        )

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_recipient_not_treasury_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=10)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=os.urandom(32),
            amount=100, code=TransactionCode.TREASURY_COUPON,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, block, tx_hash)
        self.assertEqual(block.receipts[-1].status, STATUS_FAILED)

    def test_amount_zero_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=10)
        with self.assertRaises(ValueError):
            create_transaction(
                chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
                amount=0, code=TransactionCode.TREASURY_COUPON,
                bond_transaction_id=bond_tx_id, secret_key=sender_key,
            )

    def test_no_user_record_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        # treasury with no user record for sender
        seed_treasury_account(self.node, block, treasury_balance=100_000)
        bond_tx_id = os.urandom(32)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=100, code=TransactionCode.TREASURY_COUPON,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, block, tx_hash)
        self.assertEqual(block.receipts[-1].status, STATUS_FAILED)

    def test_amount_not_multiple_of_payment_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=10)

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, 150)

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_below_one_payment_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=10)

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, PAYMENT - 1)

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_fully_paid_bond_fails(self):
        block = self.block
        sender_pk, sender_key = seed_sender_account(block, balance=1_000_000)
        # coupon_paid_until == 0 means redeemed
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=0)

        receipt = self._pay_coupon(block, sender_pk, sender_key, bond_tx_id, 100)

        self.assertEqual(receipt.status, STATUS_FAILED)


if __name__ == "__main__":
    unittest.main()
