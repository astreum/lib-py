"""Closure, ``eval`` and ``result`` lowerings, plus dynamic defs.

These cover the artifact idioms needed for the shipped Ed25519 verifier:
inline ``NAME eval``, immediate and stored lex closures, ``fold`` over a
quoted program or a captured closure, computed-value defs, ``result``, and
computed branch re-evaluation. Every source is run through both paths with
exact meter parity.
"""

from unittest import TestCase

from tests.unit.accel._both import (
    assert_both,
    assert_both_with_defs,
    parse_one,
)

from astreum.accel import interp
from astreum.accel.compiler import compile_source, compile_verifier
from astreum.accel.ir import NonConforming
from astreum.expression import NIL, bytes_, int_, link, str_, symbol
from astreum.machine import Env
from astreum.machine.main import Machine


class EvalTests(TestCase):
    def test_eval_inline_reads_caller_local(self):
        top = assert_both_with_defs(
            "(((x 1 +) f def) ((3 'x def x f eval) ed25519_auth def))"
        )
        assert top.hash() == int_(4).hash()

    def test_eval_without_definition_name_is_rejected(self):
        with self.assertRaisesRegex(
            NonConforming, r"eval without a definition name is not supported"
        ):
            compile_source("(1 eval)")


class ClosureTests(TestCase):
    def test_closure_of_definition_with_params(self):
        top = assert_both_with_defs(
            "(((x y -) sub def) ((10 3 '(x y) sub closure apply)"
            " ed25519_auth def))"
        )
        assert top.hash() == int_(7).hash()

    def test_closure_of_quoted_body_with_params(self):
        top = assert_both_with_defs(
            "(((10 3 '(x y) '(x y -) closure apply) ed25519_auth def))"
        )
        assert top.hash() == int_(7).hash()

    def test_closure_stored_in_local_applied_by_fold(self):
        top = assert_both_with_defs(
            "((('(x y) '(x y +) closure 'stp def '(1 2 3) 0"
            " '((stp) apply) fold) ed25519_auth def))"
        )
        assert top.hash() == int_(6).hash()

    def test_apply_without_known_closure_is_rejected(self):
        with self.assertRaisesRegex(
            NonConforming,
            r"apply of a value that is not a known closure is not supported",
        ):
            compile_source("(1 apply)")

    def test_closure_without_idiom_is_rejected(self):
        with self.assertRaisesRegex(
            NonConforming,
            r"closure without a quoted parameter and body idiom is not supported",
        ):
            compile_source("(1 2 closure)")

    def test_closure_of_unknown_target_is_rejected(self):
        # Outside a verifier context a bare name is not a definition target.
        with self.assertRaisesRegex(
            NonConforming,
            r"closure without a quoted parameter and body idiom is not supported",
        ):
            compile_source("('(x) f closure apply)")


class DynamicDefTests(TestCase):
    def test_def_binds_call_result(self):
        top = assert_both_with_defs(
            "(((x y +) add def) ((3 4 add '(x y) link 'dyn link apply"
            " 's def s) ed25519_auth def))"
        )
        assert top.hash() == int_(7).hash()

    def test_def_binds_computed_operator_result(self):
        top = assert_both(
            "0x05 0x06 + 'x def x"
        )
        assert top.hash() == NIL.hash()

    def test_duplicate_dynamic_def_keeps_first_binding(self):
        top = assert_both("1 2 + 'x def 4 5 + 'x def x")
        assert top.hash() == int_(3).hash()

    def test_read_of_dynamic_def_charges_live_size(self):
        # `concat` yields a run-time string; binding and reading it charges
        # the live value size.
        top = assert_both('"ab" "c" concat \'x def x')
        assert top.hash() == str_("abc").hash()


class ResultTests(TestCase):
    def test_result_unwraps_ok_tagged_value(self):
        top = assert_both_with_defs(
            "(((x ok result) f def) ((5 f '(x) link 'dyn link apply)"
            " ed25519_auth def))"
        )
        assert top.hash() == int_(5).hash()

    def test_result_leaves_err_tagged_value(self):
        top = assert_both_with_defs(
            '(((("bad" err) result) f def)'
            ' ((f \'nil link \'dyn link apply) ed25519_auth def))'
        )
        assert top.hash() == link(str_("bad"), symbol("err")).hash()

    def test_result_on_raw_continuation_refuses_compiled_route(self):
        # A raw continuation leaves an extra err value (net +1), which the
        # compiled result op cannot model; it refuses and the API falls back.
        ops = compile_source("(5 result)")
        machine = Machine(node=None, mode="auth", meter_limit=1 << 40)
        with self.assertRaisesRegex(
            interp.RefuseCompiled, r"result changed the stack depth by \+1"
        ):
            interp.run(machine, ops, [], Env())


