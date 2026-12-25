import io
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.expression import fp64_, int_, link, symbol
from astreum.machine import Env, parse, tokenize
from astreum.machine.main import Machine, stop_machine
from astreum.machine.terminal import TerminalBuffer, TerminalCell


APP_SOURCE = r"""
(
  terminal.clear
  0 0 "title" terminal.write
  terminal.size head 1 - terminal.size tail 1 - "x" terminal.write
  0 0 0xff0000 () 1 terminal.style
  terminal.size head 1 - terminal.size tail 1 - 0xff0000 () 1 terminal.style
  0
  '(0)
  '(0)
  '(
    '@app receive
    'tick
    '(
      drop
      1 +
      dup str 1 0 rot terminal.write
      1 0 0x00ff00 0x0000ff 0x01 terminal.style
      1 4 "n" terminal.write
      42 println
    )
    '(
      'key
      '(
        drop
        2 0 "K" terminal.write
        2 0 0xffaa00 () 1 terminal.style
        0 0 "K" terminal.write
      )
      '(
        'resize
        '(
          drop
          0 0 "old" terminal.write
          terminal.clear
          2 0 "d" terminal.write
          0 0 "T" terminal.write
          0 0 0xffaa00 0x001122 1 terminal.style
          1 0 "LONG-LINE" terminal.write
          1 0 0xffaa00 0x001122 1 terminal.style
          terminal.size head 1 - terminal.size tail 1 - "b" terminal.write
        )
        '(drop)
        match
      )
      match
    )
    match
  )
  '(0)
  rec
)
"""


def _parse(source):
    expr, _ = parse(tokenize(source))
    return expr


