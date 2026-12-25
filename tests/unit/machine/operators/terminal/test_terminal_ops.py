import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine import OpError, parse, tokenize
from astreum.machine.main import Machine
from astreum.machine.operators.main import (
    AUTH_BLOCKED_OPERATORS,
    DETERMINISTIC_BLOCKED_OPERATORS,
    OPERATOR_LIST,
    TERMINAL_OPERATORS,
    apply_operator,
)
from astreum.machine.operators.terminal.clear import handle_stack_clear
from astreum.machine.operators.terminal.size import handle_stack_size
from astreum.machine.operators.terminal.style import handle_stack_style
from astreum.machine.operators.terminal.write import handle_stack_write
from astreum.machine.terminal import TerminalBuffer, TerminalCell
from astreum.expression import (
    NIL,
    bytes_,
    fp32_,
    fp64_,
    get_expr_builtin_tag,
    get_expr_tag,
    int_,
    link,
    str_,
    symbol,
)


BLANK = TerminalCell(" ", None, None, False)


def _parse(source):
    expr, _ = parse(tokenize(source))
    return expr


def _run(machine, source):
    return machine.run(expr=_parse(source))


def _is_nil(expr):
    return (
        get_expr_builtin_tag(expr) == "link"
        and expr.head is None
        and expr.tail is None
    )


def _attached(mode="dynamic", rows=2, cols=4):
    machine = Machine(node=None, mode=mode)
    buffer = TerminalBuffer(rows, cols)
    machine.attach_terminal(buffer)
    return machine, buffer


def _style_stack(row, col, foreground=NIL, background=NIL, bold=None):
    if bold is None:
        bold = int_(0)
    return [row, col, foreground, background, bold]


class TestTerminalRegistration(unittest.TestCase):
    def test_four_operators_registered_without_variants(self):
        self.assertEqual(
            TERMINAL_OPERATORS,
            (
                "terminal.size",
                "terminal.clear",
                "terminal.write",
                "terminal.style",
            ),
        )
        self.assertEqual(len(TERMINAL_OPERATORS), 4)
        for name in TERMINAL_OPERATORS:
            with self.subTest(name=name):
                self.assertIn(name, OPERATOR_LIST)
                self.assertIn(name, DETERMINISTIC_BLOCKED_OPERATORS)
                self.assertIn(name, AUTH_BLOCKED_OPERATORS)
                variant = f"{name}?"
                self.assertNotIn(variant, OPERATOR_LIST)
                self.assertNotIn(variant, DETERMINISTIC_BLOCKED_OPERATORS)
                self.assertNotIn(variant, AUTH_BLOCKED_OPERATORS)

    def test_dynamic_dispatch_reaches_each_operator(self):
        machine, buffer = _attached(rows=2, cols=3)
        result = _run(machine, "(terminal.size)")
        self.assertEqual(result.head.value, 2)
        self.assertEqual(result.tail.value, 3)

        _run(machine, '(0 1 "hi" terminal.write)')
        self.assertEqual(buffer.grid[0][1].char, "h")
        self.assertEqual(buffer.grid[0][2].char, "i")

        _run(machine, "(0 1 0x010203 0x040506 1 terminal.style)")
        self.assertEqual(
            buffer.grid[0][1],
            TerminalCell("h", (1, 2, 3), (4, 5, 6), True),
        )
        self.assertEqual(buffer.grid[0][2].char, "i")

        _run(machine, "(terminal.clear)")
        self.assertEqual(buffer.grid[0][1], BLANK)
        self.assertEqual(buffer.mutation_count, 3)


