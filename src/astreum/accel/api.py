"""Gate for opt-in expression acceleration.

``Machine.run`` calls :func:`run_eval` when the machine has
``auto_compilation`` enabled. ``run_eval`` compiles the ``(expr, env)`` pair
with :func:`compiler.compile_expr`, caches the compiled program by content
hash, and runs the flat IR interpreter on the machine. The mode must be
``auth`` or ``deterministic``: dynamic mode resolves names against the live
environment, which the compiled IR does not model, so it runs the reference
evaluator.

A pair that fails to compile is remembered in a permanent negative cache
and runs the reference evaluator. A compiled run that raises
``RefuseCompiled`` or leaves a non-``Expr`` value on the stack is dropped,
remembered as negative, and reruns the whole expression through the
reference evaluator from a clean meter with the remaining budget. The
observables are then identical to a pure reference run.
"""

from collections import OrderedDict
from typing import Optional, Tuple

from astreum.expression import Expr, NIL
from astreum.machine.environment import Env
from astreum.machine.main import Machine

from astreum.accel import compiler, interp
from astreum.accel.ir import NonConforming
from astreum.accel.program import CompiledProgram


# Both caches are keyed by the expression hash and the hashes of the
# environment's definition bodies. They are intentionally unsynchronized: a
# racing reader can at worst recompile a program or run one extra compiled
# attempt before it observes the negative entry; every attempt has the same
# observables as the reference route (or falls back through RefuseCompiled),
# so no divergence results. The limits bound memory: the oldest entry is
# dropped when a cache is full.
_COMPILED: "OrderedDict[tuple, CompiledProgram]" = OrderedDict()
_NONCONFORMING: "OrderedDict[tuple, None]" = OrderedDict()
_COMPILED_LIMIT = 64
_NONCONFORMING_LIMIT = 4096


def cache_key(expr: Expr, env: Env) -> Optional[Tuple]:
    """Return the cache key of one ``(expr, env)`` pair, or None.

    The key identifies the compiled program: the expression hash and the
    hash of every definition body the environment chain binds. A pair that
    cannot be keyed (not an expression, or the environment is not a valid
    definition map) is never cached and runs the reference evaluator.

    Args:
        expr: The expression to evaluate.
        env: The environment for evaluation.

    Returns:
        The cache key, or None.
    """
    if not isinstance(expr, Expr) or not isinstance(env, Env):
        return None
    try:
        definitions = compiler.env_definitions(env)
    except NonConforming:
        return None
    return (
        expr.hash(),
        tuple(
            sorted(
                (name, body.hash()) for name, body in definitions.items()
            )
        ),
    )


def _remember_compiled(key: tuple, program: CompiledProgram) -> None:
    """Store one compiled program and drop the oldest entry when full."""
    _COMPILED[key] = program
    _COMPILED.move_to_end(key)
    while len(_COMPILED) > _COMPILED_LIMIT:
        _COMPILED.popitem(last=False)


def _remember_nonconforming(key: tuple) -> None:
    """Remember one negative cache key and drop the oldest when full."""
    _NONCONFORMING[key] = None
    _NONCONFORMING.move_to_end(key)
    while len(_NONCONFORMING) > _NONCONFORMING_LIMIT:
        _NONCONFORMING.popitem(last=False)


def _run_reference_clean(
    machine: Machine,
    expr: Expr,
    env: Env,
    saved_eval: int,
    saved_storage: int,
) -> Expr:
    """Run the reference evaluator on a fresh machine and transfer the meter.

    Used when a compiled run met a shape it cannot model faithfully. The
    reference run starts from a clean meter with the remaining budget, and
    its charges are added to the caller's meter totals.

    Args:
        machine: The caller's machine, whose meter is updated.
        expr: The expression to evaluate.
        env: The environment for evaluation.
        saved_eval: The caller's eval total before the compiled attempt.
        saved_storage: The caller's storage total before the compiled
            attempt.

    Returns:
        The reference run's result expression.
    """
    remaining = None
    if machine.meter.limit is not None:
        remaining = max(
            0, machine.meter.limit - saved_eval - saved_storage
        )
    fresh = Machine(
        node=machine.node,
        mode=machine.mode,
        meter_limit=remaining,
        auto_compilation=False,
    )
    fresh.library = machine.library
    fresh.logs = machine.logs
    fresh.tx = machine.tx
    fresh.block = machine.block
    try:
        return fresh._run_reference(expr, env)
    finally:
        machine.meter.eval = saved_eval + fresh.meter.eval
        machine.meter.storage = saved_storage + fresh.meter.storage


def _fall_back(
    machine: Machine,
    key: tuple,
    expr: Expr,
    env: Env,
    saved_eval: int,
    saved_storage: int,
) -> Expr:
    """Drop a refused compiled program and rerun the reference route."""
    _COMPILED.pop(key, None)
    _remember_nonconforming(key)
    return _run_reference_clean(
        machine, expr, env, saved_eval, saved_storage
    )


def run_eval(machine: Machine, expr: Expr, env: Env) -> Expr:
    """Evaluate one expression through the compiled route or the reference.

    Args:
        machine: The machine holding the meter and the execution mode.
        expr: The expression to evaluate.
        env: The environment for evaluation.

    Returns:
        The result expression.

    Raises:
        RuntimeError: If no path is available and an operator is blocked
            in the machine mode.
    """
    if machine.mode not in ("auth", "deterministic"):
        return machine._run_reference(expr, env)
    key = cache_key(expr, env)
    if key is None:
        return machine._run_reference(expr, env)
    if key in _NONCONFORMING:
        return machine._run_reference(expr, env)

    program = _COMPILED.get(key)
    if program is None:
        try:
            program = compiler.compile_expr(expr, env)
        except NonConforming:
            _remember_nonconforming(key)
            return machine._run_reference(expr, env)
        _remember_compiled(key, program)
    else:
        _COMPILED.move_to_end(key)

    saved_eval = machine.meter.eval
    saved_storage = machine.meter.storage
    try:
        stack = interp.run(
            machine, program.entry_ops, [], env, program.blocks
        )
    except interp.RefuseCompiled:
        return _fall_back(
            machine, key, expr, env, saved_eval, saved_storage
        )
    if any(not isinstance(value, Expr) for value in stack):
        # A closure (or any non-Expr token) became observable. The
        # evaluator yields a real lex closure Expr, so refuse the compiled
        # route.
        return _fall_back(
            machine, key, expr, env, saved_eval, saved_storage
        )
    return stack[-1] if stack else NIL
