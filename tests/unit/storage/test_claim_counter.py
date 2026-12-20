import sys
import unittest
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, "src")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from astreum.consensus.transaction.auth import validator_account_address
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.storage.model import StorageLane, StorageRecord
from astreum.expression import ZERO32
from astreum.storage.workers import claim as claim_mod
from astreum.storage.workers.claim_flow import InFlight
from astreum.storage.workers.claim_schedule import (
    ClaimQueue,
    DEFAULT_BLOCKS_PER_DAY,
    LaneChoice,
    payout_due,
    pow_budget,
    r_you_per_block,
    seconds_per_block,
)
from astreum.storage.workers.claim import (
    _build_multi_claim_tx,
    _chain_counter,
    _claim_step,
    _send_batch,
)
from astreum.utils.config import NodeConfig


def _make_keys():
    secret = ed25519.Ed25519PrivateKey.generate()
    public = secret.public_key()
    return secret, public


def _public_bytes(public):
    return public.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


class _AccountsStub:
    def __init__(self, account=None, raises=False):
        self.account = account
        self.raises = raises

    def get_account(self, address=None, node=None):
        if self.raises:
            raise RuntimeError("trie fetch failed")
        return self.account


def _make_node(storage_public_key_bytes, accounts, chain_id=1):
    node = SimpleNamespace(
        config=NodeConfig(chain_id=chain_id),
        storage_public_key_bytes=storage_public_key_bytes,
        storage_secret_key=None,
        storage_claim_bid=1,
        latest_block=SimpleNamespace(
            accounts=accounts,
            height=40,
            previous_block=SimpleNamespace(
                statistics=SimpleNamespace(weighted_fees=1, weighted_balance=100)
            ),
        ),
        logger=SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )
    return node


class TestChainCounter(unittest.TestCase):
    def setUp(self):
        self.secret, self.public = _make_keys()
        self.pk = _public_bytes(self.public)

    def test_chain_counter(self):
        node = _make_node(self.pk, _AccountsStub(account=SimpleNamespace(counter=7)))
        self.assertEqual(_chain_counter(node), 7)

    def test_missing_account_is_zero(self):
        node = _make_node(self.pk, _AccountsStub(account=None))
        self.assertEqual(_chain_counter(node), 0)

    def test_fetch_failure_is_none(self):
        node = _make_node(self.pk, _AccountsStub(raises=True))
        self.assertIsNone(_chain_counter(node))

    def test_reads_the_given_block(self):
        node = _make_node(self.pk, _AccountsStub(account=SimpleNamespace(counter=7)))
        other = SimpleNamespace(accounts=_AccountsStub(account=SimpleNamespace(counter=9)))
        self.assertEqual(_chain_counter(node, other), 9)

    def test_no_latest_block_is_none(self):
        node = _make_node(self.pk, _AccountsStub(account=SimpleNamespace(counter=6)))
        node.latest_block = None
        self.assertIsNone(_chain_counter(node))


class TestCounterReservations(unittest.TestCase):
    """A reservation must not outlive the transaction it was taken for."""

    def setUp(self):
        self.secret, self.public = _make_keys()
        self.pk = _public_bytes(self.public)
        self.node = _make_node(
            self.pk, _AccountsStub(account=SimpleNamespace(counter=3))
        )
        self.node.storage_outstanding_counters = []
        self.node.storage_counter_reserved_at = {}

    def test_no_reservation_without_a_chain_counter(self):
        with patch.object(claim_mod, "_chain_counter", lambda *a, **k: None):
            self.assertIsNone(claim_mod._reserve_counter(self.node, 40))
        self.assertEqual(self.node.storage_outstanding_counters, [])

    def test_prune_drops_a_consumed_counter(self):
        self.node.storage_outstanding_counters = [2, 3]
        self.node.storage_counter_reserved_at = {2: 10, 3: 10}
        claim_mod._prune_counters(self.node, SimpleNamespace(height=10))
        self.assertEqual(self.node.storage_outstanding_counters, [3])
        self.assertEqual(self.node.storage_counter_reserved_at, {3: 10})

    def test_prune_releases_a_timed_out_counter(self):
        self.node.storage_outstanding_counters = [3]
        self.node.storage_counter_reserved_at = {3: 10}
        claim_mod._prune_counters(
            self.node,
            SimpleNamespace(height=10 + claim_mod.COUNTER_RESERVATION_BLOCKS),
        )
        self.assertEqual(self.node.storage_outstanding_counters, [])
        self.assertEqual(self.node.storage_counter_reserved_at, {})

    def test_prune_keeps_a_recent_counter(self):
        self.node.storage_outstanding_counters = [3]
        self.node.storage_counter_reserved_at = {3: 10}
        claim_mod._prune_counters(
            self.node,
            SimpleNamespace(height=10 + claim_mod.COUNTER_RESERVATION_BLOCKS - 1),
        )
        self.assertEqual(self.node.storage_outstanding_counters, [3])