class TestTerminalDeterministicMode(unittest.TestCase):
    def test_blocked_ops_push_nil_keep_operands_and_do_not_mutate(self):
        machine, buffer = _attached(mode="deterministic")
        machine.meter.limit = 0
        buffer.write("A", 0, 0)
        buffer.style(0, 0, (1, 2, 3), (4, 5, 6), True)
        before_grid = buffer.snapshot()
        before_count = buffer.mutation_count

        cases = (
            ("terminal.size", []),
            ("terminal.clear", []),
            ("terminal.write", [int_(0), int_(0), str_("abc")]),
            (
                "terminal.style",
                [
                    int_(0),
                    int_(0),
                    bytes_(b"\x01\x02\x03"),
                    bytes_(b"\x04\x05\x06"),
                    int_(1),
                ],
            ),
        )
        for name, operands in cases:
            with self.subTest(name=name):
                stack = list(operands)
                original_ids = [id(item) for item in stack]
                result_stack = apply_operator(machine, symbol(name), stack, None)
                self.assertIs(result_stack, stack)
                self.assertEqual([id(item) for item in stack[:-1]], original_ids)
                self.assertEqual(len(stack), len(operands) + 1)
                self.assertIs(stack[-1], NIL)
                self.assertEqual(buffer.snapshot(), before_grid)
                self.assertEqual(buffer.mutation_count, before_count)
        self.assertEqual(machine.meter.eval, 0)

    def test_deterministic_run_keeps_operands_below_nil(self):
        machine, buffer = _attached(mode="deterministic")
        self.assertIs(_run(machine, "(42 terminal.size drop)").value, 42)
        self.assertIs(_run(machine, "(5 terminal.clear drop)").value, 5)
        self.assertIs(
            _run(machine, '(0 0 7 terminal.write drop)').value, 7
        )
        self.assertIs(
            _run(machine, "(0 1 () () 8 terminal.style drop)").value, 8
        )
        for row in buffer.grid:
            for cell in row:
                self.assertEqual(cell, BLANK)
        self.assertEqual(buffer.mutation_count, 0)


class TestTerminalAuthMode(unittest.TestCase):
    def test_each_terminal_op_is_auth_blocked_without_mutation(self):
        machine, buffer = _attached(mode="auth")
        buffer.write("A", 0, 0)
        buffer.style(0, 0, (1, 2, 3), (4, 5, 6), True)
        before_grid = buffer.snapshot()
        before_count = buffer.mutation_count
        sources = {
            "terminal.size": "(terminal.size)",
            "terminal.clear": "(terminal.clear)",
            "terminal.write": '(0 0 "abc" terminal.write)',
            "terminal.style": "(0 0 0x010203 0x040506 1 terminal.style)",
        }
        for name, source in sources.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    RuntimeError, f"auth: operator blocked: {name}"
                ):
                    _run(machine, source)
                self.assertEqual(buffer.snapshot(), before_grid)
                self.assertEqual(buffer.mutation_count, before_count)


class TestTerminalNoBuffer(unittest.TestCase):
    def test_handlers_consume_declared_args_and_push_nil(self):
        cases = (
            ("terminal.size", [int_(5)], handle_stack_size, True),
            ("terminal.clear", [int_(5)], handle_stack_clear, True),
            (
                "terminal.write",
                [int_(42), NIL, str_("bad")],
                handle_stack_write,
                False,
            ),
            (
                "terminal.write",
                [int_(0), int_(0), str_("hello")],
                handle_stack_write,
                False,
            ),
            (
                "terminal.style",
                [
                    str_("bad"),
                    NIL,
                    int_(1),
                    symbol("anything"),
                    str_("bold"),
                ],
                handle_stack_style,
                False,
            ),
            (
                "terminal.style",
                [int_(0), int_(0), NIL, NIL, int_(1)],
                handle_stack_style,
                False,
            ),
        )
        for name, operands, handler, keeps_operands in cases:
            with self.subTest(name=name, operands=operands):
                machine = Machine(node=None, meter_limit=0)
                stack = list(operands)
                result = handler(machine, stack, None)
                self.assertIs(result, stack)
                expected_prefix = operands if keeps_operands else []
                self.assertEqual(len(stack), len(expected_prefix) + 1)
                for got, want in zip(stack, expected_prefix):
                    self.assertIs(got, want)
                self.assertIs(stack[-1], NIL)
                self.assertEqual(machine.meter.eval, 0)
                self.assertIsNone(machine.terminal)

    def test_dynamic_no_buffer_each_op_pushes_nil(self):
        machine = Machine(node=None)
        for source in (
            "(terminal.size)",
            "(terminal.clear)",
            '(0 0 "abc" terminal.write)',
            "(0 0 () () 0 terminal.style)",
        ):
            with self.subTest(source=source):
                self.assertTrue(_is_nil(_run(machine, source)))
        self.assertIsNone(machine.terminal)

    def test_no_buffer_large_text_is_unmetered(self):
        machine = Machine(node=None, meter_limit=0)
        stack = [int_(0), int_(0), str_("x" * 1000)]
        handle_stack_write(machine, stack, None)
        self.assertEqual(machine.meter.eval, 0)
        self.assertEqual(stack, [NIL])


