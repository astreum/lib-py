"""Claim issuance: the claim items elect who pays the storage fee.

A claim's storage fee ``C`` is the storage fee the receipt books
(``receipt.storage_fee``). Each claim item carries a ``mode``: ``0`` finances
its share of ``C``, ``1`` pays it in cash. The transaction header carries
``prepay_blocks``.

At apply, once ``C`` is fixed:

- The shares split ``C`` by encoded item weight. The cash shares are paid by
  the sender and credited to the storage account.
- The financed shares write one `CLAIM_COST` bond per transaction. The bond's
  principal is ``financed_total + prepay_blocks * coupon_per_block`` and its
  pointer starts ``prepay_blocks`` ahead of the claim height.
- A nonzero ``amount`` fails the transaction. The amount field elects nothing.

Claim-cost issuance mints no principal, so it never moves the bond
statistics: ``total_bond_count`` and ``total_issued`` count the unsecured
issue only.
"""

import os
import sys
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[5]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
HELPERS_DIR = Path(__file__).resolve().parents[2] / "validation"
if str(HELPERS_DIR) not in sys.path:
    sys.path.insert(0, str(HELPERS_DIR))

from astreum.consensus.constants import STORAGE_ADDRESS, TREASURY_ADDRESS
from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.block.reward import fee_income, validator_reward
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction import apply_transaction
from astreum.consensus.transaction import apply as apply_module
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.storage.model import (
    StorageLane,
    StorageRecord,
    storage_record_from_storage,
    storage_record_to_expr,
)
from astreum.consensus.transaction.storage.initial import storage_walk_size
from astreum.consensus.transaction.treasury.bonds import load_user_bond
from astreum.consensus.transaction.treasury.record import (
    BondType,
    TreasuryUserRecord,
    load_user_record,
)
from astreum.crypto.merkle import create_merkle_tree, generate_merkle_tree_proof
from astreum.expression import Expr, NIL, ZERO32, bytes_, int_, link
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.expression.helpers import bytes_list_to_expr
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
    store_expr_tree,
    store_tx,
)
from astreum.consensus.transaction.storage.payment import challenge_index


def _build_claim_expr(claim) -> Expr:
    """Encode one claim tuple as its `Expr` link list."""
    storage_id, slot_bytes, proof, nonce, lane, mode = claim
    return link(
        bytes_(storage_id),
        link(
            bytes_(slot_bytes),
            link(
                bytes_list_to_expr(proof),
                link(int_(nonce), link(int_(lane), link(int_(mode), NIL))),
            ),
        ),
    )


def _build_claim_payload(claims, prepay_blocks: int = 0) -> Expr:
    """Encode the transaction data: the prepayment, then the claims list."""
    claims_expr = NIL
    for claim in reversed(claims):
        claims_expr = link(_build_claim_expr(claim), claims_expr)
    return link(int_(prepay_blocks), link(claims_expr, NIL))


def _slots(n: int = 5) -> list[Expr]:
    """Return *n* random slot expressions."""
    return [bytes_(os.urandom(24)) for _ in range(n)]


def _claim_for(
    storage_id: bytes, slots: list[Expr], index: int, *, mode: int = 0
) -> tuple:
    """A claim on slot *index* of *slots*, with its Merkle proof, lane 0."""
    tree = create_merkle_tree([s.hash() for s in slots])
    return (
        storage_id,
        encode_expr_to_bytes(slots[index]),
        generate_merkle_tree_proof(tree, index),
        0,
        0,
        mode,
    )


