import logging
import sys
import unittest
from collections import deque
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, "src")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from astreum.storage.workers import claim as claim_mod
from astreum.storage.workers.claim_flow import InFlight
from astreum.consensus.transaction.auth import validator_account_address
from astreum.consensus.transaction.treasury.record import BondType

A, B, C = b"\x0a" * 32, b"\x0b" * 32, b"\x0c" * 32

# The node's account address. The fixtures keep ``storage_public_key_bytes``
# at the raw key A and name the node's lanes with the derived address.
ME = validator_account_address(A)


def _entry(storage_id=A):
    return (storage_id, b"slot", [b"\x00" * 32], 1, 0, 1, 10)


def _bond(
    bond_id,
    payment=10,
    insurance=2,
    paid_until=100,
    bond_type=BondType.CLAIM_COST,
):
    return (
        bond_id,
        SimpleNamespace(
            bond_type=bond_type,
            coupon=payment,
            default_premium=insurance,
            coupon_paid_until=paid_until,
            face_value=payment * 100,
        ),
    )


class _Steps:
    """A stop event that runs one callable before each pass, then stops."""

    def __init__(self, steps):
        self.steps = steps
        self.calls = 0
        self.waits = []

    def is_set(self):
        index = self.calls
        self.calls += 1
        if index >= len(self.steps):
            return True
        self.steps[index]()
        return False

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return False


