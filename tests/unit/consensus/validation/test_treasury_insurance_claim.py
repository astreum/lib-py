"""Validation tests for the holder-initiated insurance claim (Plan C, Task 3).

An insured (``UNSECURED`` or ``CLAIM_COST``) bond with missed service is made
whole through ``TREASURY_CLAIM``:

- the missed amount ``overdue_blocks * coupon`` is simply PAID to the
  bond's holder as new money, like rent; nothing is debited from a treasury
  pot, so the supply level grows by the payout;
- the pointer advances to the current height;
- the payout is the write-off event: the issuer's ``missed_coupons`` grows by
  the overdue blocks, the issuer's ``defaulted`` and the block's
  ``total_written_off`` grows by the paid amount;
- initiation is permissionless: any sender may claim, pays the claim's own
  fees, and the payout always goes to the bond's holder;
- a bond owned by the treasury pays the treasury;
- a second claim with no arrears fails, and a redeemed bond fails;
- the secured holder-claim path is Plan 2 behavior and is pinned elsewhere.
"""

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
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.bonds import load_user_bond
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
    load_user_record,
)
from astreum.expression import NIL, ZERO32, bytes_, link
from astreum.storage.radix import (
    get_from_radix_tree,
    get_radix_node_expr,
    put_in_radix_tree,
)
from astreum.storage.radix.node import radix_node_hash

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
# The key the deleted fund ledger used. No record may ever appear at it.
FUND_KEY = b"\xff" * 31 + b"\xfe"


def _claim_data(bond_tx_id):
    """Encode a claim's data: a one-element link-list holding the bond id."""
    return link(bytes_(bond_tx_id), NIL)