class TestTerminalSizeOperator(unittest.TestCase):
    def test_size_returns_rows_and_cols_link(self):
        machine = Machine(node=None)
        buffer = TerminalBuffer(5, 9)
        machine.attach_terminal(buffer)
        result = _run(machine, "(terminal.size)")
        self.assertEqual(get_expr_tag(result), "link")
        self.assertEqual(get_expr_tag(result.head), "int")
        self.assertEqual(get_expr_tag(result.tail), "int")
        self.assertEqual(result.head.value, 5)
        self.assertEqual(result.tail.value, 9)
        self.assertEqual(buffer.mutation_count, 0)

    def test_size_reads_new_attachment_after_resize(self):
        machine = Machine(node=None)
        machine.attach_terminal(TerminalBuffer(5, 9))
        _run(machine, "(terminal.size)")
        machine.resize_terminal(2, 3)
        result = _run(machine, "(terminal.size)")
        self.assertEqual(result.head.value, 2)
        self.assertEqual(result.tail.value, 3)


class TestTerminalWriteOperator(unittest.TestCase):
    def test_write_absolute_placement_and_void(self):
        machine, buffer = _attached(rows=3, cols=5)
        result = _run(machine, '(7 0 1 "abc" terminal.write)')
        self.assertEqual(get_expr_tag(result), "int")
        self.assertEqual(result.value, 7)
        self.assertEqual(
            [cell.char for cell in buffer.grid[0]],
            [" ", "a", "b", "c", " "],
        )
        for col in (1, 2, 3):
            self.assertEqual(
                buffer.grid[0][col],
                TerminalCell("abc"[col - 1], None, None, False),
            )
        self.assertEqual(buffer.grid[0][0], BLANK)
        self.assertEqual(buffer.grid[0][4], BLANK)
        self.assertEqual(buffer.mutation_count, 1)

    def test_write_changes_only_chars_and_preserves_existing_styles(self):
        machine, buffer = _attached(rows=2, cols=4)
        _run(machine, "(0 0 0x010203 () 1 terminal.style)")
        _run(machine, "(0 1 () 0x040506 0 terminal.style)")
        _run(machine, '(0 0 "ab" terminal.write)')
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("a", (1, 2, 3), None, True)
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("b", None, (4, 5, 6), False)
        )
        self.assertEqual(buffer.grid[0][2], BLANK)
        self.assertEqual(buffer.mutation_count, 3)

        _run(machine, '(0 1 "X" terminal.write)')
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("X", None, (4, 5, 6), False)
        )
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("a", (1, 2, 3), None, True)
        )
        self.assertEqual(buffer.mutation_count, 4)

    def test_write_clipping_and_counter(self):
        machine, buffer = _attached(rows=2, cols=5)
        _run(machine, '(0 0 "abc" terminal.write)')
        _run(machine, '(0 4 "XY" terminal.write)')
        _run(machine, '(2 0 "abc" terminal.write)')
        _run(machine, '(-1 0 "abc" terminal.write)')
        _run(machine, '(0 5 "abc" terminal.write)')
        _run(machine, '(0 1000000000000000000 "abc" terminal.write)')
        _run(machine, '(-1000000000000000000 0 "abc" terminal.write)')
        _run(machine, '(1 -2 "abcde" terminal.write)')
        _run(machine, '(1 -1 "abcdefg" terminal.write)')
        _run(machine, '(0 0 "" terminal.write)')

        self.assertEqual(
            [cell.char for cell in buffer.grid[0]],
            ["a", "b", "c", " ", "X"],
        )
        self.assertEqual(
            [cell.char for cell in buffer.grid[1]],
            ["b", "c", "d", "e", "f"],
        )
        self.assertEqual(buffer.mutation_count, 10)

    def test_write_str_bytes_utf8_control_and_wide_cells(self):
        machine, buffer = _attached(rows=3, cols=5)
        handle_stack_write(
            machine,
            [int_(0), int_(0), str_("a\nb\t\x1b")],
            None,
        )
        self.assertEqual(
            [cell.char for cell in buffer.grid[0]],
            ["a", "\n", "b", "\t", "\x1b"],
        )
        self.assertEqual(buffer.grid[1], [BLANK] * 5)

        handle_stack_write(
            machine,
            [int_(1), int_(0), bytes_("hé".encode("utf-8"))],
            None,
        )
        self.assertEqual(buffer.grid[1][0].char, "h")
        self.assertEqual(buffer.grid[1][1].char, "é")

        handle_stack_write(
            machine,
            [int_(2), int_(0), str_("界x")],
            None,
        )
        self.assertEqual(buffer.grid[2][0].char, "界")
        self.assertEqual(buffer.grid[2][1].char, "x")
        self.assertEqual(buffer.mutation_count, 3)

    def test_write_accepts_bytes_literal_dynamic(self):
        machine, buffer = _attached(rows=1, cols=4)
        result = _run(machine, "(0 1 0x616263 terminal.write)")
        self.assertIs(result, NIL)
        self.assertEqual(
            [cell.char for cell in buffer.grid[0]], [" ", "a", "b", "c"]
        )

    def test_write_invalid_utf8_bytes_raises_op_error_without_mutation(self):
        machine, buffer = _attached()
        before = buffer.snapshot()
        stack = [int_(0), int_(0), bytes_(b"\xff\xfe")]
        with self.assertRaisesRegex(OpError, "terminal.write: bytes are not valid UTF-8"):
            handle_stack_write(machine, stack, None)
        self.assertEqual(buffer.snapshot(), before)
        self.assertEqual(buffer.mutation_count, 0)
        self.assertEqual(stack, [])

        result = _run(machine, "(0 0 0xfffe terminal.write)")
        self.assertIs(result, NIL)
        self.assertEqual(buffer.snapshot(), before)
        self.assertEqual(buffer.mutation_count, 0)

    def test_write_wrong_text_tag_raises_op_error_without_mutation(self):
        for text in (
            int_(42),
            symbol("x"),
            NIL,
            link(int_(1), NIL),
        ):
            with self.subTest(text=text):
                machine, buffer = _attached()
                before = buffer.snapshot()
                with self.assertRaisesRegex(
                    OpError, "terminal.write: text must be str or bytes"
                ):
                    handle_stack_write(
                        machine, [int_(0), int_(0), text], None
                    )
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, 0)

        machine, buffer = _attached()
        before = buffer.snapshot()
        for source in (
            "(0 0 42 terminal.write)",
            "(0 0 'x terminal.write)",
            "(0 0 () terminal.write)",
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, 0)

    def test_write_wrong_coordinate_tags_raise_op_error_without_mutation(self):
        bad_values = (str_("1"), bytes_(b"\x01"), NIL)
        machine, buffer = _attached()
        before = buffer.snapshot()
        for bad in bad_values:
            with self.subTest(axis="row", bad=bad):
                with self.assertRaises(OpError):
                    handle_stack_write(
                        machine, [bad, int_(0), str_("x")], None
                    )
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, 0)
            with self.subTest(axis="col", bad=bad):
                with self.assertRaises(OpError):
                    handle_stack_write(
                        machine, [int_(0), bad, str_("x")], None
                    )
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, 0)

        for source in (
            '("bad" 0 "x" terminal.write)',
            '(0 0x01 "x" terminal.write)',
            '(() 0 "x" terminal.write)',
            '(0 () "x" terminal.write)',
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, 0)

    def test_write_underflow_follows_nil_convention(self):
        machine, buffer = _attached()
        for source in (
            "(terminal.write)",
            '("x" terminal.write)',
            '(0 0 terminal.write)',
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.mutation_count, 0)

    def test_long_text_clips_without_fetching_out_of_range_characters(self):
        class _CountingStr(str):
            def __new__(cls, value):
                obj = super().__new__(cls, value)
                obj.accesses = 0
                return obj

            def __getitem__(self, key):
                if isinstance(key, int):
                    self.accesses += 1
                return super().__getitem__(key)

        counting = _CountingStr("0123456789" * 1000)
        machine, buffer = _attached(rows=2, cols=4)
        result = handle_stack_write(
            machine, [int_(0), int_(-9996), str_(counting)], None
        )
        self.assertEqual(result, [])
        self.assertEqual(counting.accesses, 4)
        self.assertEqual(
            [cell.char for cell in buffer.grid[0]], list("6789")
        )
        self.assertEqual(buffer.mutation_count, 1)


