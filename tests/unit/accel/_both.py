"""Differential helpers: run one program on the evaluator and on the IR path.

A source is a bare sequence of items, for example ``0x05 0x07 +``. The
helper adds the outer parentheses that make the items one chain.
"""

import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.accel import compiler, interp
from astreum.consensus.transaction.auth import ED25519_CALL, definition_env
from astreum.expression import NIL, Expr, bytes_, link
from astreum.machine import Env, parse, tokenize
from astreum.machine.evaluator import evaluation
from astreum.machine.main import Machine

# Meter.charge is a no-op when the limit is None, so an unlimited machine
# never accumulates a total. The auth path always carries a cost limit
# (see consensus/transaction/auth.py). This limit is high enough that no
# test program reaches it, and it makes the meter comparison real.
METER_LIMIT = 1 << 40


def parse_one(source: str) -> Expr:
    """Parse a source string that holds exactly one expression.

    Args:
        source: The source text to parse.

    Returns:
        The parsed expression.

    Raises:
        AssertionError: If tokens remain after the first expression.
    """
    expr, rest = parse(tokenize(source))
    if rest:
        raise AssertionError(f"trailing tokens: {rest!r}")
    return expr


def _chain(source: str) -> Expr:
    """Parse a bare item sequence as one runnable chain.

    Args:
        source: The item sequence, without the outer parentheses.

    Returns:
        The chain expression.
    """
    return parse_one("(" + source + ")")


def assert_both(source: str) -> Optional[Expr]:
    """Run one program on both paths and assert the chain observables.

    The evaluator runs the parsed chain on a fresh auth machine. The IR path
    runs the compiled chain on a second fresh auth machine. Both paths must
    agree on the full final operand stack, ``meter.eval`` and
    ``meter.storage``. For a conforming program the compiled path mirrors
    the evaluator's operand stack exactly: locals live off-stack, and env and
    locals never appear on the operand stack. The full-stack check catches a
    pop-count regression that would leave the top and the meters unchanged.
    When the evaluator aborts with ``RuntimeError``, the IR path must abort
    the same way, and both meters must still agree.

    Args:
        source: The item sequence, without the outer parentheses.

    Returns:
        The agreed final top value, or None when both paths aborted with
        ``RuntimeError``.
    """
    expr = _chain(source)
    ops = compiler.compile_source("(" + source + ")")

    evaluator = Machine(node=None, mode="auth", meter_limit=METER_LIMIT)
    evaluator_stack = []
    evaluator_top = None
    evaluator_error = None
    try:
        evaluation(evaluator, expr, evaluator_stack, Env())
        evaluator_top = evaluator_stack[-1] if evaluator_stack else NIL
    except RuntimeError as exc:
        evaluator_error = exc

    interpreter = Machine(node=None, mode="auth", meter_limit=METER_LIMIT)
    if evaluator_error is not None:
        try:
            interp.run(interpreter, ops, [], Env())
        except RuntimeError:
            pass
        else:
            raise AssertionError(
                f"evaluator raised {evaluator_error!r}; the IR path did not raise"
            )
        assert evaluator.meter.eval == interpreter.meter.eval, (
            f"meter.eval mismatch for {source!r}: "
            f"evaluator {evaluator.meter.eval}, IR {interpreter.meter.eval}"
        )
        assert evaluator.meter.storage == interpreter.meter.storage, (
            f"meter.storage mismatch for {source!r}: "
            f"evaluator {evaluator.meter.storage}, IR {interpreter.meter.storage}"
        )
        return

    stack = interp.run(interpreter, ops, [], Env())
    ir_top = stack[-1] if stack else NIL

    assert len(evaluator_stack) == len(stack), (
        f"stack length mismatch for {source!r}: "
        f"evaluator {evaluator_stack!r}, IR {stack!r}"
    )
    for index, (expected, actual) in enumerate(zip(evaluator_stack, stack)):
        assert expected.hash() == actual.hash(), (
            f"stack[{index}] mismatch for {source!r}: "
            f"evaluator {evaluator_stack!r}, IR {stack!r}"
        )
    assert evaluator_top.hash() == ir_top.hash(), (
        f"top mismatch for {source!r}: "
        f"evaluator {evaluator_top!r}, IR {ir_top!r}"
    )
    assert evaluator.meter.eval == interpreter.meter.eval, (
        f"meter.eval mismatch for {source!r}: "
        f"evaluator {evaluator.meter.eval}, IR {interpreter.meter.eval}"
    )
    assert evaluator.meter.storage == interpreter.meter.storage, (
        f"meter.storage mismatch for {source!r}: "
        f"evaluator {evaluator.meter.storage}, IR {interpreter.meter.storage}"
    )
    return ir_top


