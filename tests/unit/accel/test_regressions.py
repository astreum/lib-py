"""Regression pins for the whole-branch final-review divergence shapes.

Each Critical from the final review has a minimal repro pinned through the
compiled/reference boundary. Tiered verifiers must either raise
``NonConforming`` at compile time or fall back at run time with observables
identical to the reference route.
"""

from unittest import TestCase

from tests.unit.accel._both import (
    METER_LIMIT,
    assert_both,
    auth_pair,
    parse_one,
)

from astreum.accel import api, interp
from astreum.accel.compiler import compile_expr, compile_verifier
from astreum.accel.ir import NonConforming
from astreum.consensus.transaction.auth import run_verifier
from astreum.expression import NIL, int_, link, symbol
from astreum.machine import Env
from astreum.machine.main import Machine


def _auth_observables(verifier, body_hash, proof, auth_key, *, auto):
    """Run one auth verification on a fresh machine and capture observables."""
    machine = Machine(
        node=None,
        mode="auth",
        meter_limit=METER_LIMIT,
        auto_compilation=auto,
    )
    error = None
    top = None
    try:
        top = run_verifier(machine, verifier, body_hash, proof, auth_key)
    except RuntimeError as exc:
        error = str(exc)
    return top, error, machine.meter.eval, machine.meter.storage