def _wait_until(predicate, timeout=3.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _enqueue(machine, name, message):
    with machine.lock:
        actor = machine.actors.get(name)
        if actor is None or actor.closed:
            return False
        actor.mailbox.put(message)
        return True


def _chars(buffer):
    return [[cell.char for cell in row] for row in buffer.grid]


def _styled(char, fg, bg, bold):
    return TerminalCell(char, fg, bg, bold)


BLANK = TerminalCell(" ", None, None, False)


class TestTerminalActorIntegration(unittest.TestCase):
    def test_terminal_actor_app_loop_with_resize_console_and_stop(self):
        capture = io.StringIO()
        stdout_capture = io.StringIO()
        red = (255, 0, 0)
        green = (0, 255, 0)
        blue = (0, 0, 255)
        orange = (255, 170, 0)
        dark_blue = (0, 17, 34)

        with mock.patch.object(sys, "stdout", stdout_capture):
            machine = Machine(node=None, console_stream=capture)
            initial = TerminalBuffer(4, 8)
            machine.attach_terminal(initial)
            try:
                self.assertTrue(
                    machine.spawn_actor(_parse(APP_SOURCE), "@app", Env())
                )
                actor = machine.actors["@app"]
                self.assertNotIn("@pipe", machine.actors)

                # Startup: clear, write title and corner, then style those cells.
                self.assertTrue(
                    _wait_until(
                        lambda: initial.mutation_count >= 5
                        and initial.grid[3][7].char == "x"
                    )
                )
                self.assertEqual(initial.mutation_count, 5)
                self.assertEqual(
                    _chars(initial),
                    [
                        list("title   "),
                        list("        "),
                        list("        "),
                        [" ", " ", " ", " ", " ", " ", " ", "x"],
                    ],
                )
                self.assertEqual(
                    initial.grid[0][0], _styled("t", red, None, True)
                )
                self.assertEqual(
                    initial.grid[0][1], _styled("i", None, None, False)
                )
                self.assertEqual(
                    initial.grid[3][7], _styled("x", red, None, True)
                )
                self.assertEqual(initial.grid[1][0], BLANK)
                self.assertTrue(actor.thread.is_alive())

                # Tick: character write, then style that cell, then another write.
                self.assertTrue(
                    _enqueue(
                        machine,
                        "@app",
                        link(fp64_(0.1), symbol("tick")),
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: initial.mutation_count >= 8
                        and initial.grid[1][0].char == "1"
                        and capture.getvalue() == "42\n"
                    )
                )
                self.assertEqual(initial.mutation_count, 8)
                self.assertEqual(
                    initial.grid[1][0],
                    _styled("1", green, blue, True),
                )
                self.assertEqual(
                    initial.grid[1][4], _styled("n", None, None, False)
                )
                self.assertEqual(capture.getvalue(), "42\n")
                self.assertEqual(stdout_capture.getvalue(), "")
                self.assertEqual(
                    initial.grid[0][0], _styled("t", red, None, True)
                )

                # Key: write default cell, style it, then overwrite styled cell.
                self.assertTrue(
                    _enqueue(
                        machine,
                        "@app",
                        link(symbol("space"), symbol("key")),
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: initial.mutation_count >= 11
                        and initial.grid[2][0].char == "K"
                        and initial.grid[0][0].char == "K"
                    )
                )
                self.assertEqual(initial.mutation_count, 11)
                self.assertEqual(
                    _chars(initial),
                    [
                        list("Kitle   "),
                        ["1", " ", " ", " ", "n", " ", " ", " "],
                        list("K       "),
                        [" ", " ", " ", " ", " ", " ", " ", "x"],
                    ],
                )
                self.assertEqual(
                    initial.grid[0][0], _styled("K", red, None, True)
                )
                self.assertEqual(
                    initial.grid[0][1], _styled("i", None, None, False)
                )
                self.assertEqual(
                    initial.grid[1][0], _styled("1", green, blue, True)
                )
                self.assertEqual(
                    initial.grid[2][0], _styled("K", orange, None, True)
                )
                self.assertEqual(
                    initial.grid[3][7], _styled("x", red, None, True)
                )
                self.assertEqual(capture.getvalue(), "42\n")
                self.assertEqual(stdout_capture.getvalue(), "")

                # Resize: host swaps in a blank buffer before redraw.
                old_buffer = machine.terminal
                self.assertIs(old_buffer, initial)
                new_buffer = machine.resize_terminal(3, 6)
                self.assertIs(machine.terminal, new_buffer)
                self.assertIsNot(new_buffer, old_buffer)
                self.assertEqual((new_buffer.rows, new_buffer.cols), (3, 6))
                self.assertEqual(new_buffer.mutation_count, 0)
                self.assertEqual(_chars(new_buffer), [list("      ")] * 3)
                self.assertEqual(old_buffer.mutation_count, 11)
                self.assertEqual(old_buffer.grid[0][0].char, "K")

                self.assertTrue(
                    _enqueue(
                        machine,
                        "@app",
                        link(
                            link(int_(3), int_(6)),
                            symbol("resize"),
                        ),
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: new_buffer.mutation_count >= 8
                        and new_buffer.grid[0][0].char == "T"
                        and new_buffer.grid[1][5].char == "L"
                        and new_buffer.grid[2][5].char == "b"
                    )
                )
                self.assertEqual(new_buffer.mutation_count, 8)
                self.assertEqual(
                    _chars(new_buffer),
                    [
                        ["T", " ", " ", " ", " ", " "],
                        ["L", "O", "N", "G", "-", "L"],
                        ["d", " ", " ", " ", " ", "b"],
                    ],
                )
                self.assertEqual(
                    new_buffer.grid[0][0], _styled("T", orange, dark_blue, True)
                )
                self.assertEqual(
                    new_buffer.grid[1][0], _styled("L", orange, dark_blue, True)
                )
                self.assertEqual(
                    new_buffer.grid[1][1], _styled("O", None, None, False)
                )
                self.assertEqual(
                    new_buffer.grid[2][0], _styled("d", None, None, False)
                )
                self.assertEqual(
                    new_buffer.grid[2][5], _styled("b", None, None, False)
                )
                self.assertEqual(new_buffer.grid[0][1], BLANK)
                self.assertEqual(old_buffer.mutation_count, 11)
                self.assertEqual(
                    _chars(old_buffer),
                    [
                        list("Kitle   "),
                        ["1", " ", " ", " ", "n", " ", " ", " "],
                        list("K       "),
                        [" ", " ", " ", " ", " ", " ", " ", "x"],
                    ],
                )
                self.assertEqual(capture.getvalue(), "42\n")
                self.assertEqual(stdout_capture.getvalue(), "")

                # Stop: existing machine-wide stop, no new lifecycle APIs.
                self.assertTrue(stop_machine(machine, timeout=2.0))
                self.assertNotIn("@app", machine.actors)
                self.assertFalse(actor.thread.is_alive())
                self.assertTrue(actor.closed)
                self.assertTrue(stop_machine(machine, timeout=2.0))
                self.assertFalse(
                    _enqueue(
                        machine,
                        "@app",
                        link(int_(1), symbol("tick")),
                    )
                )
            finally:
                stop_machine(machine, timeout=2.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
