"""Interprocedural ``fold`` over quoted definition programs.

The chain idiom is ``VALUE ACC '(prog) fold``. The compiled path lowers the
``'(NAME eval)`` program to the block of the named definition, reproducing
the per-element lookup, ``eval`` and step charges.
"""

from pathlib import Path
from unittest import TestCase

from tests.unit.accel._both import assert_both_with_defs, parse_one

from astreum.accel.compiler import compile_verifier
from astreum.accel.ir import NonConforming
from astreum.expression import NIL, bytes_, int_


def _aex_definition_line(name: str) -> str:
    """Return one definition cell line verbatim from ``ed25519.aex``."""
    path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "astreum"
        / "consensus"
        / "verification"
        / "ed25519.aex"
    )
    suffix = f" {name} def)"
    for line in path.read_text().splitlines():
        if line.strip().endswith(suffix):
            return line.strip()
    raise AssertionError(f"definition {name!r} not found in {path}")


# field_red_step (line 15) and field_add (line 21) verbatim, with the
# constants they read from the artifact. field_red_step reads FIELD_B255
# (line 6) and field_add reads FIELD_P (line 5).
ARTIFACT_FIELD_ADD_SOURCE = "(" + " ".join((
    _aex_definition_line("FIELD_P"),
    _aex_definition_line("FIELD_B255"),
    _aex_definition_line("field_red_step"),
    _aex_definition_line("field_add"),
    "((0x01 0x02 field_add '(n m) link 'dyn link apply)"
    " ed25519_auth def)",
)) + ")"


class FoldTests(TestCase):
    # fold pops fn, acc, value -- the chain idiom is VALUE ACC '(prog) fold.
    # See fold.py and the artifact: (n bytes) n '(field_red_step eval) fold.

    def test_fold_over_bytes_through_definition(self):
        # value 0x0102 (two bytes), acc 0x00: bytes `+` raises, so this
        # test pins error-path parity (both agree on top NIL and meters).
        top = assert_both_with_defs(
            "(((drop 0x01 +) step def) ((0x0102 0x00 '(step eval) fold) ed25519_auth def))")
        assert top.hash() == NIL.hash()

    def test_fold_success_path_with_int_conversion(self):
        # value 0x0102 (two bytes), int acc 0, step (int +): int converts
        # each byte element, so the top is 0 + 1 + 2 = 3 on both paths.
        top = assert_both_with_defs(
            "(((int +) step def) ((0x0102 0 '(step eval) fold) ed25519_auth def))")
        assert top.hash() == int_(3).hash()

    def test_artifact_field_add_shape(self):
        # field_red_step (aex line 15) and field_add (aex line 21) copied
        # verbatim from src/astreum/consensus/verification/ed25519.aex with
        # the FIELD_B255 constant (line 6) inlined; the entry calls
        # field_add on two small byte arguments. Bytes `+` raises, so both
        # paths agree on top NIL and meters.
        top = assert_both_with_defs(ARTIFACT_FIELD_ADD_SOURCE)
        assert top.hash() == NIL.hash()

    def test_fold_type_dispatch_matches_evaluator(self):
        # The fold value is a run-time property: bytes, str and link all use
        # the same step definition and add one per element.
        prefix = "(((drop 1 +) step def) (("
        suffix = " 0 '(step eval) fold) ed25519_auth def))"
        for value, expected in (
            ("0x0102", 2),
            ('"abc"', 3),
            ("'(a b c)", 3),
        ):
            top = assert_both_with_defs(prefix + value + suffix)
            assert top.hash() == int_(expected).hash()

    def test_fold_of_non_sequence_pushes_nil_like_evaluator(self):
        # `fold of int` raises OpError; both paths charge 1 and push NIL.
        top = assert_both_with_defs(
            "(((drop 1 +) step def) ((5 0 '(step eval) fold)"
            " ed25519_auth def))")
        assert top.hash() == NIL.hash()

    def test_quoted_program_folds_without_a_definition(self):
        # Any quoted program chain compiles as the fold step, evaluated on
        # the fold's (acc, elem) pre-stack each element.
        top = assert_both_with_defs(
            "(((drop 1 +) step def) ((0x0102 0 '(dup drop) fold)"
            " ed25519_auth def))")
        assert top.hash() == bytes_(b"\x02").hash()

    def test_fold_step_captures_enclosing_locals(self):
        # The fold program is a closure that reads the enclosing frame's
        # integer parameter n; the compiled step captures it lexically.
        top = assert_both_with_defs(
            "((('(1 2 3) 0 '('(r i) '(r i + n +) closure apply) fold)"
            " f def) ((10 0 f '(n m) link 'dyn link apply)"
            " ed25519_auth def))")
        assert top.hash() == int_(36).hash()

    def test_non_quoted_fold_program_does_not_compile(self):
        verifier = parse_one(
            "(((drop 1 +) step def) ((0x0102 0 99 fold)"
            " ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"fold program must be a quote"
        ):
            compile_verifier(verifier)

    def test_param_definition_fold_step_is_rejected(self):
        # A definition recorded with call parameters cannot be a fold step:
        # fold evaluates the body on [acc, elem] with no params frame.
        verifier = parse_one(
            "(((x y +) step def)"
            " ((3 4 step '(x y) link 'dyn link apply) user def)"
            " ((0x0102 0 '(step eval) fold) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming,
            r"fold step definition step takes parameters: not supported",
        ):
            compile_verifier(verifier)

    def test_fold_program_naming_a_local_is_rejected(self):
        # A local binding shadows the definition name, so the quoted
        # '(step eval) does not name a definition in this frame.
        verifier = parse_one(
            "(((drop 1 +) step def)"
            " ((0x02 'step def 0x0102 0 '(step eval) fold)"
            " ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"fold program names no definition: 'step'"
        ):
            compile_verifier(verifier)

    def test_fold_program_naming_an_undefined_name_is_rejected(self):
        verifier = parse_one(
            "(((drop 1 +) step def)"
            " ((0x0102 0 '(nope eval) fold) ed25519_auth def))")
        with self.assertRaisesRegex(
            NonConforming, r"fold program names no definition: 'nope'"
        ):
            compile_verifier(verifier)

    def test_zero_element_fold_edges_match_evaluator(self):
        # Empty bytes, empty str and NIL all skip the step and return the
        # accumulator with exact meter parity.
        prefix = "(((drop 1 +) step def) (("
        suffix = " 0 '(step eval) fold) ed25519_auth def))"
        for value in ("0x", '""', "()"):
            with self.subTest(value=value):
                top = assert_both_with_defs(prefix + value + suffix)
                assert top.hash() == int_(0).hash()