class TestTerminalStyleOperator(unittest.TestCase):
    def test_style_stack_order_updates_only_target_cell_style(self):
        machine, buffer = _attached(rows=2, cols=4)
        _run(machine, '(0 0 "AB" terminal.write)')
        result = _run(machine, "(0 0 0xff0000 0x00ff00 1 terminal.style)")
        self.assertIs(result, NIL)
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("A", (255, 0, 0), (0, 255, 0), True),
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("B", None, None, False)
        )
        self.assertEqual(buffer.grid[1][0], BLANK)
        self.assertEqual(buffer.mutation_count, 2)

        _run(machine, '(1 2 "Z" terminal.write)')
        stack = _style_stack(
            int_(1),
            int_(2),
            bytes_(b"\x01\x02\x03"),
            bytes_(b"\x04\x05\x06"),
            int_(1),
        )
        result_stack = handle_stack_style(machine, stack, None)
        self.assertIs(result_stack, stack)
        self.assertEqual(result_stack, [])
        self.assertEqual(
            buffer.grid[1][2],
            TerminalCell("Z", (1, 2, 3), (4, 5, 6), True),
        )
        self.assertEqual(buffer.mutation_count, 4)

    def test_style_before_and_after_write_are_separate(self):
        machine, buffer = _attached(rows=1, cols=4)
        _run(machine, "(0 0 0xff0000 () 1 terminal.style)")
        _run(machine, '(0 0 "AB" terminal.write)')
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("A", (255, 0, 0), None, True),
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("B", None, None, False)
        )

        _run(machine, "(0 1 () 0x0000ff 1 terminal.style)")
        self.assertEqual(
            buffer.grid[0][1],
            TerminalCell("B", None, (0, 0, 255), True),
        )
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("A", (255, 0, 0), None, True),
        )
        self.assertEqual(buffer.mutation_count, 3)

    def test_style_nil_and_boundary_rgb_values(self):
        machine, buffer = _attached()
        _run(machine, '(0 0 "AB" terminal.write)')
        stack = _style_stack(
            int_(0),
            int_(0),
            bytes_(b"\x00\x00\x00"),
            bytes_(b"\xff\xff\xff"),
            int_(1),
        )
        result = handle_stack_style(machine, stack, None)
        self.assertIs(result, stack)
        self.assertEqual(result, [])
        self.assertEqual(
            buffer.grid[0][0],
            TerminalCell("A", (0, 0, 0), (255, 255, 255), True),
        )

        handle_stack_style(
            machine,
            _style_stack(int_(0), int_(1), NIL, NIL, int_(0)),
            None,
        )
        self.assertEqual(
            buffer.grid[0][1],
            TerminalCell("B", None, None, False),
        )
        self.assertEqual(buffer.mutation_count, 3)

    def test_style_bold_accepts_any_expression_via_truthiness(self):
        falsy = (
            NIL,
            int_(0),
            fp64_(0.0),
            fp32_(0.0),
            bytes_(b""),
            bytes_(b"\x00"),
            bytes_(b"\x00\x00"),
            link(str_("x"), symbol("err")),
            link(str_("not found"), symbol("none")),
        )
        truthy = (
            bytes_(b"\x01"),
            bytes_(b"\x00\x01"),
            int_(1),
            fp64_(1.5),
            fp32_(-1.0),
            link(int_(42), NIL),
            str_("hi"),
            symbol("foo"),
        )
        for expr in falsy:
            with self.subTest(expr=expr, truthy=False):
                machine, buffer = _attached()
                _run(machine, '(0 0 "F" terminal.write)')
                stack = _style_stack(
                    int_(0), int_(0), NIL, NIL, expr
                )
                handle_stack_style(machine, stack, None)
                self.assertEqual(
                    buffer.grid[0][0],
                    TerminalCell("F", None, None, False),
                )
                self.assertEqual(stack, [])
                self.assertEqual(buffer.mutation_count, 2)
        for expr in truthy:
            with self.subTest(expr=expr, truthy=True):
                machine, buffer = _attached()
                _run(machine, '(0 0 "T" terminal.write)')
                stack = _style_stack(
                    int_(0), int_(0), NIL, NIL, expr
                )
                handle_stack_style(machine, stack, None)
                self.assertEqual(
                    buffer.grid[0][0],
                    TerminalCell("T", None, None, True),
                )
                self.assertEqual(stack, [])
                self.assertEqual(buffer.mutation_count, 2)

    def test_invalid_colors_raise_and_leave_cell_and_counter_unchanged(self):
        bad_colors = (
            str_("#ff0000"),
            str_("#rgb"),
            bytes_(b""),
            bytes_(b"\x01"),
            bytes_(b"\x01\x02"),
            bytes_(b"\x01\x02\x03\x04"),
            int_(1),
            fp64_(1.5),
            symbol("red"),
            link(int_(1), NIL),
        )
        valid_foreground = bytes_(b"\x01\x02\x03")
        valid_background = bytes_(b"\x04\x05\x06")
        for bad in bad_colors:
            with self.subTest(side="fg", bad=bad):
                machine, buffer = _attached()
                _run(machine, '(0 0 "AB" terminal.write)')
                _run(machine, "(0 0 0x070809 0x0a0b0c 1 terminal.style)")
                before = buffer.snapshot()
                before_count = buffer.mutation_count
                stack = _style_stack(
                    int_(0), int_(0), bad, valid_background, int_(1)
                )
                with self.assertRaisesRegex(
                    OpError, "^terminal.style: invalid color$"
                ):
                    handle_stack_style(machine, stack, None)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)
                self.assertEqual(stack, [])

            with self.subTest(side="bg", bad=bad):
                machine, buffer = _attached()
                _run(machine, '(0 0 "AB" terminal.write)')
                _run(machine, "(0 0 0x070809 0x0a0b0c 1 terminal.style)")
                before = buffer.snapshot()
                before_count = buffer.mutation_count
                stack = _style_stack(
                    int_(0), int_(0), valid_foreground, bad, int_(1)
                )
                with self.assertRaisesRegex(
                    OpError, "^terminal.style: invalid color$"
                ):
                    handle_stack_style(machine, stack, None)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)
                self.assertEqual(stack, [])

    def test_invalid_color_becomes_nil_under_dynamic_evaluation(self):
        machine, buffer = _attached()
        _run(machine, '(0 0 "AB" terminal.write)')
        _run(machine, "(0 0 0x070809 0x0a0b0c 1 terminal.style)")
        before = buffer.snapshot()
        before_count = buffer.mutation_count
        for source in (
            '(0 0 "#ff0000" () 1 terminal.style)',
            '(0 0 () "#rgb" 1 terminal.style)',
            "(0 0 0x0102 () 1 terminal.style)",
            "(0 0 42 () 1 terminal.style)",
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)

    def test_style_out_of_bounds_is_noop_and_increments_once(self):
        machine, buffer = _attached(rows=2, cols=4)
        _run(machine, '(0 0 "AB" terminal.write)')
        _run(machine, "(0 0 0x010203 () 1 terminal.style)")
        before = buffer.snapshot()
        before_count = buffer.mutation_count
        for source in (
            "(-1 0 () () 1 terminal.style)",
            "(2 0 () () 1 terminal.style)",
            "(0 -1 () () 1 terminal.style)",
            "(0 4 () () 1 terminal.style)",
            "(1000000000000000000 0 () () 1 terminal.style)",
            "(0 -1000000000000000000 () () 1 terminal.style)",
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count + 1)
                before_count = buffer.mutation_count

    def test_nil_style_restores_default_style_and_preserves_char(self):
        machine, buffer = _attached()
        _run(machine, '(0 0 "A" terminal.write)')
        _run(machine, "(0 0 0x010203 0x040506 1 terminal.style)")
        before = buffer.mutation_count
        result = _run(machine, "(0 0 () () 0 terminal.style)")
        self.assertIs(result, NIL)
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("A", None, None, False)
        )
        self.assertEqual(buffer.mutation_count, before + 1)

    def test_invalid_row_and_col_raise_without_mutation(self):
        machine, buffer = _attached()
        _run(machine, '(0 0 "A" terminal.write)')
        before = buffer.snapshot()
        before_count = buffer.mutation_count
        bad_values = (str_("1"), bytes_(b"\x01"), NIL, symbol("x"))
        for bad in bad_values:
            with self.subTest(axis="row", bad=bad):
                with self.assertRaises(OpError):
                    handle_stack_style(
                        machine,
                        _style_stack(bad, int_(0)),
                        None,
                    )
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)
            with self.subTest(axis="col", bad=bad):
                with self.assertRaises(OpError):
                    handle_stack_style(
                        machine,
                        _style_stack(int_(0), bad),
                        None,
                    )
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)

        for source in (
            '("bad" 0 () () 0 terminal.style)',
            "(0 () () () 0 terminal.style)",
            "(0 0x01 () () 0 terminal.style)",
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.snapshot(), before)
                self.assertEqual(buffer.mutation_count, before_count)

    def test_style_underflow_follows_nil_convention(self):
        machine, buffer = _attached()
        for source in (
            "(terminal.style)",
            "(0 terminal.style)",
            "(0 0 terminal.style)",
            "(0 0 () terminal.style)",
            "(0 0 () () terminal.style)",
        ):
            with self.subTest(source=source):
                self.assertIs(_run(machine, source), NIL)
                self.assertEqual(buffer.mutation_count, 0)

    def test_clear_blanks_grid_and_clears_all_styles(self):
        machine, buffer = _attached(rows=2, cols=2)
        _run(machine, '(0 0 "ab" terminal.write)')
        _run(machine, "(0 0 0x010203 0x040506 1 terminal.style)")
        before = buffer.mutation_count
        result = _run(machine, "(terminal.clear)")
        self.assertIs(result, NIL)
        self.assertEqual(buffer.mutation_count, before + 1)
        for row in buffer.grid:
            self.assertEqual(row, [BLANK, BLANK])
        _run(machine, "(terminal.clear)")
        self.assertEqual(buffer.mutation_count, before + 2)
        _run(machine, '(0 0 "C" terminal.write)')
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("C", None, None, False)
        )

    def test_write_style_and_clear_are_void(self):
        machine, buffer = _attached()
        self.assertEqual(_run(machine, '(5 0 0 "a" terminal.write)').value, 5)
        self.assertEqual(
            _run(machine, "(6 0 0 () () 0 terminal.style)").value, 6
        )
        self.assertEqual(_run(machine, "(7 terminal.clear)").value, 7)