def assert_both_with_defs(verifier_source: str) -> Optional[Expr]:
    """Compile a verifier from definition cells and run its ABI entry.

    Args:
        verifier_source: The verifier source text: a chain of definition
            cells that includes ``ed25519_auth``.

    Returns:
        The agreed final top value, or None when both paths aborted with
        ``RuntimeError``.

    Raises:
        AssertionError: If the compiled and evaluator paths disagree.
    """
    verifier = parse_one(verifier_source)
    prog = compiler.compile_verifier(verifier)
    return assert_auth_entry(
        prog, body_hash=b"\x01", proof=b"\x02", key=b"\x03"
    )


def assert_auth_entry(
    prog, *, body_hash: bytes, proof: bytes, key: bytes
) -> Optional[Expr]:
    """Run the compiled verifier through the ABI entry on both paths.

    Builds the entry chain exactly as ``auth.run_verifier`` does:
    ``link(bytes_(body_hash), link(bytes_(proof), link(bytes_(key),
    ED25519_CALL)))``. The evaluator uses ``definition_env`` from the
    verifier the compiled program came from. The compiled path pushes the
    three ABI literals with the evaluator's literal charges, then runs
    ``prog.entry_ops`` against ``prog.blocks``.

    Args:
        prog: The compiled verifier, with ``entry_ops``, ``blocks`` and the
            source ``verifier``.
        body_hash: The body hash bytes.
        proof: The proof bytes.
        key: The account key bytes.

    Returns:
        The final top value (the two paths agree), or None when both paths
        aborted with ``RuntimeError``.

    Raises:
        AssertionError: If the two paths disagree on any observable.
    """
    verifier = getattr(prog, "source", None)
    if verifier is None:
        raise AssertionError("compiled program carries no source verifier")
    env = definition_env(verifier)
    run_expr = link(
        bytes_(body_hash),
        link(bytes_(proof), link(bytes_(key), ED25519_CALL)),
    )

    evaluator = Machine(node=None, mode="auth", meter_limit=METER_LIMIT)
    evaluator_stack = []
    evaluator_error = None
    try:
        evaluation(evaluator, run_expr, evaluator_stack, env)
    except RuntimeError as exc:
        evaluator_error = exc

    interpreter = Machine(node=None, mode="auth", meter_limit=METER_LIMIT)
    literals = [bytes_(body_hash), bytes_(proof), bytes_(key)]
    abi_ops = [("push", literal, literal.size()) for literal in literals]
    if evaluator_error is not None:
        try:
            interp.run(
                interpreter, abi_ops + prog.entry_ops, [], Env(), prog.blocks
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError(
                f"evaluator raised {evaluator_error!r}; the IR path did not raise"
            )
        assert evaluator.meter.eval == interpreter.meter.eval, (
            f"meter.eval mismatch: evaluator {evaluator.meter.eval}, "
            f"IR {interpreter.meter.eval}"
        )
        assert evaluator.meter.storage == interpreter.meter.storage, (
            f"meter.storage mismatch: evaluator {evaluator.meter.storage}, "
            f"IR {interpreter.meter.storage}"
        )
        return None

    stack = interp.run(
        interpreter, abi_ops + prog.entry_ops, [], Env(), prog.blocks
    )
    evaluator_top = evaluator_stack[-1] if evaluator_stack else NIL
    ir_top = stack[-1] if stack else NIL

    assert len(evaluator_stack) == len(stack), (
        f"stack length mismatch: evaluator {evaluator_stack!r}, IR {stack!r}"
    )
    for index, (expected, actual) in enumerate(zip(evaluator_stack, stack)):
        assert expected.hash() == actual.hash(), (
            f"stack[{index}] mismatch: evaluator {evaluator_stack!r}, "
            f"IR {stack!r}"
        )
    assert evaluator_top.hash() == ir_top.hash(), (
        f"top mismatch: evaluator {evaluator_top!r}, IR {ir_top!r}"
    )
    assert evaluator.meter.eval == interpreter.meter.eval, (
        f"meter.eval mismatch: evaluator {evaluator.meter.eval}, "
        f"IR {interpreter.meter.eval}"
    )
    assert evaluator.meter.storage == interpreter.meter.storage, (
        f"meter.storage mismatch: evaluator {evaluator.meter.storage}, "
        f"IR {interpreter.meter.storage}"
    )
    return ir_top


def auth_pair(
    verifier: Expr,
    body_hash: bytes,
    proof: bytes,
    auth_key: bytes,
) -> tuple:
    """Return the ``(expr, env)`` pair ``auth.run_verifier`` hands ``run``.

    Args:
        verifier: The verifier expression.
        body_hash: The hash the proof signs.
        proof: The proof bytes.
        auth_key: The account's key material.

    Returns:
        ``(run_expr, definition_env(verifier))``.
    """
    run_expr = link(
        bytes_(body_hash),
        link(bytes_(proof), link(bytes_(auth_key), ED25519_CALL)),
    )
    return run_expr, definition_env(verifier)


def _clone_env(env) -> Env:
    """Return a fresh copy of an environment chain.

    A reference run may mutate its environment through a top-level def, so
    each route receives its own copy.
    """
    if env is None:
        return Env()
    parent = _clone_env(env.parent) if env.parent is not None else None
    return Env(data=dict(env.data), parent=parent)


def gate_observables(expr, env, *, auto, mode="auth", limit=METER_LIMIT):
    """Run ``(expr, env)`` through ``Machine.run`` and capture observables.

    Args:
        expr: The expression to evaluate.
        env: The environment, copied before the run.
        auto: The ``auto_compilation`` setting of the fresh machine.
        mode: The machine mode.
        limit: The meter limit.

    Returns:
        ``(top, error, meter_eval, meter_storage)``; ``error`` is the
        ``RuntimeError`` message or None.
    """
    machine = Machine(
        node=None,
        mode=mode,
        meter_limit=limit,
        auto_compilation=auto,
    )
    top = None
    error = None
    try:
        top = machine.run(expr, _clone_env(env))
    except RuntimeError as exc:
        error = str(exc)
    return top, error, machine.meter.eval, machine.meter.storage


def assert_gate_both(expr, env=None, mode="auth", limit=METER_LIMIT):
    """Run ``(expr, env)`` on the reference and gate machines and compare.

    Args:
        expr: The expression to evaluate.
        env: The environment, or None for an empty environment.
        mode: The machine mode.
        limit: The meter limit.

    Returns:
        The agreed top expression, or None when both runs aborted.

    Raises:
        AssertionError: If the two routes disagree on status, top, or a
            meter total.
    """
    reference = gate_observables(expr, env, auto=False, mode=mode, limit=limit)
    actual = gate_observables(expr, env, auto=True, mode=mode, limit=limit)
    assert reference[1] == actual[1], (
        f"status mismatch: reference {reference[1]!r}, gate {actual[1]!r}"
    )
    assert reference[2] == actual[2], (
        f"meter.eval mismatch: reference {reference[2]}, gate {actual[2]}"
    )
    assert reference[3] == actual[3], (
        f"meter.storage mismatch: reference {reference[3]}, "
        f"gate {actual[3]}"
    )
    if reference[1] is not None:
        return None
    assert reference[0] is not None and actual[0] is not None
    assert reference[0].hash() == actual[0].hash(), (
        f"top mismatch: reference {reference[0]!r}, gate {actual[0]!r}"
    )
    return actual[0]