def _claim(nonce, seed=0, slot_size=40, proof_len=3, lane=0, mode=1):
    """A claim: (storage_id, slot_expr_bytes, proof, nonce, lane, mode)."""
    return (
        bytes([seed]) * 32,
        bytes([seed + 1]) * slot_size,
        [bytes([seed, k]) * 16 for k in range(proof_len)],
        nonce,
        lane,
        mode,
    )


class TestBuildMultiClaimTx(unittest.TestCase):
    def setUp(self):
        self.secret, self.public = _make_keys()
        self.pk = _public_bytes(self.public)
        self.me = validator_account_address(self.pk)
        self.node = _make_node(self.pk, _AccountsStub())
        self.node.storage_secret_key = self.secret

    def test_uses_given_counter(self):
        tx = _build_multi_claim_tx(self.node, [_claim(42)], self.secret, 11, 1)
        self.assertEqual(tx.counter, 11)

    def test_signed_and_well_formed(self):
        tx = _build_multi_claim_tx(self.node, [_claim(42)], self.secret, 0, 1)
        self.assertEqual(tx.code, TransactionCode.STORAGE_PAYMENT)
        self.assertEqual(tx.base_fee, 1)
        self.assertEqual(tx.sender, self.me)
        self.assertTrue(tx.signature)
        self.assertEqual(tx.recipient, b"\x00" * 32)

    def test_consecutive_counters(self):
        tx1 = _build_multi_claim_tx(self.node, [_claim(1)], self.secret, 3, 1)
        tx2 = _build_multi_claim_tx(self.node, [_claim(2)], self.secret, 4, 1)
        self.assertEqual((tx1.counter, tx2.counter), (3, 4))
        self.assertNotEqual(tx1.expr().hash(), tx2.expr().hash())

    def test_the_data_is_a_prepay_header_then_the_claims(self):
        from astreum.expression import NIL, int_
        from astreum.expression.helpers import resolve_list_exprs
        from astreum.storage.workers.claim import _claim_expr

        tx = _build_multi_claim_tx(self.node, [_claim(42)], self.secret, 0, 1)
        header, missed = resolve_list_exprs(self.node, tx.data)
        self.assertEqual(missed, [])
        self.assertEqual(len(header), 2)
        self.assertEqual(header[0].value, 0)
        self.assertEqual(header[0].base, int_(0).base)
        claims, missed = resolve_list_exprs(self.node, header[1])
        self.assertEqual(missed, [])
        self.assertEqual(len(claims), 1)
        # The claim is six cells, and the sixth is the cash mode.
        cells = []
        current = claims[0]
        while current is not None and current.base == "link" and current.head is not None:
            cells.append(current.head)
            current = current.tail
        self.assertEqual(len(cells), 6)
        self.assertEqual(cells[5].value, 1)
        self.assertEqual(claims[0].hash(), _claim_expr(_claim(42)).hash())

    def test_a_claim_without_a_mode_is_not_built(self):
        from astreum.storage.workers.claim import _claim_expr

        # The builder trusts the worker's six-cell claim; five cells would
        # raise rather than leave the mode unset.
        with self.assertRaises(ValueError):
            _claim_expr(_claim(42)[:5])