class CriticalReproTests(TestCase):
    def setUp(self):
        api._COMPILED.clear()
        api._NONCONFORMING.clear()

    def _assert_fallback_matches_reference(self, source, *, compile_tier):
        """Assert the gate falls back and matches the reference observables."""
        verifier = parse_one(source)
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False
        )
        if compile_tier:
            with self.assertRaises(NonConforming):
                compile_verifier(verifier)
        actual = _auth_observables(
            verifier, body_hash, proof, key, auto=True
        )
        self.assertEqual(reference[1], actual[1])
        self.assertEqual(reference[2], actual[2])
        self.assertEqual(reference[3], actual[3])
        self.assertIsNotNone(reference[0])
        self.assertEqual(reference[0].hash(), actual[0].hash())
        cache = api.cache_key(
            *auth_pair(verifier, body_hash, proof, key)
        )
        self.assertIn(cache, api._NONCONFORMING)
        self.assertNotIn(cache, api._COMPILED)
        return actual[0]

    def test_c1_runtime_symbol_def_via_type_tiers(self):
        verifier = parse_one(
            "(((0x01 0x02 type def) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def name is not provably a non-symbol"
        ):
            compile_verifier(verifier)
        self._assert_fallback_matches_reference(
            "(((0x01 0x02 type def) ed25519_auth def))",
            compile_tier=True,
        )

    def test_c1_runtime_symbol_def_via_local_tiers(self):
        verifier = parse_one(
            "(((0x02 'foo 'n def n def) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"def name is not provably a non-symbol"
        ):
            compile_verifier(verifier)
        self._assert_fallback_matches_reference(
            "(((0x02 'foo 'n def n def) ed25519_auth def))",
            compile_tier=True,
        )

    def test_c2_result_data_dependent_stack_delta_falls_back(self):
        source = "(((() 2 'ok 0x02 result >= if) ed25519_auth def))"
        verifier = parse_one(source)
        # The compiled route accepts the shape, then the runtime result guard
        # refuses the net stack change.
        compile_verifier(verifier)
        top = self._assert_fallback_matches_reference(
            source, compile_tier=False
        )
        self.assertEqual(top.hash(), link(NIL, symbol("ok")).hash())

    def test_c3_closure_consumed_by_operator_falls_back(self):
        source = "(((n m o '(x) '(x) closure 0x01 +) ed25519_auth def))"
        verifier = parse_one(source)
        expr, env = auth_pair(verifier, b"\x01", b"\x02", b"\x03")
        program = compile_expr(expr, env)
        machine = Machine(node=None, mode="auth", meter_limit=METER_LIMIT)
        with self.assertRaisesRegex(
            interp.RefuseCompiled, r"operator \+ consumed a non-Expr"
        ):
            interp.run(
                machine, program.entry_ops, [], env, program.blocks
            )
        self._assert_fallback_matches_reference(
            source, compile_tier=False
        )

    def test_c4_rot_underflow_note_phantom_tiers(self):
        source = "(((rot 'x def 'x def) ed25519_auth def))"
        verifier = parse_one(source)
        with self.assertRaisesRegex(
            NonConforming, r"def value is not a literal"
        ):
            compile_verifier(verifier)
        self._assert_fallback_matches_reference(
            source, compile_tier=True
        )

    def test_c5_cyclic_dyn_call_tiers(self):
        source = (
            "(((f 'nil link 'dyn link apply) f def)"
            " ((f 'nil link 'dyn link apply) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"cyclic definition call: f"
        ):
            compile_verifier(parse_one(source))

    def test_c5_mutual_dyn_call_cycle_tiers(self):
        source = (
            "(((g 'nil link 'dyn link apply) f def)"
            " ((f 'nil link 'dyn link apply) g def)"
            " ((g 'nil link 'dyn link apply) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"cyclic definition call"
        ):
            compile_verifier(parse_one(source))

    def test_c6_eval_self_splice_tiers(self):
        source = "(((ed25519_auth eval) ed25519_auth def))"
        with self.assertRaisesRegex(
            NonConforming, r"cyclic eval splice: ed25519_auth"
        ):
            compile_verifier(parse_one(source))

    def test_c6_mutual_eval_splice_cycle_tiers(self):
        source = (
            "(((b eval) a def) ((a eval) b def)"
            " ((a eval) ed25519_auth def))"
        )
        with self.assertRaisesRegex(
            NonConforming, r"cyclic eval splice"
        ):
            compile_verifier(parse_one(source))

    def test_gate_falls_back_for_every_critical_family(self):
        # The gate route (Machine.run with auto_compilation) must match the
        # reference on every family: tiered verifiers run the reference
        # directly, runtime refusals rerun it from a clean meter.
        for source in (
            "(((0x01 0x02 type def) ed25519_auth def))",
            "(((() 2 'ok 0x02 result >= if) ed25519_auth def))",
            "(((n m o '(x) '(x) closure 0x01 +) ed25519_auth def))",
            "(((rot 'x def 'x def) ed25519_auth def))",
        ):
            with self.subTest(source=source):
                api._COMPILED.clear()
                api._NONCONFORMING.clear()
                verifier = parse_one(source)
                reference = _auth_observables(
                    verifier, b"\x01", b"\x02", b"\x03", auto=False
                )
                actual = _auth_observables(
                    verifier, b"\x01", b"\x02", b"\x03", auto=True
                )
                self.assertEqual(reference[1], actual[1])
                self.assertEqual(reference[2], actual[2])
                self.assertEqual(reference[3], actual[3])
                self.assertIsNotNone(reference[0])
                self.assertEqual(reference[0].hash(), actual[0].hash())


class NoteInvariantPins(TestCase):
    def test_rot_swap_and_shuffle_underflow_parity(self):
        for source in (
            "rot",
            "swap",
            "drop",
            "dup",
            "0x01 swap",
            "0x01 0x02 rot",
            "rot 'x def x",
            "swap 'x def x",
            "0x01 0x02 + 'x def x",
            "0x01 0x02 is_eq 'x def x",
            "1 2 + 'x def x",
        ):
            with self.subTest(source=source):
                assert_both(source)

    def test_arity_operator_note_deletion_after_consumption(self):
        # Operators consume and replace the top notes, so a following def
        # binds the operator's result and a following if selects the right
        # branch with no stale operand note.
        top = assert_both("0x00 0x02 0x03 is_eq 99 if")
        self.assertEqual(top.hash(), int_(99).hash())
        top = assert_both("1 2 + 'x def x")
        self.assertEqual(top.hash(), int_(3).hash())
