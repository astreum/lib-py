"""Validation tests for the TREASURY_BUY (0x25) transaction code.

A purchase transfers a bond's ownership for its price at the discount rate of
the buying block:

    price = ceil(coupon / r)

The buyer pays the price and the ``tx.amount - price`` excess never leaves the
buyer's account, so the buyer needs only ``price`` in balance. The price goes
to the current holder (or the treasury when it owns the bond). The pointer does
not move.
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
from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.consensus.transaction.treasury.buy import handle_treasury_buy
from astreum.consensus.transaction.treasury.utils import bond_price
from astreum.expression import NIL, bytes_, link
from astreum.storage.radix import (
    RadixTree,
    get_from_radix_tree,
)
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
TREASURY_BALANCE = 100_000


def _buy_data(bond_tx_id):
    """Encode a buy's data: a one-element link-list holding the bond id."""
    return link(bytes_(bond_tx_id), NIL)


class TestTreasuryBuy(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()

    def _make_block(self, height, *, fee=1000, stake=100_000):
        prev_block = make_previous_block(
            cumulative_total_balance=stake, cumulative_fee=fee,
            )
        block = make_block(self.node, prev_block, height=height)
        seed_storage_account(block)
        return block

    def _price(self, block, coupon=PAYMENT):
        """The rate price at *block*: ceil(coupon / r)."""
        rate = calculate_rate_fraction(block)
        return (
            coupon * rate.denominator + rate.numerator - 1
        ) // rate.numerator

    def _seed_bond_tx(self, issuer_pk):
        """Store a real issue transaction; the bond is keyed by its hash.

        ``TREASURY_BUY`` finds the issuer through the bond's issuing
        transaction, so the trie key must be a stored transaction hash.
        """
        bond_tx = create_transaction(
            chain_id=1, counter=0, sender=issuer_pk,
            recipient=TREASURY_ADDRESS, amount=PRINCIPAL,
            code=TransactionCode.TREASURY_ISSUE,
        )
        return store_tx(self.node, bond_tx)

    def _seed_bond(
        self,
        block,
        sender_pk,
        *,
        paid_until=5,
        creation=0,
        bond_type=BondType.SECURED,
        coupon=PAYMENT,
        principal=PRINCIPAL,
        holder=TREASURY_ADDRESS,
        user_balance=10_000,
        treasury_balance=TREASURY_BALANCE,
    ):
        bond_tx_id = self._seed_bond_tx(sender_pk)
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

    def _get_bond(self, block, sender_pk, bond_tx_id):
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        user_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        user = TreasuryUserRecord.from_storage(self.node, user_head)
        bonds_trie = RadixTree(root_hash=bytes(user.bonds_root_hash))
        bond_head = get_from_radix_tree(bonds_trie, self.node, bond_tx_id)
        return TreasuryBondRecord.from_storage(self.node, bond_head)

    def _buy(self, block, sender_pk, sender_key, bond_tx_id, amount, *, counter=0,
             recipient=TREASURY_ADDRESS):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=recipient,
            amount=amount, code=TransactionCode.TREASURY_BUY,
            data=_buy_data(bond_tx_id), secret_key=sender_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    def _apply_buy_handler_only(self, block, buyer_pk, bond_tx_id, amount):
        """Call the handler directly, without ``apply``'s snapshot rollback."""
        tx = create_transaction(
            chain_id=1, counter=0, sender=buyer_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_BUY,
            data=_buy_data(bond_tx_id),
        )
        return handle_treasury_buy(
            node=self.node, block=block, transaction=tx,
            transaction_hash=os.urandom(32),
        )

    # --- price and payment ---

    def test_buy_pays_the_discount_rate_price_and_transfers_ownership(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=7))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)
        price = self._price(block)
        buyer_before = block.accounts.get_account(buyer_pk, self.node).balance

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._get_bond(block, buyer_pk, bond_tx_id)
        self.assertEqual(bond.holder, buyer_pk)
        self.assertEqual(bond.coupon_paid_until, 5)  # a purchase moves no pointer
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance, 7 + price,
        )
        buyer = block.accounts.get_account(buyer_pk, self.node)
        self.assertEqual(buyer.balance, buyer_before - price - receipt.total_fee)

    def test_buy_price_rounds_up_at_the_discount_rate(self):
        block = self._make_block(height=5, fee=3, stake=1000)
        price = self._price(block)
        buyer_pk, buyer_key = seed_sender_account(block, balance=price + 100_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=0))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance, price,
        )

    def test_buyback_price_rounds_the_rate_division_up(self):
        self.assertEqual(
            bond_price(coupon=100, rate=Fraction(3, 7)), 234,
        )
        self.assertEqual(
            bond_price(coupon=100, rate=Fraction(1, 7)), 700,
        )

    def test_buy_refunds_the_excess_to_the_buyer(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=0))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)
        price = self._price(block)
        buyer_before = block.accounts.get_account(buyer_pk, self.node).balance

        receipt = self._buy(
            block, buyer_pk, buyer_key, bond_tx_id, price + 500,
        )

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        # The excess is not a charge: only the price and fees leave the buyer.
        buyer = block.accounts.get_account(buyer_pk, self.node)
        self.assertEqual(buyer.balance, buyer_before - price - receipt.total_fee)
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance, price,
        )

    def test_buy_from_the_treasury_credits_the_treasury(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk)  # treasury holder
        price = self._price(block)

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            TREASURY_BALANCE + price,
        )
        self.assertEqual(self._get_bond(block, buyer_pk, bond_tx_id).holder, buyer_pk)

    # --- failures ---

    def test_buy_below_the_price_fails(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=7))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)

        receipt = self._buy(
            block, buyer_pk, buyer_key, bond_tx_id, self._price(block) - 1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._get_bond(block, buyer_pk, bond_tx_id).holder, holder)
        self.assertEqual(block.accounts.get_account(holder, self.node).balance, 7)

    def test_buy_by_the_current_owner_fails(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(
            block, buyer_pk, holder=buyer_pk,
        )

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, self._price(block))

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_buy_of_a_redeemed_bond_fails(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=0))
        _, bond_tx_id, _ = self._seed_bond(
            block, buyer_pk, paid_until=0, holder=holder,
        )

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, self._price(block))

        self.assertEqual(receipt.status, STATUS_FAILED)

    def test_buy_succeeds_with_the_price_but_less_than_the_amount(self):
        # Ruled semantics: the buyer needs only ``price`` in balance. Nothing
        # is escrowed, so a balance below ``transaction.amount`` is enough.
        block = self._make_block(height=5)
        price = self._price(block)
        buyer_pk, buyer_key = seed_sender_account(block, balance=price + 100_000)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=0))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)
        buyer_before = block.accounts.get_account(buyer_pk, self.node).balance
        self.assertLess(buyer_before, price + 200_000)

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, price + 200_000)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            block.accounts.get_account(buyer_pk, self.node).balance,
            buyer_before - price - receipt.total_fee,
        )
        self.assertEqual(
            block.accounts.get_account(holder, self.node).balance, price,
        )

    def test_buy_fails_with_one_unit_less_than_the_price(self):
        block = self._make_block(height=5)
        price = self._price(block)
        buyer_pk, buyer_key = seed_sender_account(block, balance=price - 1)
        holder = os.urandom(32)
        block.accounts.set_account(holder, create_account(balance=0))
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, price)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(block.accounts.get_account(holder, self.node).balance, 0)

    def test_buy_from_a_missing_owner_account_fails(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)  # no account seeded
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)
        buyer_before = block.accounts.get_account(buyer_pk, self.node).balance

        receipt = self._buy(block, buyer_pk, buyer_key, bond_tx_id, self._price(block))

        self.assertEqual(receipt.status, STATUS_FAILED)
        # A failed tx keeps its fee but must not charge the price.
        self.assertEqual(
            block.accounts.get_account(buyer_pk, self.node).balance,
            buyer_before - receipt.total_fee,
        )

    def test_buy_handler_does_not_debit_before_the_owner_is_validated(self):
        # Direct call: ``apply`` would roll the debit back, hiding the order.
        block = self._make_block(height=5)
        buyer_pk, _ = seed_sender_account(block, balance=1_000_000)
        holder = os.urandom(32)  # no account seeded
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk, holder=holder)
        buyer_before = block.accounts.get_account(buyer_pk, self.node).balance

        status = self._apply_buy_handler_only(
            block, buyer_pk, bond_tx_id, self._price(block),
        )

        self.assertEqual(status, STATUS_FAILED)
        self.assertEqual(
            block.accounts.get_account(buyer_pk, self.node).balance, buyer_before,
        )

    def test_buyback_price_is_undefined_without_a_positive_rate(self):
        # ``calculate_rate_fraction`` returns ``Fraction(0)`` when the previous
        # block has no fee income, so the handler reaches the division and the
        # guard is load-bearing.
        self.assertIsNone(bond_price(coupon=PAYMENT, rate=Fraction(0)))
        self.assertIsNone(bond_price(coupon=PAYMENT, rate=None))
        self.assertIsNone(bond_price(coupon=0, rate=Fraction(1, 100)))

    def test_buy_recipient_not_treasury_fails(self):
        block = self._make_block(height=5)
        buyer_pk, buyer_key = seed_sender_account(block, balance=1_000_000)
        _, bond_tx_id, _ = self._seed_bond(block, buyer_pk)

        receipt = self._buy(
            block, buyer_pk, buyer_key, bond_tx_id, self._price(block),
            recipient=os.urandom(32),
        )

        self.assertEqual(receipt.status, STATUS_FAILED)


if __name__ == "__main__":
    unittest.main()