class TestSendBatch(unittest.TestCase):
    """Send path: a batch goes out only when its payout exceeds its cost."""

    def setUp(self):
        self.secret, self.public = _make_keys()
        self.pk = _public_bytes(self.public)
        self.node = _make_node(self.pk, _AccountsStub())
        self.node.storage_secret_key = self.secret
        # The auth term has its own tests; keep it out of the sizing cases.
        self.node.config.ed25519_verify_cost = 0
        self.head = SimpleNamespace(height=40)

    def _entries(self, payout, count=1):
        return [(*_claim(i, seed=i), payout) for i in range(count)]

    def _send(self, entries, fee=10):
        with patch.object(claim_mod, "storage_fee", return_value=fee), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as mock_send:
            result, self.tx_bytes = _send_batch(
                self.node, self.head, entries, 5, 10**9
            )
        return result, mock_send

    def test_send_batch_profitable(self):
        entries = self._entries(payout=1000)
        result, mock_send = self._send(entries)
        self.assertIsInstance(result, InFlight)
        self.assertEqual((result.counter, result.sent_height), (5, 40))
        self.assertEqual(result.entries, entries)
        self.assertEqual(len(result.tx_hash), 32)
        self.assertGreater(result.tx_bytes, 0)
        self.assertEqual(self.tx_bytes, result.tx_bytes)
        mock_send.assert_called_once()
        tx = mock_send.call_args.args[1]
        self.assertEqual(tx.code, TransactionCode.STORAGE_PAYMENT)
        self.assertEqual(tx.counter, 5)

    def test_send_batch_sent_height_is_the_head_at_the_send(self):
        self.node.latest_block.height = 43
        entries = self._entries(payout=1000)
        result, _ = self._send(entries)
        self.assertEqual(result.sent_height, 43)

    def test_stale_plan_is_dropped_at_send(self):
        self.node.latest_block.height = (
            40 + claim_mod.CLAIM_PLAN_STALENESS_BLOCKS + 1
        )
        result, mock_send = self._send(self._entries(payout=1000))
        self.assertIsNone(result)
        mock_send.assert_not_called()
        self.assertEqual(
            claim_mod._status(self.node).get("last_drop_reason"), "plan stale"
        )

    def test_payout_is_recomputed_at_the_send_height(self):
        entry = (*_claim(1, seed=1), 1, 100, 30)
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as mock_send:
            result, _ = _send_batch(
                self.node, self.head, [entry], 5, 10**9
            )
        self.assertIsInstance(result, InFlight)
        self.assertEqual(result.entries[0][6], 1000)
        self.assertEqual(result.entries[0][7:], (100, 30))
        mock_send.assert_called_once()

    def test_send_batch_reads_the_counter_at_the_send_block(self):
        self.node.latest_block.accounts = _AccountsStub(account=SimpleNamespace(counter=7))
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as mock_send:
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1000), None, 10**9
            )
        self.assertEqual(result.counter, 7)
        self.assertEqual(mock_send.call_args.args[1].counter, 7)

    def test_send_batch_below_cost_is_dropped(self):
        result, mock_send = self._send(self._entries(payout=1))
        self.assertIsNone(result)
        mock_send.assert_not_called()

    def test_send_batch_below_the_auth_cost_is_dropped(self):
        # The payout clears the fees but cannot pay the validator's auth run.
        self.node.config.ed25519_verify_cost = 5000
        result, mock_send = self._send(self._entries(payout=1000))
        self.assertIsNone(result)
        mock_send.assert_not_called()

    def test_send_batch_that_covers_the_auth_cost_is_sent(self):
        self.node.config.ed25519_verify_cost = 500
        result, mock_send = self._send(self._entries(payout=1000))
        self.assertIsInstance(result, InFlight)
        mock_send.assert_called_once()

    def test_send_batch_below_cost_releases_the_reserved_counter(self):
        # A dropped batch is never broadcast, so its counter must go back.
        # Holding it would make every later claim carry a counter the chain
        # has not reached, and every one would fail validation.
        self.node.storage_outstanding_counters = []
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as mock_send:
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1), None, 10**9
            )
        self.assertIsNone(result)
        mock_send.assert_not_called()
        self.assertEqual(self.node.storage_outstanding_counters, [])

    def test_send_batch_below_cost_releases_a_retry_counter(self):
        # A lost-batch retry passes the original counter. A drop must free
        # it too, or the next reservation is unreachable.
        self.node.storage_outstanding_counters = [5]
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ):
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1), 5, 10**9
            )
        self.assertIsNone(result)
        self.assertEqual(self.node.storage_outstanding_counters, [])

    def test_send_batch_failure_releases_a_retry_counter(self):
        self.node.storage_outstanding_counters = [5]
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction",
            side_effect=RuntimeError("down"),
        ):
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1000), 5, 10**9
            )
        self.assertIsNone(result)
        self.assertEqual(self.node.storage_outstanding_counters, [])

    def test_send_batch_reports_its_size(self):
        result, _ = self._send(self._entries(payout=1000))
        self.assertIsInstance(result, InFlight)
        self.assertGreater(self.tx_bytes, 0)
        self.assertEqual(self.tx_bytes, result.tx_bytes)

    def test_send_batch_aggregates_payouts(self):
        result, mock_send = self._send(self._entries(payout=100, count=3))
        self.assertIsNotNone(result)
        mock_send.assert_called_once()

    def test_send_batch_send_failure(self):
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction", side_effect=RuntimeError("down")
        ):
            result, _ = _send_batch(self.node, self.head, self._entries(payout=1000), 5, 10**9)
        self.assertIsNone(result)

    def test_a_batch_defers_without_a_chain_counter(self):
        with patch.object(claim_mod, "_chain_counter", lambda *a, **k: None), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as send:
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1000), None, 10**9
            )
        self.assertIsNone(result)
        send.assert_not_called()

    def test_send_batch_uses_the_credential_when_the_account_is_missing(self):
        self.node.latest_block.accounts = _AccountsStub(account=None)
        result, mock_send = self._send(self._entries(payout=1000))
        self.assertIsInstance(result, InFlight)
        tx = mock_send.call_args.args[1]
        self.assertIsNotNone(tx.sender_node)
        self.assertEqual(tx.auth_key, self.pk)
        self.assertEqual(tx.cost_limit, self.node.config.max_auth_cost)

    def test_send_batch_uses_the_address_when_the_account_exists(self):
        self.node.latest_block.accounts = _AccountsStub(
            account=SimpleNamespace(counter=0, balance=10**9)
        )
        result, mock_send = self._send(self._entries(payout=1000))
        self.assertIsInstance(result, InFlight)
        tx = mock_send.call_args.args[1]
        self.assertIsNone(tx.sender_node)

    def test_send_batch_uses_the_credential_on_the_financed_build(self):
        self.node.latest_block.accounts = _AccountsStub(account=None)
        with patch.object(claim_mod, "storage_fee", return_value=10), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as mock_send:
            result, _ = _send_batch(
                self.node, self.head, self._entries(payout=1000), 5, 0
            )
        self.assertIsInstance(result, InFlight)
        tx = mock_send.call_args.args[1]
        self.assertIsNotNone(tx.sender_node)
        self.assertEqual(tx.cost_limit, self.node.config.max_auth_cost)


