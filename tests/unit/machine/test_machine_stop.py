import queue
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine import Env, tokenize, parse
from astreum.machine.main import Actor, Machine
from astreum.expression import int_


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

    def test_fresh_machine_has_actors_map_and_no_mailboxes_attribute(self):
        self.assertEqual(self.machine.actors, {})
        self.assertFalse(hasattr(self.machine, "mailboxes"))

    def test_spawn_actor_registers_internal_actor_record(self):
        body, _ = parse(tokenize("('worker receive drop)"))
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

        body, _ = parse(tokenize("(1 2 +)"))
        self.machine.run_actor(old_actor, body, "existing", Env())

        self.assertIs(self.machine.actors.get("existing"), replacement)

    def test_run_actor_cleanup_removes_own_actor_record(self):
        actor = Actor("existing")
        self.machine.actors["existing"] = actor

        body, _ = parse(tokenize("(1 2 +)"))
        self.machine.run_actor(actor, body, "existing", Env())

        self.assertNotIn("existing", self.machine.actors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
