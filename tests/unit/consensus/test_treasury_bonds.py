"""Unit tests for the stake-return coupon_payment path in ``treasury/bonds.py``.

The validator's stake-return path pays whole per-block payments into a
issuer's open secured bonds. It moves ``coupon_paid_until`` by one block per
payment, the same semantics as ``TREASURY_COUPON``, and leaves any amount that
is smaller than one payment staked.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
HELPERS_DIR = Path(__file__).resolve().parent / "validation"
if str(HELPERS_DIR) not in sys.path:
    sys.path.insert(0, str(HELPERS_DIR))

from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.transaction.treasury.bonds import (
    apply_treasury_coupon_payments_from_stake_return,
    load_user_bond,
    write_user_bond,
)
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
    load_user_record,
)
from astreum.expression import ZERO32
from astreum.storage.radix import (
    RadixTree,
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
    seed_storage_account,
    seed_treasury_account,
    store_expr_tree,
)

PAYMENT = 100


class TestStakeReturnCouponPayment(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=1_000_000, cumulative_fee=1000,
            )
        self.block = make_block(self.node, self.prev_block, height=5)
        seed_storage_account(self.block)
        self.issuer = os.urandom(32)

    def _seed_user_bonds(self, bonds, *, user_balance, treasury_balance=100_000):
        bonds_trie = RadixTree()
        for bond_tx_id, bond in bonds.items():
            bond_head = store_expr_tree(self.node, bond.expr())
            put_in_radix_tree(bonds_trie, self.node, bond_tx_id, bond_head)
        for trie_node in bonds_trie.nodes.values():
            self.node.hot_storage[radix_node_hash(trie_node)] = get_radix_node_expr(trie_node)

        record = TreasuryUserRecord(
            balance=user_balance,
            bonds_root_hash=bonds_trie.root_hash or ZERO32,
        )
        return seed_treasury_account(
            self.node, self.block, treasury_balance=treasury_balance,
            user_records={self.issuer: record},
        )

    def _bond(
        self,
        paid_until,
        *,
        bond_type=BondType.SECURED,
        creation=0,
        coupon=PAYMENT,
        principal=450,
    ):
        return TreasuryBondRecord(
            issue_block=creation,
            bond_type=bond_type,
            face_value=principal,
            coupon=coupon,
            coupon_paid_until=paid_until,
        )

    def _load_user(self):
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        return load_user_record(self.node, treasury.data, self.issuer)

    def _load_bond(self, bond_tx_id):
        user = self._load_user()
        bonds_trie = RadixTree(root_hash=bytes(user.bonds_root_hash))
        bond_head = get_from_radix_tree(bonds_trie, self.node, bond_tx_id)
        return TreasuryBondRecord.from_storage(self.node, bond_head)

    def _apply(self, amount):
        applied = apply_treasury_coupon_payments_from_stake_return(
            node=self.node,
            accounts=self.block.accounts,
            issuer=self.issuer,
            amount=amount,
        )
        # The stake-return path runs outside a transaction apply, so its exprs
        # land on the accounts cache rather than the block.
        for expr in self.block.accounts.pending_exprs:
            self.node.hot_storage[expr.hash()] = expr
        flush_pending(self.node, self.block)
        return applied

    def test_one_payment_advances_the_pointer_one_block(self):
        bond_tx_id = os.urandom(32)
        self._seed_user_bonds({bond_tx_id: self._bond(5)}, user_balance=10_000)

        self.assertTrue(self._apply(PAYMENT))

        user = self._load_user()
        bond = self._load_bond(bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 6)
        self.assertEqual(bond.defaulted_blocks, 0)
        self.assertEqual(user.balance, 10_000 - PAYMENT)
        self.assertEqual(user.total_coupons_paid, PAYMENT)
        self.assertEqual(
            self.block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            100_000 + PAYMENT,
        )

    def test_remainder_smaller_than_one_payment_stays_staked(self):
        bond_tx_id = os.urandom(32)
        self._seed_user_bonds({bond_tx_id: self._bond(5)}, user_balance=10_000)

        self.assertTrue(self._apply(2 * PAYMENT + 50))

        user = self._load_user()
        bond = self._load_bond(bond_tx_id)
        self.assertEqual(bond.coupon_paid_until, 7)  # two payments of one block
        self.assertEqual(user.balance, 10_000 - 2 * PAYMENT)
        self.assertEqual(
            self.block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            100_000 + 2 * PAYMENT,
        )

    def test_payments_are_spread_across_open_secured_bonds(self):
        first = os.urandom(32)
        second = os.urandom(32)
        self._seed_user_bonds(
            {first: self._bond(5), second: self._bond(7)},
            user_balance=10_000,
        )

        self.assertTrue(self._apply(3 * PAYMENT))

        self.assertEqual(self._load_bond(first).coupon_paid_until, 7)
        self.assertEqual(self._load_bond(second).coupon_paid_until, 8)
        self.assertEqual(self._load_user().balance, 10_000 - 3 * PAYMENT)

    def test_unsecured_and_redeemed_bonds_are_skipped(self):
        secured = os.urandom(32)
        unsecured = os.urandom(32)
        redeemed = os.urandom(32)
        self._seed_user_bonds(
            {
                secured: self._bond(5),
                unsecured: self._bond(5, bond_type=BondType.UNSECURED),
                redeemed: self._bond(0),
            },
            user_balance=10_000,
        )

        self.assertTrue(self._apply(PAYMENT))

        self.assertEqual(self._load_bond(secured).coupon_paid_until, 6)
        self.assertEqual(self._load_bond(unsecured).coupon_paid_until, 5)
        self.assertEqual(self._load_bond(redeemed).coupon_paid_until, 0)
        self.assertEqual(self._load_user().balance, 10_000 - PAYMENT)

    def test_insufficient_user_balance_returns_false_without_changes(self):
        bond_tx_id = os.urandom(32)
        self._seed_user_bonds({bond_tx_id: self._bond(5)}, user_balance=150)

        self.assertFalse(self._apply(200))

        self.assertEqual(self._load_bond(bond_tx_id).coupon_paid_until, 5)
        self.assertEqual(self._load_user().balance, 150)

    def test_user_without_bonds_returns_true_unchanged(self):
        seed_treasury_account(
            self.node, self.block, treasury_balance=100_000,
            user_records={self.issuer: TreasuryUserRecord(balance=500)},
        )

        self.assertTrue(self._apply(PAYMENT))

        self.assertEqual(self._load_user().balance, 500)
        self.assertEqual(
            self.block.accounts.get_account(TREASURY_ADDRESS, self.node).balance,
            100_000,
        )


_UNSET = object()


class TestBondTrieReadWrite(unittest.TestCase):
    """The bonds trie read/write path shared by every bond type."""

    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block(
            cumulative_total_balance=1_000_000, cumulative_fee=1000,
            )
        self.block = make_block(self.node, self.prev_block, height=5)
        seed_storage_account(self.block)
        self.issuer = os.urandom(32)
        seed_treasury_account(self.node, self.block, treasury_balance=100_000)

    def _treasury(self):
        return self.block.accounts.get_account(TREASURY_ADDRESS, self.node)

    def _load_user(self):
        return load_user_record(self.node, self._treasury().data, self.issuer)

    def _seed_record(self, *, balance=10_000, bonds=None, **fields):
        bonds_trie = RadixTree()
        for bond_tx_id, bond in (bonds or {}).items():
            bond_head = store_expr_tree(self.node, bond.expr())
            put_in_radix_tree(bonds_trie, self.node, bond_tx_id, bond_head)
        for trie_node in bonds_trie.nodes.values():
            self.node.hot_storage[radix_node_hash(trie_node)] = get_radix_node_expr(trie_node)
        record = TreasuryUserRecord(
            balance=balance,
            bonds_root_hash=bonds_trie.root_hash or ZERO32,
            **fields,
        )
        seed_treasury_account(
            self.node, self.block, treasury_balance=100_000,
            user_records={self.issuer: record},
        )
        return record

    def _write(self, bond, bond_tx_id, user_record=_UNSET):
        if user_record is _UNSET:
            user_record = self._load_user()
        updated = write_user_bond(
            node=self.node,
            treasury_account=self._treasury(),
            issuer=self.issuer,
            user_record=user_record,
            bond_transaction_id=bond_tx_id,
            bond=bond,
            pending_exprs=self.block.accounts.pending_exprs,
            contact=self.block.contact,
        )
        for expr in self.block.accounts.pending_exprs:
            self.node.hot_storage[expr.hash()] = expr
        return updated

    def _load_bond(self, bond_tx_id):
        return load_user_bond(
            node=self.node,
            treasury_account=self._treasury(),
            issuer=self.issuer,
            bond_transaction_id=bond_tx_id,
            contact=self.block.contact,
        )

    def _bond(self, *, bond_type=BondType.CLAIM_COST, principal=1_200, payment=6, creation=5):
        return TreasuryBondRecord(
            issue_block=creation,
            bond_type=bond_type,
            face_value=principal,
            coupon=payment,
            coupon_paid_until=creation,
        )

    def test_load_without_a_user_record_returns_none(self):
        self.assertIsNone(self._load_user())
        self.assertIsNone(self._load_bond(os.urandom(32)))

    def test_write_then_read_claim_cost_on_an_empty_record(self):
        bond_tx_id = os.urandom(32)
        bond = self._bond()

        updated = self._write(bond, bond_tx_id)

        self.assertIsNotNone(updated)
        self.assertNotEqual(updated.bonds_root_hash, ZERO32)
        user = self._load_user()
        self.assertIsNotNone(user)
        self.assertEqual(user.bonds_root_hash, updated.bonds_root_hash)
        loaded = self._load_bond(bond_tx_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.bond_type, BondType.CLAIM_COST)
        self.assertEqual(loaded.issue_block, 5)
        self.assertEqual(loaded.face_value, 1_200)
        self.assertEqual(loaded.coupon, 6)
        self.assertEqual(loaded.coupon_paid_until, 5)
        self.assertEqual(loaded.holder, TREASURY_ADDRESS)

    def test_write_then_read_claim_cost_beside_an_existing_bond(self):
        secured_tx_id = os.urandom(32)
        secured = self._bond(bond_type=BondType.SECURED, principal=500, payment=100)
        self._seed_record(bonds={secured_tx_id: secured})

        claim_tx_id = os.urandom(32)
        claim = self._bond(principal=2_400, payment=12)
        user = self._load_user()
        self.assertIsNotNone(user)
        self.assertIsNotNone(self._write(claim, claim_tx_id, user_record=user))

        loaded_user = self._load_user()
        self.assertIsNotNone(loaded_user)
        self.assertEqual(loaded_user.balance, 10_000)
        loaded_secured = self._load_bond(secured_tx_id)
        loaded_claim = self._load_bond(claim_tx_id)
        self.assertIsNotNone(loaded_secured)
        self.assertIsNotNone(loaded_claim)
        self.assertEqual(loaded_secured.bond_type, BondType.SECURED)
        self.assertEqual(loaded_secured.coupon_paid_until, 5)
        self.assertEqual(loaded_claim.bond_type, BondType.CLAIM_COST)
        self.assertEqual(loaded_claim.face_value, 2_400)
        self.assertEqual(loaded_claim.coupon, 12)

    def test_none_user_record_loads_the_existing_record(self):
        existing_tx_id = os.urandom(32)
        existing = self._bond(bond_type=BondType.SECURED, principal=500, payment=100)
        self._seed_record(
            balance=10_000,
            bonds={existing_tx_id: existing},
            total_coupons_paid=77,
            issued=33,
            defaulted=4,
        )

        claim_tx_id = os.urandom(32)
        updated = self._write(
            self._bond(principal=2_400, payment=12), claim_tx_id, user_record=None
        )

        self.assertIsNotNone(updated)
        self.assertEqual(updated.balance, 10_000)
        self.assertEqual(updated.total_coupons_paid, 77)
        self.assertEqual(updated.issued, 33)
        self.assertEqual(updated.defaulted, 4)
        user = self._load_user()
        self.assertIsNotNone(user)
        self.assertEqual(user.balance, 10_000)
        self.assertEqual(user.total_coupons_paid, 77)
        self.assertEqual(user.issued, 33)
        self.assertEqual(user.defaulted, 4)
        self.assertIsNotNone(self._load_bond(existing_tx_id))
        self.assertIsNotNone(self._load_bond(claim_tx_id))

    def test_write_with_an_empty_bonds_root_succeeds(self):
        self._seed_record(balance=10_000)
        user = self._load_user()
        self.assertIsNotNone(user)
        self.assertEqual(user.bonds_root_hash, ZERO32)

        bond_tx_id = os.urandom(32)
        updated = self._write(self._bond(), bond_tx_id, user_record=user)

        self.assertIsNotNone(updated)
        self.assertNotEqual(updated.bonds_root_hash, ZERO32)
        loaded_user = self._load_user()
        self.assertIsNotNone(loaded_user)
        self.assertEqual(loaded_user.balance, 10_000)
        self.assertIsNotNone(self._load_bond(bond_tx_id))

    def test_duplicate_bond_key_is_rejected(self):
        bond_tx_id = os.urandom(32)
        self.assertIsNotNone(self._write(self._bond(principal=1_200), bond_tx_id))
        root_before = self._load_user().bonds_root_hash

        duplicate = self._write(self._bond(principal=9_999), bond_tx_id)

        self.assertIsNone(duplicate)
        self.assertEqual(self._load_user().bonds_root_hash, root_before)
        loaded = self._load_bond(bond_tx_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.face_value, 1_200)

    def test_existing_bond_types_round_trip_through_the_trie(self):
        user = None
        for bond_type in (BondType.SECURED, BondType.UNSECURED):
            bond_tx_id = os.urandom(32)
            user = self._write(self._bond(bond_type=bond_type), bond_tx_id, user_record=user)
            self.assertIsNotNone(user)
            loaded = self._load_bond(bond_tx_id)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.bond_type, bond_type)


if __name__ == "__main__":
    unittest.main()
