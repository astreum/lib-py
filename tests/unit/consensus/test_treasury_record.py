import dataclasses
import sys
import unittest
import threading
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.consensus.transaction.treasury.record import (
    ISSUE_REQUEST_VERSION,
    BondType,
    TreasuryIssueRequest,
    TreasuryBondRecord,
    TreasuryUserRecord,
    decode_issue_request,
    encode_issue_request,
)
from astreum.expression import resolve_list_exprs
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.expression.helpers import get_expr_builtin_tag
from astreum.utils.config import NodeConfig


class _FakeNode:
    def __init__(self):
        self.hot_storage = {}
        self.hot_storage_lock = threading.Lock()
        self.hot_storage_timestamps = {}
        self.hot_storage_size = 0
        self.config = NodeConfig(
            storage_fetch_interval=0,
            storage_fetch_retries=0,
            hot_storage_limit=10 * 1024 * 1024,
            cold_storage_path=None,
        )
        self.is_connected = False
        self.logger = type(
            "L", (), {"debug": lambda *a, **kw: None, "info": lambda *a, **kw: None}
        )()

    def get_expr(self, head_hash: bytes):
        return self.hot_storage.get(head_hash)


class TestTreasuryRecord(unittest.TestCase):
    def test_a_replaced_record_encodes_its_own_fields(self):
        record = TreasuryUserRecord(balance=500)
        record.expr()
        updated = replace(record, balance=250)
        self.assertEqual(updated.expr().hash(), TreasuryUserRecord(balance=250).expr().hash())
        self.assertNotEqual(updated.expr().hash(), record.expr().hash())

    def test_to_expr_uses_expected_field_order(self):
        bonds_root_hash = b"\x01" * 32
        record = TreasuryUserRecord(
            balance=7,
            bonds_root_hash=bonds_root_hash,
            total_coupons_paid=3,
            issued=11,
            defaulted=5,
        )

        expr = record.expr()
        self.assertIsNotNone(expr.hash())

        nodes, missed = resolve_list_exprs(_FakeNode(), expr)
        self.assertFalse(missed)
        self.assertEqual(len(nodes), 5)

        self.assertEqual(get_expr_builtin_tag(nodes[0]), "int")
        self.assertEqual(nodes[0].value, 7)  # balance

        self.assertEqual(get_expr_builtin_tag(nodes[1]), "link")
        self.assertEqual(nodes[1].head_hash, bonds_root_hash)  # bonds_root_hash ref

        self.assertEqual(get_expr_builtin_tag(nodes[2]), "int")
        self.assertEqual(nodes[2].value, 3)  # total_coupons_paid

        self.assertEqual(get_expr_builtin_tag(nodes[3]), "int")
        self.assertEqual(nodes[3].value, 11)  # issued

        self.assertEqual(get_expr_builtin_tag(nodes[4]), "int")
        self.assertEqual(nodes[4].value, 5)  # defaulted

    def test_from_storage_round_trip(self):
        node = _FakeNode()
        record = TreasuryUserRecord(
            balance=42,
            bonds_root_hash=b"\x03" * 32,
            total_coupons_paid=9,
            issued=100,
            defaulted=20,
        )
        expr = record.expr()
        node.hot_storage[expr.hash()] = expr

        loaded = TreasuryUserRecord.from_storage(node, expr.hash())
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.balance, 42)
        self.assertEqual(loaded.bonds_root_hash, b"\x03" * 32)
        self.assertEqual(loaded.total_coupons_paid, 9)
        self.assertEqual(loaded.issued, 100)
        self.assertEqual(loaded.defaulted, 20)

    def test_from_storage_rejects_the_old_seven_field_shape(self):
        # The deleted guarantee trie and guaranteed capacity are not decoded:
        # the chain restarts, so no guarantee-bearing record can exist.
        node = _FakeNode()
        from astreum.expression import NIL, int_, link

        legacy_expr = link(int_(5), NIL)  # guaranteed
        legacy_expr = link(int_(4), legacy_expr)  # defaulted
        legacy_expr = link(int_(3), legacy_expr)  # issued
        legacy_expr = link(link(int_(0), NIL), legacy_expr)  # guarantees root
        legacy_expr = link(int_(7), legacy_expr)  # total_coupons_paid
        legacy_expr = link(link(int_(0), NIL), legacy_expr)  # bonds root
        legacy_expr = link(int_(500), legacy_expr)  # balance
        node.hot_storage[legacy_expr.hash()] = legacy_expr

        self.assertIsNone(TreasuryUserRecord.from_storage(node, legacy_expr.hash()))

    def test_from_storage_rejects_wrong_field_count(self):
        # A 3-field record (the shape before the bonds root was paired with
        # the counters) is not decoded.
        node = _FakeNode()
        from astreum.expression import NIL, int_, link

        legacy_expr = link(int_(0), NIL)
        legacy_expr = link(link(int_(0), NIL), legacy_expr)
        legacy_expr = link(int_(1), legacy_expr)
        node.hot_storage[legacy_expr.hash()] = legacy_expr

        loaded = TreasuryUserRecord.from_storage(node, legacy_expr.hash())
        self.assertIsNone(loaded)


