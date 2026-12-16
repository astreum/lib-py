"""Deterministic bounded differential fuzz for the accel chain and verifier paths.

The generator is seeded and small enough to run in seconds. ``NonConforming``
and ``interp.RefuseCompiled`` are sound tiers: the public API sends those
programs to the reference route. Every program that the compiled route runs
must agree with the reference on status, top, full stack (chain fuzz) and
both meter totals. The corpus includes the families of all six final-review
Critical shapes: runtime-symbol ``def`` names, data-dependent ``result``,
closure consumption, shuffle/def underflow notes, cyclic ``dyn`` calls and
cyclic ``NAME eval`` splices.
"""

import random
from unittest import TestCase

from tests.unit.accel._both import parse_one

from astreum.accel import api, compiler, interp
from astreum.accel.ir import NonConforming
from astreum.consensus.transaction.auth import run_verifier
from astreum.expression import Expr, NIL
from astreum.machine import Env
from astreum.machine.evaluator import evaluation
from astreum.machine.main import Machine
from astreum.machine.meter import MeterExceededError

SEED = 20261214
CHAIN_CASES = 2500
VERIFIER_CASES = 250
GATE_CASES = 400
CHAIN_METER_LIMIT = 600
VERIFIER_METER_LIMIT = 2000

# Tokens are chain items. Quoted groups contain their own spaces.
_CHAIN_TOKENS = (
    "0x01",
    "0x",
    "1",
    "2",
    '"a"',
    '""',
    "()",
    "'x",
    "'y",
    "'ok",
    "'nil",
    "'(x)",
    "'(x y)",
    "'(dup 0 <=)",
    "'(drop)",
    "'(1 -)",
    "'(dup drop)",
    "'(0x01)",
    "'(0x02)",
    "'(dup *)",
    "'((x) apply)",
    "'(swap *)",
    "x",
    "y",
    "+",
    "-",
    "*",
    "dup",
    "drop",
    "swap",
    "rot",
    "type",
    "head",
    "tail",
    "link",
    "ok",
    "err",
    "is_eq",
    "<=",
    ">=",
    "%",
    "&",
    "|",
    "^",
    "~",
    "int",
    "bytes",
    "str",
    "count",
    "reverse",
    "concat",
    "index",
    "split",
    "def",
    "if",
    "result",
    "match",
    "rec",
    "fold",
    "closure",
    "apply",
    "eval",
)

_VERIFIER_TOKENS = (
    "0x01",
    "0x",
    "1",
    "2",
    "()",
    "'x",
    "'ok",
    "'(x)",
    "'(dup 0 <=)",
    "'(drop)",
    "'(1 -)",
    "'(dup drop)",
    "'(ok)",
    "'(err)",
    "'(ed25519_auth eval)",
    "ed25519_auth",
    "x",
    "+",
    "-",
    "*",
    "dup",
    "drop",
    "swap",
    "rot",
    "type",
    "head",
    "tail",
    "link",
    "ok",
    "err",
    "is_eq",
    ">=",
    "int",
    "bytes",
    "count",
    "reverse",
    "def",
    "if",
    "result",
    "match",
    "rec",
    "fold",
    "closure",
    "apply",
    "eval",
)

# Every final-review Critical family, plus acyclic controls that must either
# compile with parity or tier cleanly.
_FAMILY_CHAINS = (
    "(0x01 0x02 type def)",
    "(0x02 'foo 'n def n def)",
    "(rot 'x def 'x def)",
    "(swap 'x def 'x def)",
    "(rot)",
    "(swap)",
    "(0x01 swap)",
    "(0x01 0x02 rot)",
    "(() 2 'ok 0x02 result >= if)",
    "(5 result)",
    "(5 'ok result)",
    "('ok '(x) '(x) match)",
    "(0x01 0x02 + 'x def x)",
    "(1 2 + x -)",
)

