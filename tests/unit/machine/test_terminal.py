import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine.main import Machine
from astreum.machine.terminal import TerminalBuffer, TerminalCell


BLANK = TerminalCell(" ", None, None, False)


class TestTerminalCell(unittest.TestCase):
    def test_blank_cell_fields(self):
        cell = TerminalCell(" ", None, None, False)
        self.assertEqual(cell.char, " ")
        self.assertIsNone(cell.fg)
        self.assertIsNone(cell.bg)
        self.assertIs(cell.bold, False)
        self.assertEqual(cell, BLANK)

    def test_cell_is_immutable(self):
        cell = TerminalCell("a", (1, 2, 3), (4, 5, 6), True)
        with self.assertRaises((AttributeError, TypeError)):
            cell.char = "b"
        with self.assertRaises((AttributeError, TypeError)):
            cell.bold = False


class TestTerminalBufferConstruction(unittest.TestCase):
    def test_rejects_non_int_zero_and_negative_dimensions(self):
        cases = (
            (0, 1),
            (-1, 1),
            (1, 0),
            (1, -1),
            (True, 1),
            (1, False),
            (1.0, 1),
            (1, 2.0),
            ("2", 1),
            (1, None),
        )
        for rows, cols in cases:
            with self.subTest(rows=rows, cols=cols):
                with self.assertRaises(ValueError):
                    TerminalBuffer(rows, cols)

    def test_initial_state_is_blank_default(self):
        buffer = TerminalBuffer(3, 4)
        self.assertEqual(buffer.rows, 3)
        self.assertEqual(buffer.cols, 4)
        self.assertEqual(buffer.mutation_count, 0)
        self.assertEqual(len(buffer.grid), 3)
        for row in buffer.grid:
            self.assertIsInstance(row, list)
            self.assertEqual(len(row), 4)
            for cell in row:
                self.assertEqual(cell, BLANK)

    def test_counter_is_read_only_and_no_cached_style_state_exists(self):
        buffer = TerminalBuffer(2, 2)
        with self.assertRaises(AttributeError):
            buffer.mutation_count = 1
        for name in ("fg", "bg", "bold"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(buffer, name))
        self.assertEqual(
            set(buffer.__dict__),
            {"rows", "cols", "grid", "_mutation_count"},
        )


class TestTerminalBufferWrite(unittest.TestCase):
    def test_write_changes_only_char_and_preserves_style(self):
        buffer = TerminalBuffer(2, 4)
        buffer.style(0, 0, (255, 0, 0), (0, 0, 255), True)
        buffer.write("abc", 0, 0)
        self.assertEqual(buffer.mutation_count, 2)
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("a", (255, 0, 0), (0, 0, 255), True),
        )
        self.assertEqual(
            buffer.grid[0][2],
            TerminalCell("c", None, None, False),
        )
        self.assertEqual(buffer.grid[0][3], BLANK)

        first_cell = buffer.grid[0][0]
        buffer.write("X", 0, 1)
        self.assertEqual(buffer.mutation_count, 3)
        self.assertIsNot(buffer.grid[0][1], first_cell)
        self.assertEqual(
            buffer.grid[0][1],
            TerminalCell("X", None, None, False),
        )

        old_cell = buffer.grid[0][0]
        buffer.write("b", 0, 0)
        self.assertIsNot(buffer.grid[0][0], old_cell)
        self.assertEqual(old_cell.char, "a")
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("b", (255, 0, 0), (0, 0, 255), True),
        )

    def test_write_on_default_cell_keeps_default_style(self):
        buffer = TerminalBuffer(1, 3)
        buffer.write("ab", 0, 0)
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("a", None, None, False)
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("b", None, None, False)
        )
        self.assertEqual(buffer.mutation_count, 1)

    def test_write_does_not_change_neighbor_styles(self):
        buffer = TerminalBuffer(1, 4)
        buffer.style(0, 0, (1, 2, 3), None, True)
        buffer.style(0, 1, None, (4, 5, 6), False)
        buffer.write("AB", 0, 0)
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("A", (1, 2, 3), None, True)
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("B", None, (4, 5, 6), False)
        )
        self.assertEqual(buffer.mutation_count, 3)

    def test_clipping_rules_and_counter(self):
        buffer = TerminalBuffer(2, 5)
        buffer.write("abc", 0, 0)
        self.assertEqual(buffer.mutation_count, 1)

        buffer.write("XY", 0, 4)
        self.assertEqual(buffer.grid[0][4].char, "X")

        buffer.write("abc", 2, 0)
        buffer.write("abc", -1, 0)
        buffer.write("abc", 0, 5)
        buffer.write("abc", 0, 10**18)
        buffer.write("abc", -10**18, 0)
        self.assertEqual(buffer.mutation_count, 7)

        buffer.write("abcde", 1, -2)
        self.assertEqual([c.char for c in buffer.grid[1]], list("cde  "))
        self.assertEqual(buffer.mutation_count, 8)

        buffer.write("abcdefg", 1, -1)
        self.assertEqual([c.char for c in buffer.grid[1]], list("bcdef"))
        self.assertEqual(buffer.mutation_count, 9)

        buffer.write("", 0, 0)
        self.assertEqual(buffer.mutation_count, 10)

        long_text = "0123456789" * 1000
        buffer.write(long_text, 0, -9990)
        self.assertEqual(
            [c.char for c in buffer.grid[0]], list("01234")
        )
        self.assertEqual(buffer.mutation_count, 11)

    def test_control_characters_and_wide_glyphs_are_single_cells(self):
        buffer = TerminalBuffer(2, 5)
        buffer.write("a\nb\t\x1b", 0, 0)
        self.assertEqual(
            [c.char for c in buffer.grid[0]], ["a", "\n", "b", "\t", "\x1b"]
        )
        self.assertEqual(buffer.grid[1], [BLANK] * 5)

        wide = TerminalBuffer(1, 3)
        wide.write("界x", 0, 0)
        self.assertEqual([c.char for c in wide.grid[0]], ["界", "x", " "])


