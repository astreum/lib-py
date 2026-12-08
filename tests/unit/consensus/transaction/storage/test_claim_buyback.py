"""A `CLAIM_COST` bond buys out at the discount rate and ends.

The rules under test (Plan B, Task 5, Spec 3):

- A buyback pays ``ceil(coupon / r)``, the bond's coupon stream
  discounted at the closing rate, to the bond's ``holder``. The treasury is
  paid when it owns the bond, the buyer when the bond was sold. The price
  never re-derives the payment from the principal: a bond opened at one
  rate pays the same stream at a later one.
- The price does not depend on the block height. At one rate it is the
  same at every height.
- The bond ends with the redeemed sentinel ``coupon_paid_until = 0``. Nothing
  of it is owed after that: a later settlement nets no service, and a second
  buyback is rejected.
- The payment is the exact price: the receipt refunds the excess of the
  transaction amount over it, and a short amount fails without moving holder
  money.
- Only the issuer can buy out the debt. It is the issuer's personal
  debt: the bond is looked up in the sender's own treasury record, so a
  stranger's transaction finds no bond.
- A issuer who owns the bond pays himself. The price and the refund land
  on the same account object, so the buyback costs the cash fees only.
- A zero rate has no price, and the buyback fails closed: no money moves and
  the bond stays open.
- The buyback records no default on the arrears: ``defaulted_blocks``, ``defaulted``, and the
  global default total stay flat, and ``total_coupons_paid`` does not
  change. The price is a purchase, not interest.

Rate fixture is hand-checkable. The previous block stores
``weighted_fees = 1`` and ``weighted_balance = 4``, so the rate is ``1/4``
at every height. A stored payment of 100 prices at ``100 * 4 = 400``.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
HELPERS_DIR = Path(__file__).resolve().parents[2] / "validation"
if str(HELPERS_DIR) not in sys.path:
    sys.path.insert(0, str(HELPERS_DIR))

from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.redeem import handle_treasury_redeem
from astreum.consensus.transaction.treasury.bonds import (
    load_user_bond,
    settle_claim_payout,
)
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    load_user_record,
)

from _helpers import (
    _FakeNode,
    flush_pending,
    make_block,
    make_previous_block,
    seed_account,
    seed_sender_account,
    seed_storage_account,
    seed_treasury_account,
    seed_user_with_bond,
    store_tx,
)

PRINCIPAL = 2_000
PAYMENT = 100
TREASURY_BALANCE = 100_000
# The rate is 1/4 at every height, so the price is ceil(100 * 4) = 400.
PRICE_AT_ONE = 400
PRICE_AT_TWO = 400


class TestClaimBuyback(unittest.TestCase):
    """A `CLAIM_COST` bond is bought back at the bond price and redeemed."""

    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_fee=1,
            cumulative_total_balance=4,
            )
        self.block = make_block(self.node, self.prev_block, height=1)
        seed_storage_account(self.block)

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def _seed_bond(
        self,
        issuer: bytes,
        *,
        height: int = 1,
        coupon_paid_until: int | None = None,
        holder: bytes = TREASURY_ADDRESS,
        principal: int = PRINCIPAL,
        payment: int = PAYMENT,
    ) -> bytes:
        """Seed one open `CLAIM_COST` bond and return its trie key."""
        bond_id = os.urandom(32)
        bond = TreasuryBondRecord(
            issue_block=height,
            bond_type=BondType.CLAIM_COST,
            face_value=principal,
            coupon=payment,
            coupon_paid_until=(
                height if coupon_paid_until is None else coupon_paid_until
            ),
            holder=holder,
        )
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=TREASURY_BALANCE
        )
        seed_user_with_bond(
            self.node,
            treasury,
            sender=issuer,
            user_balance=0,
            bond_tx_id=bond_id,
            bond=bond,
        )
        return bond_id

    def _close(
        self,
        sender: bytes,
        key,
        bond_id: bytes,
        amount: int,
        *,
        counter: int = 0,
    ):
        """Apply one `TREASURY_REDEEM` transaction and flush its writes."""
        tx = create_transaction(
            chain_id=1,
            counter=counter,
            sender=sender,
            recipient=TREASURY_ADDRESS,
            amount=amount,
            code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_id,
            secret_key=key,
        )
        apply_transaction(self.node, self.block, store_tx(self.node, tx))
        flush_pending(self.node, self.block)
        return self.block.receipts[-1]

    def _bond(self, issuer: bytes, bond_id: bytes) -> TreasuryBondRecord:
        """Load one bond after flushing the block's pending expressions."""
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        bond = load_user_bond(
            node=self.node,
            treasury_account=treasury,
            issuer=issuer,
            bond_transaction_id=bond_id,
        )
        self.assertIsNotNone(bond)
        return bond

    def _user_record(self, issuer: bytes):
        """Load the issuer's treasury user record."""
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        return load_user_record(self.node, treasury.data, issuer)

    def _balance(self, address: bytes) -> int:
        """Return one account's balance."""
        account = self.block.accounts.get_account(address, self.node)
        return account.balance if account is not None else 0

    # ------------------------------------------------------------------
    # price and payee
    # ------------------------------------------------------------------

    def test_buyback_pays_the_price_to_the_treasury_and_closes_the_bond(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, bond_id)
        self.assertEqual(bond.bond_type, BondType.CLAIM_COST)
        self.assertEqual(bond.coupon_paid_until, 0)
        # The record keeps its identity.
        self.assertEqual(bond.face_value, PRINCIPAL)
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PRICE_AT_ONE
        )
        # The sender pays exactly the price plus the cash fees.
        self.assertEqual(
            self._balance(sender), sender_before - PRICE_AT_ONE - receipt.total_fee
        )

    def test_the_price_follows_the_rate_at_two_heights(self):
        self.block = make_block(self.node, self.prev_block, height=2)
        seed_storage_account(self.block)
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender, height=2)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_TWO)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)
        # The rate is 1/4 at height 1 and at height 2: the height does not
        # price the bond.
        self.assertEqual(PRICE_AT_ONE, PRICE_AT_TWO)
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PRICE_AT_TWO
        )

    def test_a_small_principal_is_priced_from_its_one_unit_payment(self):
        # A principal times the rate is below one unit, so the bond pays 1
        # per block. The price is that payment over the rate: 1 * 4 = 4.
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender, principal=1, payment=1)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, 4)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before + 4)

    def test_a_buyback_pays_a_bought_bonds_owner_not_the_treasury(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        holder = os.urandom(32)
        seed_account(self.block, holder, balance=0)
        bond_id = self._seed_bond(sender, holder=holder)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._balance(holder), PRICE_AT_ONE)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)

    def test_a_self_owned_bond_buyback_nets_to_the_fees(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        # The issuer bought his own bond back first. The buyback then pays
        # the price to the same account object that pays it.
        bond_id = self._seed_bond(sender, holder=sender)
        sender_before = self._balance(sender)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE + 5_000)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)
        # The price and the refund cancel: only the cash fees leave.
        self.assertEqual(
            self._balance(sender), sender_before - receipt.total_fee
        )

    def test_the_buyback_refunds_the_excess(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE + 5_000)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PRICE_AT_ONE
        )
        self.assertEqual(
            self._balance(sender), sender_before - PRICE_AT_ONE - receipt.total_fee
        )

    # ------------------------------------------------------------------
    # rejections
    # ------------------------------------------------------------------

    def test_a_buyback_below_the_price_fails(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE - 1)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 1)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        # Only the fees leave a rejected transaction.
        self.assertEqual(
            self._balance(sender), sender_before - receipt.total_fee
        )

    def test_a_redeemed_bond_cannot_be_bought_out_twice(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        self.assertEqual(
            self._close(sender, key, bond_id, PRICE_AT_ONE).status, STATUS_SUCCESS
        )
        treasury_after = self._balance(TREASURY_ADDRESS)
        sender_after = self._balance(sender)

        receipt = self._close(sender, key, bond_id, PRICE_AT_ONE, counter=1)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_after)
        self.assertEqual(self._balance(sender), sender_after - receipt.total_fee)

    def test_a_stranger_cannot_buy_out_another_accounts_bond(self):
        issuer, _ = seed_sender_account(self.block, balance=1_000_000)
        stranger, stranger_key = seed_sender_account(
            self.block, balance=1_000_000
        )
        bond_id = self._seed_bond(issuer)
        stranger_before = self._balance(stranger)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(stranger, stranger_key, bond_id, PRICE_AT_ONE)

        self.assertEqual(receipt.status, STATUS_FAILED)
        # The debt is the issuer's: the bond stays open and untouched.
        self.assertEqual(self._bond(issuer, bond_id).coupon_paid_until, 1)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        self.assertEqual(
            self._balance(stranger), stranger_before - receipt.total_fee
        )

    def test_a_zero_rate_fails_closed_without_moving_money(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)
        # A previous block with no weighted fees gives a zero rate, so the
        # bond has no price. This calls the handler directly to pin its
        # fail-closed rule.
        self.block.previous_block = make_previous_block(
            cumulative_fee=0, cumulative_total_balance=4,
        )
        tx = create_transaction(
            chain_id=1,
            counter=0,
            sender=sender,
            recipient=TREASURY_ADDRESS,
            amount=PRICE_AT_ONE,
            code=TransactionCode.TREASURY_REDEEM,
            bond_transaction_id=bond_id,
            secret_key=key,
        )

        status = handle_treasury_redeem(
            node=self.node, block=self.block, transaction=tx
        )

        self.assertEqual(status, STATUS_FAILED)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 1)
        self.assertEqual(self._balance(sender), sender_before)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)

    # ------------------------------------------------------------------
    # nothing remains owed
    # ------------------------------------------------------------------

    def test_a_bought_out_bond_accrues_no_service_at_settlement(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        self.assertEqual(
            self._close(sender, key, bond_id, PRICE_AT_ONE).status, STATUS_SUCCESS
        )
        treasury_before = self._balance(TREASURY_ADDRESS)
        interest_before = self._user_record(sender).total_coupons_paid

        # A claim settled long after the buyback finds no open bond to net.
        self.block.height = 100
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        payout = 1_000_000
        result = settle_claim_payout(
            node=self.node,
            block=self.block,
            accounts=self.block.accounts,
            treasury_account=treasury,
            issuer=sender,
            payout=payout,
        )

        self.assertEqual(result, payout)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)
        self.assertEqual(
            self._user_record(sender).total_coupons_paid, interest_before
        )

    def test_the_buyback_writes_nothing_off(self):
        self.block = make_block(self.node, self.prev_block, height=2)
        seed_storage_account(self.block)
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        # One block of arrears: the pointer is below the current height. The
        # buyback ends the bond without a default.
        bond_id = self._seed_bond(
            sender, height=1, coupon_paid_until=1
        )
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._close(sender, key, bond_id, PRICE_AT_TWO)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, bond_id)
        user_record = self._user_record(sender)
        # The holder receives exactly the price: no arrears are added to it.
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PRICE_AT_TWO
        )
        self.assertEqual(
            self._balance(sender), sender_before - PRICE_AT_TWO - receipt.total_fee
        )
        self.assertEqual(bond.defaulted_blocks, 0)
        self.assertEqual(user_record.defaulted, 0)
        self.assertEqual(user_record.total_coupons_paid, 0)
        self.assertEqual(getattr(self.block, "global_defaulted", 0), 0)


if __name__ == "__main__":
    unittest.main()