_FAMILY_VERIFIERS = (
    "(((0x01 0x02 type def) ed25519_auth def))",
    "(((0x02 'foo 'n def n def) ed25519_auth def))",
    "(((() 2 'ok 0x02 result >= if) ed25519_auth def))",
    "(((n m o '(x) '(x) closure 0x01 +) ed25519_auth def))",
    "(((n m o '(x) '(x) closure 0x01 link) ed25519_auth def))",
    "(((rot 'x def 'x def) ed25519_auth def))",
    "(((swap 'x def 'x def) ed25519_auth def))",
    "(((f 'nil link 'dyn link apply) f def)"
    " ((f 'nil link 'dyn link apply) ed25519_auth def))",
    "(((ed25519_auth eval) ed25519_auth def))",
    "(((b eval) a def) ((a eval) b def) ((a eval) ed25519_auth def))",
    "(((x y +) add def)"
    " ((3 4 add '(x y) link 'dyn link apply) ed25519_auth def))",
    "(((drop 1 +) step def)"
    " ((0x0102 0 '(step eval) fold) ed25519_auth def))",
)


def _error_key(exc):
    if isinstance(exc, RuntimeError):
        return ("RuntimeError", str(exc))
    return (type(exc).__name__,)


def _run_chain(source):
    """Compile and differentially run one chain source.

    Returns one of ``"nonconforming"``, ``"refused"`` or ``"compared"``.
    Raises AssertionError on any observable divergence.
    """
    expr = parse_one(source)
    try:
        ops = compiler.compile_source(source)
    except NonConforming:
        return "nonconforming"

    evaluator = Machine(
        node=None, mode="auth", meter_limit=CHAIN_METER_LIMIT
    )
    evaluator_stack = []
    evaluator_error = None
    try:
        evaluation(evaluator, expr, evaluator_stack, Env())
    except (RuntimeError, MeterExceededError, RecursionError) as exc:
        evaluator_error = _error_key(exc)

    interpreter = Machine(
        node=None, mode="auth", meter_limit=CHAIN_METER_LIMIT
    )
    interpreter_stack = None
    interpreter_error = None
    try:
        interpreter_stack = interp.run(interpreter, ops, [], Env())
    except interp.RefuseCompiled:
        return "refused"
    except (RuntimeError, MeterExceededError, RecursionError) as exc:
        interpreter_error = _error_key(exc)

    assert evaluator_error == interpreter_error, (
        f"status mismatch for {source!r}: evaluator {evaluator_error!r}, "
        f"IR {interpreter_error!r}"
    )
    assert evaluator.meter.eval == interpreter.meter.eval, (
        f"meter.eval mismatch for {source!r}: "
        f"{evaluator.meter.eval} vs {interpreter.meter.eval}"
    )
    assert evaluator.meter.storage == interpreter.meter.storage, (
        f"meter.storage mismatch for {source!r}: "
        f"{evaluator.meter.storage} vs {interpreter.meter.storage}"
    )
    if evaluator_error is not None:
        return "compared"
    if any(not isinstance(value, Expr) for value in interpreter_stack):
        return "refused"
    assert len(evaluator_stack) == len(interpreter_stack), (
        f"stack length mismatch for {source!r}: "
        f"{evaluator_stack!r} vs {interpreter_stack!r}"
    )
    for index, (expected, actual) in enumerate(
        zip(evaluator_stack, interpreter_stack)
    ):
        assert expected.hash() == actual.hash(), (
            f"stack[{index}] mismatch for {source!r}: "
            f"{expected!r} vs {actual!r}"
        )
    return "compared"


def _run_verifier(source):
    """Run one verifier source against both machine routes."""
    verifier = parse_one(source)
    api._COMPILED.clear()
    api._NONCONFORMING.clear()
    try:
        compiler.compile_verifier(verifier)
    except NonConforming:
        return "nonconforming"

    body_hash, proof, key = b"\x01", b"\x02", b"\x03"

    def run(auto):
        machine = Machine(
            node=None,
            mode="auth",
            meter_limit=VERIFIER_METER_LIMIT,
            auto_compilation=auto,
        )
        error = None
        top = None
        try:
            top = run_verifier(machine, verifier, body_hash, proof, key)
        except (RuntimeError, MeterExceededError, RecursionError) as exc:
            error = _error_key(exc)
        return top, error, machine.meter.eval, machine.meter.storage

    reference = run(False)
    actual = run(True)
    assert reference[1] == actual[1], (
        f"verifier status mismatch for {source!r}: "
        f"{reference[1]!r} vs {actual[1]!r}"
    )
    assert reference[2] == actual[2], (
        f"verifier meter.eval mismatch for {source!r}: "
        f"{reference[2]} vs {actual[2]}"
    )
    assert reference[3] == actual[3], (
        f"verifier meter.storage mismatch for {source!r}: "
        f"{reference[3]} vs {actual[3]}"
    )
    if reference[1] is None:
        assert reference[0] is not None and actual[0] is not None
        assert reference[0].hash() == actual[0].hash(), (
            f"verifier top mismatch for {source!r}: "
            f"{reference[0]!r} vs {actual[0]!r}"
        )
    return "compared"