class TestTerminalMutationCounter(unittest.TestCase):
    def test_counter_rules_across_success_and_failure(self):
        machine, buffer = _attached(rows=2, cols=3)
        self.assertEqual(buffer.mutation_count, 0)
        _run(machine, '(0 0 "a" terminal.write)')
        self.assertEqual(buffer.mutation_count, 1)
        _run(machine, '(99 0 "x" terminal.write)')
        self.assertEqual(buffer.mutation_count, 2)
        _run(machine, '(0 0 "" terminal.write)')
        self.assertEqual(buffer.mutation_count, 3)
        _run(machine, "(terminal.clear)")
        self.assertEqual(buffer.mutation_count, 4)
        _run(machine, "(terminal.clear)")
        self.assertEqual(buffer.mutation_count, 5)
        _run(machine, '(0 0 "#ff0000" () 1 terminal.style)')
        self.assertEqual(buffer.mutation_count, 5)
        _run(machine, "(99 0 () () 0 terminal.style)")
        self.assertEqual(buffer.mutation_count, 6)
        _run(machine, "(0 0 0x0102 () 1 terminal.style)")
        self.assertEqual(buffer.mutation_count, 6)
        _run(machine, '("bad" 0 "x" terminal.write)')
        self.assertEqual(buffer.mutation_count, 6)
        _run(machine, "(0 0 42 terminal.write)")
        self.assertEqual(buffer.mutation_count, 6)
        _run(machine, '("bad" 0 () () 0 terminal.style)')
        self.assertEqual(buffer.mutation_count, 6)
        _run(machine, '(1 2 "b" terminal.write)')
        self.assertEqual(buffer.mutation_count, 7)
        _run(machine, "(0 0 () () 1 terminal.style)")
        self.assertEqual(buffer.mutation_count, 8)


