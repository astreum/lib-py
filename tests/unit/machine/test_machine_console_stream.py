import io
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine import Env, OpError, tokenize, parse
from astreum.machine.main import Machine
from astreum.expression import Expr, NIL, int_, link, str_, symbol
from astreum.expression.helpers import get_expr_builtin_tag
from astreum.machine.operators.console.print import (
    handle_stack_print,
    handle_stack_print_with_result,
)
from astreum.machine.operators.console.println import (
    handle_stack_println,
    handle_stack_println_with_result,
)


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


class _RecordingStream:
    def __init__(self):
        self.events = []
        self._parts = []

    def write(self, text):
        self.events.append(("write", text))
        self._parts.append(text)

    def flush(self):
        self.events.append(("flush",))

    @property
    def text(self):
        return "".join(self._parts)


class _WriteError(Exception):
    pass


class _FlushError(Exception):
    pass


class _RaisingWriteStream:
    def __init__(self, error):
        self.error = error
        self.events = []

    def write(self, text):
        self.events.append(("write", text))
        raise self.error

    def flush(self):
        self.events.append(("flush",))


class _RaisingFlushStream:
    def __init__(self, error):
        self.error = error
        self.events = []

    def write(self, text):
        self.events.append(("write", text))

    def flush(self):
        self.events.append(("flush",))
        raise self.error


class _GatedRaisingWriteStream:
    def __init__(self, error):
        self.error = error
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, text):
        self.entered.set()
        self.release.wait(2)
        raise self.error

    def flush(self):
        pass