class TestTerminalBufferStyle(unittest.TestCase):
    def test_style_changes_only_style_and_preserves_char(self):
        buffer = TerminalBuffer(2, 2)
        buffer.write("AB", 0, 0)
        buffer.style(0, 0, (255, 0, 0), (0, 0, 255), True)
        self.assertEqual(buffer.mutation_count, 2)
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("A", (255, 0, 0), (0, 0, 255), True),
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("B", None, None, False)
        )
        self.assertEqual(buffer.grid[1][0], BLANK)

        buffer.style(0, 0, None, None, False)
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("A", None, None, False)
        )
        self.assertEqual(buffer.mutation_count, 3)

    def test_style_and_write_are_independent_in_both_orders(self):
        buffer = TerminalBuffer(1, 3)
        buffer.style(0, 0, (1, 2, 3), None, True)
        buffer.write("X", 0, 0)
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("X", (1, 2, 3), None, True)
        )

        buffer.write("Y", 0, 1)
        buffer.style(0, 1, None, (4, 5, 6), True)
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("Y", None, (4, 5, 6), True)
        )
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("X", (1, 2, 3), None, True)
        )
        self.assertEqual(buffer.mutation_count, 4)

    def test_style_accepts_boundary_values(self):
        buffer = TerminalBuffer(1, 2)
        buffer.style(0, 0, (0, 0, 0), (255, 255, 255), True)
        buffer.style(0, 1, None, None, False)
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell(" ", (0, 0, 0), (255, 255, 255), True),
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell(" ", None, None, False)
        )

    def test_style_out_of_bounds_is_noop_and_increments_once(self):
        buffer = TerminalBuffer(2, 3)
        buffer.write("AB", 0, 0)
        before = buffer.snapshot()
        before_count = buffer.mutation_count
        for row, col in (
            (-1, 0),
            (2, 0),
            (0, -1),
            (0, 3),
            (10**18, 0),
            (0, 10**18),
            (-10**18, -10**18),
        ):
            with self.subTest(row=row, col=col):
                buffer.style(row, col, (1, 2, 3), (4, 5, 6), True)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count + 1)
                before_count = buffer.mutation_count

    def test_style_validation_is_atomic(self):
        buffer = TerminalBuffer(1, 2)
        buffer.write("z", 0, 0)
        buffer.style(0, 0, (1, 2, 3), (4, 5, 6), True)
        before_grid = buffer.snapshot()
        before_count = buffer.mutation_count
        invalid_cases = (
            ("fg", (1.0, 2, 3), (4, 5, 6), False),
            ("fg", (True, 2, 3), (4, 5, 6), False),
            ("fg", (-1, 0, 0), (4, 5, 6), False),
            ("fg", (256, 0, 0), (4, 5, 6), False),
            ("fg", (1, 2), (4, 5, 6), False),
            ("fg", (1, 2, 3, 4), (4, 5, 6), False),
            ("fg", [1, 2, 3], (4, 5, 6), False),
            ("fg", "red", (4, 5, 6), False),
            ("fg", 7, (4, 5, 6), False),
            ("bg", (7, 8, 9), (4.0, 5, 6), False),
            ("bg", (7, 8, 9), (4, 5, 256), False),
            ("bg", (7, 8, 9), None, "yes"),
            ("bold", (7, 8, 9), (4, 5, 6), 1),
            ("bold", (7, 8, 9), (4, 5, 6), None),
            ("bold", (7, 8, 9), (4, 5, 6), "true"),
        )
        for field, foreground, background, bold in invalid_cases:
            with self.subTest(
                field=field,
                foreground=foreground,
                background=background,
                bold=bold,
            ):
                with self.assertRaises((ValueError, TypeError)):
                    buffer.style(0, 1, foreground, background, bold)
                self.assertEqual(buffer.grid[0][1], BLANK)
                self.assertEqual(buffer.snapshot(), before_grid)
                self.assertEqual(buffer.mutation_count, before_count)

    def test_clear_blanks_grid_styles_and_increments_once(self):
        buffer = TerminalBuffer(2, 2)
        buffer.write("ab", 0, 0)
        buffer.style(0, 0, (1, 2, 3), (4, 5, 6), True)
        old_grid = buffer.grid
        before = buffer.mutation_count

        buffer.clear()
        self.assertIsNot(buffer.grid, old_grid)
        self.assertEqual(buffer.mutation_count, before + 1)
        self.assertEqual(old_grid[0][0].char, "a")
        for row in buffer.grid:
            for cell in row:
                self.assertEqual(cell, BLANK)

        buffer.clear()
        self.assertEqual(buffer.mutation_count, before + 2)