class TestTerminalShadowing(unittest.TestCase):
    def test_dynamic_def_shadows_each_reserved_name(self):
        for name in TERMINAL_OPERATORS:
            with self.subTest(name=name):
                machine, buffer = _attached()
                result = _run(machine, f"(42 '{name} def {name})")
                self.assertEqual(get_expr_tag(result), "int")
                self.assertEqual(result.value, 42)
                self.assertEqual(buffer.mutation_count, 0)

    def test_dynamic_def_bound_to_program_executes_that_program(self):
        for name in TERMINAL_OPERATORS:
            with self.subTest(name=name):
                machine, buffer = _attached()
                result = _run(
                    machine, f"('(7 8 +) '{name} def {name})"
                )
                self.assertEqual(get_expr_tag(result), "int")
                self.assertEqual(result.value, 15)
                self.assertEqual(buffer.mutation_count, 0)

    def test_deterministic_mode_pins_operator_dispatch(self):
        sources = {
            "terminal.size": "(99 'terminal.size def terminal.size)",
            "terminal.clear": "(99 'terminal.clear def terminal.clear)",
            "terminal.write": '(99 \'terminal.write def 0 0 "x" terminal.write)',
            "terminal.style": "(99 'terminal.style def 0 0 () () 0 terminal.style)",
        }
        for name, source in sources.items():
            with self.subTest(name=name):
                machine, buffer = _attached(mode="deterministic")
                result = _run(machine, source)
                self.assertTrue(_is_nil(result))
                self.assertEqual(buffer.mutation_count, 0)


