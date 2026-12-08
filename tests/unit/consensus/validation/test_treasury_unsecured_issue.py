"""Validation tests for the unsecured TREASURY_ISSUE (0x21) path.

An unsecured perpetual issue needs no guarantee and no collateral: the
issuer takes any principal ``L = transaction.amount``, the treasury mints
it, and the per-interval insurance premium is the whole cost. ``L`` is
credited to the issuer and the treasury is not debited, so the supply
level grows by the mint. The premium is recorded at issue as
``default_premium`` and collected with the service, never deducted
from the principal. The locked coupon is ``ceil(L * r)`` at the discount
rate of the issue block.
"""

import inspect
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

from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.transaction import apply_transaction, create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.storage.radix import RadixTree, get_from_radix_tree

from _helpers import (
    _FakeNode,
    flush_pending,
    make_block,
    make_previous_block,
    seed_sender_account,
    seed_storage_account,
    seed_treasury_account,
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


def expected_insurance_interval_fee(
    *, principal: int, issued: int = 0, defaulted: int = 0,
    global_bond_count: int, global_issued: int, global_defaulted: int,
) -> int | None:
    """Return the ceil-form insurance fee the plan requires, or None."""
    if global_bond_count <= 0:
        return 0
    denominator = issued * global_bond_count + global_issued
    if denominator <= 0:
        return None
    numerator = principal * (defaulted * global_bond_count + global_defaulted)
    return (numerator + denominator - 1) // denominator


class TestTreasuryUnsecuredIssue(unittest.TestCase):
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
            bond_type=BondType.UNSECURED, secret_key=sender_key,
        )

    def _read_bond(self, sender_pk, tx_hash):
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        issuer_head = get_from_radix_tree(treasury.data, self.node, sender_pk)
        issuer = TreasuryUserRecord.from_storage(self.node, issuer_head)
        self.assertIsNotNone(issuer)
        bonds_trie = RadixTree(root_hash=bytes(issuer.bonds_root_hash))
        bond_head = get_from_radix_tree(bonds_trie, self.node, tx_hash)
        return issuer, TreasuryBondRecord.from_storage(self.node, bond_head)

    def _issue(self, *, principal, treasury_balance):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        seed_treasury_account(
            self.node, self.block, treasury_balance=treasury_balance,
        )
        tx = self._make_issue_tx(sender_pk, sender_key, amount=principal)
        tx_hash = store_tx(self.node, tx)
        sender_before = self.block.accounts.get_account(sender_pk, self.node).balance
        supply_before = self.block.total_balance

        apply_transaction(self.node, self.block, tx_hash)
        flush_pending(self.node, self.block)

        return sender_pk, tx_hash, sender_before, supply_before

    # --- the mint ---

    def test_an_unsecured_issue_takes_any_principal_with_only_the_premium(self):
        principal = 100
        sender_pk, tx_hash, sender_before, _ = self._issue(
            principal=principal, treasury_balance=0,
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)

        sender = self.block.accounts.get_account(sender_pk, self.node)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)

        # No price, no fee haircut: the issuer receives the whole principal.
        self.assertEqual(sender.balance, sender_before + principal - receipt.total_fee)
        # The treasury mints the principal; it is not debited and is not a gate.
        self.assertEqual(treasury.balance, 0)

        issuer, bond = self._read_bond(sender_pk, tx_hash)
        self.assertIsNotNone(bond)
        self.assertEqual(issuer.issued, principal)
        self.assertEqual(bond.bond_type, BondType.UNSECURED)
        self.assertEqual(bond.face_value, principal)
        self.assertEqual(bond.coupon, expected_payment(principal, self.block))
        self.assertEqual(bond.coupon_paid_until, self.block.height)
        self.assertEqual(bond.default_premium, 0)  # first-ever unsecured bond
        self.assertEqual(bond.missed_coupons, 0)
        self.assertEqual(bond.holder, TREASURY_ADDRESS)
        self.assertEqual(self.block.statistics.total_issued, principal)
        self.assertEqual(self.block.statistics.total_bond_count, 1)

    def test_a_treasury_balance_below_the_principal_does_not_gate_the_issue(self):
        principal = 100
        sender_pk, _, sender_before, _ = self._issue(
            principal=principal, treasury_balance=principal - 1,
        )

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        sender = self.block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance, sender_before + principal - self.block.receipts[-1].total_fee,
        )
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        self.assertEqual(treasury.balance, principal - 1)

    def test_the_issue_mints_the_principal_into_the_supply(self):
        principal = 100
        _, _, _, supply_before = self._issue(principal=principal, treasury_balance=0)

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)

        # The mint is the credit of L; the burned fees (everything but the
        # storage fee, which is re-credited) are a separate reduction.
        burned = receipt.total_fee - receipt.storage_fee
        self.assertEqual(self.block.total_balance - supply_before + burned, principal)
        self.assertGreater(self.block.total_balance, supply_before)

    def test_the_principal_is_unbounded_by_the_treasury_balance(self):
        principal = 1_000_000_000
        sender_pk, tx_hash, _, _ = self._issue(
            principal=principal, treasury_balance=0,
        )

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        self.assertEqual(treasury.balance, 0)
        _, bond = self._read_bond(sender_pk, tx_hash)
        self.assertEqual(bond.face_value, principal)

    # --- the premium is the whole cost ---

    def test_the_premium_is_the_measured_interval_fee_not_a_haircut(self):
        principal = 100
        self.block.statistics = BlockStatistics(total_bond_count=10, total_issued=10_000, total_written_off=3_333)

        fee = expected_insurance_interval_fee(
            principal=principal, global_bond_count=10,
            global_issued=10_000, global_defaulted=3_333,
        )
        self.assertEqual(fee, 34)  # ceil(33.33), not floor(33.33)

        sender_pk, tx_hash, sender_before, _ = self._issue(
            principal=principal, treasury_balance=0,
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        _, bond = self._read_bond(sender_pk, tx_hash)
        self.assertEqual(bond.default_premium, fee)

        sender = self.block.accounts.get_account(sender_pk, self.node)
        self.assertEqual(
            sender.balance,
            sender_before + principal - receipt.total_fee,
        )

    def test_a_premium_at_or_above_the_principal_fails(self):
        # Every issued unit defaulted: p = 1, so I = L.
        self.block.statistics = BlockStatistics(total_bond_count=10, total_issued=10_000, total_written_off=10_000)

        self._issue(principal=100, treasury_balance=0)

        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    # --- the guarantee apparatus is not reachable from an issue ---

    def test_create_transaction_takes_no_guarantee_parameter(self):
        parameters = inspect.signature(create_transaction).parameters
        for name in ("guarantee_amount", "guarantee_refs", "price", "expiry"):
            self.assertNotIn(name, parameters)

    def test_a_issue_transaction_carries_only_the_bond_type(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        tx = self._make_issue_tx(sender_pk, sender_key, amount=100)

        from astreum.consensus.transaction.treasury.utils import _data_nodes

        nodes = _data_nodes(tx.data)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].value, int(BondType.UNSECURED))

    def test_the_bond_record_carries_no_guarantee_field(self):
        sender_pk, tx_hash, _, _ = self._issue(principal=100, treasury_balance=0)

        _, bond = self._read_bond(sender_pk, tx_hash)
        self.assertFalse(hasattr(bond, "claimed_guarantees"))

    # --- failures ---

    def test_recipient_not_treasury_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=os.urandom(32),
            amount=100, code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.UNSECURED, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)

    def test_zero_principal_is_rejected_at_create(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        with self.assertRaises(ValueError):
            self._make_issue_tx(sender_pk, sender_key, amount=0)

    def test_a_claim_cost_issue_fails(self):
        sender_pk, sender_key = seed_sender_account(self.block, balance=10_000_000)
        tx = create_transaction(
            chain_id=1, counter=0, sender=sender_pk, recipient=TREASURY_ADDRESS,
            amount=100, code=TransactionCode.TREASURY_ISSUE,
            bond_type=BondType.CLAIM_COST, secret_key=sender_key,
        )
        tx_hash = store_tx(self.node, tx)

        apply_transaction(self.node, self.block, tx_hash)
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)


if __name__ == "__main__":
    unittest.main()