class ComputedBranchTests(TestCase):
    def test_computed_comparison_cond_matches_evaluator(self):
        top = assert_both_with_defs(
            "(((5 3 > '(0x01) '(0x00) if) ed25519_auth def))"
        )
        assert top.hash() == bytes_(b"\x01").hash()

    def test_ok_err_branch_values_reevaluate(self):
        top = assert_both_with_defs(
            "(((1 1 is_eq (0x01 ok) (\"bad\" err) if)"
            " ed25519_auth def))"
        )
        assert top.hash() == link(bytes_(b"\x01"), symbol("ok")).hash()

    def test_nested_if_result_branch_reevaluates(self):
        top = assert_both_with_defs(
            "(((1 1 is_eq (1 2 < (0x01 ok) (0x02 err) if)"
            " (\"bad\" err) if) ed25519_auth def))"
        )
        assert top.hash() == link(bytes_(b"\x01"), symbol("ok")).hash()

    def test_def_inside_if_branch(self):
        top = assert_both_with_defs(
            "(((1 '(1 'x def x) '(2) if) ed25519_auth def))"
        )
        assert top.hash() == int_(1).hash()

    def test_both_if_arms_bind_same_name_and_read_after(self):
        top = assert_both(
            "1 '(0x05 'x def 0x05) '(0x06 'x def 0x06) if x"
        )
        assert top.hash() == bytes_(b"\x05").hash()

    def test_one_if_arm_bind_read_after_uses_maybe_get(self):
        top = assert_both("1 '(0x05 'x def 0x05) '(0x06) if x")
        assert top.hash() == bytes_(b"\x05").hash()

    def test_empty_parens_pushes_nil(self):
        top = assert_both_with_defs("(((1 () link) ed25519_auth def))")
        assert top.hash() == link(int_(1), NIL).hash()


class RejectionTests(TestCase):
    def test_def_without_value_is_rejected(self):
        verifier = parse_one("((('x def) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"def value is not a literal"
        ):
            compile_verifier(verifier)

    def test_quote_bound_local_cannot_feed_if(self):
        # A bound read may hold a link expression that the evaluator
        # re-evaluates rather than re-pushes, so it must tier.
        verifier = parse_one(
            "((( '(0x00) 'x def x '(0x01) '(0x02) if)"
            " ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"operand is not a quoted chain or literal"
        ):
            compile_verifier(verifier)

    def test_def_in_if_arm_followed_by_redef_is_rejected(self):
        # The evaluator keeps an if-arm def in the caller env; the compiler
        # models it as maybe bound and rejects a later def of that name.
        verifier = parse_one(
            "(((1 '(1 'x def 1) '(2) if 0x05 'x def x)"
            " ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def of maybe-bound name"
        ):
            compile_verifier(verifier)

    def test_read_of_if_arm_def_after_join_tiers_in_definition(self):
        # Only one arm binds x, so a later definition-body read of x is a
        # maybe-bound capture and tiers.
        verifier = parse_one(
            "(((1 '(1 'x def 1) '(2) if x) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"definition body reads maybe-bound name"
        ):
            compile_verifier(verifier)

    def test_def_in_rec_operand_is_rejected(self):
        verifier = parse_one(
            "(((5 '(dup 0 <=) '(1 'y def) '(1 -) 'nil rec)"
            " ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def inside rec operand is not supported"
        ):
            compile_verifier(verifier)

    def test_def_in_fold_program_is_rejected(self):
        verifier = parse_one(
            "(((0x0102 0 '((drop 1 +) 'y def) fold)"
            " ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def inside fold program is not supported"
        ):
            compile_verifier(verifier)

    def test_def_in_optimized_fold_definition_is_rejected(self):
        # The optimized '(NAME eval) fold path scans the definition block and
        # rejects a def in its frame just like a quoted fold program.
        verifier = parse_one(
            "(((drop 1 + 'y def) step def)"
            " ((0x0102 0 '(step eval) fold) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def inside fold program is not supported"
        ):
            compile_verifier(verifier)

    def test_tagged_condition_with_definition_name_payload_is_rejected(self):
        # A tagged condition whose payload is a definition-name symbol would
        # env-hit in the evaluator's re-evaluation; tier it.
        verifier = parse_one(
            "(((0x01) leaf def)"
            " (('leaf ok '(0x01) '(0x02) if) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming,
            r"branch operand cannot be re-evaluated faithfully",
        ):
            compile_verifier(verifier)

    def test_tagged_condition_with_structural_operator_is_rejected(self):
        # A structural operator symbol would run with a fresh Env in the IR
        # instead of the evaluator's live env; tier it.
        verifier = parse_one(
            "(((0x01) leaf def)"
            " (('if ok '(0x01) '(0x02) if) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming,
            r"branch operand cannot be re-evaluated faithfully",
        ):
            compile_verifier(verifier)
