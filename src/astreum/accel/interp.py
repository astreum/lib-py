"""Interpreter for the flat IR.

The interpreter runs compiled ops on a real ``Machine``. Leaf operators go
through ``apply_operator``, so operator semantics, blocked-operator aborts
and operator charges come from the existing machine code. The interpreter
owns only the evaluator's charge sites for literals, locals, def failures
and name reads.

Locals live in a list that ``run`` creates. The list is per run, like the
evaluator's fresh environment. A ``call`` creates a fresh locals frame for
its arguments and runs the named block from the ``blocks`` table on a
fresh stack, then pushes the block's resulting top.

``iff`` mirrors ``handle_stack_if``. It pops the else, then and cond values
that the walk pushed, runs a block to re-evaluate the condition, charges
``condition.size()``, and runs the chosen arm's block. A ``None`` block
means the operand is a literal value, so the interpreter re-pushes the
popped value and charges its size.

``match`` mirrors ``handle_stack_match``. It pops fail_cl, succ_cl, succ_tag
and val, charges nothing itself, pushes the payload (``val.head``) or ``val``
and runs the chosen arm block. Underflow and an escaping error charge 1 and
push NIL. A hoisted binding uses ``maybe_get``: a set slot pushes the value
with its live size; an unset slot charges ``expr.size() + 1`` and pushes the
unbound marker.

``rec`` mirrors ``handle_stack_rec``. It pops rec2, rec1, then and pred,
runs the predicate block each iteration, charges the condition size, runs
``then`` and stops on truth, or runs rec1 and counts down. After the loop
it runs rec2 once per count. The compiler bakes the four operand sizes in.

``fold`` mirrors ``handle_stack_fold`` and ``_step``. It pops fn, acc and
value, charges ``acc.size()`` once, dispatches on the value type (bytes,
str or link) with the same per-element charges, and for each element runs
the compiled definition block on a copy of ``[acc, elem]`` after charging
the runtime step cost plus the baked lookup and ``eval`` charges.
"""

from typing import List

from astreum.accel.ir import ARITY
from astreum.expression import (
    Expr,
    NIL,
    bytes_,
    get_expr_builtin_tag,
    get_expr_tag,
    is_builtin_composite,
    link,
    str_,
    symbol,
)
from astreum.machine import OpError
from astreum.machine.environment import Env
from astreum.machine.operators._if import is_truthy
from astreum.machine.operators.main import apply_operator


# An unfilled local slot. A hoisted match binding may never be set, so a
# maybe-get must tell "never bound" apart from a real NIL value.
_UNSET = object()


class RefuseCompiled(Exception):
    """Raised when a compiled route meets a shape it cannot model faithfully.

    The public API catches this exception, clears the compiled cache entry,
    remembers the verifier as non-conforming and reruns the reference route
    from a clean meter.
    """


class _Closure:
    """A compiled lexical closure value.

    The value stays on the IR stack or in a local slot exactly like the
    evaluator's closure expression. Its ``size`` matches the evaluator
    closure expression size so def and read charges agree.
    """

    def __init__(self, block_name, nargs, captures, size):
        self.block_name = block_name
        self.nargs = nargs
        self.captures = captures
        self._size = size

    def size(self):
        return self._size


def _ensure_exprs(values, where):
    """Refuse the compiled route when an operation consumes a non-Expr.

    ``_Closure`` is an internal IR token, not a real evaluator expression.
    The evaluator can return or pass a real lex closure, so any operator,
    branch, result or fold step that would observe the token must fall back.

    Args:
        values: The stack values about to be consumed.
        where: The name of the consuming operation for the refusal message.

    Raises:
        RefuseCompiled: If any value is not an ``Expr``.
    """
    for value in values:
        if not isinstance(value, Expr):
            raise RefuseCompiled(
                f"{where} consumed a non-Expr {type(value).__name__} value"
            )