class _ExplodingMeter:
    def __init__(self):
        self.calls = 0

    def charge_bytes(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("terminal operator attempted meter charge")


class TestTerminalUnmetered(unittest.TestCase):
    def test_handlers_mutate_with_exhausted_meter(self):
        machine = Machine(node=None, meter_limit=0)
        buffer = TerminalBuffer(2, 4)
        machine.attach_terminal(buffer)

        size_stack = handle_stack_size(machine, [], None)
        self.assertEqual(size_stack[-1].head.value, 2)
        self.assertEqual(size_stack[-1].tail.value, 4)

        handle_stack_write(
            machine,
            [int_(0), int_(0), str_("ab")],
            None,
        )
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("a", None, None, False)
        )
        self.assertEqual(
            buffer.grid[0][1], TerminalCell("b", None, None, False)
        )
        self.assertEqual(buffer.mutation_count, 1)

        handle_stack_style(
            machine,
            _style_stack(
                int_(0),
                int_(0),
                bytes_(b"\x01\x02\x03"),
                NIL,
                int_(1),
            ),
            None,
        )
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("a", (1, 2, 3), None, True)
        )
        self.assertEqual(buffer.mutation_count, 2)

        handle_stack_clear(machine, [], None)
        self.assertEqual(buffer.grid[0][0], BLANK)
        self.assertEqual(buffer.mutation_count, 3)
        self.assertEqual(machine.meter.eval, 0)
        self.assertEqual(machine.meter.storage, 0)
        self.assertEqual(machine.meter.total, 0)

    def test_terminal_ops_never_call_charge_bytes(self):
        cases = (
            ("terminal.size", [], handle_stack_size),
            ("terminal.clear", [], handle_stack_clear),
            (
                "terminal.write",
                [int_(0), int_(0), str_("abc")],
                handle_stack_write,
            ),
            (
                "terminal.style",
                _style_stack(
                    int_(0),
                    int_(0),
                    NIL,
                    NIL,
                    int_(1),
                ),
                handle_stack_style,
            ),
        )
        for name, operands, handler in cases:
            with self.subTest(mode="dynamic", name=name):
                machine, buffer = _attached()
                meter = _ExplodingMeter()
                machine.meter = meter
                handler(machine, list(operands), None)
                self.assertEqual(meter.calls, 0)
            with self.subTest(mode="deterministic", name=name):
                machine, buffer = _attached(mode="deterministic")
                meter = _ExplodingMeter()
                machine.meter = meter
                stack = list(operands)
                result = apply_operator(machine, symbol(name), stack, None)
                self.assertIs(result, stack)
                self.assertEqual(len(stack), len(operands) + 1)
                self.assertIs(stack[-1], NIL)
                self.assertEqual(meter.calls, 0)
                self.assertEqual(buffer.mutation_count, 0)

    def test_dynamic_clear_size_write_and_style_work_with_exhausted_meter(self):
        machine = Machine(node=None, meter_limit=0)
        buffer = TerminalBuffer(2, 3)
        machine.attach_terminal(buffer)
        self.assertTrue(_is_nil(_run(machine, "(terminal.clear)")))
        self.assertEqual(buffer.mutation_count, 1)
        result = _run(machine, "(terminal.size)")
        self.assertEqual(result.head.value, 2)
        self.assertEqual(result.tail.value, 3)

        style_stack = _style_stack(
            int_(0),
            int_(0),
            bytes_(b"\x01\x02\x03"),
            NIL,
            int_(1),
        )
        result_stack = apply_operator(
            machine, symbol("terminal.style"), style_stack, None
        )
        self.assertIs(result_stack, style_stack)
        self.assertEqual(style_stack, [])
        self.assertEqual(buffer.mutation_count, 2)

        write_stack = [int_(0), int_(0), str_("z")]
        result_stack = apply_operator(
            machine, symbol("terminal.write"), write_stack, None
        )
        self.assertIs(result_stack, write_stack)
        self.assertEqual(write_stack, [])
        self.assertEqual(
            buffer.grid[0][0], TerminalCell("z", (1, 2, 3), None, True)
        )
        self.assertEqual(buffer.mutation_count, 3)
        self.assertEqual(machine.meter.total, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
