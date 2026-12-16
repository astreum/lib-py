"""Recursion: ``rec`` compiles to a checked loop.

``rec`` pops four stack values (rec2, rec1, then, pred) and re-evaluates
each one. A quoted item arrives as a data chain; its re-evaluation runs the
chain's ops. See ``tests/unit/machine/operators/test_rec.py``.

The brief's two sources use ``0x`` byte literals. The machine's comparison
and arithmetic operators accept only ints and floats (``comparison.py``,
``arithmetic/sub.py``), so a byte program never reaches a truthy predicate:
the predicate and the mapping step both fail, and ``rec`` loops until the
meter limit. The differential oracle cannot run such a source. These tests
keep every item verbatim except the literal spelling: ``0x05`` becomes
``5``, ``0x00`` becomes ``0`` and ``0x01`` becomes ``1``.
"""

from unittest import TestCase

from tests.unit.accel._both import assert_both

from astreum.accel.compiler import compile_source
from astreum.accel.ir import NonConforming


class RecTests(TestCase):
    def test_countdown_matches_evaluator(self):
        assert_both("5 '(dup 0 <=) '(drop) '(1 -) 'nil rec")

    def test_rec2_replays_after_unwind(self):
        assert_both("3 '(dup 0 <=) '(dup) '(1 -) '(drop) rec")

    def test_factorial_idiom_matches_machine_test(self):
        # The machine's own factorial: rec1 grows the stack by the new
        # counter, then rec2 folds it after the predicate turns true.
        assert_both("5 '(dup 0 is_eq) '(drop 1) '(dup 1 -) '(swap *) rec")

    def test_literal_unwind_replays_after_unwind(self):
        # rec2 is a literal, not a quote. It re-pushes once per unwind.
        assert_both("5 '(dup 0 <=) '(drop) '(1 -) 99 rec")

    def test_blocked_operator_in_then_aborts_on_both_paths(self):
        # `println` is blocked in auth mode. Both paths must raise and agree
        # on the charge spent before the abort.
        assert_both("5 '(dup 0 <=) '(println) '(1 -) 'nil rec")

    def test_predicate_must_leave_one_value(self):
        # `'nil` is a quote of NIL; its re-evaluation pushes nothing.
        with self.assertRaisesRegex(
            NonConforming, r"rec pred must leave one value: got \+0"
        ):
            compile_source("(5 'nil '(drop) '(1 -) 'nil rec)")

    def test_non_quote_operand_does_not_compile(self):
        # The unbound name `x` is not a quoted chain or a literal.
        with self.assertRaisesRegex(
            NonConforming, r"rec operand is not a quoted chain or literal"
        ):
            compile_source("(5 '(dup 0 <=) '(drop) '(1 -) x rec)")

    def test_fewer_than_four_operands_does_not_compile(self):
        with self.assertRaisesRegex(
            NonConforming, r"rec needs four quoted-chain or literal operands"
        ):
            compile_source("('(p) '(t) '(r1) rec)")