class TestTreasuryInsuranceClaim(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=100_000, cumulative_fee=1000,
            )

    def _make_block(self, height):
        block = make_block(self.node, self.prev_block, height=height)
        seed_storage_account(block)
        return block

    def _seed_bond_tx(self, issuer_pk):
        """Store a real issue transaction; the bond is keyed by its hash."""
        bond_tx = create_transaction(
            chain_id=1, counter=0, sender=issuer_pk,
            recipient=TREASURY_ADDRESS, amount=PRINCIPAL,
            code=TransactionCode.TREASURY_ISSUE,
        )
        return store_tx(self.node, bond_tx)

    def _seed_bond(
        self,
        block,
        issuer_pk,
        *,
        paid_until,
        holder,
        creation=0,
        bond_type=BondType.UNSECURED,
        coupon=PAYMENT,
        principal=PRINCIPAL,
        default_premium=0,
        user_balance=10_000,
        treasury_balance=0,
        user_defaulted=0,
        user_issued=0,
    ):
        bond_tx_id = self._seed_bond_tx(issuer_pk)
        self._bond_id = bond_tx_id
        bond = TreasuryBondRecord(
            issue_block=creation,
            bond_type=bond_type,
            face_value=principal,
            coupon=coupon,
            coupon_paid_until=paid_until,
            default_premium=default_premium,
            holder=holder,
        )
        treasury = seed_treasury_account(
            self.node, block, treasury_balance=treasury_balance,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=issuer_pk, user_balance=user_balance,
            bond_tx_id=bond_tx_id, bond=bond,
        )
        # ``seed_user_with_bond`` writes a record with zero history; rewrite it
        # with a nonzero history when a test needs one.
        if user_defaulted or user_issued:
            head = get_from_radix_tree(treasury.data, self.node, issuer_pk)
            record = TreasuryUserRecord.from_storage(self.node, head)
            updated = TreasuryUserRecord(
                balance=record.balance,
                bonds_root_hash=record.bonds_root_hash,
                total_coupons_paid=record.total_coupons_paid,
                issued=user_issued,
                defaulted=user_defaulted,
            )
            put_in_radix_tree(
                treasury.data, self.node, issuer_pk, updated.expr().hash()
            )
            self.node.hot_storage[updated.expr().hash()] = updated.expr()
            for trie_node in treasury.data.nodes.values():
                self.node.hot_storage[radix_node_hash(trie_node)] = (
                    get_radix_node_expr(trie_node)
                )
            treasury.data_hash = treasury.data.root_hash or ZERO32
            block.accounts.set_account(TREASURY_ADDRESS, treasury)
        return treasury, bond_tx_id, bond

    def _claim(self, block, claimant_pk, claimant_key, bond_tx_id, *, counter=0,
               amount=0):
        tx = create_transaction(
            chain_id=1, counter=counter, sender=claimant_pk,
            recipient=TREASURY_ADDRESS, amount=amount,
            code=TransactionCode.TREASURY_CLAIM,
            data=_claim_data(bond_tx_id), secret_key=claimant_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, tx))
        flush_pending(self.node, block)
        return block.receipts[-1]

    def _bond(self, block, issuer_pk, bond_tx_id):
        flush_pending(self.node, block)
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        bond = load_user_bond(
            node=self.node,
            treasury_account=treasury,
            issuer=issuer_pk,
            bond_transaction_id=bond_tx_id,
        )
        self.assertIsNotNone(bond)
        return bond

    def _user_record(self, block, issuer_pk):
        flush_pending(self.node, block)
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        record = load_user_record(
            self.node, treasury.data, issuer_pk, contact=block.contact
        )
        self.assertIsNotNone(record)
        return record

    def _balance(self, block, address):
        account = block.accounts.get_account(address, self.node)
        return account.balance if account is not None else 0

    def _assert_no_fund(self, block):
        """No fund record exists anywhere in the treasury data trie."""
        flush_pending(self.node, block)
        treasury = block.accounts.get_account(TREASURY_ADDRESS, self.node)
        self.assertIsNone(
            get_from_radix_tree(treasury.data, self.node, FUND_KEY),
            "a fund record was written; an insurance payout is simply minted",
        )

    # --- the payout is new money to the holder ---

    def test_the_claim_pays_the_owner_the_missed_amount_as_new_money(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        treasury_seed = 50_000
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=owner_pk,
            treasury_balance=treasury_seed,
        )
        supply_before = block.total_balance

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            self._balance(block, owner_pk),
            100_000 + 3 * PAYMENT - receipt.total_fee,
        )
        # The treasury is never debited: the payout is minted, so its pot
        # keeps every unit it held.
        self.assertEqual(
            self._balance(block, TREASURY_ADDRESS), treasury_seed,
        )
        burned = receipt.total_fee - receipt.storage_fee
        self.assertEqual(
            block.total_balance - supply_before + burned, 3 * PAYMENT
        )
        self._assert_no_fund(block)

    def test_the_claim_advances_the_pointer_to_the_current_height(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(block, issuer_pk, paid_until=7, holder=owner_pk)

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8)
        self.assertEqual(
            self._balance(block, owner_pk),
            100_000 + PAYMENT - receipt.total_fee,
        )

    def test_the_payout_is_the_write_off_event(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=owner_pk,
            user_defaulted=1_000, user_issued=5_000,
        )

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(block, issuer_pk, self._bond_id)
        record = self._user_record(block, issuer_pk)
        self.assertEqual(bond.missed_coupons, 3)
        self.assertEqual(record.defaulted, 1_000 + 3 * PAYMENT)
        # The history that feeds the estimator is otherwise untouched.
        self.assertEqual(record.issued, 5_000)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)

    def test_a_second_claim_with_no_arrears_fails(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        stranger_pk, stranger_key = seed_sender_account(block, balance=1_000_000)
        self._seed_bond(block, issuer_pk, paid_until=5, holder=owner_pk)

        first = self._claim(block, owner_pk, owner_key, self._bond_id)
        self.assertEqual(first.status, STATUS_SUCCESS)
        owner_after_first = self._balance(block, owner_pk)
        global_after_first = (block.statistics.total_written_off if block.statistics else 0)

        second = self._claim(block, stranger_pk, stranger_key, self._bond_id)

        self.assertEqual(second.status, STATUS_FAILED)
        self.assertEqual(self._balance(block, owner_pk), owner_after_first)
        bond = self._bond(block, issuer_pk, self._bond_id)
        self.assertEqual(bond.coupon_paid_until, 8)
        self.assertEqual(bond.missed_coupons, 3)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), global_after_first)

    def test_a_redeemed_bond_fails(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(block, issuer_pk, paid_until=0, holder=owner_pk)

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._balance(block, owner_pk), 100_000 - receipt.total_fee)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 0)

    def test_a_prepaid_pointer_has_nothing_to_claim(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(block, issuer_pk, paid_until=9, holder=owner_pk)

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 9)
        self.assertEqual(self._balance(block, owner_pk), 100_000 - receipt.total_fee)

    def test_a_malformed_pointer_below_creation_fails_closed(self):
        # The insured write-off paths reject a pointer below the creation
        # block; a claim must not mint an unbounded payout from it.
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, creation=10, holder=owner_pk,
        )

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._balance(block, owner_pk), 100_000 - receipt.total_fee)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 0)

    # --- same-block visibility ---

    def test_a_same_block_issue_is_visible_to_the_claim(self):
        # The issue writes a second bond and moves the issuer's bonds trie
        # root. Those trie nodes are pending, not stored, so the claim must
        # read them from the block before it can find the overdue bond.
        block = self._make_block(height=8)
        issuer_pk, issuer_key = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(block, issuer_pk, paid_until=5, holder=owner_pk)

        issue_tx = create_transaction(
            chain_id=1, counter=0, sender=issuer_pk,
            recipient=TREASURY_ADDRESS, amount=700,
            code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.UNSECURED, secret_key=issuer_key,
        )
        apply_transaction(self.node, block, store_tx(self.node, issue_tx))
        self.assertEqual(block.receipts[-1].status, STATUS_SUCCESS)

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        record = self._user_record(block, issuer_pk)
        # The claim sees the fresh issue and keeps its history.
        self.assertEqual(record.issued, 700)
        self.assertEqual(record.defaulted, 3 * PAYMENT)
        self.assertEqual(
            self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8
        )

    # --- permissionless initiation ---

    def test_anyone_may_initiate_and_the_payout_goes_to_the_owner(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, _ = seed_sender_account(block, balance=100_000)
        stranger_pk, stranger_key = seed_sender_account(block, balance=1_000_000)
        self._seed_bond(block, issuer_pk, paid_until=5, holder=owner_pk)

        receipt = self._claim(block, stranger_pk, stranger_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        # The initiator pays the claim's own fees and receives nothing.
        self.assertEqual(
            self._balance(block, stranger_pk),
            1_000_000 - receipt.total_fee,
        )
        self.assertEqual(self._balance(block, owner_pk), 100_000 + 3 * PAYMENT)
        self.assertEqual(self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8)
        self.assertEqual(
            self._user_record(block, issuer_pk).defaulted, 3 * PAYMENT
        )
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)

    def test_the_payout_creates_the_owner_account_when_missing(self):
        # A permissionless claim must be able to make a real holder whole even
        # when the holder has no account yet. The mint creates the account.
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        stranger_pk, stranger_key = seed_sender_account(block, balance=1_000_000)
        owner_pk = b"\x42" * 32
        self._seed_bond(block, issuer_pk, paid_until=5, holder=owner_pk)

        receipt = self._claim(block, stranger_pk, stranger_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._balance(block, owner_pk), 3 * PAYMENT)

    def test_a_bond_owned_by_the_treasury_pays_the_treasury(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        stranger_pk, stranger_key = seed_sender_account(block, balance=1_000_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=TREASURY_ADDRESS,
        )

        receipt = self._claim(block, stranger_pk, stranger_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._balance(block, TREASURY_ADDRESS), 3 * PAYMENT)
        self.assertEqual(
            self._balance(block, stranger_pk),
            1_000_000 - receipt.total_fee,
        )
        self.assertEqual(self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8)
        self.assertEqual(
            self._user_record(block, issuer_pk).defaulted, 3 * PAYMENT
        )

    def test_a_treasury_owned_claim_cost_bond_pays_the_treasury(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        stranger_pk, stranger_key = seed_sender_account(block, balance=1_000_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=TREASURY_ADDRESS,
            bond_type=BondType.CLAIM_COST, default_premium=5,
        )

        receipt = self._claim(block, stranger_pk, stranger_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(self._balance(block, TREASURY_ADDRESS), 3 * PAYMENT)
        self.assertEqual(
            self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8
        )
        record = self._user_record(block, issuer_pk)
        self.assertEqual(record.defaulted, 3 * PAYMENT)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)

    # --- the claim-cost bond rides the same branch ---

    def test_a_claim_cost_bond_rides_the_insurance_branch(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=owner_pk,
            bond_type=BondType.CLAIM_COST, default_premium=5,
        )

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(
            self._balance(block, owner_pk),
            100_000 + 3 * PAYMENT - receipt.total_fee,
        )
        self.assertEqual(
            self._balance(block, TREASURY_ADDRESS),
            0,
            "the claim does not move the premium; only the minted payout moves",
        )
        self.assertEqual(self._bond(block, issuer_pk, self._bond_id).coupon_paid_until, 8)
        self.assertEqual(
            self._user_record(block, issuer_pk).defaulted, 3 * PAYMENT
        )
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 3 * PAYMENT)
        self._assert_no_fund(block)

    # --- guard failures leave no state behind ---

    def test_a_nonzero_amount_fails(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(block, issuer_pk, paid_until=5, holder=owner_pk)

        receipt = self._claim(
            block, owner_pk, owner_key, self._bond_id, amount=1,
        )

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._balance(block, owner_pk), 100_000 - receipt.total_fee)
        bond = self._bond(block, issuer_pk, self._bond_id)
        self.assertEqual(bond.coupon_paid_until, 5)
        self.assertEqual(bond.missed_coupons, 0)
        record = self._user_record(block, issuer_pk)
        self.assertEqual(record.defaulted, 0)
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 0)

    def test_a_zero_payment_amount_fails(self):
        block = self._make_block(height=8)
        issuer_pk, _ = seed_sender_account(block, balance=1_000_000)
        owner_pk, owner_key = seed_sender_account(block, balance=100_000)
        self._seed_bond(
            block, issuer_pk, paid_until=5, holder=owner_pk,
            coupon=0,
        )

        receipt = self._claim(block, owner_pk, owner_key, self._bond_id)

        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertEqual(self._balance(block, owner_pk), 100_000 - receipt.total_fee)
        bond = self._bond(block, issuer_pk, self._bond_id)
        self.assertEqual(bond.coupon_paid_until, 5)
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(
            self._user_record(block, issuer_pk).defaulted, 0
        )
        self.assertEqual((block.statistics.total_written_off if block.statistics else 0), 0)


if __name__ == "__main__":
    unittest.main()