class TestTerminalBufferSnapshot(unittest.TestCase):
    def test_snapshot_is_detached_copy_with_cells(self):
        buffer = TerminalBuffer(2, 3)
        buffer.write("ab", 0, 0)
        buffer.style(0, 0, (255, 0, 0), (0, 255, 0), True)
        snapshot = buffer.snapshot()
        self.assertIsInstance(snapshot, tuple)
        self.assertEqual(len(snapshot), 2)
        for row in snapshot:
            self.assertIsInstance(row, tuple)
            self.assertEqual(len(row), 3)
        self.assertEqual(snapshot[0][0].char, "a")
        self.assertEqual(snapshot[0][0].fg, (255, 0, 0))
        self.assertEqual(snapshot[0][0].bg, (0, 255, 0))
        self.assertIs(snapshot[0][0].bold, True)

        buffer.write("zz", 0, 0)
        buffer.grid[1][2] = TerminalCell("Q", None, None, False)
        buffer.clear()
        self.assertEqual(snapshot[0][0].char, "a")
        self.assertEqual(snapshot[1][2], BLANK)
        self.assertIsNot(snapshot, buffer.snapshot())


class TestMachineTerminalAttachment(unittest.TestCase):
    def test_machine_terminal_defaults_to_none(self):
        machine = Machine(node=None)
        self.assertIsNone(machine.terminal)

    def test_attach_terminal_and_detach(self):
        machine = Machine(node=None)
        buffer = TerminalBuffer(2, 3)
        self.assertIs(machine.attach_terminal(buffer), buffer)
        self.assertIs(machine.terminal, buffer)
        self.assertIsNone(machine.attach_terminal(None))
        self.assertIsNone(machine.terminal)

    def test_attach_terminal_rejects_non_buffer_without_changing_state(self):
        machine = Machine(node=None)
        buffer = TerminalBuffer(1, 1)
        machine.attach_terminal(buffer)
        for bad in (object(), "buffer", 3, buffer.grid):
            with self.subTest(bad=bad):
                with self.assertRaises(TypeError):
                    machine.attach_terminal(bad)
                self.assertIs(machine.terminal, buffer)

    def test_resize_terminal_swaps_in_fresh_blank_buffer(self):
        machine = Machine(node=None)
        old = TerminalBuffer(2, 3)
        old.write("A", 0, 0)
        old.style(0, 0, (1, 2, 3), (4, 5, 6), True)
        old_mutation = old.mutation_count
        machine.attach_terminal(old)

        new = machine.resize_terminal(3, 2)
        self.assertIs(machine.terminal, new)
        self.assertIsNot(new, old)
        self.assertIsInstance(new, TerminalBuffer)
        self.assertEqual((new.rows, new.cols), (3, 2))
        self.assertEqual(new.mutation_count, 0)
        for row in new.grid:
            for cell in row:
                self.assertEqual(cell, BLANK)

        self.assertEqual(old.grid[0][0].char, "A")
        old.write("B", 1, 0)
        self.assertEqual(old.mutation_count, old_mutation + 1)
        self.assertEqual(new.grid[1][0], BLANK)

    def test_resize_terminal_invalid_dimensions_keeps_old_attachment(self):
        machine = Machine(node=None)
        old = TerminalBuffer(1, 1)
        machine.attach_terminal(old)
        with self.assertRaises(ValueError):
            machine.resize_terminal(0, 4)
        self.assertIs(machine.terminal, old)

    def test_attachment_and_resize_do_not_take_machine_lock(self):
        machine = Machine(node=None)
        buffer = TerminalBuffer(1, 1)
        machine.lock.acquire()
        try:
            self.assertIs(machine.attach_terminal(buffer), buffer)
            new = machine.resize_terminal(2, 2)
            self.assertIs(machine.terminal, new)
        finally:
            machine.lock.release()

    def test_buffer_has_no_machine_lock_dependency(self):
        buffer = TerminalBuffer(2, 2)
        self.assertFalse(hasattr(buffer, "lock"))
        self.assertFalse(hasattr(buffer, "_lock"))
        self.assertFalse(hasattr(buffer, "machine"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