def _evaluate_runtime_expr(machine, expr, stack):
    """Evaluate a runtime literal/operator expression like the evaluator.

    Used for branch operands whose value is computed at run time (for
    example an ok/err tagged result). It is faithful only for literal
    atoms, links, quote syntax and leaf operator symbols. Any other symbol
    raises ``RefuseCompiled``: a non-operator symbol can resolve against the
    live environment (definition names and locals) in the evaluator, and a
    structural operator would run with a fresh Env instead of the live one.
    The public API then falls back to the reference route.

    Args:
        machine: The machine that holds the meter.
        expr: The expression value to re-evaluate.
        stack: The evaluation stack.

    Returns:
        The updated stack.

    Raises:
        RefuseCompiled: If the value contains a symbol the IR cannot model
            faithfully without the live environment.
    """
    if expr is None or expr is NIL:
        return stack
    if not isinstance(expr, Expr):
        raise RefuseCompiled(
            f"runtime re-evaluation of non-Expr {type(expr).__name__} "
            "is not faithful"
        )
    if expr.base == "symbol":
        if expr.value in ARITY:
            pops = ARITY[expr.value][0]
            if pops:
                _ensure_exprs(
                    stack[-pops:] if pops <= len(stack) else stack,
                    f"operator {expr.value}",
                )
            try:
                return apply_operator(machine, expr, stack, Env())
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                return stack
        raise RefuseCompiled(
            f"runtime re-evaluation of symbol {expr.value!r} is not faithful"
        )
    if expr.base == "bytes" or is_builtin_composite(expr):
        machine.meter.charge_bytes(expr.size())
        stack.append(expr)
        return stack
    if expr.base == "link":
        if expr.head is not None and expr.head.base == "symbol" and expr.head.value == "'":
            if expr.tail is None or expr.tail is NIL:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
            else:
                machine.meter.charge_bytes(expr.tail.head.size())
                stack.append(expr.tail.head)
            return stack
        if expr.head is not None:
            stack = _evaluate_runtime_expr(machine, expr.head, stack)
        if expr.tail is not None and expr.tail is not NIL:
            stack = _evaluate_runtime_expr(machine, expr.tail, stack)
        return stack
    machine.meter.charge_bytes(expr.size())
    stack.append(expr)
    return stack


def _run_branch(machine, block, value, stack, env, locals_, blocks):
    """Re-evaluate one branch value.

    A ``None`` block re-pushes a literal value (charging its size) unless
    the value is NIL, which evaluates to nothing. The ``"reeval"`` sentinel
    evaluates the value expression at run time. Otherwise the compiled
    block runs.
    """
    if block is None:
        if value is NIL:
            return stack
        _ensure_exprs((value,), "branch step")
        machine.meter.charge_bytes(value.size())
        stack.append(value)
        return stack
    if block == "reeval":
        return _evaluate_runtime_expr(machine, value, stack)
    _ensure_exprs((value,), "branch step")
    _run_ops(machine, block, stack, env, locals_, blocks)
    return stack


def _fold_step(
    machine,
    block,
    step_charge: int,
    env,
    blocks,
    acc: Expr,
    elem: Expr,
    step_locals=None,
) -> Expr:
    """Run one element of a compiled fold.

    Mirrors ``_step_for``'s per-element step: charge the live accumulator
    and element sizes plus one, charge the baked definition lookup and
    ``eval`` costs, then run the definition block on a copy of
    ``[acc, elem]``. The new accumulator is the result stack's top, or NIL
    when the block leaves the stack empty.

    Args:
        machine: The machine that holds the meter.
        block: The compiled definition body ops.
        step_charge: The baked per-element lookup and eval charge.
        env: The environment for operator calls.
        blocks: The compiled block table.
        acc: The current accumulator.
        elem: The current element.

    Returns:
        The next accumulator value.
    """
    machine.meter.charge_bytes(acc.size() + elem.size() + 1)
    machine.meter.charge_bytes(step_charge)
    inner_stack: List[Expr] = [acc, elem]
    call_locals = list(step_locals) if step_locals is not None else []
    try:
        _run_ops(machine, block, inner_stack, env, call_locals, blocks)
    except (OpError, IndexError):
        machine.meter.charge_bytes(1)
        inner_stack.append(NIL)
    if not inner_stack:
        return NIL
    return inner_stack.pop()