class TestComputeClaim(unittest.TestCase):
    """_build_claims: the slot, its proof and a PoW nonce, from the records table."""

    def setUp(self):
        from astreum.expression import bytes_
        from astreum.crypto.merkle import create_merkle_tree

        self.pk = _public_bytes(_make_keys()[1])
        self.me = validator_account_address(self.pk)
        self.storage_id = b"\x21" * 32
        self.slots = [bytes_(bytes([i]) * 20) for i in range(7)]
        self.ids = [s.hash() for s in self.slots]
        self.root = create_merkle_tree(self.ids).root
        self.node = SimpleNamespace(
            storage_public_key_bytes=self.pk,
            storage_claim_hash_rate=1000.0,
            latest_block=SimpleNamespace(height=5, storage_difficulty=0),
        )

    def _record(self, **kw):
        fields = dict(
            lanes=(
                # incumbent: no work needed
                StorageLane(block_hash=b"\x11" * 32, height=0, winner=self.me),
                StorageLane(block_hash=b"\x12" * 32, height=0, winner=ZERO32),
            ),
            new_count=len(self.slots),
            new_size=100,
            slots_root=self.root,
        )
        fields.update(kw)
        return StorageRecord(**fields)

    def _run(self, record, blob=None, local=True, lane=0, bits=0):
        blob = b"".join(self.ids) if blob is None else blob
        by_id = {s.hash(): s for s in self.slots}
        with patch.object(
            claim_mod, "get_records_from_cold_storage", return_value={self.storage_id: blob}
        ), patch.object(claim_mod, "get_expr_from_hot_storage", return_value=None), patch.object(
            claim_mod,
            "get_exprs_from_cold_storage",
            side_effect=lambda n, ids: {i: by_id[i] for i in ids if local and i in by_id},
        ):
            return claim_mod._build_claims(
                self.node,
                self.node.latest_block,
                [(self.storage_id, record, LaneChoice(lane, bits))],
                1 << 20,
                lambda: False,
            )

    def test_claim_verifies_against_the_records_root(self):
        from astreum.crypto.merkle import MerkleTree, verify_merkle_tree_proof
        from astreum.expression.encoding import decode_expr_from_bytes
        from astreum.consensus.transaction.storage.payment import challenge_index

        record = self._record()
        entries = self._run(record)
        self.assertEqual(len(entries), 1)
        (
            storage_id,
            slot_bytes,
            proof,
            nonce,
            lane,
            mode,
            payout,
            new_size,
            base_height,
            plan_height,
        ) = entries[0]
        self.assertEqual(mode, 1)
        self.assertEqual(storage_id, self.storage_id)
        self.assertEqual(lane, 0)
        self.assertEqual(payout, 100 * 5)
        self.assertEqual(new_size, 100)
        self.assertEqual(base_height, 0)
        self.assertEqual(plan_height, self.node.latest_block.height)
        status = claim_mod._status(self.node)
        self.assertEqual(status["build_done"], 1)
        self.assertIsNotNone(self.node.storage_claim_proof_ema)
        self.assertIsNotNone(self.node.storage_claim_pow_ema)
        index = challenge_index(record.lanes[0].block_hash, self.storage_id, record.new_count, 0)
        self.assertEqual(decode_expr_from_bytes(slot_bytes).hash(), self.ids[index])
        self.assertTrue(
            verify_merkle_tree_proof(
                MerkleTree(self.root, record.new_count), index, self.ids[index], proof
            )
        )

    def test_nonce_meets_the_bits(self):
        from astreum.consensus.transaction.storage.payment import _leading_zero_bits
        from astreum.expression.expr import _encode_int
        from blake3 import blake3

        record = self._record()
        entry = self._run(record, bits=8)[0]
        storage_id, slot_bytes, _proof, nonce, lane = entry[:5]
        slot_id = self.ids[
            claim_mod._challenge_index(record.lanes[0].block_hash, storage_id, record.new_count, 0)
        ]
        work = blake3(
            record.lanes[0].block_hash + self.me + storage_id + slot_id + slot_bytes
            + _encode_int(nonce) + bytes([lane])
        ).digest()
        self.assertGreaterEqual(_leading_zero_bits(work), 8)

    def test_no_slot_list_no_claim(self):
        with patch.object(claim_mod, "get_records_from_cold_storage", return_value={}), patch.object(
            claim_mod, "get_expr_from_hot_storage", return_value=None
        ), patch.object(claim_mod, "get_exprs_from_cold_storage", return_value={}):
            self.assertEqual(
                claim_mod._build_claims(
                    self.node,
                    self.node.latest_block,
                    [(self.storage_id, self._record(), LaneChoice(0, 0))],
                    10,
                    lambda: False,
                ),
                [],
            )

    def test_a_slot_list_that_does_not_give_the_root_is_not_claimed(self):
        blob = b"".join(reversed(self.ids))
        self.assertEqual(self._run(self._record(), blob=blob), [])

    def test_a_list_of_the_wrong_length_is_not_claimed(self):
        self.assertEqual(self._run(self._record(), blob=b"".join(self.ids[:-1])), [])

    def test_slot_data_not_held_no_claim(self):
        self.assertEqual(self._run(self._record(), local=False), [])

    def test_empty_record_no_claim(self):
        self.assertEqual(self._run(self._record(new_count=0)), [])

    def test_build_two_records_one_get_each(self):
        other_id = b"\x22" * 32
        blob = b"".join(self.ids)
        by_id = {s.hash(): s for s in self.slots}
        plans = [
            (self.storage_id, self._record(), LaneChoice(0, 0)),
            (other_id, self._record(), LaneChoice(0, 0)),
        ]
        with patch.object(
            claim_mod,
            "get_records_from_cold_storage",
            return_value={self.storage_id: blob, other_id: blob},
        ) as get_records, patch.object(
            claim_mod, "get_expr_from_hot_storage", return_value=None
        ), patch.object(
            claim_mod,
            "get_exprs_from_cold_storage",
            side_effect=lambda n, ids: {i: by_id[i] for i in ids},
        ) as get_exprs:
            entries = claim_mod._build_claims(
                self.node, self.node.latest_block, plans, 10, lambda: False
            )
        self.assertEqual([e[0] for e in entries], [self.storage_id, other_id])
        get_records.assert_called_once()
        get_exprs.assert_called_once()

    def test_find_nonce_stops_on_stop_event(self):
        with patch.object(claim_mod.time, "sleep") as sleep:
            result = claim_mod._find_nonce(self.node, b"p", 0, 256, 1 << 20, lambda: True)
        self.assertIsNone(result)
        sleep.assert_not_called()

    def test_find_nonce_updates_hash_rate(self):
        self.node.storage_claim_hash_rate = 1.0  # one nonce a chunk
        stops = iter([False, True])
        result = claim_mod._find_nonce(self.node, b"p", 0, 256, 1 << 20, lambda: next(stops))
        self.assertIsNone(result)
        self.assertGreater(self.node.storage_claim_hash_rate, 1.0)

    def test_find_nonce_budget(self):
        with patch.object(claim_mod, "blake3") as hasher:
            hasher.return_value.digest.return_value = b"\xff" * 32
            result = claim_mod._find_nonce(self.node, b"p", 0, 256, 10, lambda: False)
        self.assertIsNone(result)
        self.assertEqual(hasher.call_count, 10)

    def test_find_nonce_yields_after_each_chunk(self):
        stops = iter([False, False, True])
        with patch.object(claim_mod.time, "sleep") as sleep:
            claim_mod._find_nonce(self.node, b"p", 0, 256, 1 << 30, lambda: next(stops))
        self.assertEqual(sleep.call_count, 2)

    def test_find_nonce_resumes_from_start_nonce(self):
        self.node.storage_claim_hash_rate = 1.0
        progress = []
        with patch.object(claim_mod, "blake3") as hasher:
            hasher.return_value.digest.return_value = b"\xff" * 32
            result = claim_mod._find_nonce(
                self.node,
                b"p",
                0,
                256,
                10,
                lambda: False,
                start_nonce=5,
                on_progress=progress.append,
            )
        self.assertIsNone(result)
        self.assertEqual(hasher.call_count, 5)
        self.assertEqual(progress[0], 6)
        self.assertEqual(progress[-1], 10)

    def test_nonce_cursor_resumes_across_builds(self):
        record = self._record()
        starts = []

        def fake_find(
            node, prefix, lane, bits, max_nonces, should_stop,
            start_nonce=0, on_progress=None,
        ):
            starts.append(start_nonce)
            if on_progress is not None:
                on_progress(start_nonce + 10)
            return None

        blob = b"".join(self.ids)
        by_id = {s.hash(): s for s in self.slots}
        with patch.object(
            claim_mod, "get_records_from_cold_storage",
            return_value={self.storage_id: blob},
        ), patch.object(
            claim_mod, "get_expr_from_hot_storage", return_value=None
        ), patch.object(
            claim_mod, "get_exprs_from_cold_storage",
            side_effect=lambda n, ids: {i: by_id[i] for i in ids},
        ), patch.object(claim_mod, "_find_nonce", side_effect=fake_find):
            for _ in range(2):
                entries = claim_mod._build_claims(
                    self.node,
                    self.node.latest_block,
                    [(self.storage_id, record, LaneChoice(0, 0))],
                    1000,
                    lambda: True,
                )
                self.assertEqual(entries, [])
        self.assertEqual(starts, [0, 10])

    def test_measure_hash_rate_positive(self):
        self.assertGreater(claim_mod.measure_hash_rate(), 0)


