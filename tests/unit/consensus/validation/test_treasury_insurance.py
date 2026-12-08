"""Per-interval insurance premiums on insured bonds (Plan C, Task 2).

The rules under test (Spec 4, Premiums; Plan C, Task 2; the design holder's
no-fund ruling):

- An insured bond carries ``default_premium``: one premium per block
  of service settled. `UNSECURED` (self-taken) and `CLAIM_COST` bonds are
  insured; a `SECURED` bond pays no premium.
- The premium is collected with the service, from the issuer:
  - on the coupon payment path, the issuer pays ``blocks * fee`` on top of the
    payment;
  - on the claim-netting path, the premium comes out of the claim payout
    after the service, and the bond holder still receives the whole service.
- Premiums are treasury income, like fees: they are credited to the treasury
  account's balance. THERE IS NO FUND: no ledger write, no sub-account key,
  no separate record anywhere in the treasury data trie.
- The premium rate comes from the existing smoothed estimator at issue.
  Nothing derives a rate from a ledger, because no ledger exists.
- A zero-fee bond collects nothing.
- A payout that covers the service but not the premium settles nothing,
  like a payout that cannot cover the service.

The premium fee value itself is set at issue (self-taken and claim-cost
alike: the measured estimator). These tests plant the fee on the bond record
to test the collection points only.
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

from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_SUCCESS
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
from astreum.storage.radix import get_from_radix_tree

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

PAYMENT = 100
FEE = 7
HEIGHT = 20
# The key the deleted fund ledger used. No record may ever appear at it.
FUND_KEY = b"\xff" * 31 + b"\xfe"


class TestTreasuryIntervalInsurance(unittest.TestCase):
    """The premium is treasury income; no fund exists."""

    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=1_000_000,
            cumulative_fee=1000,
            )
        self.block = make_block(self.node, self.prev_block, height=HEIGHT)
        seed_storage_account(self.block)

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def _seed_bond(
        self,
        issuer: bytes,
        *,
        bond_type: BondType = BondType.UNSECURED,
        default_premium: int = FEE,
        coupon_paid_until: int = HEIGHT,
        issue_block: int = HEIGHT,
        holder: bytes = TREASURY_ADDRESS,
    ) -> bytes:
        """Seed one open bond on a fresh treasury and return its id."""
        bond_id = os.urandom(32)
        bond = TreasuryBondRecord(
            issue_block=issue_block,
            bond_type=bond_type,
            face_value=2_000,
            coupon=PAYMENT,
            coupon_paid_until=coupon_paid_until,
            default_premium=default_premium,
            holder=holder,
        )
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=0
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

    def _pay_coupon(self, sender: bytes, key, bond_id: bytes, amount: int):
        """Apply one coupon payment and flush its writes."""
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

    def _treasury(self):
        return self.block.accounts.get_account(TREASURY_ADDRESS, self.node)

    def _bond(self, issuer: bytes, bond_id: bytes) -> TreasuryBondRecord:
        flush_pending(self.node, self.block)
        bond = load_user_bond(
            node=self.node,
            treasury_account=self._treasury(),
            issuer=issuer,
            bond_transaction_id=bond_id,
        )
        self.assertIsNotNone(bond)
        return bond

    def _assert_no_fund(self):
        """No fund record exists anywhere in the treasury data trie."""
        flush_pending(self.node, self.block)
        self.assertIsNone(
            get_from_radix_tree(self._treasury().data, self.node, FUND_KEY),
            "a fund record was written; premiums are treasury income only",
        )

    def _balance(self, address: bytes) -> int:
        account = self.block.accounts.get_account(address, self.node)
        return account.balance if account is not None else 0

    def _settle(self, issuer: bytes, payout: int) -> int:
        treasury = self._treasury()
        return settle_claim_payout(
            node=self.node,
            block=self.block,
            accounts=self.block.accounts,
            treasury_account=treasury,
            issuer=issuer,
            payout=payout,
        )

    # ------------------------------------------------------------------
    # the coupon payment path
    # ------------------------------------------------------------------

    def test_coupon_payment_credits_one_premium_per_paid_block_to_the_treasury(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, 3 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT + 3)
        premium = 3 * FEE
        # The holder side (the treasury) receives the service plus the
        # premium; the issuer pays both on top of the cash fees.
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + 3 * PAYMENT + premium
        )
        self.assertEqual(
            self._balance(sender),
            sender_before - 3 * PAYMENT - premium - receipt.total_fee,
        )
        self._assert_no_fund()

    def test_coupon_payment_pays_a_non_treasury_owner_the_service_and_the_treasury_the_premium(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        holder = os.urandom(32)
        seed_account(self.block, holder, balance=0)
        bond_id = self._seed_bond(sender, holder=holder)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, 2 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._balance(holder), 2 * PAYMENT)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before + 2 * FEE)
        self._assert_no_fund()

    def test_coupon_payment_of_a_zero_fee_bond_collects_nothing(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(sender, default_premium=0)
        sender_before = self._balance(sender)
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, 2 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + 2 * PAYMENT
        )
        self.assertEqual(
            self._balance(sender), sender_before - 2 * PAYMENT - receipt.total_fee
        )
        self._assert_no_fund()

    def test_coupon_payment_of_a_secured_bond_collects_no_premium(self):
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(
            sender, bond_type=BondType.SECURED, default_premium=FEE
        )
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        # The service only: the secured type is not insured.
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PAYMENT
        )
        self._assert_no_fund()

    def test_coupon_payment_from_arrears_pays_the_premium_only_on_paid_blocks(self):
        # The pointer sits five blocks behind, so five blocks are written off
        # and only the two paid blocks are settled. The written-off blocks buy
        # no service, so they pay no premium.
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(
            sender,
            coupon_paid_until=HEIGHT - 5,
            issue_block=0,
        )
        treasury_before = self._balance(TREASURY_ADDRESS)
        sender_before = self._balance(sender)

        receipt = self._pay_coupon(sender, key, bond_id, 2 * PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        premium = 2 * FEE
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + 2 * PAYMENT + premium
        )
        self.assertEqual(
            self._balance(sender),
            sender_before - 2 * PAYMENT - premium - receipt.total_fee,
        )
        bond = self._bond(sender, bond_id)
        self.assertEqual(bond.missed_coupons, 5)
        self.assertEqual(bond.coupon_paid_until, HEIGHT + 2)
        user_record = load_user_record(
            self.node, self._treasury().data, sender, contact=self.block.contact
        )
        self.assertEqual(user_record.defaulted, 5 * PAYMENT)
        self._assert_no_fund()

    def test_a_claim_cost_bond_pays_coupons_and_pays_its_premium(self):
        # The coupon payment premium predicate covers every non-secured type, so a
        # claim-cost bond with a fee pays it through the coupon payment path.
        sender, key = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(
            sender, bond_type=BondType.CLAIM_COST, default_premium=FEE
        )
        treasury_before = self._balance(TREASURY_ADDRESS)

        receipt = self._pay_coupon(sender, key, bond_id, PAYMENT)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            self._balance(TREASURY_ADDRESS), treasury_before + PAYMENT + FEE
        )
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT + 1)
        self._assert_no_fund()

    # ------------------------------------------------------------------
    # the claim-netting path
    # ------------------------------------------------------------------

    def test_netting_credits_one_premium_per_settled_block_to_the_treasury(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        holder = os.urandom(32)
        seed_account(self.block, holder, balance=0)
        bond_id = self._seed_bond(
            sender,
            coupon_paid_until=HEIGHT - 4,
            issue_block=0,
            holder=holder,
        )
        treasury_before = self._balance(TREASURY_ADDRESS)
        payout = 1_000

        credited = self._settle(sender, payout)

        # Four blocks settle: service 400 to the holder, premium 28 to the
        # treasury as income.
        self.assertEqual(credited, payout - 4 * PAYMENT - 4 * FEE)
        self.assertEqual(self._balance(holder), 4 * PAYMENT)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before + 4 * FEE)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT)
        self._assert_no_fund()

    def test_netting_a_claim_cost_bond_credits_its_premium(self):
        # Claim-cost issuance prices its fee with the same estimator; the
        # collection point charges the fee the record carries.
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        holder = os.urandom(32)
        seed_account(self.block, holder, balance=0)
        bond_id = self._seed_bond(
            sender,
            bond_type=BondType.CLAIM_COST,
            coupon_paid_until=HEIGHT - 3,
            issue_block=0,
            holder=holder,
        )
        treasury_before = self._balance(TREASURY_ADDRESS)

        credited = self._settle(sender, 1_000)

        self.assertEqual(credited, 1_000 - 3 * PAYMENT - 3 * FEE)
        self.assertEqual(self._balance(holder), 3 * PAYMENT)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before + 3 * FEE)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT)
        self._assert_no_fund()

    def test_netting_a_zero_fee_bond_collects_nothing(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        holder = os.urandom(32)
        seed_account(self.block, holder, balance=0)
        bond_id = self._seed_bond(
            sender,
            default_premium=0,
            coupon_paid_until=HEIGHT - 2,
            issue_block=0,
            holder=holder,
        )
        treasury_before = self._balance(TREASURY_ADDRESS)

        credited = self._settle(sender, 1_000)

        self.assertEqual(credited, 1_000 - 2 * PAYMENT)
        self.assertEqual(self._balance(holder), 2 * PAYMENT)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT)
        self._assert_no_fund()

    def test_a_payout_short_of_service_and_premium_settles_nothing(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        bond_id = self._seed_bond(
            sender,
            default_premium=50,
            coupon_paid_until=HEIGHT - 2,
            issue_block=0,
        )
        # Two blocks: service 200, premium 100. 250 covers the service only.
        payout = 250
        treasury_before = self._balance(TREASURY_ADDRESS)

        credited = self._settle(sender, payout)

        self.assertEqual(credited, payout)
        self.assertEqual(self._balance(TREASURY_ADDRESS), treasury_before)
        self.assertEqual(self._bond(sender, bond_id).coupon_paid_until, HEIGHT - 2)
        self._assert_no_fund()

    # ------------------------------------------------------------------
    # accumulation
    # ------------------------------------------------------------------

    def test_premiums_from_two_issuers_in_one_block_accumulate_in_the_treasury(self):
        first, first_key = seed_sender_account(self.block, balance=1_000_000)
        second, second_key = seed_sender_account(self.block, balance=1_000_000)
        bond_a = os.urandom(32)
        bond_b = os.urandom(32)
        treasury = seed_treasury_account(self.node, self.block, treasury_balance=0)
        seed_user_with_bond(
            self.node,
            treasury,
            sender=first,
            user_balance=0,
            bond_tx_id=bond_a,
            bond=TreasuryBondRecord(
                issue_block=HEIGHT,
                bond_type=BondType.UNSECURED,
                face_value=2_000,
                coupon=PAYMENT,
                coupon_paid_until=HEIGHT,
                default_premium=FEE,
            ),
        )
        seed_user_with_bond(
            self.node,
            treasury,
            sender=second,
            user_balance=0,
            bond_tx_id=bond_b,
            bond=TreasuryBondRecord(
                issue_block=HEIGHT,
                bond_type=BondType.UNSECURED,
                face_value=2_000,
                coupon=PAYMENT,
                coupon_paid_until=HEIGHT,
                default_premium=FEE,
            ),
        )

        for sender, key, bond_id in (
            (first, first_key, bond_a),
            (second, second_key, bond_b),
        ):
            tx = create_transaction(
                chain_id=1,
                counter=0,
                sender=sender,
                recipient=TREASURY_ADDRESS,
                amount=PAYMENT,
                code=TransactionCode.TREASURY_COUPON,
                bond_transaction_id=bond_id,
                secret_key=key,
            )
            apply_transaction(self.node, self.block, store_tx(self.node, tx))

        self.assertEqual(
            [receipt.status for receipt in self.block.receipts],
            [STATUS_SUCCESS, STATUS_SUCCESS],
        )
        # Two services plus two premiums: both are treasury income here.
        self.assertEqual(self._balance(TREASURY_ADDRESS), 2 * PAYMENT + 2 * FEE)
        self._assert_no_fund()


if __name__ == "__main__":
    unittest.main()
