"""Validation tests for the secured TREASURY_ISSUE (0x21) transaction code.

A perpetual issue lends the principal ``L = transaction.amount`` and locks a
per-block coupon at the discount rate of its issue block:

    coupon = ceil(L * r)

There is no interval and no payment count. ``coupon_paid_until`` starts at the
issue's own block height.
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

from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.issue import (
    _coupon_at_rate,
    handle_treasury_issue,
)
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.expression import resolve_list_exprs
from astreum.expression import ZERO32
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

# The discount rate is r = 250_000 / 1_000_000 = 1/4, the same weighted
# pair the previous block stores.
STAKE = 1_000_000
CTF = 250_000


def expected_payment(principal: int, block) -> int:
    """Return the per-block payment for *principal* at *block*'s rate."""
    rate = calculate_rate_fraction(block)
    return (principal * rate.numerator + rate.denominator - 1) // rate.denominator


class TestTreasuryIssue(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=STAKE, total_balance=STAKE,
            cumulative_fee=CTF,
            )
        self.block = make_block(self.node, self.prev_block, height=1)
        seed_storage_account(self.block)

    def _make_issue_tx(self, sender_pk, sender_key, *, amount, counter=0):
        return create_transaction(
            chain_id=1, counter=counter, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=amount, code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.SECURED, secret_key=sender_key,
        )

    def _read_bond(self, sender_pk, tx_hash):
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        user_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        user = TreasuryUserRecord.from_storage(self.node, user_head)
        self.assertIsNotNone(user)
        self.assertNotEqual(user.bonds_root_hash, ZERO32)
        bonds_trie = RadixTree(root_hash=bytes(user.bonds_root_hash))
        bond_head = get_from_radix_tree(bonds_trie, self.node, tx_hash)
        return user, TreasuryBondRecord.from_storage(self.node, bond_head)

    # --- success ---

    def test_issue_locks_the_coupon_at_the_discount_rate(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 101

        record = TreasuryUserRecord(
            balance=principal + 1000,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block,
            treasury_balance=principal + 1000,
            user_records={sender_pk: record},
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        sender_before = self.block.accounts.get_account(sender_pk, self.node).balance
        treasury_before = self.block.accounts.get_account(TREASURY_ADDRESS, self.node).balance

        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)

        sender = self.block.accounts.get_account(sender_pk, self.node)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        # The treasury lends exactly the principal.
        self.assertEqual(
            sender.balance,
            sender_before + principal - receipt.total_fee,
        )
        self.assertEqual(treasury.balance, treasury_before - principal)

        _, bond = self._read_bond(sender_pk, tx_hash)
        self.assertIsNotNone(bond)
        self.assertEqual(bond.bond_type, BondType.SECURED)
        self.assertEqual(bond.face_value, principal)
        self.assertEqual(bond.coupon, expected_payment(principal, self.block))
        self.assertEqual(bond.holder, TREASURY_ADDRESS)

    def test_issue_payment_rounds_up(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 1
        record = TreasuryUserRecord(
            balance=principal,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block,
            treasury_balance=principal,
            user_records={sender_pk: record},
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        _, bond = self._read_bond(sender_pk, tx_hash)
        # The discount rate is below one, so a one-unit principal still rounds
        # up to one unit of service.
        self.assertEqual(bond.coupon, 1)

    def test_issue_payment_is_the_principal_times_the_rate(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 2_000
        record = TreasuryUserRecord(
            balance=principal,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block,
            treasury_balance=principal,
            user_records={sender_pk: record},
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        _, bond = self._read_bond(sender_pk, tx_hash)
        # ceil(2_000 * 1/4) = 500.
        self.assertEqual(bond.coupon, 500)
        self.assertEqual(bond.face_value, principal)

    def test_paid_until_block_is_the_origination_height(self):
        self.block = make_block(self.node, self.prev_block, height=7)
        seed_storage_account(self.block)
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block,
            treasury_balance=principal,
            user_records={sender_pk: record},
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        _, bond = self._read_bond(sender_pk, tx_hash)
        self.assertEqual(bond.issue_block, 7)
        self.assertEqual(bond.coupon_paid_until, 7)

    def test_redeemed_secured_bond_does_not_reduce_available_collateral(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=principal + 1000,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=sender_pk,
            user_balance=principal,  # no capacity consumed by the redeemed bond
            bond_tx_id=os.urandom(32),
            bond=TreasuryBondRecord(
                issue_block=0,
                bond_type=BondType.SECURED,
                face_value=500,
                coupon=125,
                coupon_paid_until=0,
            ),
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)

    def test_open_secured_bond_consumes_collateral(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=principal + 1000,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=sender_pk,
            user_balance=principal + 500,  # exactly 500 left for the new bond
            bond_tx_id=os.urandom(32),
            bond=TreasuryBondRecord(
                issue_block=0,
                bond_type=BondType.SECURED,
                face_value=500,
                coupon=125,
                coupon_paid_until=1,
            ),
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)

    def test_open_secured_bond_can_leave_too_little_collateral(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=principal + 1000,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=sender_pk,
            # 599 without the open bond would cover L, but 600 - 500 = 99.
            user_balance=principal + 500 - 1,
            bond_tx_id=os.urandom(32),
            bond=TreasuryBondRecord(
                issue_block=0,
                bond_type=BondType.SECURED,
                face_value=500,
                coupon=125,
                coupon_paid_until=1,
            ),
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_open_unsecured_bond_does_not_reduce_collateral(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        treasury = seed_treasury_account(
            self.node, self.block, treasury_balance=principal + 1000,
        )
        seed_user_with_bond(
            self.node, treasury,
            sender=sender_pk,
            # Same 599 that fails against an open secured bond.
            user_balance=principal + 500 - 1,
            bond_tx_id=os.urandom(32),
            bond=TreasuryBondRecord(
                issue_block=0,
                bond_type=BondType.UNSECURED,
                face_value=500,
                coupon=125,
                coupon_paid_until=1,
            ),
        )

        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)

    # --- rate guards ---

    def test_coupon_at_rate_rejects_non_positive_inputs(self):
        self.assertIsNone(_coupon_at_rate(principal=100, rate=Fraction(0)))
        self.assertIsNone(_coupon_at_rate(principal=100, rate=None))
        self.assertIsNone(_coupon_at_rate(principal=0, rate=Fraction(1, 20)))
        self.assertEqual(
            _coupon_at_rate(principal=100, rate=Fraction(1, 20)),
            5,
        )

    def test_coupon_at_rate_is_the_principal_times_the_rate(self):
        # The fixture's weighted pair is 1/4.
        rate = calculate_rate_fraction(self.block)
        self.assertEqual(rate, Fraction(1, 4))
        self.assertEqual(_coupon_at_rate(principal=2_000, rate=rate), 500)
        # ceil(450 * 1/4) = ceil(112.5) = 113.
        self.assertEqual(_coupon_at_rate(principal=450, rate=rate), 113)

    def test_coupon_at_rate_reads_the_weighted_rate_not_the_all_time_rate(self):
        # The all-time ratio is 1/4; the weighted ratio is 1/10.
        self.block.previous_block.statistics = BlockStatistics(
            CTF, STAKE, STAKE, 0, weighted_fees=1, weighted_balance=10,
        )
        principal = 100
        rate = calculate_rate_fraction(self.block)
        payment = _coupon_at_rate(principal=principal, rate=rate)
        self.assertEqual(payment, 10)
        self.assertNotEqual(payment, (principal * CTF + STAKE - 1) // STAKE)

    # --- create / wire shape ---

    def test_issue_request_has_no_interval_or_count(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        tx = self._make_issue_tx(sender_pk, sender_key, amount=100)

        nodes, missed = resolve_list_exprs(self.node, tx.data)
        self.assertFalse(missed)
        # The issue data is the bond type alone: no guarantee refs follow it.
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].value, int(BondType.SECURED))

        with self.assertRaises(TypeError):
            create_transaction(
                chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
                amount=100, code=TransactionCode.TREASURY_ISSUE,
                payment_interval_blocks=4, payment_count=2,
                bond_type=BondType.SECURED, secret_key=sender_key,
            )

    # --- failures ---

    def test_recipient_not_treasury_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=os.urandom(32),
            amount=100, code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.SECURED, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_amount_zero_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        with self.assertRaises(ValueError):
            self._make_issue_tx(sender_pk, sender_key, amount=0)

    def test_no_user_record_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=10_000)
        tx = self._make_issue_tx(sender_pk, sender_key, amount=100)
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_insufficient_collateral_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal - 1,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=10_000,
            user_records={sender_pk: record},
        )
        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_treasury_insufficient_balance_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal,
            bonds_root_hash=ZERO32,
            total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=principal - 1,
            user_records={sender_pk: record},
        )
        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_claim_cost_bond_type_cannot_be_issued(self):
        # CLAIM_COST bonds are written only by the chain at claim apply. A
        # issue request carrying type 2 must fail without moving cash or
        # writing a bond.
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal, bonds_root_hash=ZERO32, total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=principal,
            user_records={sender_pk: record},
        )
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=principal, code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.CLAIM_COST, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)
        sender = self.block.accounts.get_account(sender_pk, self.node)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        sender_before = sender.balance
        treasury_before = treasury.balance
        treasury_data_before = treasury.data.root_hash

        status = handle_treasury_issue(
            node=self.node,
            block=self.block,
            transaction=tx,
            transaction_hash=tx_hash,
            sender_account=sender,
            treasury_account=treasury,
        )

        self.assertEqual(status, STATUS_FAILED)
        self.assertEqual(sender.balance, sender_before)
        self.assertEqual(treasury.balance, treasury_before)
        self.assertEqual(treasury.data.root_hash, treasury_data_before)
        user_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        user = TreasuryUserRecord.from_storage(self.node, user_head)
        self.assertIsNotNone(user)
        self.assertEqual(user.bonds_root_hash, ZERO32)

    def test_zero_cumulative_fee_fails(self):
        # The block fee engine rejects zero fees before apply reaches the
        # handler, so the plan's guard is checked at the handler boundary.
        prev_block = make_previous_block(
            cumulative_total_balance=STAKE, total_balance=STAKE,
            cumulative_fee=0,
            )
        self.block = make_block(self.node, prev_block, height=1)
        seed_storage_account(self.block)
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal, bonds_root_hash=ZERO32, total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=principal,
            user_records={sender_pk: record},
        )
        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)

        status = handle_treasury_issue(
            node=self.node,
            block=self.block,
            transaction=tx,
            transaction_hash=tx_hash,
            sender_account=self.block.accounts.get_account(sender_pk, self.node),
            treasury_account=self.block.accounts.get_account(TREASURY_ADDRESS, self.node),
        )
        self.assertEqual(status, STATUS_FAILED)

    def test_zero_cumulative_balance_fails(self):
        prev_block = make_previous_block(
            cumulative_total_balance=0, total_balance=0,
            cumulative_fee=CTF,
            )
        self.block = make_block(self.node, prev_block, height=1)
        seed_storage_account(self.block)
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        principal = 100
        record = TreasuryUserRecord(
            balance=principal, bonds_root_hash=ZERO32, total_coupons_paid=0,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=principal,
            user_records={sender_pk: record},
        )
        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)

        status = handle_treasury_issue(
            node=self.node,
            block=self.block,
            transaction=tx,
            transaction_hash=tx_hash,
            sender_account=self.block.accounts.get_account(sender_pk, self.node),
            treasury_account=self.block.accounts.get_account(TREASURY_ADDRESS, self.node),
        )
        self.assertEqual(status, STATUS_FAILED)


if __name__ == "__main__":
    unittest.main()