def _run_gate_chain(source):
    """Run one chain through the ``Machine.run`` gate on both settings.

    Returns ``"aborted"`` when both routes raised, else ``"compared"``.
    Raises AssertionError on any observable divergence.
    """
    expr = parse_one(source)

    def run(auto):
        machine = Machine(
            node=None,
            mode="auth",
            meter_limit=CHAIN_METER_LIMIT,
            auto_compilation=auto,
        )
        error = None
        top = None
        try:
            top = machine.run(expr, Env())
        except (RuntimeError, MeterExceededError, RecursionError) as exc:
            error = _error_key(exc)
        return top, error, machine.meter.eval, machine.meter.storage

    reference = run(False)
    actual = run(True)
    assert reference[1] == actual[1], (
        f"gate status mismatch for {source!r}: "
        f"{reference[1]!r} vs {actual[1]!r}"
    )
    assert reference[2] == actual[2], (
        f"gate meter.eval mismatch for {source!r}: "
        f"{reference[2]} vs {actual[2]}"
    )
    assert reference[3] == actual[3], (
        f"gate meter.storage mismatch for {source!r}: "
        f"{reference[3]} vs {actual[3]}"
    )
    if reference[1] is not None:
        return "aborted"
    assert reference[0] is not None and actual[0] is not None
    assert reference[0].hash() == actual[0].hash(), (
        f"gate top mismatch for {source!r}: "
        f"{reference[0]!r} vs {actual[0]!r}"
    )
    return "compared"


class DifferentialFuzzTests(TestCase):
    def setUp(self):
        api._COMPILED.clear()
        api._NONCONFORMING.clear()

    def test_deterministic_chain_fuzz_includes_all_critical_families(self):
        outcomes = {
            "compared": 0,
            "nonconforming": 0,
            "refused": 0,
        }
        for source in _FAMILY_CHAINS:
            outcomes[_run_chain(source)] += 1
        rng = random.Random(SEED)
        for _ in range(CHAIN_CASES):
            length = rng.randint(1, 6)
            source = (
                "("
                + " ".join(rng.choice(_CHAIN_TOKENS) for _ in range(length))
                + ")"
            )
            outcomes[_run_chain(source)] += 1
        # The fuzz must exercise both the compiled path and the sound tiers.
        self.assertGreater(outcomes["compared"], 100)
        self.assertGreater(outcomes["nonconforming"], 100)
        self.assertGreater(outcomes["refused"], 0)

    def test_deterministic_verifier_fuzz_includes_cycles_and_guards(self):
        outcomes = {
            "compared": 0,
            "nonconforming": 0,
        }
        for source in _FAMILY_VERIFIERS:
            outcomes[_run_verifier(source)] += 1
        rng = random.Random(SEED + 1)
        for _ in range(VERIFIER_CASES):
            length = rng.randint(1, 5)
            body = " ".join(
                rng.choice(_VERIFIER_TOKENS) for _ in range(length)
            )
            source = f"(({body} ed25519_auth def))"
            outcomes[_run_verifier(source)] += 1
        self.assertGreater(outcomes["compared"], 20)
        self.assertGreater(outcomes["nonconforming"], 20)

    def test_gate_fuzz_matches_reference(self):
        api._COMPILED.clear()
        api._NONCONFORMING.clear()
        outcomes = {"compared": 0, "aborted": 0}
        for source in _FAMILY_CHAINS:
            outcomes[_run_gate_chain(source)] += 1
        rng = random.Random(SEED + 2)
        for _ in range(GATE_CASES):
            length = rng.randint(1, 6)
            source = (
                "("
                + " ".join(rng.choice(_CHAIN_TOKENS) for _ in range(length))
                + ")"
            )
            outcomes[_run_gate_chain(source)] += 1
        self.assertGreater(outcomes["compared"], 50)
