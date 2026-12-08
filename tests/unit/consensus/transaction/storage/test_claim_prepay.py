"""`CLAIM_COST` bonds prepay through Plan 2's handler with no new path.

The rules under test (Plan B, Task 4):

- `TREASURY_COUPON` accepts a `CLAIM_COST` bond as it accepts every other
  bond type. Paying ``N * coupon`` advances ``coupon_paid_until`` by
  ``N``, credits the payment to the bond's `holder` (the treasury by
  default), and drops the sender's balance by the payment.
- Prepaid blocks accrue no service: after a prepay, settlement nets zero
  service on that bond and leaves its pointer alone.
- A prepay of a clean bond keeps `defaulted_blocks` and the default totals
  flat.
- A `CLAIM_COST` bond takes no default branch. Arrears stay on the pointer
  like a secured bond's arrears.
- The whole-multiple rule rejects a partial payment, and a redeemed bond
  (``coupon_paid_until == 0``) is rejected.

No source file changes in this task. The handler's only bond-type branch is
the `UNSECURED` default.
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
    seed_sender_account,
    seed_storage_account,
    seed_treasury_account,
    seed_user_with_bond,
    store_tx,
)

PAYMENT = 100
HEIGHT = 5


class TestClaimCostPrepay(unittest.TestCase):
    """The existing prepay handler serves `CLAIM_COST` bonds unchanged."""

    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block()
        self.block = make_block(self.node, self.prev_block, height=HEIGHT)
        seed_storage_account(self.block)

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def _seed_bond(
        self,
        sender: bytes,
        *,
        coupon_paid_until: int = HEIGHT,
        coupon: int = PAYMENT,
        issue_block: int = HEIGHT,
    ) -> bytes:
        """Seed one open `CLAIM_COST` bond and return its trie key."""
        bond_id = os.urandom(32)
        bond = TreasuryBondRecord(
            issue_block=issue_block,
            bond_type=BondType.CLAIM_COST,
            face_value=2_000,
            coupon=coupon,
            coupon_paid_until=coupon_paid_until,
        )
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=0
        )
        seed_user_with_bond(
            self.node,
            treasury,
            sender=sender,
            user_balance=0,
            bond_tx_id=bond_id,
            bond=bond,
        )
        return bond_id

    def _pay_coupon(self, sender: bytes, key: bytes, bond_id: bytes, amount: int):
        """Apply one `TREASURY_COUPON` transaction and flush its writes."""
        tx = create_transaction(
            chain_id=1,
            counter=0,
            sender=sender,
            recipient=TREASURY_ADDRESS,
            amount=amount,
            code=TransactionCode.TREASURY_COUPON,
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
    # prepay through Plan 2's handler
    # ------------------------------------------------------------------

    def test_a_claim_cost_bond_prepays_through_the_existing_handler(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, 3 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, bond_id)
        self.assertEqual(bond.bond_type, BondType.CLAIM_COST)
        self.assertEqual(bond.coupon_paid_until, HEIGHT + 3)
        self.assertEqual(bond.defaulted_blocks, 0)
        # The whole payment is credited to the bond's holder, the treasury.
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + 3 * PAYMENT
        )
        # The payment leaves the sender, plus the cash fees of the tx.
        self.assertEqual(
            self._balance(sender),
            sender_before - 3 * PAYMENT - receipt.total_fee,
        )
        user_record = self._user_record(sender)
        self.assertEqual(user_record.total_coupons_paid, 3 * PAYMENT)
        self.assertEqual(user_record.defaulted, 0)

    def test_prepaid_blocks_accrue_no_service_at_settlement(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        self.assertEqual(
            self._pay_coupon(sender, key, bond_id, 3 * PAYMENT).status, STATUS_SUCCESS
        )
        # The pointer runs three blocks ahead of the chain.
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT + 3)
        treasury_before = self._balance(TREASURY_ADDRESS)
        interest_before = self._user_record(sender).total_coupons_paid

        # Settle at a height the prepay already covers.
        self.block.height = HEIGHT + 2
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

        # No service is due, so the whole payout reaches the sender.
        self.assertEqual(result, payout)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        self.assertEqual(
            self._user_record(sender).total_coupons_paid, interest_before
        )
        # The settled pointer is not pulled backwards to the height.
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT + 3)

    def test_defaulted_blocks_and_defaults_stay_flat_through_a_prepay(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, bond_id)
        self.assertEqual(bond.defaulted_blocks, 0)
        user_record = self._user_record(sender)
        self.assertEqual(user_record.defaulted, 0)
        self.assertEqual(getattr(self.block, "global_defaulted", 0), 0)

    def test_claim_cost_arrears_are_not_defaulted(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        # Three blocks of arrears: the pointer is below the current height.
        # The bond was issued earlier, so the malformed-pointer guard does
        # not apply.
        bond_id = self._seed_bond(
            sender, coupon_paid_until=HEIGHT - 3, issue_block=0
        )

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, bond_id)
        # Only the one paid block moves the pointer. No default to h.
        self.assertEqual(bond.coupon_paid_until, HEIGHT - 2)
        self.assertEqual(bond.defaulted_blocks, 0)
        user_record = self._user_record(sender)
        self.assertEqual(user_record.defaulted, 0)
        self.assertEqual(getattr(self.block, "global_defaulted", 0), 0)

    # ------------------------------------------------------------------
    # rejections stay shared with every bond type
    # ------------------------------------------------------------------

    def test_a_partial_payment_is_rejected(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT + 1)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        # Only the fees leave a rejected transaction.
        self.assertEqual(
            self._balance(sender), sender_before - receipt.total_fee
        )

    def test_a_redeemed_bond_is_rejected(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender, coupon_paid_until=0)

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, 0)


if __name__ == "__main__":
    unittest.main()
