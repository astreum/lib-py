"""Validation tests for the TREASURY_CLOSE (0x23) transaction code.

A close ends an open perpetual loan. Every type is priced at the buyout price
``ceil(payment_amount / r)``. A secured loan pays that price plus its
arrears at face value; an unsecured loan pays the price and writes its
arrears off to ``defaulted``.

Overdue convention: ``paid_until_block`` is the last block whose payment is
settled, so ``overdue_blocks = max(0, current_height - paid_until_block)``.
A close sets ``paid_until_block = 0``.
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
    LoanType,
    TreasuryLoanRecord,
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
    seed_user_with_loan,
    store_tx,
)

PAYMENT = 100
PRINCIPAL = 450
# The settlement rate is weighted_fees / weighted_balance = 1000 / 1_000_000
# = 1/1000, so a payment of 100 closes at 100_000. Every sender must be
# funded well above that.
SENDER_BALANCE = 100_000_000
RATE = Fraction(1, 1000)


def price_at(payment=PAYMENT):
    """Return the buyout price of *payment* per block at the fixture rate."""
    return (payment * RATE.denominator + RATE.numerator - 1) // RATE.numerator


class TestTreasuryClose(unittest.TestCase):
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

    def _seed_loan(
        self,
        block,
        sender_pk,
        *,
        paid_until,
        creation=0,
        loan_type=LoanType.SECURED,
        payment_amount=PAYMENT,
        principal=PRINCIPAL,
        owner=TREASURY_ADDRESS,
        user_balance=10_000,
        treasury_balance=100_000,
    ):
        loan_tx_id = os.urandom(32)
        loan = TreasuryLoanRecord(
            creation_block_number=creation,
            loan_type=loan_type,
            discounted_amount=principal,
            payment_amount=payment_amount,
            paid_until_block=paid_until,
            owner=owner,
        )
        treasury = seed_treasury_account(
            self.node, block, treasury_balance=treasury_balance,
        )
        seed_user_with_loan(
            self.node, treasury,
            sender=sender_pk, user_balance=user_balance,
            loan_tx_id=loan_tx_id, loan=loan,
        )
        return treasury, loan_tx_id, loan

    def _get_user_and_loan(self, block, sender_pk, loan_tx_id):
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        user_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        user = TreasuryUserRecord.from_storage(self.node, user_head)
        loans_trie = RadixTree(root_hash=bytes(user.loans_root_hash))
        loan_head = get_from_radix_tree(loans_trie, self.node, loan_tx_id)
        loan = TreasuryLoanRecord.from_storage(self.node, loan_head)
        return user, loan

    def _close(self, block, sender_pk, sender_key, loan_tx_id, amount, *, counter=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_CLOSE,
            loan_transaction_id=loan_tx_id, secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    def _repay(self, block, sender_pk, sender_key, loan_tx_id, amount, *, counter=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_REPAY,
            loan_transaction_id=loan_tx_id, secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    # --- secured success ---

    def test_close_secured_pays_the_price_without_catchup(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=5)
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.paid_until_block, 0)
        self.assertEqual(loan.missed_count, 0)
        self.assertEqual(user.total_interest_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - price - receipt.total_fee,
        )

    def test_close_secured_charges_the_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=5)
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, total_cost)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.paid_until_block, 0)
        self.assertEqual(user.total_interest_paid, 3 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + total_cost,
        )

    def test_close_secured_refunds_excess_to_the_sender_account(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=5)
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._close(
            block, sender_pk, sender_key, loan_tx_id, total_cost + 350,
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
        user, _ = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(user.balance, 10_000)  # refund is not staked

    def test_close_secured_pays_the_whole_cost_to_the_owner(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        owner = os.urandom(32)
        block.accounts.set_account(owner, create_account(balance=7))
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, owner=owner,
        )
        treasury_before = treasury.balance
        total_cost = price_at() + 3 * PAYMENT

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, total_cost)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before,
        )
        self.assertEqual(
            block.accounts.get_account(owner, self.node).balance,
            7 + total_cost,
        )

    # --- secured overdue boundary ---

    def test_close_secured_at_exactly_the_current_block_has_no_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=8)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(user.total_interest_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_secured_one_block_before_the_current_block_has_one_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=7)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(
            block, sender_pk, sender_key, loan_tx_id, price + PAYMENT,
        )

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(user.total_interest_paid, PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price + PAYMENT,
        )

    def test_close_secured_with_a_prepaid_pointer_has_no_catchup(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=9)
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, _ = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(user.total_interest_paid, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_secured_insufficient_for_the_catchup_fails(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(block, sender_pk, paid_until=5)

        receipt = self._close(
            block, sender_pk, sender_key, loan_tx_id,
            price_at() + 3 * PAYMENT - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    # --- unsecured success ---

    def test_close_unsecured_charges_the_price_and_writes_off_arrears(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, loan_type=LoanType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.paid_until_block, 0)
        self.assertEqual(loan.missed_count, 3)
        self.assertEqual(user.defaulted, 3 * PAYMENT)
        # An unsecured close writes off arrears; their face value is not
        # interest, so nothing reaches total_interest_paid.
        self.assertEqual(user.total_interest_paid, 0)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_after_a_repay_write_off_retains_the_earlier_loss(self):
        # A repay that writes off blocks, then a clean close: the three
        # counters accumulate across both events and never reset at close.
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, loan_type=LoanType.UNSECURED,
        )

        repay_receipt = self._repay(
            block, sender_pk, sender_key, loan_tx_id, PAYMENT,
        )
        self.assertEqual(repay_receipt.status, STATUS_SUCCESS)
        _, after_repay = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(after_repay.missed_count, 3)  # blocks 6, 7, 8
        self.assertEqual(after_repay.paid_until_block, 9)

        # The pointer is ahead of the chain, so the close writes off nothing
        # new. The earlier write-off must still stand.
        close_receipt = self._close(
            block, sender_pk, sender_key, loan_tx_id, price_at(), counter=1,
        )

        self.assertEqual(close_receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.paid_until_block, 0)
        self.assertEqual(loan.missed_count, 3)
        self.assertEqual(user.defaulted, 3 * PAYMENT)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)

    def test_close_unsecured_refunds_excess_to_the_sender_account(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, loan_type=LoanType.UNSECURED,
        )
        sender_before = block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price + 350)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        sender = block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before - price - receipt.total_fee,
        )
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_unsecured_credits_a_non_treasury_owner(self):
        block = self._make_block(height=5)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        owner = os.urandom(32)
        block.accounts.set_account(owner, create_account(balance=3))
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, loan_type=LoanType.UNSECURED,
            owner=owner,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(block.accounts.get_account(owner, self.node).balance, 3 + price)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before,
        )

    def test_close_unsecured_insufficient_amount_fails(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=5, loan_type=LoanType.UNSECURED,
        )

        receipt = self._close(
            block, sender_pk, sender_key, loan_tx_id, price_at() - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    # --- unsecured overdue boundary ---

    def test_close_unsecured_at_exactly_the_current_block_writes_off_nothing(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=8, loan_type=LoanType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.missed_count, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_unsecured_one_block_before_the_current_block_writes_off_one(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=7, loan_type=LoanType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.missed_count, 1)
        self.assertEqual(user.defaulted, PAYMENT)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), PAYMENT)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    def test_close_unsecured_with_a_prepaid_pointer_writes_off_nothing(self):
        block = self._make_block(height=8)
        sender_pk, sender_key = seed_sender_account(block, balance=SENDER_BALANCE)
        treasury, loan_tx_id, _ = self._seed_loan(
            block, sender_pk, paid_until=9, loan_type=LoanType.UNSECURED,
        )
        treasury_before = treasury.balance
        price = price_at()

        receipt = self._close(block, sender_pk, sender_key, loan_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user, loan = self._get_user_and_loan(block, sender_pk, loan_tx_id)
        self.assertEqual(loan.missed_count, 0)
        self.assertEqual(user.defaulted, 0)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            treasury_before + price,
        )

    # --- failures ---

    def test_close_insufficient_amount_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(self.block, sender_pk, paid_until=10)

        receipt = self._close(
            self.block, sender_pk, sender_key, loan_tx_id, price_at() - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_close_no_user_record_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        seed_treasury_account(self.node, self.block, treasury_balance=100_000)
        loan_tx_id = os.urandom(32)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=500, code=TransactionCode.TREASURY_CLOSE,
            loan_transaction_id=loan_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_close_already_closed_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(self.block, sender_pk, paid_until=0)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=500, code=TransactionCode.TREASURY_CLOSE,
            loan_transaction_id=loan_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_close_recipient_not_treasury_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(self.block, sender_pk, paid_until=10)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=os.urandom(32),
            amount=500, code=TransactionCode.TREASURY_CLOSE,
            loan_transaction_id=loan_tx_id, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_close_amount_zero_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=SENDER_BALANCE)
        _, loan_tx_id, _ = self._seed_loan(self.block, sender_pk, paid_until=10)
        with self.assertRaises(ValueError):
            create_transaction(
                chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
                amount=0, code=TransactionCode.TREASURY_CLOSE,
                loan_transaction_id=loan_tx_id, secret_key=sender_key,
            )


if __name__ == "__main__":
    unittest.main()