def run(machine, ir_ops: list, stack: List[Expr], env, blocks=None) -> List[Expr]:
    """Run IR ops on a machine.

    Args:
        machine: The machine that holds the meter and the execution mode.
        ir_ops: The IR op list.
        stack: The starting evaluation stack.
        env: The environment for operator calls.
        blocks: The compiled block table for ``call`` ops, or None.

    Returns:
        The final evaluation stack.

    Raises:
        RuntimeError: If an operator is blocked in the machine mode.
        ValueError: If an IR op has an unknown tag or block name.
    """
    return _run_ops(machine, ir_ops, stack, env, [], blocks)


def _run_ops(
    machine, ir_ops: list, stack: List[Expr], env, locals_: list, blocks
) -> List[Expr]:
    """Run IR ops against a shared locals list.

    Args:
        machine: The machine that holds the meter and the execution mode.
        ir_ops: The IR op list.
        stack: The evaluation stack.
        env: The environment for operator calls.
        locals_: The locals list, shared with nested blocks.
        blocks: The compiled block table for ``call`` ops, or None.

    Returns:
        The final evaluation stack.

    Raises:
        RuntimeError: If an operator is blocked in the machine mode.
        ValueError: If an IR op has an unknown tag or block name.
    """
    for op in ir_ops:
        tag = op[0]

        if tag == "push":
            _, expr, charge = op
            machine.meter.charge_bytes(charge)
            stack.append(expr)

        elif tag == "charge":
            _, charge = op
            machine.meter.charge_bytes(charge)

        elif tag == "op":
            _, name = op
            pops = ARITY.get(name, (0, 0))[0]
            if pops:
                _ensure_exprs(
                    stack[-pops:] if pops <= len(stack) else stack,
                    f"operator {name}",
                )
            try:
                stack = apply_operator(machine, symbol(name), stack, env)
            except (OpError, IndexError):
                # The evaluator charges 1, pushes NIL and continues.
                machine.meter.charge_bytes(1)
                stack.append(NIL)

        elif tag == "local.set":
            # The def succeeds. The compiler folded the quoted name push and
            # the def cost into one charge, and the name never reaches the
            # stack. The value is popped and stored.
            _, local, charge = op
            machine.meter.charge_bytes(charge)
            value = stack.pop()
            if local >= len(locals_):
                locals_.extend([_UNSET] * (local + 1 - len(locals_)))
            locals_[local] = value

        elif tag == "local.set_dynamic":
            # A def whose value size is only known at run time. The compiler
            # folded the quoted name push and the def name size into the
            # baked charge, then adds the live value size.
            _, local, charge = op
            if not stack:
                machine.meter.charge_bytes(charge + 1)
                stack.append(NIL)
                continue
            value = stack.pop()
            machine.meter.charge_bytes(charge + value.size())
            if local >= len(locals_):
                locals_.extend([_UNSET] * (local + 1 - len(locals_)))
            locals_[local] = value

        elif tag == "local.get":
            # A bound read pushes the value raw and charges the symbol size
            # plus the bound value size, both baked at compile time.
            _, local, charge = op
            machine.meter.charge_bytes(charge)
            stack.append(locals_[local])

        elif tag == "param.get":
            # A call parameter read pushes the bound argument raw and
            # charges the symbol size plus the argument's run-time size.
            _, local, name_size = op
            value = locals_[local]
            machine.meter.charge_bytes(name_size + value.size())
            stack.append(value)

        elif tag == "maybe_get":
            # A read of a name that only one match arm binds. A set slot is
            # the evaluator's env hit; an unset slot is the env miss, which
            # charges expr.size() + 1 and pushes the unbound marker.
            _, local, name_size = op
            if local < len(locals_) and locals_[local] is not _UNSET:
                value = locals_[local]
                machine.meter.charge_bytes(name_size + value.size())
                stack.append(value)
            else:
                machine.meter.charge_bytes(name_size + 1)
                stack.append(link(None, None))

        elif tag == "def_dup":
            # The evaluator charges the def cost, fails on the live name,
            # then charges 1 and pushes NIL. The first binding stays.
            _, charge = op
            machine.meter.charge_bytes(charge)
            stack.pop()
            stack.append(NIL)

        elif tag == "def_dup_dynamic":
            # Duplicate def of a live name with a run-time value size.
            _, charge = op
            if stack:
                value = stack.pop()
                machine.meter.charge_bytes(charge + value.size() + 1)
            else:
                machine.meter.charge_bytes(charge + 1)
            stack.append(NIL)

        elif tag == "make_closure":
            # Mirrors handle_stack_closure. The walk already pushed the
            # parameter quote and the body (or definition body). The lex
            # snapshot does not charge; only params.size + body.size does.
            _, block_name, nargs, capture_sources = op
            if len(stack) < 2:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            body = stack.pop()
            params = stack.pop()
            _ensure_exprs((params, body), "closure creation")
            if get_expr_builtin_tag(params) != "link":
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            machine.meter.charge_bytes(params.size() + body.size())
            captures = []
            for source in capture_sources:
                captures.append(locals_[source])
            size = 38 + body.size() + params.size()
            stack.append(_Closure(block_name, nargs, captures, size))

        elif tag == "apply_closure":
            # Mirrors handle_stack_apply for a lex closure: pop the closure,
            # charge the argument sizes, bind arguments in the closure block's
            # fresh frame with the captured values after them, run the block
            # on a fresh stack, and push the block's top if it left one.
            if not stack:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            fn = stack.pop()
            if not isinstance(fn, _Closure):
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            nargs = fn.nargs
            if len(stack) < nargs:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            if nargs:
                cost = sum(stack[-1 - i].size() for i in range(nargs))
                machine.meter.charge_bytes(cost)
                args = stack[-nargs:]
                del stack[-nargs:]
            else:
                machine.meter.charge_bytes(0)
                args = []
            block = None if blocks is None else blocks.get(fn.block_name)
            if block is None:
                raise ValueError(f"unknown IR block: {fn.block_name!r}")
            inner_stack: List[Expr] = []
            call_locals = list(args) + list(fn.captures)
            try:
                _run_ops(
                    machine, block, inner_stack, env, call_locals, blocks
                )
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            if inner_stack:
                stack.append(inner_stack.pop())

        elif tag == "result":
            # Mirrors handle_stack_result for tagged values. A raw value is
            # treated as a continuation and re-evaluated in the current env.
            # The compiler models the op as net zero stack effect; the
            # evaluator's error paths and continuations can grow or shrink the
            # stack, so refuse the compiled route when the applied effect is
            # not exactly zero.
            _ensure_exprs(stack, "result")
            before = len(stack)
            if not stack:
                stack.append(link(str_("stack underflow"), symbol("err")))
            else:
                top = stack.pop()
                top_tag = get_expr_tag(top)
                if (
                    get_expr_builtin_tag(top) == "link"
                    and top_tag != "link"
                ):
                    if top_tag == "err":
                        stack.append(top)
                    else:
                        stack.append(top.head)
                else:
                    continuation = top
                    if not stack:
                        stack.append(continuation)
                        stack.append(
                            link(
                                str_("no tagged value on stack"),
                                symbol("err"),
                            )
                        )
                    else:
                        tagged = stack.pop()
                        tagged_tag = get_expr_tag(tagged)
                        if not (
                            get_expr_builtin_tag(tagged) == "link"
                            and tagged_tag != "link"
                        ):
                            stack.append(tagged)
                            stack.append(continuation)
                            stack.append(
                                link(
                                    str_("expected tagged value, got raw"),
                                    symbol("err"),
                                )
                            )
                        elif tagged_tag == "err":
                            stack.append(tagged)
                        else:
                            stack.append(tagged.head)
                            stack = _evaluate_runtime_expr(
                                machine, continuation, stack
                            )
            delta = len(stack) - before
            if delta != 0:
                raise RefuseCompiled(
                    f"result changed the stack depth by {delta:+d}"
                )

        elif tag == "def_fail":
            # The evaluator pops both operands, then fails on the name tag:
            # charge 1 and push NIL. On underflow it pops nothing.
            if len(stack) >= 2:
                del stack[-2:]
            machine.meter.charge_bytes(1)
            stack.append(NIL)

        elif tag == "push_unbound":
            # The evaluator charges expr.size() + 1 and pushes the unbound
            # marker. The marker is a link with no head and no tail.
            _, expr = op
            machine.meter.charge_bytes(expr.size() + 1)
            stack.append(link(None, None))

        elif tag == "iff":
            # The walk pushed else, then and cond with their charges. The
            # condition and the chosen arm are re-evaluated here. Any OpError
            # or IndexError that escapes the nested run is caught at the
            # `if` application site: charge 1, push NIL, continue.
            _, cond_block, then_block, else_block = op
            if len(stack) < 3:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            else_value = stack.pop()
            then_value = stack.pop()
            cond_value = stack.pop()
            _ensure_exprs(
                (cond_value, then_value, else_value), "if branch"
            )
            try:
                stack = _run_branch(
                    machine,
                    cond_block,
                    cond_value,
                    stack,
                    env,
                    locals_,
                    blocks,
                )
                if not stack:
                    raise OpError("stack underflow")
                condition = stack.pop()
                _ensure_exprs((condition,), "if condition")
                machine.meter.charge_bytes(condition.size())
                if is_truthy(condition):
                    block, value = then_block, then_value
                else:
                    block, value = else_block, else_value
                stack = _run_branch(
                    machine, block, value, stack, env, locals_, blocks
                )
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)

        elif tag == "match":
            # Mirrors handle_stack_match. `match` charges nothing itself;
            # the walk already charged the three operand pushes. It pops
            # fail_cl, succ_cl, succ_tag and val, then pushes the payload
            # (val.head) or val and runs the chosen arm. Underflow and an
            # escaping OpError/IndexError charge 1 and push NIL, like the
            # evaluator's application-site catch.
            _, tag_value, succ_block, fail_block = op
            if len(stack) < 4:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            fail_cl = stack.pop()
            succ_cl = stack.pop()
            succ_tag = stack.pop()
            val = stack.pop()
            _ensure_exprs(
                (val, succ_tag, succ_cl, fail_cl), "match"
            )
            expected = (
                tag_value
                if tag_value is not None
                else getattr(succ_tag, "value", None)
            )
            matched = get_expr_tag(val) == expected
            try:
                if matched:
                    stack.append(val.head)
                    _run_ops(
                        machine, succ_block, stack, env, locals_, blocks
                    )
                else:
                    stack.append(val)
                    _run_ops(
                        machine, fail_block, stack, env, locals_, blocks
                    )
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)

        elif tag == "rec":
            # The walk pushed the four operands with their charges. `rec`
            # pops rec2, rec1, then and pred, then re-evaluates each one.
            # Every operand size is static, so the compiler baked it in.
            # An escaping OpError or IndexError is caught at the `rec`
            # application site: charge 1, push NIL, keep the partial stack.
            _, pred_block, then_block, rec1_block, rec2_block, sizes = op
            pred_size, then_size, rec1_size, rec2_size = sizes
            if len(stack) < 4:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            _ensure_exprs(stack[-4:], "rec")
            del stack[-4:]
            try:
                count = 0
                while True:
                    machine.meter.charge_bytes(pred_size)
                    stack = _run_branch(
                        machine,
                        pred_block,
                        NIL,
                        stack,
                        env,
                        locals_,
                        blocks,
                    )
                    condition = stack.pop()
                    _ensure_exprs((condition,), "rec condition")
                    machine.meter.charge_bytes(condition.size())
                    if is_truthy(condition):
                        machine.meter.charge_bytes(then_size)
                        stack = _run_branch(
                            machine,
                            then_block,
                            NIL,
                            stack,
                            env,
                            locals_,
                            blocks,
                        )
                        break
                    machine.meter.charge_bytes(rec1_size)
                    stack = _run_branch(
                        machine,
                        rec1_block,
                        NIL,
                        stack,
                        env,
                        locals_,
                        blocks,
                    )
                    count += 1
                for _ in range(count):
                    machine.meter.charge_bytes(rec2_size)
                    stack = _run_branch(
                        machine,
                        rec2_block,
                        NIL,
                        stack,
                        env,
                        locals_,
                        blocks,
                    )
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)

        elif tag == "fold":
            # Mirrors handle_stack_fold. The walk pushed value, acc and the
            # program quote; fold pops fn, acc then value, charges acc once,
            # and dispatches on the value's run-time type. An escaping
            # OpError or IndexError is caught at the operator application
            # site: charge 1 and push NIL.
            if len(op) == 4:
                _, block_name, step_charge, capture_sources = op
            else:
                _, block_name, step_charge = op
                capture_sources = []
            if capture_sources:
                step_locals = [locals_[source] for source in capture_sources]
            else:
                step_locals = None
            try:
                fn = stack.pop()
                acc = stack.pop()
                value = stack.pop()
                _ensure_exprs((value, acc, fn), "fold")
                value_tag = get_expr_tag(value)
                machine.meter.charge_bytes(acc.size())
                fn_tag = get_expr_tag(fn)
                if fn_tag != "link":
                    raise OpError(f"fn of {fn_tag}")
                block = None if blocks is None else blocks.get(block_name)
                if block is None:
                    raise ValueError(f"unknown IR block: {block_name!r}")
                if value_tag == "bytes":
                    if value.value:
                        machine.meter.charge_bytes(len(value.value))
                        for i in range(len(value.value)):
                            elem = bytes_(value.value[i:i + 1])
                            machine.meter.charge_bytes(1)
                            acc = _fold_step(
                                machine, block, step_charge, env, blocks,
                                acc, elem, step_locals,
                            )
                elif value_tag == "str":
                    if value.value:
                        machine.meter.charge_bytes(
                            len(value.value.encode("utf-8"))
                        )
                        for ch in value.value:
                            elem = str_(ch)
                            machine.meter.charge_bytes(
                                len(ch.encode("utf-8"))
                            )
                            acc = _fold_step(
                                machine, block, step_charge, env, blocks,
                                acc, elem, step_locals,
                            )
                elif value_tag == "link":
                    if value is not NIL and value.head is not None:
                        current = value
                        while (
                            get_expr_builtin_tag(current) == "link"
                            and current.head is not None
                        ):
                            machine.meter.charge_bytes(current.head.size())
                            acc = _fold_step(
                                machine, block, step_charge, env, blocks,
                                acc, current.head, step_locals,
                            )
                            if current.tail is NIL or current.tail is None:
                                break
                            current = current.tail
                else:
                    raise OpError(f"fold of {value_tag}")
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            stack.append(acc)

        elif tag == "call":
            # Mirrors handle_stack_apply for a ``dyn`` function: charge the
            # argument sizes before popping, bind the arguments to a fresh
            # locals frame, run the block on a fresh stack, and push the
            # resulting top. Underflow before the cost charges 1 and pushes
            # NIL without popping, like apply's escaping IndexError.
            _, block_name, nargs = op
            if len(stack) < nargs:
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            if nargs:
                cost = sum(stack[-1 - i].size() for i in range(nargs))
                machine.meter.charge_bytes(cost)
                args = stack[-nargs:]
                del stack[-nargs:]
            else:
                machine.meter.charge_bytes(0)
                args = []
            block = None if blocks is None else blocks.get(block_name)
            if block is None:
                raise ValueError(f"unknown IR block: {block_name!r}")
            inner_stack: List[Expr] = []
            call_locals = list(args)
            try:
                _run_ops(
                    machine, block, inner_stack, env, call_locals, blocks
                )
            except (OpError, IndexError):
                machine.meter.charge_bytes(1)
                stack.append(NIL)
                continue
            if inner_stack:
                stack.append(inner_stack.pop())

        else:
            raise ValueError(f"unknown IR op: {tag!r}")

    return stack