class TestMachineConsoleStreamAttribute(unittest.TestCase):
    def test_default_console_stream_is_none_plain_attribute(self):
        machine = Machine(node=None)
        self.assertIsNone(machine.console_stream)
        self.assertNotIn("console_stream", vars(Machine))
        self.assertNotIsInstance(
            vars(Machine).get("console_stream"), property
        )
        self.assertFalse(hasattr(machine, "_console_lock"))

    def test_default_attribute_does_not_freeze_stdout_at_construction(self):
        machine = Machine(node=None)
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertIsNone(machine.console_stream)
        self.assertIsNone(machine.console_stream)

    def test_constructor_console_stream_stores_exact_object(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        self.assertIs(machine.console_stream, stream)
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertIs(machine.console_stream, stream)

    def test_assignment_replace_and_none_reset_store_exact_object(self):
        first = _RecordingStream()
        second = object()
        machine = Machine(node=None)
        machine.console_stream = first
        self.assertIs(machine.console_stream, first)
        machine.console_stream = second
        self.assertIs(machine.console_stream, second)
        machine.console_stream = None
        self.assertIsNone(machine.console_stream)

    def test_constructor_accepts_stream_without_eager_validation(self):
        sentinel = object()
        machine = Machine(
            node=None,
            meter_limit=500,
            mode="deterministic",
            auto_compilation=True,
            console_stream=sentinel,
        )
        self.assertIsNone(machine.node)
        self.assertEqual(machine.meter.limit, 500)
        self.assertEqual(machine.mode, "deterministic")
        self.assertTrue(machine.auto_compilation)
        self.assertIs(machine.console_stream, sentinel)

    def test_existing_constructor_defaults_unchanged(self):
        machine = Machine(node=None)
        self.assertIsNone(machine.node)
        self.assertIsNone(machine.meter.limit)
        self.assertEqual(machine.mode, "dynamic")
        self.assertFalse(machine.auto_compilation)
        self.assertEqual(machine.actors, {})
        self.assertEqual(machine.logs, [])

    def test_machines_have_independent_console_streams(self):
        stream_a = _RecordingStream()
        stream_b = object()
        original_stdout = sys.stdout
        machine_a = Machine(node=None)
        machine_b = Machine(node=None)
        machine_a.console_stream = stream_a
        self.assertIs(machine_a.console_stream, stream_a)
        self.assertIsNone(machine_b.console_stream)
        machine_b.console_stream = stream_b
        self.assertIs(machine_b.console_stream, stream_b)
        self.assertIs(sys.stdout, original_stdout)
        machine_a.console_stream = None
        self.assertIsNone(machine_a.console_stream)
        self.assertIs(machine_b.console_stream, stream_b)

    def test_constructor_stream_does_not_affect_other_machine(self):
        stream_a = _RecordingStream()
        machine_a = Machine(node=None, console_stream=stream_a)
        machine_b = Machine(node=None)
        self.assertIs(machine_a.console_stream, stream_a)
        self.assertIsNone(machine_b.console_stream)


class TestConsoleStreamRouting(unittest.TestCase):
    def test_dynamic_default_uses_current_stdout_at_write_time(self):
        machine = Machine(node=None)
        first = _RecordingStream()
        second = _RecordingStream()
        with mock.patch.object(sys, "stdout", first):
            machine.run(expr=_parse("(1 print)"))
        self.assertIsNone(machine.console_stream)
        self.assertEqual(first.events, [("write", "1"), ("flush",)])
        self.assertEqual(second.events, [])
        with mock.patch.object(sys, "stdout", second):
            machine.run(expr=_parse("(2 println)"))
        self.assertIsNone(machine.console_stream)
        self.assertEqual(first.events, [("write", "1"), ("flush",)])
        self.assertEqual(second.events, [("write", "2\n"), ("flush",)])

    def test_each_style_stdout_patch_after_machine_creation(self):
        machine = Machine(node=None)
        captured = _RecordingStream()
        original_stdout = sys.stdout
        sys.stdout = captured
        try:
            result = machine.run(
                expr=_parse("('(1 2 3) '(println) each)")
            )
        finally:
            sys.stdout = original_stdout
        self.assertEqual(
            captured.events,
            [
                ("write", "1\n"),
                ("flush",),
                ("write", "2\n"),
                ("flush",),
                ("write", "3\n"),
                ("flush",),
            ],
        )
        self.assertEqual(get_expr_builtin_tag(result), "link")

    def test_constructor_stream_receives_output_and_stdout_is_untouched(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        stdout = _RecordingStream()
        with mock.patch.object(sys, "stdout", stdout):
            machine.run(expr=_parse("(42 print)"))
            machine.run(expr=_parse("(42 println)"))
        self.assertIs(machine.console_stream, stream)
        self.assertEqual(
            stream.events,
            [
                ("write", "42"),
                ("flush",),
                ("write", "42\n"),
                ("flush",),
            ],
        )
        self.assertEqual(stdout.events, [])

    def test_stringio_constructor_stream_captures_output(self):
        captured = io.StringIO()
        machine = Machine(node=None, console_stream=captured)
        stdout = _RecordingStream()
        with mock.patch.object(sys, "stdout", stdout):
            machine.run(expr=_parse('("hello" println)'))
        self.assertEqual(captured.getvalue(), '"hello"\n')
        self.assertEqual(stdout.events, [])

    def test_assignment_reassignment_and_none_reset_route_output(self):
        first = _RecordingStream()
        second = _RecordingStream()
        stdout = _RecordingStream()
        machine = Machine(node=None)
        machine.console_stream = first
        with mock.patch.object(sys, "stdout", stdout):
            machine.run(expr=_parse("(1 print)"))
            machine.console_stream = second
            machine.run(expr=_parse("(2 println)"))
            machine.console_stream = None
            machine.run(expr=_parse("(3 println)"))
        self.assertEqual(first.events, [("write", "1"), ("flush",)])
        self.assertEqual(
            second.events, [("write", "2\n"), ("flush",)]
        )
        self.assertEqual(
            stdout.events, [("write", "3\n"), ("flush",)]
        )

    def test_exact_payloads_and_payload_types(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        machine.run(expr=_parse("(42 print)"))
        machine.run(expr=_parse('("hi" println)'))
        structured = link(int_(1), link(int_(2), NIL))
        handle_stack_print(machine, [structured], None)
        handle_stack_println(machine, [structured], None)
        self.assertEqual(
            stream.events,
            [
                ("write", "42"),
                ("flush",),
                ("write", repr(str_("hi")) + "\n"),
                ("flush",),
                ("write", repr(structured)),
                ("flush",),
                ("write", repr(structured) + "\n"),
                ("flush",),
            ],
        )
        for event in stream.events:
            if event[0] == "write":
                self.assertIs(type(event[1]), str)

    def test_empty_stack_println_writes_newline_and_flushes(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        machine.run(expr=_parse("(println)"))
        self.assertEqual(stream.events, [("write", "\n"), ("flush",)])

    def test_empty_stack_println_handler_writes_newline(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        handle_stack_println(machine, [], None)
        self.assertEqual(stream.events, [("write", "\n"), ("flush",)])

    def test_empty_stack_print_raises_underflow_without_stream_events(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        with self.assertRaisesRegex(OpError, "stack underflow"):
            handle_stack_print(machine, [], None)
        self.assertEqual(stream.events, [])

    def test_bare_empty_stack_print_follows_evaluator_nil_without_write(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        result = machine.run(expr=_parse("(print)"))
        self.assertIs(result, NIL)
        self.assertEqual(stream.events, [])

    def test_result_wrappers_keep_existing_tagged_behavior(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)

        ok_stack = [int_(7)]
        handle_stack_print_with_result(machine, ok_stack, None)
        self.assertTrue(_is_tagged(ok_stack[-1], "ok"))

        err_stack = []
        handle_stack_print_with_result(machine, err_stack, None)
        self.assertTrue(_is_tagged(err_stack[-1], "err"))
        self.assertEqual(err_stack[-1].head.value, "stack underflow")

        newline_stack = []
        handle_stack_println_with_result(machine, newline_stack, None)
        self.assertTrue(_is_tagged(newline_stack[-1], "ok"))

        self.assertEqual(
            stream.events,
            [
                ("write", "7"),
                ("flush",),
                ("write", "\n"),
                ("flush",),
            ],
        )

    def test_write_exception_propagates_and_skips_flush(self):
        for source, expected_payload in (
            ("(42 print)", "42"),
            ("(42 println)", "42\n"),
        ):
            with self.subTest(source=source):
                error = _WriteError("write failed")
                stream = _RaisingWriteStream(error)
                machine = Machine(node=None, console_stream=stream)
                with self.assertRaises(_WriteError) as caught:
                    machine.run(expr=_parse(source))
                self.assertIs(caught.exception, error)
                self.assertEqual(
                    stream.events, [("write", expected_payload)]
                )

    def test_flush_exception_propagates_after_write(self):
        for source, expected_payload in (
            ("(42 print)", "42"),
            ("(42 println)", "42\n"),
        ):
            with self.subTest(source=source):
                error = _FlushError("flush failed")
                stream = _RaisingFlushStream(error)
                machine = Machine(node=None, console_stream=stream)
                with self.assertRaises(_FlushError) as caught:
                    machine.run(expr=_parse(source))
                self.assertIs(caught.exception, error)
                self.assertEqual(
                    stream.events,
                    [("write", expected_payload), ("flush",)],
                )

    def test_stream_object_missing_write_or_flush_fails_when_used(self):
        missing_write = object()
        machine = Machine(node=None, console_stream=missing_write)
        with self.assertRaises(AttributeError):
            machine.run(expr=_parse("(42 print)"))

        class _WriteOnly:
            def __init__(self):
                self.writes = []

            def write(self, text):
                self.writes.append(text)

        write_only = _WriteOnly()
        machine.console_stream = write_only
        with self.assertRaises(AttributeError):
            machine.run(expr=_parse("(42 print)"))
        self.assertEqual(write_only.writes, ["42"])

    def test_actor_stream_error_escapes_thread_and_actor_record_is_removed(self):
        stream = _GatedRaisingWriteStream(_WriteError("actor write failed"))
        machine = Machine(node=None, console_stream=stream)
        with mock.patch("threading.excepthook"):
            self.assertTrue(
                machine.spawn_actor(
                    _parse("(42 println)"), "writer", Env()
                )
            )
            actor = machine.actors["writer"]
            try:
                self.assertTrue(stream.entered.wait(2))
                self.assertIn("writer", machine.actors)
                stream.release.set()
                self.assertTrue(
                    _wait_until(
                        lambda: "writer" not in machine.actors
                    )
                )
                actor.thread.join(2)
                self.assertFalse(actor.thread.is_alive())
                self.assertNotIn("writer", machine.actors)
            finally:
                stream.release.set()
                actor.thread.join(2)

    def test_two_machines_and_default_machine_are_isolated(self):
        stream_a = _RecordingStream()
        stream_b = _RecordingStream()
        stdout = _RecordingStream()
        machine_a = Machine(node=None, console_stream=stream_a)
        machine_b = Machine(node=None, console_stream=stream_b)
        machine_c = Machine(node=None)
        with mock.patch.object(sys, "stdout", stdout):
            machine_a.run(expr=_parse("(1 println)"))
            machine_b.run(expr=_parse("(2 println)"))
            machine_c.run(expr=_parse("(3 println)"))
            replacement = _RecordingStream()
            machine_a.console_stream = replacement
            machine_a.run(expr=_parse("(4 println)"))
            machine_b.run(expr=_parse("(5 println)"))
        self.assertEqual(
            stream_a.events, [("write", "1\n"), ("flush",)]
        )
        self.assertEqual(
            stream_b.events,
            [
                ("write", "2\n"),
                ("flush",),
                ("write", "5\n"),
                ("flush",),
            ],
        )
        self.assertEqual(
            replacement.events, [("write", "4\n"), ("flush",)]
        )
        self.assertEqual(
            stdout.events, [("write", "3\n"), ("flush",)]
        )
        self.assertIsNone(machine_c.console_stream)

    def test_multiple_actors_share_machine_stream(self):
        stream = _RecordingStream()
        machine = Machine(node=None, console_stream=stream)
        self.assertTrue(
            machine.spawn_actor(_parse("(1 println)"), "one", Env())
        )
        self.assertTrue(
            machine.spawn_actor(_parse("(2 println)"), "two", Env())
        )
        self.assertTrue(
            _wait_until(lambda: not machine.actors)
        )
        writes = [e[1] for e in stream.events if e[0] == "write"]
        flushes = [e for e in stream.events if e[0] == "flush"]
        self.assertEqual(sorted(writes), ["1\n", "2\n"])
        self.assertEqual(len(flushes), 2)

    def test_deterministic_mode_blocks_without_touching_streams(self):
        stream = _RecordingStream()
        machine = Machine(
            node=None, mode="deterministic", console_stream=stream
        )
        for source in ("(42 print)", "(42 println)"):
            with self.subTest(source=source):
                result = machine.run(expr=_parse(source))
                self.assertIs(result, NIL)
        self.assertEqual(stream.events, [])

        stdout = _RecordingStream()
        default_machine = Machine(node=None, mode="deterministic")
        with mock.patch.object(sys, "stdout", stdout):
            result = default_machine.run(
                expr=_parse("(42 println)")
            )
        self.assertIs(result, NIL)
        self.assertEqual(stdout.events, [])
        self.assertIsNone(default_machine.console_stream)

    def test_auth_mode_raises_without_touching_streams(self):
        stream = _RecordingStream()
        machine = Machine(
            node=None, mode="auth", console_stream=stream
        )
        for source in ("(42 print)", "(42 println)"):
            with self.subTest(source=source):
                with self.assertRaisesRegex(
                    RuntimeError, "auth: operator blocked"
                ):
                    machine.run(expr=_parse(source))
        self.assertEqual(stream.events, [])

        stdout = _RecordingStream()
        default_machine = Machine(node=None, mode="auth")
        with mock.patch.object(sys, "stdout", stdout):
            with self.assertRaisesRegex(
                RuntimeError, "auth: operator blocked"
            ):
                default_machine.run(expr=_parse("(42 println)"))
        self.assertEqual(stdout.events, [])
        self.assertIsNone(default_machine.console_stream)

    def test_tx_log_and_machine_logs_do_not_use_console_stream(self):
        stream = _RecordingStream()
        machine = Machine(
            node=None, meter_limit=10_000, console_stream=stream
        )
        machine.block = type("Block", (), {})()
        machine.tx = type("Tx", (), {"signature": b""})()
        with mock.patch(
            "astreum.machine.operators.transaction.log.storage_walk_fee",
            return_value=1,
        ):
            result = machine.run(expr=_parse("('value tx.log)"))
        self.assertIs(result, NIL)
        self.assertEqual(len(machine.logs), 1)
        self.assertEqual(machine.logs[0].value, "value")
        self.assertEqual(stream.events, [])

        machine.run(expr=_parse("(42 println)"))
        self.assertEqual(len(machine.logs), 1)
        self.assertEqual(stream.events, [("write", "42\n"), ("flush",)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