class TestSplitClaims(unittest.TestCase):
    """Bundles are cut near MAX_CLAIM_TX_BYTES so a tx fits one response page."""

    def _entries(self, count, slot_size):
        return [(*_claim(i, seed=i, slot_size=slot_size), 10) for i in range(count)]

    def _group_bytes(self, group):
        from astreum.expression import NIL, link

        expr = NIL
        for entry in reversed(group):
            expr = link(claim_mod._claim_expr(entry[:6]), expr)
        return claim_mod._tree_bytes(expr)

    def test_small_claims_share_one_tx(self):
        groups = claim_mod._split_claims(self._entries(5, 100))
        self.assertEqual([len(g) for g in groups], [5])

    def test_big_claims_split_into_several_txs(self):
        entries = self._entries(7, 20_000)
        groups = claim_mod._split_claims(entries)
        self.assertGreater(len(groups), 1)
        self.assertEqual([e for g in groups for e in g], entries)  # order and content kept
        for g in groups:
            self.assertLessEqual(self._group_bytes(g), claim_mod.MAX_CLAIM_TX_BYTES + 200)

    def test_a_claim_over_the_limit_gets_its_own_tx(self):
        entries = self._entries(1, 100) + self._entries(1, 70_000) + self._entries(1, 100)
        groups = claim_mod._split_claims(entries)
        self.assertEqual([len(g) for g in groups], [1, 1, 1])

    def test_no_entries_no_groups(self):
        self.assertEqual(claim_mod._split_claims([]), [])