class TestTreasuryBondRecord(unittest.TestCase):
    def _base_kwargs(self):
        return dict(
            issue_block=10,
            bond_type=BondType.UNSECURED,
            face_value=900,
            coupon=100,
            coupon_paid_until=10,
        )

    def test_field_set_is_the_perpetual_shape(self):
        field_names = [
            f.name for f in dataclasses.fields(TreasuryBondRecord) if not f.name.startswith("_")
        ]
        self.assertEqual(
            field_names,
            [
                "issue_block",
                "bond_type",
                "face_value",
                "coupon",
                "coupon_paid_until",
                "default_premium",
                "defaulted_blocks",
                "holder",
            ],
        )

    def test_to_expr_uses_expected_field_order(self):
        record = TreasuryBondRecord(
            **self._base_kwargs(),
            default_premium=17,
            defaulted_blocks=3,
            holder=b"\xaa" * 32,
        )
        nodes, missed = resolve_list_exprs(_FakeNode(), record.expr())
        self.assertFalse(missed)
        self.assertEqual(len(nodes), 8)

        self.assertEqual(nodes[0].value, 10)  # issue_block
        self.assertEqual(nodes[1].value, int(BondType.UNSECURED))  # bond_type
        self.assertEqual(nodes[2].value, 900)  # face_value
        self.assertEqual(nodes[3].value, 100)  # coupon
        self.assertEqual(nodes[4].value, 10)  # coupon_paid_until
        self.assertEqual(nodes[5].value, 17)  # default_premium
        self.assertEqual(nodes[6].value, 3)  # defaulted_blocks
        self.assertEqual(get_expr_builtin_tag(nodes[7]), "bytes")  # holder
        self.assertEqual(nodes[7].value, b"\xaa" * 32)

    def test_round_trip(self):
        node = _FakeNode()
        custom_owner = b"\xaa" * 32
        record = TreasuryBondRecord(
            **self._base_kwargs(),
            default_premium=17,
            defaulted_blocks=3,
            holder=custom_owner,
        )
        expr = record.expr()
        node.hot_storage[expr.hash()] = expr

        loaded = TreasuryBondRecord.from_storage(node, expr.hash())
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.issue_block, 10)
        self.assertEqual(loaded.bond_type, BondType.UNSECURED)
        self.assertEqual(loaded.face_value, 900)
        self.assertEqual(loaded.coupon, 100)
        self.assertEqual(loaded.coupon_paid_until, 10)
        self.assertEqual(loaded.default_premium, 17)
        self.assertEqual(loaded.defaulted_blocks, 3)
        self.assertEqual(loaded.holder, custom_owner)

    def test_round_trip_defaults(self):
        node = _FakeNode()
        record = TreasuryBondRecord(
            **{**self._base_kwargs(), "bond_type": BondType.SECURED},
        )
        expr = record.expr()
        node.hot_storage[expr.hash()] = expr

        loaded = TreasuryBondRecord.from_storage(node, expr.hash())
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.default_premium, 0)
        self.assertEqual(loaded.defaulted_blocks, 0)
        self.assertEqual(loaded.holder, TREASURY_ADDRESS)

    def test_bond_type_values_are_stable(self):
        self.assertEqual(int(BondType.SECURED), 0)
        self.assertEqual(int(BondType.UNSECURED), 1)
        self.assertEqual(int(BondType.CLAIM_COST), 2)

    def test_round_trip_claim_cost_bond(self):
        node = _FakeNode()
        record = TreasuryBondRecord(
            issue_block=42,
            bond_type=BondType.CLAIM_COST,
            face_value=1_200,
            coupon=6,
            coupon_paid_until=42,
        )
        expr = record.expr()
        node.hot_storage[expr.hash()] = expr

        nodes, missed = resolve_list_exprs(node, expr)
        self.assertFalse(missed)
        self.assertEqual(len(nodes), 8)
        self.assertEqual(nodes[1].value, int(BondType.CLAIM_COST))

        loaded = TreasuryBondRecord.from_storage(node, expr.hash())
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.issue_block, 42)
        self.assertEqual(loaded.bond_type, BondType.CLAIM_COST)
        self.assertEqual(loaded.face_value, 1_200)
        self.assertEqual(loaded.coupon, 6)
        self.assertEqual(loaded.coupon_paid_until, 42)
        self.assertEqual(loaded.default_premium, 0)
        self.assertEqual(loaded.defaulted_blocks, 0)
        self.assertEqual(loaded.holder, TREASURY_ADDRESS)

    def test_existing_bond_types_round_trip_unchanged(self):
        for bond_type in (BondType.SECURED, BondType.UNSECURED):
            with self.subTest(bond_type=bond_type):
                node = _FakeNode()
                record = TreasuryBondRecord(
                    **{**self._base_kwargs(), "bond_type": bond_type},
                )
                expr = record.expr()
                node.hot_storage[expr.hash()] = expr

                loaded = TreasuryBondRecord.from_storage(node, expr.hash())
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.bond_type, bond_type)

    def test_from_storage_rejects_legacy_shapes(self):
        # The old fixed-term records are not decoded: the chain restarts at
        # genesis, so no old-shape record can exist on chain.
        node = _FakeNode()
        from astreum.expression import NIL, bytes_, int_, link

        legacy_eleven = link(bytes_(b"\xaa" * 32), NIL)  # holder
        legacy_eleven = link(int_(0), legacy_eleven)  # defaulted_blocks
        legacy_eleven = link(int_(17), legacy_eleven)  # default_premium
        legacy_eleven = link(link(int_(500), NIL), legacy_eleven)  # claimed
        legacy_eleven = link(int_(5), legacy_eleven)  # payment_interval_blocks
        legacy_eleven = link(int_(100), legacy_eleven)  # coupon
        legacy_eleven = link(int_(15), legacy_eleven)  # next_payment_block_number
        legacy_eleven = link(int_(int(BondType.SECURED)), legacy_eleven)
        legacy_eleven = link(int_(10), legacy_eleven)  # payment_count
        legacy_eleven = link(int_(900), legacy_eleven)  # face_value
        legacy_eleven = link(int_(10), legacy_eleven)  # issue_block
        node.hot_storage[legacy_eleven.hash()] = legacy_eleven

        loaded = TreasuryBondRecord.from_storage(node, legacy_eleven.hash())
        self.assertIsNone(loaded)

        legacy_ten = NIL
        legacy_ten = link(int_(0), legacy_ten)  # defaulted_blocks
        legacy_ten = link(int_(17), legacy_ten)  # default_premium
        legacy_ten = link(link(int_(500), NIL), legacy_ten)  # claimed
        legacy_ten = link(int_(5), legacy_ten)  # payment_interval_blocks
        legacy_ten = link(int_(100), legacy_ten)  # coupon
        legacy_ten = link(int_(15), legacy_ten)  # next_payment_block_number
        legacy_ten = link(int_(int(BondType.UNSECURED)), legacy_ten)
        legacy_ten = link(int_(10), legacy_ten)  # payment_count
        legacy_ten = link(int_(900), legacy_ten)  # face_value
        legacy_ten = link(int_(10), legacy_ten)  # issue_block
        node.hot_storage[legacy_ten.hash()] = legacy_ten

        loaded = TreasuryBondRecord.from_storage(node, legacy_ten.hash())
        self.assertIsNone(loaded)


class TestBorrowRequest(unittest.TestCase):
    def test_issue_request_round_trip_is_two_bytes(self):
        request = TreasuryIssueRequest(bond_type=BondType.UNSECURED)

        payload = encode_issue_request(request)

        self.assertEqual(payload, bytes([ISSUE_REQUEST_VERSION, int(BondType.UNSECURED)]))
        self.assertEqual(len(payload), 2)
        self.assertEqual(decode_issue_request(payload), request)

    def test_decode_issue_request_rejects_unknown_bond_type(self):
        self.assertIsNone(decode_issue_request(bytes([ISSUE_REQUEST_VERSION, 99])))

    def test_encode_issue_request_rejects_unknown_bond_type(self):
        request = TreasuryIssueRequest(bond_type=99)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            encode_issue_request(request)


if __name__ == "__main__":
    unittest.main()
