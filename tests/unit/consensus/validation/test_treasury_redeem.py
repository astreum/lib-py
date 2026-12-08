"""Validation tests for the TREASURY_REDEEM (0x23) transaction code.

A redemption ends an open perpetual bond. Every type is priced at the bond price
``ceil(coupon / r)``. A secured bond pays that price plus its
arrears at face value; an unsecured bond pays the price and writes its
arrears off to ``defaulted``.

Overdue convention: ``coupon_paid_until`` is the last block whose payment is
settled, so ``overdue_blocks = max(0, current_height - coupon_paid_until)``.
A redemption sets ``coupon_paid_until = 0``.
"""

import os
import sys
import unittest
from fractions import Fraction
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
# The discount rate is weighted_fees / weighted_balance = 1000 / 1_000_000
# = 1/1000, so a coupon of 100 redeems at 100_000. Every sender must be
# funded well above that.
SENDER_BALANCE = 100_000_000
RATE = Fraction(1, 1000)


def price_at(payment=PAYMENT):
    """Return the bond price of *coupon* per block at the fixture rate."""
    return (payment * RATE.denominator + RATE.numerator - 1) // RATE.numerator


class TestTreasuryRedeem(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=1_000_000, cumulative_fee=1000,
            )
        self.block = make_block(self.node, self.prev_block, height=5)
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
        holder=TREASURY_ADDRESS,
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
            holder=holder,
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

    def _redeem(self, block, sender_pk, sender_key, bond_tx_id, amount, *, counter=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    def _pay_coupon(self, block, sender_pk, sender_key, bond_tx_id, amount, *, counter=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_COUPON,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    # --- secured success ---

    def test_redeem_secured_pays_the_price_without_catchup(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 0)
        self.assertEqual(bond.defaulted_blocks, 0)
        self.assertEqual(user.total_coupons_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - price - receipt.total_fee,
        )

    def test_redeem_secured_charges_the_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, total_cost)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 0)
        self.assertEqual(user.total_coupons_paid, 3 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + total_cost,
        )

    def test_redeem_secured_refunds_excess_to_the_sender_account(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._redeem(
            block, sender_pk, sender_key, bond_tx_id, total_cost + 350,
        )

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - total_cost - receipt.total_fee,
        )
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + total_cost,
        )
        user, _ = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(user.balance, 10_000)  # refund is not staked

    def test_redeem_secured_pays_the_whole_cost_to_the_owner(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=7))
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, holder=holder,
        )
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, total_cost)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before,
        )
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance,
            7 + total_cost,
        )

    # --- secured overdue boundary ---

    def test_redeem_secured_at_exactly_the_current_block_has_no_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=8)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(user.total_coupons_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_secured_one_block_before_the_current_block_has_one_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=7)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(
            block, sender_pk, sender_key, bond_tx_id, price + PAYMENT,
        )

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(user.total_coupons_paid, PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price + PAYMENT,
        )

    def test_redeem_secured_with_a_prepaid_pointer_has_no_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=9)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(user.total_coupons_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_secured_insufficient_for_the_catchup_fails(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(block, sender_pk, paid_until=5)

        receipt = self._redeem(
            block, sender_pk, sender_key, bond_tx_id,
            price_at() + 3 * PAYMENT - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    # --- unsecured success ---

    def test_redeem_unsecured_charges_the_price_and_writes_off_arrears(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 0)
        self.assertEqual(bond.defaulted_blocks, 3)
        self.assertEqual(user.defaulted, 3 * PAYMENT)
        # An unsecured redemption defaults on the arrears; their face value is not
        # interest, so nothing reaches total_coupons_paid.
        self.assertEqual(user.total_coupons_paid, 0)
        self.assertEqual((block.statistics.total_defaulted if block.statistics else 0), 3 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_after_a_coupon_payment_default_retains_the_earlier_loss(self):
        # A coupon payment that defaults on blocks, then a clean redemption: the three
        # counters accumulate across both events and never reset at redemption.
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
        )

        coupon_receipt = self._pay_coupon(
            block, sender_pk, sender_key, bond_tx_id, PAYMENT,
        )
        self.assertEqual(coupon_receipt.status, STATUS_SUCCESS)
        _, after_coupon = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(after_coupon.defaulted_blocks, 3)  # blocks 6, 7, 8
        self.assertEqual(after_coupon.coupon_paid_until, 9)

        # The pointer is ahead of the chain, so the redemption defaults on nothing
        # new. The earlier default must still stand.
        redeem_receipt = self._redeem(
            block, sender_pk, sender_key, bond_tx_id, price_at(), counter=1,
        )

        self.assertEqual(redeem_receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 0)
        self.assertEqual(bond.defaulted_blocks, 3)
        self.assertEqual(user.defaulted, 3 * PAYMENT)
        self.assertEqual((block.statistics.total_defaulted if block.statistics else 0), 3 * PAYMENT)

    def test_redeem_unsecured_refunds_excess_to_the_sender_account(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
        )
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price + 350)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - price - receipt.total_fee,
        )
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_unsecured_credits_a_non_treasury_owner(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=3))
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
            holder=holder,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(block.accounts.get_account(holder, self.node).balance, 3 + price)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before,
        )

    def test_redeem_unsecured_insufficient_amount_fails(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=5, bond_type=BondType.UNSECURED,
        )

        receipt = self._redeem(
            block, sender_pk, sender_key, bond_tx_id, price_at() - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    # --- unsecured overdue boundary ---

    def test_redeem_unsecured_at_exactly_the_current_block_writes_off_nothing(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=8, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.defaulted_blocks, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual((block.statistics.total_defaulted if block.statistics else 0), 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_unsecured_one_block_before_the_current_block_writes_off_one(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=7, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.defaulted_blocks, 1)
        self.assertEqual(user.defaulted, PAYMENT)
        self.assertEqual((block.statistics.total_defaulted if block.statistics else 0), PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_redeem_unsecured_with_a_prepaid_pointer_writes_off_nothing(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, bond_tx_id, _ = self._seed_bond(
            block, sender_pk, paid_until=9, bond_type=BondType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._redeem(block, sender_pk, sender_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, bond = self._get_user_and_bond(block, sender_pk, bond_tx_id)
        self.assertEqual(bond.defaulted_blocks, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    # --- failures ---

    def test_redeem_insufficient_amount_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(self.block, sender_pk, paid_until=10)

        receipt = self._redeem(
            self.block, sender_pk, sender_key, bond_tx_id, price_at() - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_redeem_no_user_record_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        seed_treasury_account(self.node, self.block, treasury_balance=100_000)
        bond_tx_id = os.urandom(32)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=500, code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_redeem_already_redeemed_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(self.block, sender_pk, paid_until=0)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=500, code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_redeem_recipient_not_treasury_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(self.block, sender_pk, paid_until=10)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=os.urandom(32),
            amount=500, code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_redeem_amount_zero_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, bond_tx_id, _ = self._seed_bond(self.block, sender_pk, paid_until=10)
        with self.assertRaises(ValueError):
            create_transaction(
                chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
                amount=0, code=TransactionCode.TREASURY_REDEEM,
                bond_transaction_id=bond_tx_id, secret_key=sender_key,
            )


if __name__ == "__main__":
    unittest.main()
