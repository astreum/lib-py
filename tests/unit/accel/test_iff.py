"""Branches: ``if`` compiles to ``iff`` with join checks.

``if`` pops three stack values (else, then, cond) and re-evaluates the
chosen ones. A quoted item arrives as a data chain; its re-evaluation runs
the chain's ops. See ``tests/unit/machine/operators/test_if.py``.
"""

from unittest import TestCase

from tests.unit.accel._both import assert_both

from astreum.accel.compiler import compile_source
from astreum.accel.ir import NonConforming


class IffTests(TestCase):
    # `if` pops three stack values (cond, then, else) and re-evaluates the
    # chosen ones. A quoted item arrives as a data chain; its re-evaluation
    # runs the chain's ops. See test_if.py in the machine operator tests.

    def test_quoted_true_arm_runs(self):
        # The true arm runs; bytes `*` raises, so the top is nil.
        assert_both("0x02 '(0x01) '(dup *) '(drop) if")

    def test_quoted_false_arm_runs(self):
        assert_both("0x02 '(0x00) '(dup *) '(drop) if")    # top: nil

    def test_plain_value_idiom_matches_machine_test(self):
        assert_both("0x01 99 42 if")                       # top: 99
        assert_both("0x00 99 42 if")                       # top: 42

    def test_auth_fixture_idiom(self):
        assert_both("0x02 0x02 is_eq '(0x01) '(0x00) if")  # top: 0x01

    def test_arms_with_different_effects_do_not_compile(self):
        # The outer parentheses make one complete chain. Without them the
        # parser reports trailing tokens before the `if` is compiled.
        source = "(0x01 0x02 '(dup dup <) '(drop) '(dup dup) if)"
        with self.assertRaisesRegex(
            NonConforming, r"if arms disagree: then -1, else \+2"
        ):
            compile_source(source)

    def test_unbound_cond_is_falsey(self):
        assert_both("'x 99 42 if")                         # top: 42

    def test_operator_consumed_values_do_not_leak_into_selection(self):
        # The `is_eq` consumes 0x02 and 0x03; a stale 0x03 note must not be
        # mis-bound as the cond. The cond is 0x00 (falsey), so the else arm
        # runs and the top is 99.
        assert_both("0x00 0x02 0x03 is_eq 99 if")

    def test_bound_local_as_cond(self):
        # `x` is bound to the literal 1 (truthy), so the then arm runs.
        assert_both("1 'x def x 99 42 if")                 # top: 99

    def test_blocked_operator_in_chosen_arm_aborts_on_both_paths(self):
        # `println` is blocked in auth mode. Both paths must raise and agree
        # on the charge spent before the abort.
        assert_both("0x01 '(println) '(drop) if")