def _ceil_fraction(value: Fraction) -> int:
    """Return ``ceil(value)`` for an exact `Fraction`."""
    return -(-value.numerator // value.denominator)


def _claim_service(claim_fee: int, block: object) -> int:
    """``ceil(claim_fee * r)`` for *block*, from the plan's formula."""
    return _ceil_fraction(claim_fee * calculate_rate_fraction(block))


class TestClaimOrigination(unittest.TestCase):
    """The claim items and the header elect the claim storage fee payer."""

    BASE_FEE = 7

    def setUp(self):
        self.node = _FakeNode()
        self.prev_block = make_previous_block()
        self.block = make_block(self.node, self.prev_block)
        seed_storage_account(self.block)

    # ------------------------------------------------------------------
    # fixtures
    # ------------------------------------------------------------------

    def _seed_storage_record(
        self,
        storage_id: bytes,
        *,
        winner: bytes,
        new_size: int = 100,
    ) -> tuple[StorageRecord, list[Expr]]:
        """Put a record with one incumbent lane in the storage trie."""
        slots = _slots()
        block_hash = self.block.previous_block_hash
        record = StorageRecord(
            creation_block_hash=block_hash,
            lanes=(
                StorageLane(block_hash=block_hash, height=0, winner=winner),
                StorageLane(block_hash=block_hash, height=0, winner=ZERO32),
            ),
            new_size=new_size,
            new_count=len(slots),
            slots_root=create_merkle_tree([s.hash() for s in slots]).root,
        )
        storage_account = self.block.accounts.get_account(STORAGE_ADDRESS, self.node)
        record_head = store_expr_tree(self.node, storage_record_to_expr(record))
        put_in_radix_tree(storage_account.data, self.node, storage_id, record_head)
        for trie_node in storage_account.data.nodes.values():
            self.node.hot_storage[radix_node_hash(trie_node)] = get_radix_node_expr(
                trie_node
            )
        storage_account.data_hash = storage_account.data.root_hash or ZERO32
        return record, slots

    def _claim(
        self,
        record: StorageRecord,
        slots: list[Expr],
        storage_id: bytes,
        *,
        mode: int = 0,
    ):
        """A valid claim on the record's incumbent lane."""
        index = challenge_index(
            record.lanes[0].block_hash, storage_id, record.new_count, 0
        )
        return _claim_for(storage_id, slots, index, mode=mode)

    def _build_tx(self, sender_pk: bytes, payload: Expr, amount: int) -> Transaction:
        """Build the claim transaction without applying it."""
        sender = self.block.accounts.get_account(sender_pk, self.node)
        return Transaction(
            chain_id=1,
            amount=amount,
            code=TransactionCode.STORAGE_PAYMENT,
            counter=sender.counter,
            cost_limit=0,
            base_fee=self.BASE_FEE,
            data=payload,
            recipient=STORAGE_ADDRESS,
            sender=sender_pk,
        )

    def _submit_claim(
        self,
        sender_pk: bytes,
        claims,
        *,
        amount: int = 0,
        prepay_blocks: int = 0,
    ) -> bytes:
        """Build, store, and apply one STORAGE_PAYMENT transaction."""
        payload = _build_claim_payload(claims, prepay_blocks=prepay_blocks)
        store_expr_tree(self.node, payload)
        tx = self._build_tx(sender_pk, payload, amount)
        tx_hash = store_tx(self.node, tx)
        apply_transaction(self.node, self.block, tx_hash)
        return tx_hash

    def _seed_record_and_claim(
        self, sender: bytes, *, new_size: int = 100, mode: int = 0
    ):
        """Seed a storage record and return ``(storage_id, claim)``."""
        storage_id = os.urandom(32)
        record, slots = self._seed_storage_record(
            storage_id, winner=sender, new_size=new_size
        )
        return storage_id, self._claim(record, slots, storage_id, mode=mode)

    def _bond(self, sender: bytes, tx_hash: bytes):
        """Load one bond after flushing the block's pending expressions."""
        flush_pending(self.node, self.block)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        return load_user_bond(
            node=self.node,
            treasury_account=treasury,
            issuer=sender,
            bond_transaction_id=tx_hash,
        )

    def _balances(self, sender: bytes) -> tuple[int, int, int]:
        """Return (sender balance, treasury balance, storage balance)."""
        sender_account = self.block.accounts.get_account(sender, self.node)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        storage = self.block.accounts.get_account(STORAGE_ADDRESS, self.node)
        return (
            sender_account.balance,
            treasury.balance if treasury is not None else 0,
            storage.balance,
        )

    def _record(self, issuer: bytes):
        """Load the issuer's treasury user record, if any."""
        flush_pending(self.node, self.block)
        treasury = self.block.accounts.get_account(TREASURY_ADDRESS, self.node)
        if treasury is None:
            return None
        return load_user_record(self.node, treasury.data, issuer)

    def _assert_fee_booked(self, receipt) -> None:
        """Pin the receipt's concrete fee fields and the fee income."""
        self.assertEqual(receipt.base_fee, self.BASE_FEE)
        self.assertEqual(receipt.data_fee, 0)
        self.assertEqual(receipt.execution_fee, 0)
        self.assertGreater(receipt.storage_fee, 0)
        booked = (
            receipt.base_fee
            + receipt.storage_fee
            + receipt.data_fee
            + receipt.execution_fee
        )
        self.assertEqual(booked, receipt.total_fee)
        self.assertEqual(fee_income(self.block.receipts), booked)
        before = self.prev_block.statistics
        after = before.updated(total_balance=self.block.total_balance, fee_income=fee_income(self.block.receipts), claims=self.block.storage_claim_count)
        self.assertEqual(after.total_fees - before.total_fees, booked)

    def _at_quarter_rate(self):
        """A block whose previous rate is 1/4."""
        prev_block = make_previous_block(
            cumulative_fee=1, cumulative_total_balance=4,
        )
        self.block = make_block(self.node, prev_block, height=1)
        seed_storage_account(self.block)

    def _apply_with_storage_fee(
        self,
        sender: bytes,
        claims,
        *,
        storage_fee: int,
        amount: int = 0,
        prepay_blocks: int = 0,
    ):
        """Apply a claim with a pinned receipt storage fee."""
        payload = _build_claim_payload(claims, prepay_blocks=prepay_blocks)
        store_expr_tree(self.node, payload)
        tx = self._build_tx(sender, payload, amount)
        tx_hash = store_tx(self.node, tx)

        def fixed_point(node, block, build, base_storage_fee, named):
            """Build a receipt whose storage fee is *storage_fee*."""
            return build(storage_fee)

        with patch.object(
            apply_module, "receipt_at_fixed_point", side_effect=fixed_point
        ):
            apply_transaction(self.node, self.block, tx_hash)
        return tx_hash

    # ------------------------------------------------------------------
    # all cash: mode 1 pays C and writes no bond
    # ------------------------------------------------------------------

    def test_all_cash_claim_pays_the_fee_and_writes_no_bond(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        self.block.statistics = BlockStatistics(total_bond_count=4, total_issued=123)
        _, claim = self._seed_record_and_claim(sender, mode=1)

        sender_before, _, storage_before = self._balances(sender)
        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertEqual(receipt.storage_fee, 10)
        # The sender pays the whole fee in cash; the storage account keeps it.
        self.assertEqual(self._balances(sender)[2], storage_before + 10)
        self.assertEqual(
            self._balances(sender)[0],
            sender_before + receipt.mint - receipt.base_fee - 10,
        )
        self.assertIsNone(self._bond(sender, tx_hash))
        # Claim-cost issuance never moves the minted-principal statistics.
        self.assertEqual(self.block.statistics.total_bond_count, 4)
        self.assertEqual(self.block.statistics.total_issued, 123)
        self._assert_fee_booked(receipt)

    # ------------------------------------------------------------------
    # all financed: mode 0 writes one bond for C
    # ------------------------------------------------------------------

    def test_all_financed_claim_writes_one_bond(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        self.block.statistics = BlockStatistics(total_bond_count=4, total_issued=123)
        _, claim = self._seed_record_and_claim(sender)

        sender_before, _, storage_before = self._balances(sender)
        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, tx_hash)
        self.assertIsNotNone(bond)
        self.assertEqual(bond.bond_type, BondType.CLAIM_COST)
        self.assertEqual(bond.face_value, 10)
        self.assertEqual(bond.coupon, 3)
        self.assertEqual(bond.coupon_paid_until, self.block.height)
        self.assertEqual(bond.issue_block, self.block.height)
        self.assertEqual(bond.holder, TREASURY_ADDRESS)
        # No cash moved for C; only the base fee is paid.
        self.assertEqual(self._balances(sender)[2], storage_before)
        self.assertEqual(
            self._balances(sender)[0],
            sender_before + receipt.mint - receipt.base_fee,
        )
        self.assertEqual(self.block.statistics.total_bond_count, 4)
        self.assertEqual(self.block.statistics.total_issued, 123)
        self._assert_fee_booked(receipt)

    def test_prepaid_financed_claim_prices_the_fixed_point(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        self.block.statistics = BlockStatistics(total_bond_count=4, total_issued=123)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10, prepay_blocks=2
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, tx_hash)
        self.assertIsNotNone(bond)
        # The fixed point is 3, 4, 5, 5: payment 5, principal 10 + 2 * 5.
        self.assertEqual(bond.coupon, 5)
        self.assertEqual(bond.face_value, 20)
        self.assertEqual(bond.coupon_paid_until, self.block.height + 2)
        self.assertEqual(self.block.statistics.total_bond_count, 4)
        self.assertEqual(self.block.statistics.total_issued, 123)

    def test_prepay_above_the_claim_fee_is_rejected(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10, prepay_blocks=3
        )

        # The fixed point settles at payment 10, and 3 * 10 > 10.
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))

    def test_prepay_at_the_wall_is_rejected(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10, prepay_blocks=4
        )

        # 4 * 1/4 == 1, so the fixed point cannot converge.
        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))

    def test_cash_claim_with_a_prepay_fails(self):
        # A prepayment is service bought on the bond. An all-cash claim has
        # no bond to prepay, so the transaction fails.
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender, mode=1)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10, prepay_blocks=2
        )

        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))

    def test_zero_rate_fails_the_claim_origination(self):
        prev_block = make_previous_block(
            cumulative_fee=0, cumulative_total_balance=4,
        )
        self.block = make_block(self.node, prev_block, height=1)
        seed_storage_account(self.block)
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=2_000
        )

        # A zero rate cannot price the bond, so no bond is written.
        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))

    # ------------------------------------------------------------------
    # mixed cash and financed shares
    # ------------------------------------------------------------------

    def test_mixed_cash_and_financed_splits_the_fee(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, financed = self._seed_record_and_claim(sender, mode=0)
        _, cash = self._seed_record_and_claim(sender, mode=1)

        # The shares split C = 10 by encoded weight. The mode cell makes the
        # two weights differ by one byte, so compute the same split the chain
        # computes: floor for every share but the last, which takes the rest.
        weights = [
            storage_walk_size(self.node, self.block, _build_claim_expr(claim))
            for claim in (financed, cash)
        ]
        total_weight = sum(weights)
        shares = [10 * weight // total_weight for weight in weights[:-1]]
        shares.append(10 - sum(shares))
        financed_total, cash_total = shares

        # Solve the plan's fixed point for the financed share.
        rate = Fraction(1, 4)
        payment = _ceil_fraction(financed_total * rate)
        while True:
            nxt = _ceil_fraction(Fraction(financed_total + 2 * payment) * rate)
            if nxt == payment:
                break
            payment = nxt
        principal = financed_total + 2 * payment

        sender_before, _, storage_before = self._balances(sender)
        tx_hash = self._apply_with_storage_fee(
            sender, [financed, cash], storage_fee=10, prepay_blocks=2
        )

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, tx_hash)
        self.assertIsNotNone(bond)
        self.assertEqual(bond.coupon, payment)
        self.assertEqual(bond.face_value, principal)
        self.assertEqual(bond.coupon_paid_until, self.block.height + 2)
        # The sender pays only the cash share; the storage account keeps it.
        self.assertEqual(self._balances(sender)[2], storage_before + cash_total)
        self.assertEqual(
            self._balances(sender)[0],
            sender_before + receipt.mint - receipt.base_fee - cash_total,
        )

    # ------------------------------------------------------------------
    # the amount field elects nothing
    # ------------------------------------------------------------------

    def test_a_nonzero_amount_fails_the_claim(self):
        self._at_quarter_rate()
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._apply_with_storage_fee(
            sender, [claim], storage_fee=10, amount=1
        )

        self.assertEqual(self.block.receipts[-1].status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))

    # ------------------------------------------------------------------
    # the fee is booked in full
    # ------------------------------------------------------------------

    def test_financed_claim_reward_is_the_cash_base_fee(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._submit_claim(sender, [claim])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        # total_fee - storage_fee is the base fee, and the sender paid it in
        # cash: no phantom mint from the financed storage fee.
        self.assertEqual(validator_reward(self.block.receipts), receipt.base_fee)
        bond = self._bond(sender, tx_hash)
        self.assertEqual(bond.face_value, receipt.storage_fee)

    def test_zero_balance_claim_with_payout_below_the_storage_fee_succeeds(self):
        # The payout covers the base fee but not the storage fee. The fee is
        # financed; no cash is taken for it.
        sender, _ = seed_sender_account(self.block, balance=0)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender, new_size=10)

        tx_hash = self._submit_claim(sender, [claim])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        self.assertLessEqual(receipt.base_fee, receipt.mint)
        self.assertGreater(receipt.storage_fee, receipt.mint)

        sender_after, treasury_after, storage_after = self._balances(sender)
        self.assertEqual(sender_after, receipt.mint - receipt.base_fee)
        self.assertEqual(treasury_after, 0)
        self.assertEqual(storage_after, 0)

        bond = self._bond(sender, tx_hash)
        self.assertIsNotNone(bond)
        self.assertEqual(bond.face_value, receipt.storage_fee)
        self._assert_fee_booked(receipt)

    def test_zero_balance_claim_below_the_base_fee_fails(self):
        # The base fee is cash and is never financed.
        sender, _ = seed_sender_account(self.block, balance=0)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender, new_size=1)

        tx_hash = self._submit_claim(sender, [claim])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_FAILED)
        self.assertIsNone(self._bond(sender, tx_hash))
        sender_after, _, _ = self._balances(sender)
        self.assertEqual(sender_after, 0)

    def test_first_time_claimant_with_no_treasury_record_gets_one(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._submit_claim(sender, [claim])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        user_record = self._record(sender)
        self.assertIsNotNone(user_record)
        self.assertEqual(user_record.balance, 0)
        self.assertNotEqual(user_record.bonds_root_hash, ZERO32)
        self.assertEqual(
            self._bond(sender, tx_hash).face_value,
            receipt.storage_fee,
        )
        self._assert_fee_booked(receipt)

    def test_a_financed_claim_records_the_measured_insurance_premium(self):
        # One estimator prices every insured bond: the same smoothed blend of
        # the claimant's own history and the global counters, applied to the
        # claim-cost principal C, rounded up.
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        self.block.statistics = BlockStatistics(total_bond_count=10, total_issued=10_000, total_defaulted=3_333)
        seed_treasury_account(
            self.node,
            self.block,
            treasury_balance=0,
            user_records={
                sender: TreasuryUserRecord(
                    balance=10_000, issued=4_000, defaulted=1_000,
                )
            },
        )
        _, claim = self._seed_record_and_claim(sender)

        tx_hash = self._submit_claim(sender, [claim])

        receipt = self.block.receipts[-1]
        self.assertEqual(receipt.status, STATUS_SUCCESS)
        bond = self._bond(sender, tx_hash)
        self.assertIsNotNone(bond)
        denominator = 4_000 * 10 + 10_000
        numerator = receipt.storage_fee * (1_000 * 10 + 3_333)
        expected = (numerator + denominator - 1) // denominator
        self.assertEqual(bond.default_premium, expected)

    def test_a_second_financed_claim_keeps_the_first_bond(self):
        sender, _ = seed_sender_account(self.block, balance=1_000_000)
        seed_treasury_account(self.node, self.block, treasury_balance=0)
        _, first_claim = self._seed_record_and_claim(sender)
        _, second_claim = self._seed_record_and_claim(sender)

        first_hash = self._submit_claim(sender, [first_claim])
        second_hash = self._submit_claim(sender, [second_claim])

        self.assertEqual(self.block.receipts[-1].status, STATUS_SUCCESS)
        self.assertIsNotNone(self._bond(sender, first_hash))
        self.assertIsNotNone(self._bond(sender, second_hash))
        self.assertNotEqual(first_hash, second_hash)

    # ------------------------------------------------------------------
    # the plan's rate identity
    # ------------------------------------------------------------------

    def test_claim_service_is_byte_rent_within_rounding(self):
        # Computed from the spec and plan formulas, not from the code:
        # C = 2 * ceil(bytes * fee_rate / r), service = ceil(C * r),
        # and the service is 2 * bytes * fee_rate up to rounding
        # (spec 192-193, plan 132-134).
        stored_bytes = 1318
        fee_rate = Fraction(1, 3)
        rate = Fraction(1, 7)

        claim_fee = 2 * _ceil_fraction(Fraction(stored_bytes) * fee_rate / rate)
        service = _ceil_fraction(claim_fee * rate)
        byte_rent = 2 * stored_bytes * fee_rate

        self.assertEqual(claim_fee, 6152)
        self.assertEqual(service, 879)
        self.assertGreaterEqual(service, byte_rent)
        self.assertLess(service - byte_rent, 1 + 2 * rate)


class TestClaimFeeShares(unittest.TestCase):
    """The split arithmetic, pinned with exact weights."""

    def test_weights_one_and_three(self):
        self.assertEqual(
            apply_module._claim_fee_shares(10, [(0, 1), (1, 3)]),
            [2, 8],
        )

    def test_three_equal_weights(self):
        self.assertEqual(
            apply_module._claim_fee_shares(10, [(0, 1), (1, 1), (0, 1)]),
            [3, 3, 4],
        )

    def test_zero_weight_returns_none(self):
        self.assertIsNone(apply_module._claim_fee_shares(10, [(0, 0)]))
        self.assertIsNone(apply_module._claim_fee_shares(10, []))


class TestClaimBondRate(unittest.TestCase):
    """A financed claim needs a measured rate, not a zero one."""

    def test_claim_bond_terms_fail_without_a_rate(self):
        self.assertIsNone(
            apply_module._claim_bond_terms(
                financed_total=10_000,
                rate=None,
                prepay_blocks=10,
                claim_fee=10_000,
            )
        )

    def test_claim_bond_terms_fail_at_a_zero_rate(self):
        self.assertIsNone(
            apply_module._claim_bond_terms(
                financed_total=10_000,
                rate=Fraction(0),
                prepay_blocks=10,
                claim_fee=10_000,
            )
        )


if __name__ == "__main__":
    unittest.main()
