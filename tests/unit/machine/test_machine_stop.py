import gc
import io
import queue
import sys
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine import Env, tokenize, parse
from astreum.machine.main import (
    Actor,
    Machine,
    _MachineStopped,
    _STOP_SENTINEL,
    stop_machine,
)
from astreum.expression import NIL, int_
from astreum.expression.helpers import get_expr_builtin_tag


def _parse(source):
    expr, _ = parse(tokenize(source))
    return expr


def _wait_until(predicate, timeout=2.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _is_tagged(expr, tag):
    return (
        get_expr_builtin_tag(expr) == "link"
        and expr.tail is not None
        and get_expr_builtin_tag(expr.tail) == "symbol"
        and expr.tail.value == tag
    )


def _is_nil(expr):
    return (
        get_expr_builtin_tag(expr) == "link"
        and expr.head is None
        and expr.tail is None
    )


class _BlockingStdin:
    def __init__(self):
        self.release = threading.Event()
        self.lines = []
        self.calls = 0

    def readline(self):
        self.calls += 1
        self.release.wait(5)
        if self.lines:
            return self.lines.pop(0)
        return ""


class TestActorModel(unittest.TestCase):
    def setUp(self):
        self.machine = Machine(node=None)

    def test_fresh_machine_has_actors_map_and_no_legacy_attribute(self):
        self.assertEqual(self.machine.actors, {})
        self.assertFalse(hasattr(self.machine, "mail" + "boxes"))
        self.assertFalse(hasattr(self.machine, "stop_machine"))

    def test_spawn_actor_registers_internal_actor_record(self):
        body = _parse("('worker receive drop)")
        self.assertTrue(self.machine.spawn_actor(body, "worker", Env()))

        actor = self.machine.actors["worker"]
        try:
            self.assertIsInstance(actor, Actor)
            self.assertEqual(actor.name, "worker")
            self.assertIsInstance(actor.mailbox, queue.Queue)
            self.assertIsInstance(actor.thread, threading.Thread)
            self.assertTrue(actor.thread.is_alive())
            self.assertFalse(actor.closed)
            self.assertIsNone(actor.stop_event)
        finally:
            actor.mailbox.put(int_(1))
            actor.thread.join(2)
        self.assertNotIn("worker", self.machine.actors)

    def test_enable_console_registers_pipe_actor_and_disable_signals_event(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            self.machine.enable_console()
            try:
                self.assertEqual(set(self.machine.actors), {"@pipe"})
                actor = self.machine.actors["@pipe"]
                self.assertIsInstance(actor, Actor)
                self.assertEqual(actor.name, "@pipe")
                self.assertIsInstance(actor.mailbox, queue.Queue)
                self.assertIsInstance(actor.thread, threading.Thread)
                self.assertTrue(actor.thread.is_alive())
                self.assertFalse(actor.closed)
                self.assertIsInstance(actor.stop_event, threading.Event)
                self.assertFalse(actor.stop_event.is_set())

                self.machine.disable_console()
                self.assertTrue(actor.stop_event.is_set())
            finally:
                fake_stdin.release.set()
                if "@pipe" in self.machine.actors:
                    thread = self.machine.actors["@pipe"].thread
                    if thread is not None:
                        thread.join(2)

    def test_disable_console_without_console_does_not_raise(self):
        self.machine.disable_console()

    def test_run_actor_identity_cleanup_does_not_remove_replacement(self):
        old_actor = Actor("existing")
        replacement = Actor("existing")
        self.machine.actors["existing"] = replacement

        self.machine.run_actor(old_actor, _parse("(1 2 +)"), "existing", Env())

        self.assertIs(self.machine.actors.get("existing"), replacement)
        self.assertIsNot(replacement.mailbox, old_actor.mailbox)

    def test_run_actor_cleanup_removes_own_actor_record(self):
        actor = Actor("existing")
        self.machine.actors["existing"] = actor

        self.machine.run_actor(actor, _parse("(1 2 +)"), "existing", Env())

        self.assertNotIn("existing", self.machine.actors)


class TestMachineStop(unittest.TestCase):
    def setUp(self):
        self.machine = Machine(node=None)

    def test_stop_importable_and_returns_true_with_no_actors_and_is_idempotent(self):
        self.assertTrue(stop_machine(self.machine))
        self.assertTrue(stop_machine(self.machine, timeout=0))
        self.assertTrue(stop_machine(self.machine, timeout=None))

    def test_stop_with_unstarted_fixture_record_returns_true_and_closes_record(self):
        actor = Actor("fixture")
        self.machine.actors["fixture"] = actor

        self.assertTrue(stop_machine(self.machine))

        self.assertTrue(actor.closed)
        self.assertIs(actor.mailbox.get_nowait(), _STOP_SENTINEL)
        self.assertIs(self.machine.actors.get("fixture"), actor)

    def test_idle_actor_exits_on_own_and_stop_returns_true_with_record_cleaned(self):
        body = _parse("('idle receive drop)")
        self.assertTrue(self.machine.spawn_actor(body, "idle", Env()))
        actor = self.machine.actors["idle"]
        try:
            actor.mailbox.put(int_(1))
            self.assertTrue(
                _wait_until(lambda: "idle" not in self.machine.actors)
            )
            self.assertFalse(actor.thread.is_alive())
        finally:
            if actor.thread.is_alive():
                stop_machine(self.machine, timeout=2.0)

        self.assertTrue(stop_machine(self.machine, timeout=2.0))
        self.assertNotIn("idle", self.machine.actors)

    def test_multiple_actors_all_exit_on_one_stop(self):
        spawned = []
        for name in ("a", "b", "c"):
            body = _parse(f"('{name} receive)")
            self.assertTrue(self.machine.spawn_actor(body, name, Env()))
            spawned.append(self.machine.actors[name])

        self.assertTrue(stop_machine(self.machine, timeout=2.0))

        for name in ("a", "b", "c"):
            self.assertNotIn(name, self.machine.actors)
        for actor in spawned:
            self.assertFalse(actor.thread.is_alive())

    def test_blocked_receive_actor_exits_and_record_is_removed(self):
        body = _parse("('worker receive)")
        self.assertTrue(self.machine.spawn_actor(body, "worker", Env()))
        actor = self.machine.actors["worker"]

        self.assertTrue(stop_machine(self.machine, timeout=2.0))

        self.assertFalse(actor.thread.is_alive())
        self.assertNotIn("worker", self.machine.actors)

    def test_actor_ignoring_nil_and_looping_back_to_receive_exits_promptly(self):
        body = _parse("('worker receive drop 'worker receive)")
        self.assertTrue(self.machine.spawn_actor(body, "worker", Env()))
        actor = self.machine.actors["worker"]
        try:
            actor.mailbox.put(NIL)
            self.assertTrue(_wait_until(lambda: actor.mailbox.empty()))
            time.sleep(0.01)
            self.assertTrue(actor.thread.is_alive())

            self.assertTrue(stop_machine(self.machine, timeout=2.0))
            self.assertFalse(actor.thread.is_alive())
            self.assertNotIn("worker", self.machine.actors)
        finally:
            if actor.thread.is_alive():
                stop_machine(self.machine, timeout=2.0)

    def test_actor_reaching_receive_after_stop_unwinds_via_stopped_flag(self):
        gate = threading.Event()
        outcomes = []

        def runner():
            gate.wait(2)
            try:
                self.machine.run(expr=_parse("('target receive)"))
                outcomes.append("returned")
            except _MachineStopped:
                outcomes.append("stopped")

        actor = Actor("target")
        actor.thread = threading.Thread(target=runner, daemon=True)
        self.machine.actors["target"] = actor
        actor.thread.start()
        try:
            self.assertFalse(stop_machine(self.machine, timeout=0.01))
            gate.set()
            actor.thread.join(2)
            self.assertFalse(actor.thread.is_alive())
            self.assertEqual(outcomes, ["stopped"])
            self.assertTrue(stop_machine(self.machine, timeout=1.0))
        finally:
            gate.set()
            actor.thread.join(2)

    def test_queued_messages_before_stop_are_not_delivered(self):
        actor = Actor("target")
        actor.mailbox.put(int_(42))
        self.machine.actors["target"] = actor
        self.assertTrue(stop_machine(self.machine))

        with self.assertRaises(_MachineStopped):
            self.machine.run(expr=_parse("('target receive)"))

        # The pre-stop message stays queued behind nothing delivered.
        first = actor.mailbox.get_nowait()
        self.assertEqual(get_expr_builtin_tag(first), "int")
        self.assertEqual(first.value, 42)

    def test_closed_actor_receive_on_running_machine_unwinds(self):
        machine = Machine(node=None)
        actor = Actor("target", closed=True)
        actor.mailbox.put(int_(1))
        machine.actors["target"] = actor

        with self.assertRaises(_MachineStopped):
            machine.run(expr=_parse("('target receive)"))

    def test_permanent_stop_refuses_spawn_actor_and_spawn_operators(self):
        self.assertTrue(stop_machine(self.machine))

        self.assertFalse(
            self.machine.spawn_actor(_parse("(1 2 + drop)"), "new", Env())
        )
        self.assertTrue(_is_nil(self.machine.run(expr=_parse("('() 'new spawn)"))))

        result = self.machine.run(expr=_parse("('() 'new spawn?)"))
        self.assertTrue(_is_tagged(result, "err"))
        self.assertEqual(get_expr_builtin_tag(result.head), "str")
        self.assertEqual(result.head.value, "spawn failed")

    def test_send_after_stop_uses_unknown_actor_behavior_and_does_not_enqueue(self):
        self.assertTrue(stop_machine(self.machine))
        actor = Actor("target")
        self.machine.actors["target"] = actor

        self.assertTrue(_is_nil(self.machine.run(expr=_parse("('target 'late send)"))))
        self.assertTrue(actor.mailbox.empty())

        result = self.machine.run(expr=_parse("('target 'late send?)"))
        self.assertTrue(_is_tagged(result, "err"))
        self.assertEqual(get_expr_builtin_tag(result.head), "str")
        self.assertEqual(result.head.value, "send to unknown actor")
        self.assertTrue(actor.mailbox.empty())

    def test_send_to_closed_actor_on_running_machine_is_unknown_and_not_enqueued(self):
        machine = Machine(node=None)
        actor = Actor("target", closed=True)
        machine.actors["target"] = actor

        result = machine.run(expr=_parse("('target 'late send?)"))
        self.assertTrue(_is_tagged(result, "err"))
        self.assertEqual(get_expr_builtin_tag(result.head), "str")
        self.assertEqual(result.head.value, "send to unknown actor")
        self.assertTrue(actor.mailbox.empty())

    def test_concurrent_send_stop_stress_does_not_crash_or_deliver_after_stop(self):
        delivered = []
        receiver_errors = []
        sender_errors = []
        receive_expr = _parse("('target receive)")
        actor = Actor("target")

        def receiver():
            try:
                while True:
                    try:
                        msg = self.machine.run(expr=receive_expr)
                    except _MachineStopped:
                        return
                    delivered.append(msg)
            except BaseException as exc:  # pragma: no cover - failure capture
                receiver_errors.append(exc)

        actor.thread = threading.Thread(target=receiver, daemon=True)
        self.machine.actors["target"] = actor
        actor.thread.start()

        def sender():
            try:
                expr = _parse("('target 'msg send)")
                for _ in range(100):
                    self.machine.run(expr=expr)
            except BaseException as exc:  # pragma: no cover - failure capture
                sender_errors.append(exc)

        senders = [
            threading.Thread(target=sender, daemon=True) for _ in range(2)
        ]
        try:
            for thread in senders:
                thread.start()
            result = stop_machine(self.machine, timeout=2.0)
            for thread in senders:
                thread.join(2)
            actor.thread.join(2)

            self.assertTrue(result)
            self.assertFalse(actor.thread.is_alive())
            for thread in senders:
                self.assertFalse(thread.is_alive())
            self.assertEqual(receiver_errors, [])
            self.assertEqual(sender_errors, [])

            delivered_at_stop = len(delivered)
            self.assertTrue(
                _is_nil(self.machine.run(expr=_parse("('target 'msg send)")))
            )
            time.sleep(0.02)
            self.assertEqual(len(delivered), delivered_at_stop)
        finally:
            for thread in senders:
                thread.join(2)
            stop_machine(self.machine, timeout=2.0)
            actor.thread.join(2)

    def test_pipe_resolves_through_same_actor_lookup_for_send_and_receive(self):
        pipe = Actor("@pipe", stop_event=threading.Event())
        self.machine.actors["@pipe"] = pipe

        self.assertTrue(_is_nil(self.machine.run(expr=_parse("('@pipe 'hi send)"))))
        msg = pipe.mailbox.get_nowait()
        self.assertEqual(get_expr_builtin_tag(msg), "symbol")
        self.assertEqual(msg.value, "hi")

        pipe.mailbox.put(int_(7))
        result = self.machine.run(expr=_parse("('@pipe receive)"))
        self.assertEqual(get_expr_builtin_tag(result), "int")
        self.assertEqual(result.value, 7)

    def test_busy_actor_timeout_returns_false_keeps_record_and_retry_joins(self):
        gate = threading.Event()
        actor = Actor("busy")
        actor.thread = threading.Thread(target=lambda: gate.wait(5), daemon=True)
        self.machine.actors["busy"] = actor
        actor.thread.start()
        try:
            self.assertFalse(stop_machine(self.machine, timeout=0.05))
            self.assertTrue(actor.closed)
            self.assertIs(self.machine.actors.get("busy"), actor)
            self.assertTrue(actor.thread.is_alive())

            gate.set()
            actor.thread.join(2)
            self.assertFalse(actor.thread.is_alive())
            self.assertTrue(stop_machine(self.machine, timeout=2.0))
        finally:
            gate.set()
            actor.thread.join(2)

    def test_busy_actor_shared_timeout_deadline(self):
        gates = [threading.Event(), threading.Event()]
        actors = []
        for index, gate in enumerate(gates):
            actor = Actor(f"busy{index}")
            actor.thread = threading.Thread(
                target=lambda g=gate: g.wait(5), daemon=True
            )
            self.machine.actors[actor.name] = actor
            actor.thread.start()
            actors.append(actor)
        try:
            started = time.monotonic()
            result = stop_machine(self.machine, timeout=0.2)
            elapsed = time.monotonic() - started
            self.assertFalse(result)
            self.assertLess(elapsed, 0.35)
            for actor in actors:
                self.assertIs(self.machine.actors.get(actor.name), actor)
        finally:
            for gate in gates:
                gate.set()
            for actor in actors:
                actor.thread.join(2)
        self.assertTrue(stop_machine(self.machine, timeout=2.0))

    def test_timeout_none_waits_for_actor_to_exit(self):
        gate = threading.Event()
        actor = Actor("slow")
        actor.thread = threading.Thread(target=lambda: gate.wait(5), daemon=True)
        self.machine.actors["slow"] = actor
        actor.thread.start()

        def release_later():
            time.sleep(0.1)
            gate.set()

        releaser = threading.Thread(target=release_later, daemon=True)
        releaser.start()
        try:
            started = time.monotonic()
            result = stop_machine(self.machine, timeout=None)
            elapsed = time.monotonic() - started
            self.assertTrue(result)
            self.assertFalse(actor.thread.is_alive())
            self.assertGreaterEqual(elapsed, 0.05)
        finally:
            gate.set()
            actor.thread.join(2)
            releaser.join(2)

    def test_stop_from_actor_thread_skips_join_and_signals_endpoint(self):
        results = {}
        actor = Actor("self")

        def runner():
            try:
                results["value"] = stop_machine(self.machine, timeout=1.0)
            except BaseException as exc:  # pragma: no cover - failure capture
                results["error"] = exc

        actor.thread = threading.Thread(target=runner, daemon=True)
        self.machine.actors["self"] = actor
        actor.thread.start()
        actor.thread.join(2)

        self.assertFalse(actor.thread.is_alive())
        self.assertNotIn("error", results)
        self.assertIsInstance(results.get("value"), bool)
        self.assertTrue(actor.closed)
        self.assertTrue(self.machine._stopped)
        self.assertIs(actor.mailbox.get_nowait(), _STOP_SENTINEL)
        self.assertTrue(stop_machine(self.machine, timeout=1.0))

    def test_finite_meter_death_cleans_actor_record_and_later_stop_returns_true(self):
        machine = Machine(node=None, meter_limit=20)
        body = _parse(
            "(1000 '(dup 0 is_eq) '(drop 0) '(dup 1 -) '(+) rec)"
        )
        self.assertTrue(machine.spawn_actor(body, "worker", Env()))
        self.assertTrue(_wait_until(lambda: "worker" not in machine.actors))
        self.assertTrue(stop_machine(machine, timeout=2.0))

    def test_sync_run_pure_expression_still_works_after_stop(self):
        self.assertTrue(stop_machine(self.machine))
        result = self.machine.run(expr=_parse("(1 2 +)"))
        self.assertEqual(get_expr_builtin_tag(result), "int")
        self.assertEqual(result.value, 3)

    def test_no_actor_threads_remain_after_stop_success(self):
        for name in ("one", "two"):
            body = _parse(f"('{name} receive)")
            self.assertTrue(self.machine.spawn_actor(body, name, Env()))
        actors = list(self.machine.actors.values())

        self.assertTrue(stop_machine(self.machine, timeout=2.0))

        self.assertEqual(self.machine.actors, {})
        for actor in actors:
            self.assertFalse(actor.thread.is_alive())


class TestConsoleEndpointStop(unittest.TestCase):
    def test_stop_machine_closes_pipe_signals_sentinel_and_ignores_parked_reader(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            reader = pipe.thread
            body = _parse("('worker receive)")
            self.assertTrue(machine.spawn_actor(body, "worker", Env()))
            worker = machine.actors["worker"]
            try:
                self.assertTrue(_wait_until(lambda: fake_stdin.calls >= 1))
                started = time.monotonic()
                result = stop_machine(machine, timeout=1.0)
                elapsed = time.monotonic() - started

                self.assertTrue(result)
                self.assertLess(elapsed, 0.5)
                self.assertTrue(pipe.closed)
                self.assertTrue(pipe.stop_event.is_set())
                self.assertIs(machine.actors.get("@pipe"), pipe)
                self.assertIs(pipe.mailbox.get_nowait(), _STOP_SENTINEL)
                self.assertFalse(worker.thread.is_alive())
                self.assertNotIn("worker", machine.actors)
                self.assertTrue(reader.is_alive())
            finally:
                fake_stdin.release.set()
                if reader.is_alive():
                    reader.join(2)

    def test_enable_console_after_stop_is_noop(self):
        machine = Machine(node=None)
        self.assertTrue(stop_machine(machine))
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            with patch("astreum.machine.main._stdin_reader") as reader_mock:
                machine.enable_console()
                self.assertNotIn("@pipe", machine.actors)
                self.assertFalse(reader_mock.called)
                self.assertEqual(fake_stdin.calls, 0)

    def test_enable_console_after_stop_with_existing_pipe_does_not_replace_or_start_reader(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            reader = pipe.thread
            try:
                self.assertTrue(_wait_until(lambda: fake_stdin.calls >= 1))
                self.assertTrue(stop_machine(machine, timeout=1.0))
                calls_before = fake_stdin.calls
                with patch("astreum.machine.main._stdin_reader") as reader_mock:
                    machine.enable_console()
                    self.assertFalse(reader_mock.called)
                self.assertIs(machine.actors.get("@pipe"), pipe)
                self.assertTrue(pipe.closed)
                self.assertEqual(fake_stdin.calls, calls_before)
                self.assertTrue(reader.is_alive())
            finally:
                fake_stdin.release.set()
                if reader.is_alive():
                    reader.join(2)

    def test_disable_console_does_not_stop_machine_or_spawned_actors(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            body = _parse("('worker receive)")
            self.assertTrue(machine.spawn_actor(body, "worker", Env()))
            worker = machine.actors["worker"]
            try:
                machine.disable_console()
                self.assertTrue(pipe.stop_event.is_set())
                self.assertFalse(machine._stopped)
                self.assertFalse(pipe.closed)
                self.assertFalse(worker.closed)
                self.assertIs(machine.actors.get("worker"), worker)
                self.assertTrue(worker.thread.is_alive())
            finally:
                fake_stdin.release.set()
                if pipe.thread is not None:
                    pipe.thread.join(2)
                stop_machine(machine, timeout=2.0)
                worker.thread.join(2)

    def test_console_reader_normal_line_puts_str_and_eof_exits(self):
        fake_stdin = _BlockingStdin()
        fake_stdin.lines = ["hello\n"]
        fake_stdin.release.set()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            reader = pipe.thread
            reader.join(2)

            self.assertFalse(reader.is_alive())
            msg = pipe.mailbox.get(timeout=1)
            self.assertEqual(get_expr_builtin_tag(msg), "str")
            self.assertEqual(msg.value, "hello")
            self.assertTrue(pipe.stop_event.is_set())

    def test_console_reader_eof_exits_without_putting(self):
        with patch.object(sys, "stdin", io.StringIO("")):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            pipe.thread.join(2)

            self.assertFalse(pipe.thread.is_alive())
            with self.assertRaises(queue.Empty):
                pipe.mailbox.get_nowait()
            self.assertTrue(pipe.stop_event.is_set())

    def test_console_reader_drops_line_returned_after_stop_event(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            pipe = machine.actors["@pipe"]
            reader = pipe.thread
            try:
                self.assertTrue(_wait_until(lambda: fake_stdin.calls >= 1))
                machine.disable_console()
                self.assertTrue(pipe.stop_event.is_set())

                fake_stdin.lines = ["late\n"]
                fake_stdin.release.set()
                reader.join(2)

                self.assertFalse(reader.is_alive())
                with self.assertRaises(queue.Empty):
                    pipe.mailbox.get_nowait()
            finally:
                fake_stdin.release.set()
                if reader.is_alive():
                    reader.join(2)

    def test_parked_console_reader_does_not_keep_machine_alive(self):
        fake_stdin = _BlockingStdin()
        with patch.object(sys, "stdin", fake_stdin):
            machine = Machine(node=None)
            machine.enable_console()
            reader = machine.actors["@pipe"].thread
            try:
                self.assertTrue(_wait_until(lambda: fake_stdin.calls >= 1))
                ref = weakref.ref(machine)
                del machine
                gc.collect()
                self.assertIsNone(ref())
                self.assertTrue(reader.is_alive())
            finally:
                fake_stdin.release.set()
                reader.join(2)
        self.assertFalse(reader.is_alive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
