"""Machine acceleration gate: config, cache, fallback and allow-list."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests.unit.accel._both import (
    METER_LIMIT,
    assert_both,
    auth_pair,
    gate_observables,
    parse_one,
)

from astreum.accel import (
    NonConforming,
    api,
    compiler,
    compile_verifier,
    ir,
)
from astreum.consensus.transaction.auth import run_verifier
from astreum.consensus.verification.ed25519 import (
    ED25519_SCRIPT_TEXT,
    ED25519_VERIFIER,
)
from astreum.expression import bytes_, get_expr_tag, int_, link
from astreum.machine import Env, tokenize
from astreum.machine.main import Machine
from astreum.machine.operators.main import OPERATOR_LIST
from astreum.utils.config import NodeConfig


# Non-leaf operators lowered today, plus the call idiom the compiler handles.
# They are structural rather than fixed stack effects in ARITY.
_LOWERED_OPERATORS = frozenset({
    "if", "rec", "fold", "match", "def",
    "closure", "apply", "eval", "result",
})

_STRUCTURAL_OPERATORS = _LOWERED_OPERATORS


def _auth_observables(verifier, body_hash, proof, auth_key, *, auto, mode="auth"):
    """Run one auth verification and capture observables.

    Args:
        verifier: The verifier expression.
        body_hash: The hash the proof signs.
        proof: The proof bytes.
        auth_key: The account's key material.
        auto: The ``auto_compilation`` setting of the fresh machine.
        mode: The machine mode.

    Returns:
        ``(top, error, eval_units, storage_units)``. On a ``RuntimeError``
        the top is None and the error message is recorded.
    """
    machine = Machine(
        node=None,
        mode=mode,
        meter_limit=METER_LIMIT,
        auto_compilation=auto,
    )
    top = None
    error = None
    try:
        top = run_verifier(machine, verifier, body_hash, proof, auth_key)
    except RuntimeError as exc:
        error = str(exc)
    return top, error, machine.meter.eval, machine.meter.storage


def _assert_same_observables(test, reference, actual):
    """Assert two runs agree on status, top and both meter totals."""
    test.assertEqual(reference[1], actual[1])
    test.assertEqual(reference[2], actual[2])
    test.assertEqual(reference[3], actual[3])
    if reference[1] is None:
        test.assertIsNotNone(reference[0])
        test.assertIsNotNone(actual[0])
        test.assertEqual(reference[0].hash(), actual[0].hash())
    else:
        test.assertIsNone(actual[0])


class GateTests(TestCase):
    def setUp(self):
        api._COMPILED.clear()
        api._NONCONFORMING.clear()

    def test_gate_matches_reference_on_auth_verifier(self):
        verifier = parse_one("(((n m o o) ed25519_auth def))")
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False
        )
        # The compiled route must not call the reference evaluator.
        with patch(
            "astreum.machine.main.evaluation",
            side_effect=AssertionError("reference evaluator used"),
        ):
            actual = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
        self.assertIsNone(reference[1])
        _assert_same_observables(self, reference, actual)
        self.assertEqual(actual[0].hash(), bytes_(key).hash())

        # A blocked operator aborts both routes with the same RuntimeError
        # and the same meter totals.
        blocked = parse_one("(((n m o println) ed25519_auth def))")
        blocked_reference = _auth_observables(
            blocked, body_hash, proof, key, auto=False
        )
        blocked_actual = _auth_observables(
            blocked, body_hash, proof, key, auto=True
        )
        self.assertIsNotNone(blocked_reference[1])
        self.assertIn("blocked", blocked_reference[1])
        _assert_same_observables(self, blocked_reference, blocked_actual)

    def test_default_lever_off_never_compiles(self):
        verifier = parse_one("(((n m o o) ed25519_auth def))")
        reference = _auth_observables(
            verifier, b"\x01", b"\x02", b"\x03", auto=False
        )
        with patch.object(
            api.compiler,
            "compile_expr",
            side_effect=AssertionError("compiled route used by default"),
        ):
            actual = _auth_observables(
                verifier, b"\x01", b"\x02", b"\x03", auto=False
            )
        _assert_same_observables(self, reference, actual)

    def test_node_config_enables_gate(self):
        enabled = NodeConfig(machine_auto_compilation=True)
        machine = Machine(
            node=SimpleNamespace(config=enabled), mode="auth"
        )
        self.assertTrue(machine.auto_compilation)
        default = Machine(
            node=SimpleNamespace(config=NodeConfig()), mode="auth"
        )
        self.assertFalse(default.auto_compilation)
        override = Machine(
            node=SimpleNamespace(config=enabled),
            mode="auth",
            auto_compilation=False,
        )
        self.assertFalse(override.auto_compilation)

    def test_compile_cache_hits_per_expr_and_env(self):
        expr_one = parse_one("(2 3 f '(x y) link 'dyn link apply)")
        expr_two = parse_one("(2 4 f '(x y) link 'dyn link apply)")
        add_env = Env({"f": parse_one("(x y +)")})
        sub_env = Env({"f": parse_one("(x y -)")})

        def run(expr, env):
            machine = Machine(
                node=None,
                mode="auth",
                meter_limit=METER_LIMIT,
                auto_compilation=True,
            )
            return machine.run(expr, env)

        with patch(
            "astreum.machine.main.evaluation",
            side_effect=AssertionError("reference evaluator used"),
        ), patch.object(
            api.compiler, "compile_expr", wraps=compiler.compile_expr
        ) as spy:
            first = run(expr_one, Env(dict(add_env.data)))
            second = run(expr_one, Env(dict(add_env.data)))
            other_expr = run(expr_two, Env(dict(add_env.data)))
            other_env = run(expr_one, Env(dict(sub_env.data)))
        self.assertEqual(first.hash(), int_(5).hash())
        self.assertEqual(second.hash(), int_(5).hash())
        self.assertEqual(other_expr.hash(), int_(6).hash())
        self.assertEqual(other_env.hash(), int_(-1).hash())
        # Same pair twice compiles once; another expression or another
        # environment binding compiles again.
        self.assertEqual(spy.call_count, 3)

        # The auth route keys on the whole entry expression, which carries
        # the ABI literals: the same values hit, a new proof compiles again.
        verifier = parse_one("(((n m o o) ed25519_auth def))")
        with patch.object(
            api.compiler, "compile_expr", wraps=compiler.compile_expr
        ) as spy:
            for _ in range(2):
                _auth_observables(
                    verifier, b"\x01", b"\x02", b"\x03", auto=True
                )
            _auth_observables(verifier, b"\x04", b"\x02", b"\x03", auto=True)
        self.assertEqual(spy.call_count, 2)

    def test_nonconforming_falls_back_and_negative_caches(self):
        # The definition body reads an unbound name, so the compiled route
        # rejects the pair and falls back to the evaluator.
        verifier = parse_one("(((n m o missing) ed25519_auth def))")
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False
        )
        with patch.object(
            api.compiler, "compile_expr", wraps=compiler.compile_expr
        ) as spy:
            first = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
            second = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
        # Negative caching: the pair is compiled once and remembered, so
        # the second run goes straight to the reference route.
        self.assertEqual(spy.call_count, 1)
        self.assertIsNone(first[1])
        self.assertIsNone(second[1])
        _assert_same_observables(self, reference, first)
        _assert_same_observables(self, reference, second)
        cache = api.cache_key(
            *auth_pair(verifier, body_hash, proof, key)
        )
        self.assertIn(cache, api._NONCONFORMING)
        self.assertNotIn(cache, api._COMPILED)
        # The unbound `missing` read leaves the evaluator's unbound marker.
        self.assertEqual(first[0].hash(), link(None, None).hash())
        self.assertEqual(second[0].hash(), link(None, None).hash())

    def test_closure_observable_falls_back(self):
        # The evaluator returns a real lex closure Expr; the IR only has an
        # internal _Closure token, so the gate refuses the compiled route,
        # negates the cache entry and runs the reference route cleanly.
        verifier = parse_one(
            "(((n m o '(n) '(n) closure) ed25519_auth def))"
        )
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False
        )
        with patch.object(
            api.compiler, "compile_expr", wraps=compiler.compile_expr
        ) as spy:
            first = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
            second = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
        self.assertIsNone(reference[1])
        self.assertEqual(get_expr_tag(reference[0]), "lex")
        self.assertEqual(spy.call_count, 1)
        self.assertIsNone(first[1])
        self.assertIsNone(second[1])
        _assert_same_observables(self, reference, first)
        _assert_same_observables(self, reference, second)
        self.assertEqual(get_expr_tag(first[0]), "lex")
        self.assertEqual(get_expr_tag(second[0]), "lex")
        cache = api.cache_key(
            *auth_pair(verifier, body_hash, proof, key)
        )
        self.assertNotIn(cache, api._COMPILED)
        self.assertIn(cache, api._NONCONFORMING)

    def test_runtime_refuse_compiled_catch_arm_falls_back(self):
        # Force the interp to raise RefuseCompiled once; the gate must clear
        # the compiled cache, negative-cache the pair and run the clean
        # reference route with matching observables. A second run skips the
        # compiled route via the negative cache.
        verifier = parse_one("(((n m o 0x01) ed25519_auth def))")
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False
        )
        with patch.object(
            api.interp,
            "run",
            side_effect=api.interp.RefuseCompiled("probe refusal"),
        ) as run_spy:
            first = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
            second = _auth_observables(
                verifier, body_hash, proof, key, auto=True
            )
        self.assertEqual(run_spy.call_count, 1)
        _assert_same_observables(self, reference, first)
        _assert_same_observables(self, reference, second)
        cache = api.cache_key(
            *auth_pair(verifier, body_hash, proof, key)
        )
        self.assertNotIn(cache, api._COMPILED)
        self.assertIn(cache, api._NONCONFORMING)

    def test_dynamic_mode_routes_to_reference(self):
        # Dynamic mode resolves a local named after an operator instead of
        # the operator. The gate must route the run to the reference path
        # and never touch the compiler, even with the lever on.
        verifier = parse_one("(((3 4 '+ def +) ed25519_auth def))")
        body_hash, proof, key = b"\x01", b"\x02", b"\x03"
        reference = _auth_observables(
            verifier, body_hash, proof, key, auto=False, mode="dynamic"
        )
        with patch.object(
            api.compiler,
            "compile_expr",
            side_effect=AssertionError("compiled path used in dynamic mode"),
        ):
            actual = _auth_observables(
                verifier, body_hash, proof, key, auto=True, mode="dynamic"
            )
        _assert_same_observables(self, reference, actual)

    def test_top_level_def_tiers_to_reference(self):
        # A top-level def would mutate the caller's env in the evaluator;
        # the compiled route uses locals, so the gate tiers the pair.
        expr = parse_one("(0x07 'x def x)")
        with self.assertRaisesRegex(
            NonConforming, r"top-level def binds in the caller environment"
        ):
            compiler.compile_expr(expr, Env())
        reference = gate_observables(expr, Env(), auto=False)
        env = Env()
        machine = Machine(
            node=None,
            mode="auth",
            meter_limit=METER_LIMIT,
            auto_compilation=True,
        )
        top = machine.run(expr, env)
        self.assertEqual(top.hash(), reference[0].hash())
        self.assertEqual(top.hash(), bytes_(b"\x07").hash())
        self.assertEqual(machine.meter.eval, reference[2])
        self.assertEqual(machine.meter.storage, reference[3])
        # The fallback ran the reference evaluator, so the caller's env
        # holds the binding the evaluator writes.
        self.assertIsNotNone(env.get("x"))
        cache = api.cache_key(expr, Env())
        self.assertIn(cache, api._NONCONFORMING)

    def test_env_parent_chain_merges_bindings(self):
        parent = Env({"f": parse_one("(x y +)")})
        child = Env({"g": bytes_(b"\x07")}, parent=parent)
        expr = parse_one("(2 3 f '(x y) link 'dyn link apply g)")
        reference = gate_observables(expr, child, auto=False)
        with patch(
            "astreum.machine.main.evaluation",
            side_effect=AssertionError("reference evaluator used"),
        ):
            actual = gate_observables(expr, child, auto=True)
        _assert_same_observables(self, reference, actual)
        self.assertEqual(actual[0].hash(), bytes_(b"\x07").hash())

        shadow = Env({"f": parse_one("(x y *)")}, parent=parent)
        shadow_expr = parse_one("(2 3 f '(x y) link 'dyn link apply)")
        reference = gate_observables(shadow_expr, shadow, auto=False)
        with patch(
            "astreum.machine.main.evaluation",
            side_effect=AssertionError("reference evaluator used"),
        ):
            actual = gate_observables(shadow_expr, shadow, auto=True)
        _assert_same_observables(self, reference, actual)
        self.assertEqual(actual[0].hash(), int_(6).hash())

    def test_compile_expr_rejects_bad_inputs(self):
        with self.assertRaisesRegex(NonConforming, "not an Expr"):
            compiler.compile_expr(7, Env())
        with self.assertRaisesRegex(NonConforming, "collides with an operator"):
            compiler.compile_expr(
                parse_one("(1)"), Env({"+": parse_one("(1)")})
            )
        with self.assertRaisesRegex(NonConforming, "not a definition"):
            compiler.compile_expr(parse_one("(1)"), Env({"x": 3}))

    def test_cache_limits_bound_memory(self):
        with patch.object(api, "_COMPILED_LIMIT", 2):
            for literal in ("0x01", "0x02", "0x03"):
                machine = Machine(
                    node=None,
                    mode="auth",
                    meter_limit=METER_LIMIT,
                    auto_compilation=True,
                )
                machine.run(parse_one(literal), Env())
        self.assertEqual(len(api._COMPILED), 2)
        self.assertNotIn(
            api.cache_key(parse_one("0x01"), Env()), api._COMPILED
        )
        api._NONCONFORMING.clear()
        with patch.object(api, "_NONCONFORMING_LIMIT", 2):
            for literal in ("0x01", "0x02", "0x03"):
                machine = Machine(
                    node=None,
                    mode="auth",
                    meter_limit=METER_LIMIT,
                    auto_compilation=True,
                )
                machine.run(parse_one(f"({literal} 'a def)"), Env())
        self.assertEqual(len(api._NONCONFORMING), 2)
        self.assertNotIn(
            api.cache_key(
                parse_one("(0x01 'a def)"), Env()
            ),
            api._NONCONFORMING,
        )

    def test_allow_list_covers_ed25519_operators(self):
        used = set(tokenize(ED25519_SCRIPT_TEXT)) & set(OPERATOR_LIST)
        self.assertTrue(used)
        missing = used - set(ir.ARITY) - _STRUCTURAL_OPERATORS
        self.assertEqual(
            missing,
            set(),
            f"operators outside the allow-list: {sorted(missing)}",
        )
        # The leaf operators added to the allow-list for the artifact run
        # with charge parity on both paths.
        for source in (
            "0x05 0x03 &",
            "0x05 0x02 |",
            "0x05 0x03 ^",
            "0xdeadbeef 0 index",
            "0x01 0x02 link",
            "0x01 type",
        ):
            with self.subTest(source=source):
                assert_both(source)
        self.assertIs(NonConforming, ir.NonConforming)

    def test_shipped_artifact_compiles(self):
        # The shipped artifact compiles end-to-end to a compiled program;
        # the entry call and every reachable definition block are present.
        program = compile_verifier(ED25519_VERIFIER)
        self.assertTrue(program.entry_ops)
        self.assertEqual(len(program.blocks), 72)
        self.assertIn("ed25519_auth", program.blocks)
        self.assertIn("ed_verify", program.blocks)
        self.assertNotIn("field_reduce", program.blocks)
        self.assertNotIn(ED25519_VERIFIER.hash(), api._NONCONFORMING)