class TestClaimLoop(unittest.TestCase):
    def setUp(self):
        self.counter = 0
        self.node = SimpleNamespace(
            is_storage_provider=True,
            latest_block=None,
            new_record_ids=deque(),
            storage_claim_band=1,
            storage_claim_hash_rate=5.0,
            storage_claim_inclusion_delay=1,
            storage_claim_poll_seconds=2,
            storage_blocks_per_day=None,
            storage_profit_records={},
            storage_lane_losses=0,
            storage_lane_blocks_held=0,
            storage_public_key_bytes=A,
            config=SimpleNamespace(
                storage_claim_fee_window=64,
                storage_claim_poll_seconds=2,
                storage_target_return=0.0261,
                ed25519_verify_cost=0,
            ),
            logger=logging.getLogger("test_claim_loop"),
        )
        self.records = [A, B, C]
        self.fair = None
        self.step = MagicMock(return_value=[_entry()])
        self.send = MagicMock(side_effect=self._send)
        self.measure = MagicMock(return_value=7.0)
        self.capacity_min = None
        self.real_send = False
        self.scan = lambda node, batch=None: iter(self.records)
        self.confirm = None

    def _send(self, node, head, entries, counter, balance):
        counter = self.counter if counter is None else counter
        return InFlight(counter, node.latest_block.height, entries, tx_bytes=100), 100

    def _head(self, height):
        tree = object()
        account = SimpleNamespace(data=tree, counter=0)
        head = SimpleNamespace(
            height=height,
            tree=tree,
            accounts=SimpleNamespace(get_account=lambda address, node: account),
            previous_block=SimpleNamespace(
                statistics=SimpleNamespace(weighted_fees=1, weighted_balance=100)
            ),
        )
        return head

    def _set_head(self, height):
        head = self._head(height)
        self.node.latest_block = head
        return head

    def _at(self, height, counter=None):
        def run():
            if counter is not None:
                self.counter = counter
            self._set_head(height)

        return run

    def _run(self, steps):
        self.stop = _Steps(steps)
        self.node.communication_stop_event = self.stop

        def confirm(node, in_flight, head, counter_moved=False):
            return ("included", head.height) if counter_moved else ("lost", None)

        patches = [
            patch.object(claim_mod, "_claim_step", self.step),
            patch.object(claim_mod, "_chain_counter", lambda node, block=None: self.counter),
            patch.object(claim_mod, "measure_hash_rate", self.measure),
            patch.object(claim_mod, "iter_records_in_cold_storage", self.scan),
            patch.object(claim_mod, "fair_interval", lambda head: self.fair),
            patch.object(claim_mod, "calculate_discount_rate", lambda *a, **k: 0.0),
            patch.object(claim_mod, "confirm_inclusion", self.confirm or confirm),
        ]
        if not self.real_send:
            patches.append(patch.object(claim_mod, "_send_batch", self.send))
        if self.capacity_min is not None:
            patches.append(patch.object(claim_mod, "capacity_min", lambda *a: self.capacity_min))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        claim_mod.claim_storage(self.node)

    def test_one_tx_in_flight(self):
        self._run([self._at(10), self._at(10), self._at(10)])
        self.assertEqual(self.send.call_count, 1)

    def test_next_batch_after_inclusion(self):
        self._run([self._at(10), self._at(11, counter=1)])
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.node.storage_claim_band, 2)
        self.assertEqual(self.node.storage_claim_inclusion_delay, 1)

    def test_included_record_is_read_again_before_the_backlog(self):
        self._run([self._at(10), self._at(11, counter=1)])
        self.assertEqual(len(self.step.call_args_list), 2)
        self.assertEqual(self.step.call_args_list[0].args[3], [A])
        second_ids = self.step.call_args_list[1].args[3]
        self.assertEqual(second_ids[0], A)
        self.assertIn(B, second_ids)

    def test_lost_tx_resent_with_same_counter(self):
        self.node.storage_claim_band = 4
        entries = [_entry()]
        self.step.return_value = entries
        self._run([self._at(10), self._at(12)])
        self.assertEqual(self.send.call_count, 2)
        first, second = self.send.call_args_list
        self.assertEqual(second.args[2], first.args[2])
        self.assertIsNone(first.args[3])
        self.assertEqual(second.args[3], 0)
        self.assertEqual(self.node.storage_claim_band, 2)

    def test_lost_resend_is_capped_and_records_are_requeued(self):
        self.node.storage_claim_band = 4
        self.step.return_value = [_entry()]
        self._run([self._at(10), self._at(12), self._at(14)])
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.node.storage_claim_band, 1)
        self.assertIsNone(self.node.storage_claim_status["in_flight"])
        queue = self.step.call_args_list[0].args[4]
        self.assertIn((15, A), queue.heap)

    def test_status_reports_head_band_and_in_flight(self):
        self._run([self._at(10)])
        status = self.node.storage_claim_status
        self.assertEqual(status["head_height"], 10)
        self.assertEqual(status["band"], 1)
        self.assertEqual(status["in_flight"]["status"], "pending")

    def test_unprofitable_single_claim_is_carried_to_the_next_batch(self):
        self.node.storage_claim_status = {}

        def entry(storage_id, plan_height):
            return (
                storage_id,
                b"slot",
                [b"\x00" * 32],
                1,
                0,
                1,
                10,
                100,
                0,
                plan_height,
            )

        first = entry(A, 10)
        second = entry(B, 11)
        self.step.side_effect = [[first], [second]]
        calls = []

        def send(node, head, entries, counter, balance):
            calls.append(list(entries))
            if len(calls) == 1:
                node.storage_claim_status["last_drop_reason"] = (
                    "payout below cost"
                )
                return None, 0
            return InFlight(0, head.height, entries, tx_bytes=200), 200

        self.send.side_effect = send
        self._run([self._at(10), self._at(11)])
        self.assertEqual(len(calls), 2)
        self.assertEqual([entry[0] for entry in calls[1]], [A, B])

    def test_new_record_ids_drained(self):
        self.node.new_record_ids.extend([A, B])
        self.records = []
        self.step.return_value = []
        self._run([self._at(10)])
        queue = self.step.call_args.args[4]
        self.assertEqual(queue.known, {A, B})
        self.assertEqual(len(self.node.new_record_ids), 0)

    def test_hash_rate_benchmark_once(self):
        self.node.storage_claim_hash_rate = None
        self.step.return_value = []
        self._run([self._at(10), self._at(10)])
        self.measure.assert_called_once()
        self.assertEqual(self.node.storage_claim_hash_rate, 7.0)

    def test_hash_rate_kept_when_set(self):
        self.step.return_value = []
        self._run([self._at(10)])
        self.measure.assert_not_called()
        self.assertEqual(self.node.storage_claim_hash_rate, 5.0)

    def test_release_when_need_over_capacity(self):
        self.fair = 10
        self.capacity_min = 0.1
        self.records = []
        seen = []

        def step(node, head, tree, ids, queue, held, bytes_per_claim, should_stop):
            seen.append((set(held), set(queue.released)))
            if not held:
                held.update({A: (100, 0), B: (200, 0), C: (300, 0)})
            return []

        self.step.side_effect = step
        self._run([self._at(10), self._at(10)])
        self.assertEqual(seen[1], ({C}, {A, B}))

    def test_slow_inclusion_does_not_grow_the_band(self):
        self.node.storage_claim_band = 4
        self._run([self._at(10), self._at(13, counter=1)])
        self.assertEqual(self.node.storage_claim_band, 4)
        self.assertEqual(self.node.storage_claim_inclusion_delay, 3)

    def test_counter_move_without_the_tx_keeps_the_claim_pending(self):
        self.confirm = lambda node, in_flight, head, counter_moved=False: (
            "pending",
            None,
        )
        self._run([self._at(10), self._at(11, counter=1), self._at(12)])
        self.assertEqual(self.send.call_count, 1)

    def test_pending_watchdog_requeues_without_band_loss(self):
        self.node.storage_claim_band = 4
        self.step.side_effect = [[_entry()], [], []]
        self.confirm = lambda node, in_flight, head, counter_moved=False: (
            "pending",
            None,
        )
        self._run(
            [
                self._at(10),
                self._at(11, counter=1),
                self._at(140, counter=1),
            ]
        )
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.node.storage_claim_band, 4)
        self.assertEqual(self.step.call_count, 2)
        self.assertIsNone(self.node.storage_claim_status["in_flight"])
        queue = self.step.call_args_list[0].args[4]
        self.assertIn((141, A), queue.heap)

    def test_included_height_sets_the_delay_not_the_head(self):
        self.confirm = lambda node, in_flight, head, counter_moved=False: (
            "included",
            12,
        )
        self._run([self._at(10), self._at(15, counter=1)])
        self.assertEqual(self.node.storage_claim_inclusion_delay, 2)
        self.assertEqual(self.node.storage_claim_band, 2)

    def test_loop_waits_the_configured_poll_seconds(self):
        self.node.storage_claim_poll_seconds = 7
        self.step.return_value = []
        self._run([self._at(10)])
        self.assertTrue(self.stop.waits)
        self.assertEqual(set(self.stop.waits), {7})

    def test_due_claim_bids_double_the_estimate(self):
        from astreum.storage.workers.claim_schedule import LaneChoice

        record = self._record((ME, 5), new_size=13_000)
        with patch.object(claim_mod, "estimate_transaction_base_fee", lambda n, h: 100):
            self._step_once(record, due=10, choice=LaneChoice(0, 0))
        self.assertEqual(self.node.storage_claim_bid, 200)

    def test_slack_claim_bids_the_estimate(self):
        from astreum.storage.workers.claim_schedule import LaneChoice

        record = self._record((ME, 5), new_size=1_000_000_000)
        with patch.object(claim_mod, "estimate_transaction_base_fee", lambda n, h: 100):
            self._step_once(record, due=10, choice=LaneChoice(0, 0), fair=None)
        self.assertEqual(self.node.storage_claim_bid, 100)

    def test_bootstrap_due_follows_the_target_return(self):
        import math

        record = self._record((ME, 5), new_size=13_000)
        self.node.storage_public_key_bytes = A
        self.node.storage_profit_records = {}
        self.node.storage_claim_bid = 1
        self.node.storage_claim_hash_rate = 5.0
        self.node.storage_claim_inclusion_delay = 1
        self.node.storage_blocks_per_day = 1570
        head = self._head(10)
        head.storage_difficulty = 0
        build = MagicMock(return_value=[])
        from astreum.storage.workers.claim_schedule import ClaimQueue

        expected = 5 + math.ceil(1 / ((0.0261 / 100 / 1570) * 13_000))
        queue = ClaimQueue()
        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            MagicMock(return_value=(_record_head(), None)),
        ), patch.object(
            claim_mod, "storage_record_from_storage", MagicMock(return_value=record)
        ), patch.object(claim_mod, "fair_interval", lambda h: None), patch.object(
            claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)
        ), patch.object(claim_mod, "_build_claims", build):
            claim_mod._claim_step(
                self.node, head, object(), [A], queue, {}, 0, lambda: False
            )
        self.assertEqual(queue.heap, [(expected, A)])
        build.assert_not_called()

    def test_the_step_defers_at_an_unknown_rate(self):
        queue = _queue()
        build = MagicMock(return_value=[])
        with patch.object(
            claim_mod, "calculate_rate_fraction", lambda b: None
        ), patch.object(claim_mod, "fair_interval", lambda h: 50), patch.object(
            claim_mod, "_build_claims", build
        ):
            entries = claim_mod._claim_step(
                self.node, self._head(10), object(), [A], queue, {}, 0,
                lambda: False,
            )
        self.assertEqual(entries, [])
        build.assert_not_called()
        self.assertEqual(queue.heap, [(60, A)])

    def test_an_unknown_counter_stays_pending(self):
        from astreum.storage.workers.claim_flow import in_flight_status

        in_flight = InFlight(counter=3, sent_height=10, entries=[])
        self.assertEqual(in_flight_status(in_flight, None, 40), "pending")

    def test_released_lane_leaves_the_snapshot(self):
        self.fair = 10
        self.capacity_min = 0.05
        self.records = []
        calls = []

        def step(node, head, tree, ids, queue, held, bytes_per_claim, should_stop):
            calls.append(1)
            if len(calls) == 1:
                held[A] = (100, 0)
                node.storage_profit_records[A] = (100, 0, 0, True)
            return []

        self.step.side_effect = step
        self._run([self._at(10), self._at(10)])
        self.assertNotIn(A, self.node.storage_profit_records)

    def test_bytes_per_claim_from_last_send(self):
        entries = [_entry(A), _entry(B), _entry(C)]
        self.step.return_value = entries
        self.send.side_effect = lambda node, head, e, counter, balance: (
            InFlight(self.counter if counter is None else counter, head.height, e, tx_bytes=900),
            900,
        )
        self._run([self._at(10), self._at(11, counter=1)])
        self.assertEqual(self.step.call_count, 2)
        self.assertEqual(self.step.call_args_list[0].args[6], 0)
        self.assertEqual(self.step.call_args_list[1].args[6], 300)

    def test_bytes_per_claim_from_a_dropped_batch(self):
        entries = [_entry(A), _entry(B), _entry(C)]
        self.step.return_value = entries
        self.send.side_effect = lambda node, head, e, counter, balance: (None, 900)
        self._run([self._at(10), self._at(11)])
        self.assertEqual(self.step.call_count, 2)
        self.assertEqual(self.step.call_args_list[0].args[6], 0)
        self.assertEqual(self.step.call_args_list[1].args[6], 300)

    def test_failed_account_read_is_logged_and_retried(self):
        def broken():
            head = self._head(10)
            head.accounts = SimpleNamespace(get_account=MagicMock(side_effect=RuntimeError("read failed")))
            self.node.latest_block = head

        with self.assertLogs("test_claim_loop", level="ERROR") as logs:
            self._run([broken, self._at(10)])
        self.assertIn("read failed", "\n".join(logs.output))
        self.step.assert_called_once()
        self.assertEqual(self.send.call_count, 1)

    def test_send_height_is_the_head_at_the_send(self):
        self.real_send = True
        self.node.storage_claim_band = 4
        self.node.storage_secret_key = object()

        def step(*args):
            self._set_head(12)
            return [_entry()]

        self.step.side_effect = step
        patches = [
            patch.object(claim_mod, "_build_multi_claim_tx", lambda *a, **kw: SimpleNamespace(hash=b"h", expr=lambda: None)),
            patch.object(claim_mod, "_tree_bytes", lambda expr: 100),
            patch.object(claim_mod, "storage_fee", lambda n: 0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with patch("astreum.consensus.transaction.send.send_transaction") as send_transaction:
            self._run([self._at(10), lambda: None])
        self.assertEqual(send_transaction.call_count, 1)
        self.assertEqual(self.node.storage_claim_band, 4)

    def test_startup_scan_queues_every_record_in_one_pass(self):
        self.records = [bytes([i]) * 32 for i in range(1, 101)]
        self.step.return_value = []
        self._run([self._at(10)])
        queue = self.step.call_args.args[4]
        self.assertEqual(queue.known, set(self.records))

    def test_finished_scan_is_not_read_again(self):
        starts = []

        def scan(node, batch=None):
            starts.append(batch)
            return iter([A, B])

        self.scan = scan
        self.step.return_value = []
        self._run([self._at(10), self._at(10), self._at(10)])
        self.assertEqual(starts, [1])

    def test_scan_error_is_logged_and_the_scan_starts_again(self):
        def failing():
            yield A
            raise OSError("scan failed")

        scans = iter([failing(), iter([A, B, C])])
        self.scan = lambda node, batch=None: next(scans)
        known = []
        self.step.side_effect = lambda node, head, tree, ids, queue, *rest: known.append(set(queue.known)) or []
        with self.assertLogs("test_claim_loop", level="ERROR") as logs:
            self._run([self._at(10), self._at(10)])
        self.assertIn("scan failed", "\n".join(logs.output))
        self.assertEqual(known, [{A}, {A, B, C}])

    def test_zero_fair_interval_does_not_fail_the_pass(self):
        self.fair = 0
        self.capacity_min = 0.1
        self.records = []

        def step(node, head, tree, ids, queue, held, bytes_per_claim, should_stop):
            held.update({A: (100, 0), B: (200, 0)})
            return []

        self.step.side_effect = step
        with self.assertNoLogs("test_claim_loop", level="ERROR"):
            self._run([self._at(10), self._at(10)])

    def test_released_ids_are_dropped_from_pending(self):
        entries = [_entry(A), _entry(B)]
        calls = []

        def step(node, head, tree, ids, queue, held, bytes_per_claim, should_stop):
            calls.append(ids)
            if len(calls) == 1:
                queue.released.add(B)
                return entries
            return []

        self.step.side_effect = step
        with patch.object(claim_mod, "_split_claims", lambda e: [e[:1], e[1:]]):
            self._run([self._at(10), self._at(11, counter=1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual([c.args[2] for c in self.send.call_args_list], [[entries[0]]])

    def test_failed_step_puts_popped_ids_back(self):
        heaps = []

        def step(node, head, tree, ids, queue, held, bytes_per_claim, should_stop):
            heaps.append(sorted(queue.heap))
            if len(heaps) == 1:
                self.assertEqual(ids, [A])
                raise RuntimeError("step failed")
            return []

        self.step.side_effect = step
        with self.assertLogs("test_claim_loop", level="ERROR") as logs:
            self._run([self._at(10), self._at(10)])
        self.assertIn("step failed", "\n".join(logs.output))
        self.assertEqual(len(heaps), 2)
        self.assertIn((11, A), heaps[1])
        self.assertEqual(heaps[1].count((11, A)), 1)

    def test_first_included_claim_sets_no_gap(self):
        self._run([self._at(10), self._at(10, counter=1)])
        self.assertIsNone(getattr(self.node, "storage_claim_gap", None))
        self.assertEqual(getattr(self.node, "storage_claim_gap_count", 0), 0)
        self.assertEqual(self.node.storage_last_claim_height, 10)

    def test_included_claim_moves_the_running_mean(self):
        self.node.storage_last_claim_height = 6
        self.node.storage_claim_gap = 10
        self.node.storage_claim_gap_count = 3
        self._run([self._at(10), self._at(10, counter=1)])
        self.assertEqual(self.node.storage_claim_gap, 8)
        self.assertEqual(self.node.storage_claim_gap_count, 4)
        self.assertEqual(self.node.storage_last_claim_height, 10)

    def test_target_runway_is_the_gap_plus_the_delay(self):
        self.node.storage_claim_gap = 7
        self.node.storage_claim_inclusion_delay = 3
        self.assertEqual(claim_mod._target_runway(self.node), 10)

    def test_no_target_before_the_first_gap(self):
        self.assertIsNone(claim_mod._target_runway(self.node))

    def test_block_rate_loads_and_attaches_the_parent(self):
        head = SimpleNamespace(previous_block=None)
        parent = SimpleNamespace()
        with patch.object(claim_mod, "get_previous_block", lambda n, b: parent), \
             patch.object(
                 claim_mod, "calculate_rate_fraction", lambda b: Fraction(1, 100)
             ):
            self.assertEqual(
                claim_mod._block_rate(self.node, head), Fraction(1, 100)
            )
        self.assertIs(head.previous_block, parent)

    def test_block_rate_is_none_without_a_parent(self):
        head = SimpleNamespace(previous_block=None)
        with patch.object(claim_mod, "get_previous_block", lambda n, b: None):
            self.assertIsNone(claim_mod._block_rate(self.node, head))

    def test_block_rate_is_none_at_a_zero_rate(self):
        head = SimpleNamespace(previous_block=SimpleNamespace())
        with patch.object(
            claim_mod, "calculate_rate_fraction", lambda b: Fraction(0)
        ):
            self.assertIsNone(claim_mod._block_rate(self.node, head))

    def test_prepay_is_none_when_the_rate_is_unknown(self):
        head = self._head(10)
        with patch.object(claim_mod, "_block_rate", lambda n, b: None):
            self.assertIsNone(claim_mod._prepay_blocks(self.node, head, 10))

    def _built(
        self,
        gap=None,
        delay=3,
        rate=Fraction(1, 100),
        balance=0,
        mode=1,
        losses=0,
        held=0,
        projected_rate=Fraction(1, 100),
        fee=10,
    ):
        self.node.storage_secret_key = object()
        self.node.storage_claim_bid = 1
        self.node.config = SimpleNamespace(chain_id=1, ed25519_verify_cost=0)
        self.node.storage_claim_gap = gap
        self.node.storage_claim_gap_count = 0 if gap is None else 1
        self.node.storage_claim_inclusion_delay = delay
        self.node.storage_lane_losses = losses
        self.node.storage_lane_blocks_held = held
        head = self._head(10)
        self.node.latest_block = head
        build = MagicMock(
            return_value=SimpleNamespace(hash=b"h", expr=lambda: None)
        )
        entry = _entry()
        entry = (*entry[:5], mode, entry[6])
        with patch.object(claim_mod, "_build_multi_claim_tx", build), patch.object(
            claim_mod, "_tree_bytes", lambda expr: 100
        ), patch.object(claim_mod, "storage_fee", lambda n: fee), patch.object(
            claim_mod, "calculate_rate_fraction", lambda b: rate
        ), patch.object(
            claim_mod,
            "estimate_rate",
            lambda *a, **k: (
                None
                if projected_rate is None
                else {"projected_rate": projected_rate}
            ),
        ), patch.object(
            claim_mod, "_default_premium", lambda *a: 0
        ), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ):
            self.batch_result = claim_mod._send_batch(
                self.node, head, [entry], 0, balance
            )
        return build

    def _built_prepay(self, **kwargs):
        return self._built(**kwargs).call_args.kwargs["prepay_blocks"]

    def test_prepay_is_zero_for_a_cash_batch(self):
        # A cash claim has no bond to prepay; the chain rejects a nonzero
        # prepayment when the financed share is zero.
        build = self._built(gap=10, balance=10**9)
        self.assertEqual(build.call_args.kwargs["prepay_blocks"], 0)
        self.assertEqual(build.call_args.args[1][0][5], 1)

    def test_a_funded_batch_pays_cash(self):
        build = self._built(gap=10, balance=10**9)
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])

    def test_an_unfunded_batch_finances(self):
        build = self._built(gap=10, balance=0)
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [0])
        self.assertEqual(build.call_args.kwargs["prepay_blocks"], 13)

    def test_a_retry_redecides_the_mode_from_the_balance(self):
        # A financed retry that now has cash must not stay financed.
        build = self._built(gap=10, balance=10**9, mode=0)
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])
        self.assertEqual(build.call_args.kwargs["prepay_blocks"], 0)

    def test_prepay_is_half_the_fee_before_the_first_gap(self):
        # The batch fee is 20, so the half-fee default is 10 blocks.
        self.assertEqual(self._built_prepay(gap=None), 10)

    def test_first_prepay_steps_down_to_the_half_fee(self):
        self.assertEqual(
            claim_mod._first_prepay_blocks(20, Fraction(1, 100)), 10
        )

    def test_first_prepay_is_zero_when_the_fee_cannot_fund_a_block(self):
        self.assertEqual(
            claim_mod._first_prepay_blocks(1, Fraction(1, 100)), 0
        )

    def test_first_prepay_is_zero_at_a_zero_rate(self):
        self.assertEqual(
            claim_mod._first_prepay_blocks(20, Fraction(0)), 0
        )

    def test_first_prepay_solves_at_a_tiny_rate(self):
        # The rate that priced the live bond. The linear step-down walks
        # ~13.7M blocks; the half fee is 4,251 of 8,502.
        self.assertEqual(
            claim_mod._first_prepay_blocks(8502, Fraction(1, 41_104_126)), 4251
        )

    def test_first_prepay_uses_the_measured_delay_as_a_floor(self):
        self.assertEqual(
            self._built_prepay(gap=None, delay=40, fee=1000), 40
        )

    def test_first_prepay_stops_at_the_wall(self):
        self.assertEqual(
            self._built_prepay(gap=None, delay=100, fee=1000), 49
        )

    def test_prepay_is_the_measured_target_for_a_financed_batch(self):
        self.assertEqual(self._built_prepay(gap=10), 13)

    def test_prepay_stops_one_block_below_the_wall(self):
        self.assertEqual(self._built_prepay(gap=100, delay=10), 49)

    def test_a_financed_batch_defers_at_an_unknown_rate(self):
        build = self._built(gap=10, balance=0, rate=Fraction(0))
        self.assertIsNone(self.batch_result[0])
        self.assertEqual(self.batch_result[1], 100)
        self.assertEqual(build.call_count, 1)

    def test_a_funded_batch_stays_cash_at_an_unknown_rate(self):
        build = self._built(gap=10, balance=10**9, rate=Fraction(0), fee=0)
        self.assertIsNotNone(self.batch_result[0])
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])
        self.assertEqual(build.call_count, 1)

    def test_an_unreadable_premium_does_not_finance(self):
        self.node.storage_lane_losses = 1
        self.node.storage_lane_blocks_held = 10
        with patch.object(
            claim_mod, "_block_rate", lambda n, b: Fraction(1, 100)
        ), patch.object(
            claim_mod,
            "estimate_rate",
            lambda *a, **k: {"projected_rate": Fraction(11, 100)},
        ), patch.object(
            claim_mod, "_prepay_blocks", lambda *a: 13
        ), patch.object(
            claim_mod, "_default_premium", lambda *a: None
        ):
            self.assertFalse(
                claim_mod._bond_is_cheaper(self.node, self._head(10), 1000)
            )

    def test_a_bond_is_taken_when_it_is_cheaper_than_cash(self):
        # The pre-ceil coupon_payment is 22.99, so the payment is not a floor.
        # The estimated rate is above the current rate, so the redemption price
        # is below the fee and the bond costs less than paying cash.
        build = self._built(
            gap=10,
            balance=10**9,
            losses=1,
            held=1,
            projected_rate=Fraction(11, 100),
            fee=1000,
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [0])
        self.assertEqual(build.call_args.kwargs["prepay_blocks"], 13)

    def test_a_bond_before_the_first_gap_uses_the_half_fee_prepay(self):
        build = self._built(
            gap=None,
            balance=0,
            losses=1,
            held=1,
            projected_rate=Fraction(11, 100),
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [0])
        self.assertEqual(build.call_args.kwargs["prepay_blocks"], 10)

    def test_a_bond_stays_cash_when_the_estimated_rate_is_flat(self):
        build = self._built(
            gap=10,
            balance=10**9,
            losses=1,
            held=1,
            projected_rate=Fraction(1, 100),
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])

    def test_a_bond_needs_an_estimated_rate(self):
        build = self._built(
            gap=10,
            balance=10**9,
            losses=1,
            held=1,
            projected_rate=None,
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])

    def test_a_bond_needs_a_measured_life(self):
        build = self._built(
            gap=10,
            balance=10**9,
            losses=0,
            held=0,
            projected_rate=Fraction(11, 100),
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])

    def test_a_rounding_floor_bond_stays_cash(self):
        # The pre-ceil coupon_payment is 0.33, so the payment is the one-unit
        # floor. The projected redemption looks cheap; the bond is still refused.
        build = self._built(
            gap=10,
            balance=10**9,
            losses=1,
            held=1,
            projected_rate=Fraction(11, 100),
        )
        self.assertEqual([claim[5] for claim in build.call_args.args[1]], [1])

    def _coupon_node(
        self, autopay=True, height=80, verify_cost=0, max_auth_cost=60_000_000
    ):
        return SimpleNamespace(
            config=SimpleNamespace(
                chain_id=1,
                storage_bond_autopay=autopay,
                ed25519_verify_cost=verify_cost,
                max_auth_cost=max_auth_cost,
            ),
            storage_public_key_bytes=A,
            storage_secret_key=object(),
            storage_claim_bid=0,
            storage_claim_gap=50,
            storage_claim_gap_count=1,
            storage_claim_inclusion_delay=0,
            storage_outstanding_counters=[],
            logger=logging.getLogger("test_claim_loop"),
            latest_block=self._head(height),
        )

    def _send_coupons(self, node, bonds, balance, book, fee=lambda n: 0):
        sent = []

        def build(node_, bond_id, amount, counter):
            return SimpleNamespace(
                expr=lambda: None, bond_id=bond_id, amount=amount
            )

        with patch.object(claim_mod, "_coupon_tx", side_effect=build), patch.object(
            claim_mod, "_tree_bytes", lambda expr: 100
        ), patch.object(claim_mod, "storage_fee", fee), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as send:
            send.side_effect = lambda n, tx: sent.append(tx)
            count = claim_mod._send_coupons(
                node, node.latest_block, bonds, balance, book
            )
        return count, sent

    def test_autopay_off_sends_nothing(self):
        node = self._coupon_node(autopay=False)
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(node, [_bond(B)], 10**9, book)
        self.assertEqual(count, 0)
        self.assertEqual(sent, [])

    def test_autopay_waits_at_half_the_target(self):
        node = self._coupon_node()
        book = {"target_runway": 50, "worst_runway": 25, "rows": []}
        count, sent = self._send_coupons(node, [_bond(B)], 10**9, book)
        self.assertEqual(count, 0)
        self.assertEqual(sent, [])

    def test_autopay_waits_for_the_previous_pays_coupons(self):
        node = self._coupon_node()
        node.storage_outstanding_counters = [0]
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(node, [_bond(B)], 10**9, book)
        self.assertEqual(count, 0)
        self.assertEqual(sent, [])

    def test_autopay_pays_coupons_each_bond_most_overdue_first(self):
        node = self._coupon_node()
        bonds = [_bond(A, paid_until=90), _bond(B, paid_until=80)]
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(node, bonds, 10**9, book)
        self.assertEqual(count, 2)
        self.assertEqual([tx.bond_id for tx in sent], [B, A])
        self.assertEqual([tx.amount for tx in sent], [500, 400])

    def test_autopay_caps_the_total_by_the_balance(self):
        node = self._coupon_node()
        bonds = [_bond(A, paid_until=90), _bond(B, paid_until=80)]
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(node, bonds, 25, book)
        self.assertEqual(count, 1)
        self.assertEqual([tx.bond_id for tx in sent], [B])
        self.assertEqual([tx.amount for tx in sent], [20])

    def test_autopay_reserves_the_transaction_cost(self):
        node = self._coupon_node()
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        # The cost is 200 and service is 12, so the minimum is 17 blocks and
        # the balance funds exactly that. Without the reservation the cap
        # would spend the cost twice and send 33 blocks.
        count, sent = self._send_coupons(
            node, [_bond(B, paid_until=80)], 404, book, fee=lambda n: 100
        )
        self.assertEqual(count, 1)
        self.assertEqual([tx.amount for tx in sent], [170])

    def test_autopay_buys_enough_blocks_to_cover_the_transaction(self):
        node = self._coupon_node()
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(
            node, [_bond(B, paid_until=80)], 10**9, book, fee=lambda n: 1000
        )
        self.assertEqual(count, 1)
        cost = 2000
        self.assertGreaterEqual(sent[0].amount // 10, (cost + 11) // 12)

    def _redeem_book(self, price=100, redeem=True, bond_id=B):
        return {
            "rows": [
                {
                    "bond_id": bond_id,
                    "redeem": redeem,
                    "redemption_price": price,
                    "redemption_break_even": Fraction(10),
                }
            ]
        }

    def _send_redeems(self, node, balance, book, fee=lambda n: 0):
        sent = []

        def build(node_, bond_id, amount, counter):
            return SimpleNamespace(
                expr=lambda: None, amount=amount, counter=counter
            )

        with patch.object(claim_mod, "_redeem_tx", side_effect=build), patch.object(
            claim_mod, "_tree_bytes", lambda expr: 100
        ), patch.object(claim_mod, "storage_fee", fee), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as send:
            send.side_effect = lambda n, tx: sent.append(tx)
            spent = claim_mod._send_redeems(
                node, node.latest_block, balance, book
            )
        return spent, sent

    def test_redeem_is_sent_when_the_bond_is_marked(self):
        node = self._coupon_node()
        spent, sent = self._send_redeems(node, 1000, self._redeem_book())
        self.assertEqual(spent, 100)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].amount, 100)

    def test_redeem_is_off_when_autopay_is_off(self):
        node = self._coupon_node(autopay=False)
        spent, sent = self._send_redeems(node, 1000, self._redeem_book())
        self.assertEqual(spent, 0)
        self.assertEqual(sent, [])

    def test_redeem_is_skipped_when_the_balance_is_short(self):
        node = self._coupon_node()
        spent, sent = self._send_redeems(
            node, 50, self._redeem_book(), fee=lambda n: 100
        )
        self.assertEqual(spent, 0)
        self.assertEqual(sent, [])

    def test_redeem_waits_when_the_bond_is_not_marked(self):
        node = self._coupon_node()
        spent, sent = self._send_redeems(
            node, 1000, self._redeem_book(redeem=False)
        )
        self.assertEqual(spent, 0)
        self.assertEqual(sent, [])

    def test_redeem_releases_its_counter_on_a_send_failure(self):
        node = self._coupon_node()
        node.storage_outstanding_counters = []
        with patch.object(claim_mod, "_redeem_tx", return_value=SimpleNamespace(
            expr=lambda: None, amount=100, counter=0
        )), patch.object(
            claim_mod, "_tree_bytes", lambda expr: 100
        ), patch.object(claim_mod, "storage_fee", lambda n: 0), patch(
            "astreum.consensus.transaction.send.send_transaction",
            side_effect=RuntimeError("down"),
        ):
            spent = claim_mod._send_redeems(
                node, node.latest_block, 1000, self._redeem_book()
            )
        self.assertEqual(spent, 0)
        self.assertEqual(node.storage_outstanding_counters, [])

    def _signing_node(self, **overrides):
        node = self._coupon_node(**overrides)
        key = Ed25519PrivateKey.generate()
        node.storage_secret_key = key
        node.storage_public_key_bytes = key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
        return node

    def test_a_coupon_tx_carries_the_auth_budget(self):
        node = self._signing_node()
        tx = claim_mod._coupon_tx(node, B, 10, 3)
        self.assertEqual(tx.cost_limit, node.config.max_auth_cost)

    def test_a_redeem_tx_carries_the_auth_budget(self):
        node = self._signing_node()
        tx = claim_mod._redeem_tx(node, B, 100, 3)
        self.assertEqual(tx.cost_limit, node.config.max_auth_cost)

    def test_a_coupon_tx_cost_includes_the_auth_run(self):
        node = self._signing_node(verify_cost=50_000_000)
        tx = claim_mod._coupon_tx(node, B, 10, 3)
        self.assertGreaterEqual(
            claim_mod._coupon_tx_cost(node, tx), 50_000_000
        )

    def test_a_redeem_tx_cost_includes_the_auth_run(self):
        node = self._signing_node(verify_cost=50_000_000)
        self.assertGreaterEqual(claim_mod._redeem_cost(node), 50_000_000)

    def test_autopay_skips_a_coupon_that_cannot_cover_the_auth_run(self):
        node = self._coupon_node(verify_cost=50_000_000)
        book = {"target_runway": 50, "worst_runway": 0, "rows": []}
        count, sent = self._send_coupons(
            node, [_bond(B, paid_until=80)], 100_000_000, book
        )
        self.assertEqual(count, 0)
        self.assertEqual(sent, [])

    def test_redeem_is_skipped_when_the_balance_cannot_meet_the_auth_run(self):
        node = self._coupon_node(verify_cost=50_000_000)
        spent, sent = self._send_redeems(
            node, 10_000_000, self._redeem_book()
        )
        self.assertEqual(spent, 0)
        self.assertEqual(sent, [])

    def _record(self, *lanes, new_size=13_000):
        import types

        return types.SimpleNamespace(
            new_size=new_size,
            lanes=tuple(
                types.SimpleNamespace(winner=winner, height=height)
                for winner, height in lanes
            ),
        )

    def _step_once(
        self,
        record,
        due=60,
        choice=None,
        rate=None,
        build=None,
        fair=50,
        block=None,
        read=None,
    ):
        from astreum.storage.workers.claim_schedule import ClaimQueue

        build = build or MagicMock(return_value=[])
        self.last_build = build
        self.node.storage_public_key_bytes = A
        if not hasattr(self.node, "storage_profit_records"):
            self.node.storage_profit_records = {}
        self.node.storage_claim_bytes_per_claim = 0
        self.node.storage_claim_bid = 1
        self.node.storage_claim_hash_rate = 5.0
        head = self._head(10)
        head.storage_difficulty = 0
        queue = ClaimQueue()
        held = {}
        patches = [
            patch.object(
                claim_mod,
                "get_from_radix_tree",
                MagicMock(return_value=_record_head()),
            ),
            patch.object(
                claim_mod,
                "get_from_radix_tree_with_block",
                MagicMock(return_value=(_record_head(), block)),
            ),
            patch.object(
                claim_mod,
                "storage_record_from_storage",
                MagicMock(side_effect=read)
                if read is not None
                else MagicMock(return_value=record),
            ),
            patch.object(claim_mod, "fair_interval", lambda h: fair),
            patch.object(
                claim_mod, "plan_record", MagicMock(return_value=(choice, due))
            ),
            patch.object(claim_mod, "_build_claims", build),
        ]
        if rate is not None:
            from fractions import Fraction

            rate_value = Fraction(*rate)
        else:
            from fractions import Fraction

            rate_value = Fraction(1, 1000)
        patches.append(
            patch.object(
                claim_mod, "calculate_rate_fraction", lambda h: rate_value
            )
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        entries = claim_mod._claim_step(
            self.node, head, object(), [A], queue, held, 0, lambda: False
        )
        return entries, queue, held

    def test_record_read_uses_the_block_that_holds_it(self):
        from astreum.storage.workers.claim_schedule import LaneChoice

        record = self._record((ME, 5), new_size=13_000)
        block = b"\x11" * 32
        entry = _entry()

        def read(node, expr_id, **kwargs):
            if kwargs.get("block_hash") != block:
                raise ValueError("record cells need their block")
            return record

        entries, _, _ = self._step_once(
            record,
            due=0,
            choice=LaneChoice(0, 0),
            fair=50,
            build=MagicMock(return_value=[entry]),
            block=block,
            read=read,
        )
        self.assertEqual(entries, [entry])

    def test_due_lane_whose_rent_cannot_service_its_bond_is_not_claimed(self):
        from astreum.storage.workers.claim_schedule import LaneChoice

        build = MagicMock(return_value=[])
        with patch.object(claim_mod, "claim_cost", lambda *a: 1461):
            record = self._record((ME, 50), new_size=1)
            entries, queue, _ = self._step_once(
                record, due=10, choice=LaneChoice(0, 0), rate=(1, 1461), build=build
            )
            self.assertEqual(entries, [])
            self.assertEqual(build.call_count, 0)
            self.assertIn((60, A), queue.heap)

            record = self._record((ME, 50), new_size=2)
            self.node.storage_profit_records = {}
            self._step_once(
                record, due=10, choice=LaneChoice(0, 0), rate=(1, 1461), build=build
            )
            self.assertEqual(build.call_count, 1)

    def test_low_payout_batch_is_still_sent(self):
        self.node.storage_secret_key = object()
        self.node.storage_claim_bid = 1
        self.node.config = SimpleNamespace(chain_id=1, ed25519_verify_cost=0)
        head = self._head(10)
        self.node.latest_block = head
        tx = SimpleNamespace(hash=b"h", expr=lambda: None)
        with patch.object(claim_mod, "_build_multi_claim_tx", lambda *a, **kw: tx), \
             patch.object(claim_mod, "_tree_bytes", lambda expr: 100), \
             patch.object(claim_mod, "storage_fee", lambda n: 0), \
             patch("astreum.consensus.transaction.send.send_transaction") as send:
            in_flight, tx_bytes = claim_mod._send_batch(
                self.node, head, [_entry()], 0, 0
            )
        self.assertIsNotNone(in_flight)
        self.assertEqual(tx_bytes, 100)
        send.assert_called_once()

    def _send_one(self, payout, bid=10, tx_bytes=100, fee=lambda n: 0):
        self.node.storage_secret_key = object()
        self.node.storage_claim_bid = bid
        self.node.config = SimpleNamespace(chain_id=1, ed25519_verify_cost=0)
        head = self._head(10)
        self.node.latest_block = head
        entry = (A, b"slot", [b"\x00" * 32], 1, 0, 1, payout)
        tx = SimpleNamespace(hash=b"h", expr=lambda: None)
        with patch.object(
            claim_mod, "_build_multi_claim_tx", lambda *a, **kw: tx
        ), patch.object(
            claim_mod, "_tree_bytes", lambda expr: tx_bytes
        ), patch.object(
            claim_mod, "storage_fee", fee
        ), patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as send:
            in_flight, size = claim_mod._send_batch(
                self.node, head, [entry], 0, 10**9
            )
        return in_flight, size, send

    def test_batch_below_its_cost_is_not_sent(self):
        in_flight, size, send = self._send_one(payout=9, bid=10)
        self.assertIsNone(in_flight)
        self.assertEqual(size, 100)
        send.assert_not_called()

    def test_batch_equal_to_its_cost_is_not_sent(self):
        in_flight, size, send = self._send_one(payout=10, bid=10)
        self.assertIsNone(in_flight)
        self.assertEqual(size, 100)
        send.assert_not_called()

    def test_batch_above_its_cost_is_sent(self):
        in_flight, size, send = self._send_one(payout=11, bid=10)
        self.assertIsNotNone(in_flight)
        self.assertEqual(size, 100)
        send.assert_called_once()

    def test_a_dropped_batch_returns_its_entries_to_the_queue(self):
        self.real_send = True
        self.records = [A]
        self.node.storage_secret_key = object()
        self.node.storage_claim_band = 1
        tx = SimpleNamespace(hash=b"h", expr=lambda: None)
        patches = [
            patch.object(
                claim_mod, "estimate_transaction_base_fee", lambda n, h: 1000
            ),
            patch.object(claim_mod, "_build_multi_claim_tx", lambda *a, **kw: tx),
            patch.object(claim_mod, "_tree_bytes", lambda expr: 100),
            patch.object(claim_mod, "storage_fee", lambda n: 6),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with patch(
            "astreum.consensus.transaction.send.send_transaction"
        ) as send:
            self._run([self._at(10), self._at(11)])
        send.assert_not_called()
        self.assertEqual(self.step.call_count, 2)
        self.assertEqual(self.step.call_args_list[0].args[3], [A])
        self.assertIn(A, self.step.call_args_list[1].args[3])

    def test_snapshot_writes_the_winning_lane_height(self):
        record = self._record((ME, 50), (B, 20))
        self._step_once(record, due=60)
        self.assertEqual(
            self.node.storage_profit_records[A], (13_000, 50, 60, True)
        )

    def test_snapshot_writes_the_earliest_lane_height_when_not_holding(self):
        record = self._record((B, 40), (C, 20))
        self._step_once(record, due=60)
        self.assertEqual(
            self.node.storage_profit_records[A], (13_000, 20, 60, False)
        )

    def test_unreadable_record_drops_its_snapshot_entry(self):
        self.node.storage_profit_records = {A: (1, 1, 1, True)}
        self.node.storage_public_key_bytes = A
        self.node.storage_claim_bid = 1
        with patch.object(claim_mod, "get_from_radix_tree_with_block", MagicMock(return_value=(None, None))), \
             patch.object(claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)), \
             patch.object(claim_mod, "fair_interval", lambda h: None):
            claim_mod._claim_step(
                self.node, self._head(10), object(), [A], _queue(), {}, 0, lambda: False
            )
        self.assertNotIn(A, self.node.storage_profit_records)

    def test_unreadable_record_logs_one_warning_not_an_error(self):
        self.node.storage_profit_records = {A: (1, 1, 1, True)}
        self.node.storage_public_key_bytes = A
        self.node.storage_claim_bid = 1

        def read(node, storage_id, **kwargs):
            raise ValueError("cells not fetchable")

        with patch.object(
            claim_mod,
            "get_from_radix_tree_with_block",
            MagicMock(return_value=(_record_head(), None)),
        ), patch.object(
            claim_mod, "storage_record_from_storage", side_effect=read
        ), patch.object(
            claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)
        ), patch.object(claim_mod, "fair_interval", lambda h: None):
            with self.assertLogs("test_claim_loop", level="DEBUG") as logs:
                claim_mod._claim_step(
                    self.node,
                    self._head(10),
                    object(),
                    [A],
                    _queue(),
                    {},
                    0,
                    lambda: False,
                )
        warnings = [r for r in logs.records if r.levelname == "WARNING"]
        errors = [r for r in logs.records if r.levelname == "ERROR"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("cells not fetchable", warnings[0].getMessage())
        self.assertIn(A.hex(), warnings[0].getMessage())
        self.assertEqual(errors, [])
        self.assertNotIn(A, self.node.storage_profit_records)

    def test_empty_record_drops_its_snapshot_entry(self):
        record = self._record((ME, 50), new_size=0)
        self.node.storage_profit_records = {A: (1, 1, 1, True)}
        self._step_once(record, due=60)
        self.assertNotIn(A, self.node.storage_profit_records)

    def test_lost_lane_drops_the_entry_and_logs_once(self):
        record = self._record((B, 40), (C, 20))
        self.node.storage_profit_records = {}
        self._step_once(record, due=60)
        self.node.storage_profit_records[A] = (13_000, 50, 60, True)
        self.node.storage_public_key_bytes = A
        self.node.storage_claim_bid = 1
        head = self._head(10)
        head.storage_difficulty = 0
        with patch.object(claim_mod, "get_from_radix_tree_with_block", MagicMock(return_value=(_record_head(), None))), \
             patch.object(claim_mod, "storage_record_from_storage", MagicMock(return_value=record)), \
             patch.object(claim_mod, "calculate_rate_fraction", lambda h: Fraction(1, 1000)), \
             patch.object(claim_mod, "fair_interval", lambda h: None), \
             patch.object(claim_mod, "plan_record", MagicMock(return_value=(None, 60))):
            with self.assertLogs("test_claim_loop", level="INFO") as logs:
                claim_mod._claim_step(
                    self.node, head, object(), [A], _queue(), {}, 0, lambda: False
                )
        self.assertNotIn(A, self.node.storage_profit_records)
        self.assertEqual(self.node.storage_lane_losses, 1)
        self.assertEqual(
            len([line for line in logs.output if "lane lost" in line.lower()]), 1
        )

    def test_scarce_proofs_go_to_the_best_net_lane(self):
        from astreum.storage.workers.claim_schedule import ClaimQueue, LaneChoice

        records = {
            A: self._record((ME, 5), new_size=100),
            B: self._record((ME, 5), new_size=300),
        }
        head = self._head(10)
        head.storage_difficulty = 0
        self.node.storage_public_key_bytes = A
        self.node.storage_profit_records = {}
        self.node.storage_claim_bid = 1
        self.node.storage_claim_hash_rate = 5.0
        self.node.storage_claim_inclusion_delay = 1
        build = MagicMock(return_value=[(B, b"slot", [], 1, 0, 1, 10)])
        queue = ClaimQueue()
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
            claim_mod, "plan_record", MagicMock(return_value=(LaneChoice(0, 0), 10))
        ), patch.object(claim_mod, "_build_claims", build):
            claim_mod._claim_step(
                self.node, head, object(), [A, B], queue, {}, 0, lambda: False
            )
        plans = build.call_args.args[2]
        self.assertEqual([storage_id for storage_id, _, _ in plans], [B, A])
        self.assertEqual(queue.heap, [(11, A)])


        entries = [_entry(A), _entry(B), _entry(C)]
        self.step.return_value = entries
        self.send.side_effect = lambda node, head, e, counter, balance: (
            InFlight(self.counter if counter is None else counter, head.height, e, tx_bytes=900),
            900,
        )
        self._run([self._at(10), self._at(11, counter=1)])
        self.assertEqual(self.node.storage_claim_bytes_per_claim, 300)


def _queue():
    from astreum.storage.workers.claim_schedule import ClaimQueue

    return ClaimQueue()


def _record_head():
    return SimpleNamespace(hash=lambda: b"h")


if __name__ == "__main__":
    unittest.main()
