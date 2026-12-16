"""Flat-chain parity: the evaluator against the compiled IR path."""

from unittest import TestCase

from tests.unit.accel._both import assert_both


class FlatChainTests(TestCase):
    def test_arithmetic_top_and_meter_match(self):
        # Bytes `+` raises OpError, so both paths charge 1 per literal, push
        # nil and continue: top nil, meter.eval 3 on both.
        assert_both("0x05 0x07 +")

    def test_int_arithmetic_applies_the_operator(self):
        assert_both("5 7 +")         # int `+` succeeds: top 12, meter.eval 3

    def test_stack_shuffle_applies_each_operator(self):
        assert_both("5 dup swap drop")  # dup/swap/drop succeed: top 5, meter 4

    def test_underflow_continues_like_the_evaluator(self):
        assert_both("+")             # charge 1, NIL pushed, run continues

    def test_blocked_operator_aborts(self):
        assert_both("0x01 println")  # both paths raise RuntimeError
