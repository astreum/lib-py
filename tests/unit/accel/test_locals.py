"""Locals parity: ``def`` and bound reads on both paths.

The machine binds a name with the quote shorthand: ``42 'x def`` binds ``x``
to 42 (see ``tests/unit/machine/operators/test_def.py``). ``'(x)`` quotes the
one-item chain ``(x)`` instead of the symbol ``x``, so its ``def`` takes the
evaluator's ``def of link`` error path. The brief's five sources use
``'(x)``; ``assert_both`` is differential, so they pin that error path. The
tests after them use ``'x`` and exercise the binding path itself.
"""

from unittest import TestCase

from tests.unit.accel._both import assert_both


class LocalsTests(TestCase):
    def test_def_pops_and_read_matches_evaluator(self):
        # `'(x)` pushes the one-item chain, so `def` fails on a link and the
        # trailing `x` is unbound: the top is the unbound marker.
        assert_both("0x03 '(x) def x")

    def test_def_then_drop_returns_nil_like_evaluator(self):
        assert_both("0x03 '(x) def x drop")

    def test_redefining_a_name_preserves_first_binding(self):
        # Both defs fail on the quoted chain, so `x` stays unbound.
        assert_both("0x01 '(x) def 0x02 '(x) def x")

    def test_unquoted_name_is_def_of_link(self):
        assert_both("0x03 x def")

    def test_unbound_symbol_pushes_nil_marker(self):
        assert_both("nope")

    def test_quoted_symbol_binds_and_reads(self):
        assert_both("0x03 'x def x")

    def test_bound_read_then_drop_returns_nil(self):
        assert_both("0x03 'x def x drop")

    def test_duplicate_def_keeps_first_binding(self):
        assert_both("0x01 'x def 0x02 'x def x")

    def test_two_locals_use_separate_slots(self):
        assert_both("1 'x def 2 'y def y x -")

    def test_def_underflow_leaves_stack_and_continues(self):
        # `def` sees fewer than two items. The evaluator raises before it
        # pops anything, charges 1 and pushes NIL, so the lone item stays.
        # The IR path's def_fail must match that stack and charge. `def`
        # alone covers the empty stack, `0x03 def` the one-item stack.
        assert_both("def")
        assert_both("0x03 def")
