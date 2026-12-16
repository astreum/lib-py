"""Definition cells and ``dyn`` calls.

A verifier is a chain of ``(value NAME def)`` cells. Definitions bind their
values in the machine environment; the entry call uses the ``dyn`` idiom
``NAME '(params) link 'dyn link apply``. The compiled path turns each idiom
into a static call to the definition's block.
"""

from unittest import TestCase

from tests.unit.accel._both import assert_auth_entry, parse_one

from astreum.accel.compiler import compile_verifier
from astreum.accel.ir import NonConforming
from astreum.expression import NIL, bytes_, int_


class CallTests(TestCase):
    def test_fake_verifier_compiles_and_runs(self):
        verifier = parse_one("(((drop drop drop 0x01) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == bytes_(b"\x01").hash()

    def test_two_definitions_and_nested_call(self):
        # f ignores its argument and returns sq(6) = 36.
        verifier = parse_one(
            "(((x x *) sq def) ((6 sq '(x) link 'dyn link apply) f def)"
            " ((3 f '(n) link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == int_(36).hash()

    def test_nested_call_error_path_parity(self):
        # bytes * raises OpError inside sq, so the top is NIL.
        verifier = parse_one(
            "(((x x *) sq def) ((0x06 sq '(x) link 'dyn link apply) f def)"
            " ((0x03 f '(n) link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == NIL.hash()

    def test_duplicate_definition_name_does_not_compile(self):
        verifier = parse_one(
            "(((drop drop drop 0x01) ed25519_auth def)"
            " ((drop drop drop 0x01) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"definition bound twice: ed25519_auth"
        ):
            compile_verifier(verifier)

    def test_operator_named_definition_does_not_compile(self):
        verifier = parse_one("(((x) drop def))")
        with self.assertRaisesRegex(
            NonConforming, r"definition name collides with an operator: drop"
        ):
            compile_verifier(verifier)

    def test_bare_definition_name_does_not_compile(self):
        verifier = parse_one(
            "(((0x01) sq def) ((sq) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"definition name is not in a call idiom"
        ):
            compile_verifier(verifier)

    def test_bare_unknown_name_in_definition_body_does_not_compile(self):
        # `n` is not a parameter of sq; a dyn call chains the caller's
        # environment, so this read would capture from the caller's frame.
        verifier = parse_one(
            "(((n x *) sq def)"
            " ((3 sq '(x) link 'dyn link apply) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming,
            r"unbound name 'n'.*capture is not supported",
        ):
            compile_verifier(verifier)

    def test_call_underflow_inside_body_matches_evaluator(self):
        # ed25519_auth calls one-argument f on an empty stack. Both paths
        # charge 1, push NIL and continue.
        verifier = parse_one(
            "(((x) f def)"
            " ((f '(x) link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == NIL.hash()

    def test_blocked_operator_inside_called_body_aborts_both_paths(self):
        # `println` is blocked in auth mode. Both paths propagate the
        # RuntimeError and spend the same meters.
        verifier = parse_one(
            "(((println) boom def)"
            " ((0x01 boom '(x) link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top is None

    def test_two_parameter_argument_order_matches_evaluator(self):
        # sub(a, b) = a - b. 10 3 must bind a=10, b=3 and yield 7.
        verifier = parse_one(
            "(((a b -) sub def)"
            " ((10 3 sub '(a b) link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == int_(7).hash()

    def test_zero_argument_call_matches_evaluator(self):
        # `'nil` is the quote of the empty chain; the parser reads `'()` as a
        # quote of the symbol `'`.
        verifier = parse_one(
            "(((0x01) zero def)"
            " ((zero 'nil link 'dyn link apply) ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == bytes_(b"\x01").hash()

    def test_call_result_as_call_argument_matches_evaluator(self):
        # sq(6) feeds sq again: 36 * 36 = 1296.
        verifier = parse_one(
            "(((x x *) sq def)"
            " ((6 sq '(x) link 'dyn link apply sq '(x) link 'dyn link apply)"
            " ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == int_(1296).hash()

    def test_call_inside_quoted_if_arm_matches_evaluator(self):
        # cond 0 selects the else arm, which runs sq(6) = 36.
        verifier = parse_one(
            "(((x x *) sq def)"
            " ((0 0x01 '(6 sq '(x) link 'dyn link apply) if)"
            " ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == int_(36).hash()

    def test_local_def_shadows_definition_name(self):
        # The body calls the global zero-arg sq, then binds a local sq = 5
        # and reads 5 instead of the global definition.
        verifier = parse_one(
            "(((0x01) sq def)"
            " ((0x01 sq 'nil link 'dyn link apply 5 'sq def sq)"
            " ed25519_auth def))")
        prog = compile_verifier(verifier)
        top = assert_auth_entry(
            prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
        )
        assert top.hash() == int_(5).hash()