class TestClaimStep(unittest.TestCase):
    def setUp(self):
        self.pk = _public_bytes(_make_keys()[1])
        self.me = validator_account_address(self.pk)
        self.other_a = b"\x02" * 32
        self.other_b = b"\x03" * 32
        self.storage_id = b"\x0c" * 32
        self.node = SimpleNamespace(
            config=NodeConfig(chain_id=1),
            storage_public_key_bytes=self.pk,
            storage_claim_band=1,
            storage_claim_hash_rate=1000.0,
            storage_claim_inclusion_delay=1,
            storage_claim_bid=1,
            storage_profit_records={},
            logger=SimpleNamespace(
                info=lambda *a, **k: None,
                debug=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                exception=lambda *a, **k: None,
            ),
        )
        self.head = SimpleNamespace(
            height=60,
            storage_difficulty=0,
            previous_block=SimpleNamespace(
                statistics=SimpleNamespace(weighted_fees=1, weighted_balance=100)
            ),
        )
        self.queue = ClaimQueue()
        self.held = {}

    def _holder_due(self, lane_height, new_size):
        rate = r_you_per_block(
            self.node.config.storage_target_return, DEFAULT_BLOCKS_PER_DAY
        )
        return payout_due(lane_height, new_size, rate)

    def _record(self, winner0, winner1, height0=0, height1=0):
        return StorageRecord(
            new_size=100,
            lanes=(
                StorageLane(block_hash=b"\x11" * 32, height=height0, winner=winner0),
                StorageLane(block_hash=b"\x12" * 32, height=height1, winner=winner1),
            ),
            new_count=1,
        )

    def _step(self, record, build=None, interval=50, radix=True):
        head_expr = SimpleNamespace(hash=lambda: b"\x0e" * 32) if radix else None
        build = build or MagicMock(return_value=[])
        from fractions import Fraction

        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            return_value=(head_expr, None),
        ), patch.object(
            claim_mod, "storage_record_from_storage", return_value=record
        ), patch.object(claim_mod, "fair_interval", return_value=interval), patch.object(
            claim_mod, "calculate_rate_fraction", return_value=Fraction(1, 1000)
        ), patch.object(
            claim_mod, "_build_claims", build
        ), patch(
            "astreum.storage.workers.claim_schedule.storage_fee",
            return_value=0,
        ):
            entries = _claim_step(
                self.node,
                self.head,
                object(),
                [self.storage_id],
                self.queue,
                self.held,
                100,
                lambda: False,
            )
        return entries, build

    def test_step_holder_not_due_pushed(self):
        record = self._record(self.me, self.other_a, height0=30)
        record.new_size = 200_000
        entries, build = self._step(record)
        self.assertEqual(entries, [])
        self.assertEqual(
            self.queue.heap,
            [(self._holder_due(30, record.new_size), self.storage_id)],
        )
        build.assert_not_called()

    def test_step_builds_due_claim(self):
        record = self._record(self.me, self.other_a)
        record.new_size = 200_000
        entry = (self.storage_id, b"s", [b"p"], 3, 0, 6000)
        entries, build = self._step(record, build=MagicMock(return_value=[entry]))
        self.assertEqual(entries, [entry])
        self.assertEqual(self.queue.heap, [])
        self.assertIn(self.storage_id, self.held)
        plans = build.call_args.args[2]
        self.assertEqual(plans, [(self.storage_id, record, LaneChoice(0, 0))])

    def test_step_claims_a_due_lane_without_a_cash_floor(self):
        record = self._record(self.me, self.other_a)
        record.new_size = 200_000
        entries, build = self._step(record)
        self.assertEqual(entries, [])
        build.assert_called_once()
        self.assertEqual(self.queue.heap, [(61, self.storage_id)])

    def test_step_drops_held_when_lane_lost(self):
        self.held[self.storage_id] = (100, 3)
        entries, _ = self._step(self._record(self.other_a, self.other_b, height0=59, height1=59))
        self.assertEqual(entries, [])
        self.assertNotIn(self.storage_id, self.held)

    def test_step_records_held_lane(self):
        from astreum.consensus.transaction.storage.difficulty import shared_prefix_bits

        self._step(self._record(self.me, self.other_a, height0=30))
        self.assertEqual(self.held[self.storage_id], (100, shared_prefix_bits(self.me, self.storage_id)))

    def test_step_missing_record_pushed_back(self):
        entries, build = self._step(None, radix=False)
        self.assertEqual(entries, [])
        self.assertEqual(self.queue.heap, [(110, self.storage_id)])
        build.assert_not_called()

    def test_step_missing_record_drops_held(self):
        self.held[self.storage_id] = (100, 3)
        self._step(None, radix=False)
        self.assertNotIn(self.storage_id, self.held)

    def test_step_read_failure_pushed_back_and_others_handled(self):
        failing = b"\x0d" * 32
        record = self._record(self.me, self.other_a, height0=30)
        record.new_size = 200_000
        self.held[failing] = (100, 3)

        def radix(tree, node, storage_id):
            if storage_id == failing:
                raise RuntimeError("read failed")
            return SimpleNamespace(hash=lambda: b"\x0e" * 32), None

        with patch.object(claim_mod, "get_from_radix_tree_with_block", side_effect=radix), patch.object(
            claim_mod, "storage_record_from_storage", return_value=record
        ), patch.object(claim_mod, "fair_interval", return_value=50), patch.object(
            claim_mod, "calculate_rate_fraction", return_value=Fraction(1, 1000)
        ), patch.object(
            claim_mod, "_build_claims", MagicMock(return_value=[])
        ), patch(
            "astreum.storage.workers.claim_schedule.storage_fee",
            return_value=0,
        ):
            entries = _claim_step(
                self.node,
                self.head,
                object(),
                [failing, self.storage_id],
                self.queue,
                self.held,
                100,
                lambda: False,
            )
        self.assertEqual(entries, [])
        self.assertEqual(
            sorted(self.queue.heap),
            sorted([
                (110, failing),
                (self._holder_due(30, record.new_size), self.storage_id),
            ]),
        )
        self.assertNotIn(failing, self.held)
        self.assertIn(self.storage_id, self.held)

    def test_step_one_budget_for_the_whole_step(self):
        other_id = b"\x0d" * 32
        record = self._record(self.me, self.other_a)
        record.new_size = 200_000
        entry_a = (self.storage_id, b"s", [b"p"], 3, 0, 6000)
        entry_b = (other_id, b"s", [b"p"], 4, 0, 6000)
        build = MagicMock(return_value=[entry_a, entry_b])
        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            return_value=(SimpleNamespace(hash=lambda: b"\x0e" * 32), None),
        ), patch.object(claim_mod, "storage_record_from_storage", return_value=record), patch.object(
            claim_mod, "fair_interval", return_value=50
        ), patch.object(claim_mod, "calculate_rate_fraction", return_value=Fraction(1, 1000)), patch.object(claim_mod, "_build_claims", build), patch(
            "astreum.storage.workers.claim_schedule.storage_fee",
            return_value=0,
        ):
            entries = _claim_step(
                self.node,
                self.head,
                object(),
                [self.storage_id, other_id],
                self.queue,
                self.held,
                100,
                lambda: False,
            )
        self.assertEqual(entries, [entry_a, entry_b])
        build.assert_called_once()
        budget = pow_budget(
            self.node.storage_claim_hash_rate,
            50,
            2,
            block_seconds=seconds_per_block(
                getattr(self.node, "storage_blocks_per_day", None)
            ),
        )
        self.assertEqual(build.call_args.args[3], budget)
        self.assertEqual(self.queue.heap, [])

    def test_step_unbuilt_claim_pushed_back(self):
        record = self._record(self.me, self.other_a)
        record.new_size = 200_000
        entries, build = self._step(record)
        self.assertEqual(entries, [])
        build.assert_called_once()
        self.assertEqual(self.queue.heap, [(61, self.storage_id)])

    def test_step_stops_planning_when_should_stop(self):
        other_id = b"\x0d" * 32
        record = self._record(self.me, self.other_a)
        build = MagicMock(return_value=[])
        calls = []

        def stop():
            calls.append(1)
            return len(calls) > 1

        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            lambda tree, node, storage_id: (
                SimpleNamespace(hash=lambda sid=storage_id: sid),
                None,
            ),
        ), patch.object(
            claim_mod, "storage_record_from_storage", return_value=record
        ), patch.object(claim_mod, "fair_interval", lambda h: 50), patch.object(
            claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)
        ), patch.object(
            claim_mod,
            "plan_record",
            MagicMock(return_value=(LaneChoice(0, 0), 10)),
        ), patch.object(claim_mod, "_build_claims", build), patch(
            "astreum.storage.workers.claim_schedule.storage_fee",
            return_value=0,
        ):
            claim_mod._claim_step(
                self.node,
                self.head,
                object(),
                [self.storage_id, other_id],
                self.queue,
                self.held,
                0,
                stop,
            )
        plans = build.call_args.args[2]
        self.assertEqual([plan[0] for plan in plans], [self.storage_id])
        self.assertIn((self.head.height + 1, other_id), self.queue.heap)

    def test_step_keeps_only_plans_that_fit_the_build_budget(self):
        other_id = b"\x0d" * 32
        records = {
            self.storage_id: self._record(self.me, self.other_a),
            other_id: self._record(self.me, self.other_a),
        }
        records[self.storage_id].new_size = 100
        records[other_id].new_size = 300
        self.node.storage_claim_hash_rate = 1000.0
        self.node.storage_claim_build_budget_seconds = 1.0
        build = MagicMock(return_value=[])
        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            lambda tree, node, storage_id: (
                SimpleNamespace(hash=lambda sid=storage_id: sid),
                None,
            ),
        ), patch.object(
            claim_mod,
            "storage_record_from_storage",
            lambda node, storage_id, **kwargs: records[storage_id],
        ), patch.object(claim_mod, "fair_interval", lambda h: 50), patch.object(
            claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)
        ), patch.object(
            claim_mod,
            "plan_record",
            MagicMock(return_value=(LaneChoice(0, 10), 10)),
        ), patch.object(claim_mod, "_build_claims", build):
            claim_mod._claim_step(
                self.node,
                self.head,
                object(),
                [self.storage_id, other_id],
                self.queue,
                self.held,
                0,
                lambda: False,
            )
        plans = build.call_args.args[2]
        self.assertEqual([plan[0] for plan in plans], [other_id])
        self.assertEqual(
            sorted(self.queue.heap),
            sorted([
                (self.head.height + 1, other_id),
                (self.head.height + 1, self.storage_id),
            ]),
        )


class TestClaimBid(unittest.TestCase):
    def test_the_claim_tx_carries_the_head_bid(self):
        node = _make_node(b"\x01" * 32, _AccountsStub())
        node.storage_claim_bid = 7
        node.config = NodeConfig(chain_id=1, ed25519_verify_cost=0)
        head = SimpleNamespace(height=40)
        built = {}

        def build(*args, **kwargs):
            built["base_fee"] = args[4]
            built["prepay_blocks"] = kwargs.get("prepay_blocks")
            return SimpleNamespace(hash=b"h" * 32, expr=lambda: object())

        with patch.object(claim_mod, "_build_multi_claim_tx", side_effect=build), \
             patch.object(claim_mod, "_tree_bytes", return_value=100), \
             patch.object(claim_mod, "storage_fee", return_value=0), \
             patch("astreum.consensus.transaction.send.send_transaction"):
            in_flight, _ = _send_batch(
                node, head, [(*_claim(42), 10)], 0, 0
            )

        self.assertIsNotNone(in_flight)
        self.assertEqual(built["base_fee"], 7)


if __name__ == "__main__":
    unittest.main()
