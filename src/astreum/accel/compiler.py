"""Compiler from chain expressions to the flat IR.

``compile_expr`` compiles any expression against the definition bindings of
an environment. ``compile_verifier`` compiles the auth artifact shape: a
verifier's definition cells and the fixed ABI entry call. Both emit the
same IR ops and blocks.

The compiler walks one chain in order. A literal item becomes a push with
its charge baked in. A leaf operator item becomes an op. A ``def`` whose
value is a literal and whose name is a quoted symbol binds a local. A name
read becomes a local get, and an unbound name in a standalone chain becomes
the evaluator's unbound-marker push. Inside a definition body an unknown
bare name is rejected as unsupported capture: a ``dyn`` call chains the
caller's environment, so such a read would resolve against another frame.
A quoted item that is not a def name becomes a data push, the three values
before ``if`` become an ``iff``, the four values before ``rec`` become a
``rec`` loop, the tag and two closures before ``match`` become a ``match``
op, the ``dyn`` call idiom ``NAME '(params) link 'dyn link apply`` becomes a
static ``call``, a lex closure idiom ``'(params) TARGET closure [apply]``
compiles its target definition or quoted body into a closure value/blocks
(with lexical captures), ``NAME eval`` inlines the definition body in the
caller context, and ``fold`` compiles either ``'(NAME eval)`` over the
definition's block or any quoted program as a synthetic step block. A plain
bare definition name whose body is a literal constant pushes the bound value
raw with its static lookup charge. Other items raise ``NonConforming``.

A ``def`` inside a ``match`` arm binds into the caller's frame, so its local
slot is allocated at the match site and the arm emits ``local.set``. A read
after the match whose name only one arm binds uses ``maybe_get``: the live
charge and value follow the set/unset slot, like the evaluator's env hit and
env miss. A name that both arms bind is definitely bound after the join.

Charge parity with the evaluator is exact. The evaluator charges for the
literal push, for the quoted value push, for the def, for a bound read and
for an unbound read. The compiler folds the quoted name push into the def
op, so the def charge holds both parts. ``if`` re-evaluates its operands:
the three item pushes charge in the walk, then ``iff`` runs a block for the
condition, charges ``condition.size()`` at run time, and runs the chosen
arm's block. ``rec`` also re-evaluates its operands: the four item pushes
charge in the walk, and the loop charges each operand's size, which is
static for a quoted item or a literal. A call charges the definition-name
lookup, the two quotes and the two links as a static prefix, then charges
the argument sizes at run time like the machine's ``apply``. Parameter
reads charge the symbol size plus the bound value size at run time.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from astreum.expression import (
    Expr,
    NIL,
    get_expr_builtin_tag,
    is_builtin_composite,
)
from astreum.machine import parse, tokenize
from astreum.machine.environment import Env
from astreum.machine.operators.main import OPERATOR_LIST

from astreum.accel.ir import ARITY, NonConforming
from astreum.accel.program import CompiledProgram


@dataclass
class _ProgramState:
    """State shared by every block compiled for one verifier.

    Attributes:
        definitions: The definition body of each name.
        blocks: The completed block of each compiled block.
        signatures: The parameter-name tuple each definition is called with.
        block_depths: The final static depth of each completed block.
        compiling: The names whose blocks are in progress (cycle guard).
        next_block_id: The suffix for the next synthetic block name.
    """

    definitions: Dict[str, Expr] = field(default_factory=dict)
    blocks: Dict[str, list] = field(default_factory=dict)
    signatures: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    block_depths: Dict[str, int] = field(default_factory=dict)
    compiling: Set[str] = field(default_factory=set)
    next_block_id: int = 0


@dataclass
class _ClosureInfo:
    """Static shape of a closure value.

    Attributes:
        block_name: The compiled block the closure body runs.
        nargs: The number of arguments the body binds.
        returns: True when the body leaves one result value.
    """

    block_name: str
    nargs: int
    returns: bool


@dataclass
class _Allocation:
    """Local slots shared by the arms of one match.

    Attributes:
        next_local: The index for the next new local.
        slots: The slot of each name that a match arm allocates.
    """

    next_local: int
    slots: Dict[str, int] = field(default_factory=dict)


@dataclass
class Ctx:
    """Compilation context.

    Attributes:
        depth: The stack depth delta after the items compiled so far.
        locals: The local index of each defined name.
        next_local: The index for the next new local.
        local_sizes: The size of the value bound to each local index, or
            ``None`` for a call parameter or a join whose live size varies.
        state: The program state when compiling a verifier, or ``None`` for
            a standalone chain.
        in_definition: True when compiling a definition body, where an
            unknown bare name would capture from the caller's frame.
        maybe_bound: The names whose local was set by only one match arm, so
            a later read must test the slot at run time.
        allocations: The slot allocator shared by the current match arms, or
            ``None`` outside a match.
        local_closures: The static closure shape of locals bound to closures.
        parent_bound: The captured names that live in a closure's parent
            environment; a def of one would shadow the parent binding.
        literal_locals: The names whose bound value is a provably literal
            expression, so a branch re-push is faithful for a read.
        forbid_def_reason: When not None, a quoted-name def in this frame
            raises NonConforming; the evaluator frame persists across steps
            or iterations where the IR frame is fresh.
        exact: True when ``depth`` is the exact stack depth. It becomes
            False after a conservative control-flow join or inside a branch
            block that runs on top of an existing base stack.
        base_depth: Lower bound of stack values below the tracked notes that
            a branch block or arm can consume (its enclosing stack).
    """

    depth: int = 0
    locals: Dict[str, int] = field(default_factory=dict)
    next_local: int = 0
    local_sizes: Dict[int, Optional[int]] = field(default_factory=dict)
    state: Optional[_ProgramState] = None
    in_definition: bool = False
    maybe_bound: Set[str] = field(default_factory=set)
    allocations: Optional[_Allocation] = None
    local_closures: Dict[str, _ClosureInfo] = field(default_factory=dict)
    parent_bound: Set[str] = field(default_factory=set)
    literal_locals: Set[str] = field(default_factory=set)
    forbid_def_reason: Optional[str] = None
    exact: bool = True
    base_depth: int = 0


@dataclass
class _BranchValue:
    """One walked value that ``if``, ``rec`` or ``match`` can use.

    Attributes:
        kind: ``"quote"`` (the pushed value is a data chain, so
            re-evaluation runs the inner expression), ``"literal"``
            (re-evaluation re-pushes the value), ``"scalar"`` (a computed
            literal, so the interpreter re-pushes the popped value),
            ``"compare"`` (a comparison result: bytes or NIL),
            ``"tagged"`` (an ``ok``/``err`` wrapped value), ``"if_result"``
            (the value left by an ``if``), ``"closure"``, or ``"other"``
            (not usable as a branch or loop operand).
        expr: The quote inner or the literal expression.
        walk_delta: The stack depth change from walking the item.
        size: The static value size when known.
        closure: The static closure shape for a closure value.
        reeval_safe: True when the runtime value is provably literal or
            operator-only for re-evaluation; False when it provably contains
            an env-resolvable symbol or non-leaf operator; None when only a
            run-time guard can tell.
    """

    kind: str
    expr: Optional[Expr] = None
    walk_delta: int = 1
    size: Optional[int] = None
    closure: Optional[_ClosureInfo] = None
    reeval_safe: Optional[bool] = None


# Leaf operators whose result is always a one-byte bytes literal on success
# or NIL on failure. Re-evaluating such a result charges its live size and
# re-pushes it, or does nothing for NIL.
_LITERAL_RESULT_OPS = frozenset({"is_eq", "<", ">", "<=", ">="})

# Leaf operators that return a literal value or NIL on failure, so a branch
# re-evaluation re-pushes the live value (or nothing for NIL).
_SCALAR_RESULT_OPS = frozenset({
    "+", "-", "*", "/", "%", "&", "|", "^", "~", "<<",
    "bytes", "int", "str",
})

# A branch block sentinel: the interpreter evaluates the popped operand value
# as an expression, mirroring ``evaluation`` on a computed branch value.
REEVAL_BLOCK = "reeval"


def _nil_note() -> _BranchValue:
    """Return a stack note for the evaluator's error-path NIL value."""
    return _BranchValue("scalar", NIL, 1, size=NIL.size(), reeval_safe=True)


def _check_note_invariant(ctx: Ctx, recent: List[_BranchValue]) -> None:
    """Reject a stack note list that over-represents the static stack.

    Every note stands for one value the evaluator has on the stack. A note
    beyond ``ctx.depth`` would let a later ``def`` or branch bind a phantom
    value, so non-conforming input tiers instead of compiling.

    Args:
        ctx: The compilation context.
        recent: The stack notes.

    Returns:
        None

    Raises:
        NonConforming: If the notes exceed the static stack depth or the
            depth is negative.
    """
    total = ctx.depth + ctx.base_depth
    if total < 0 or len(recent) > total:
        raise NonConforming(
            f"stack notes over-represent the stack: depth={total}, "
            f"notes={len(recent)}"
        )


def _is_reeval_safe(expr: Expr) -> bool:
    """Tell whether re-evaluating an expression is faithful without env.

    The runtime re-evaluator handles literal atoms, links, quote syntax and
    leaf operator symbols. Any other symbol can resolve against the live
    environment or is a structural operator with a fresh-env mismatch, so it
    is not provably safe.

    Args:
        expr: The expression to check.

    Returns:
        True when every reachable atom is a literal, quote syntax, or an
        ``ARITY`` leaf operator symbol.
    """
    if expr is None or expr is NIL:
        return True
    if expr.base == "symbol":
        return expr.value in ARITY
    if expr.base == "link":
        if (
            expr.head is not None
            and expr.head.base == "symbol"
            and expr.head.value == "'"
        ):
            return True
        head_safe = expr.head is None or _is_reeval_safe(expr.head)
        tail_safe = expr.tail is None or _is_reeval_safe(expr.tail)
        return head_safe and tail_safe
    return True


def _block_ctx(ctx: Ctx, exact: bool = True, base_depth: int = 0) -> Ctx:
    """Return a fresh context for compiling one block.

    Args:
        ctx: The outer compilation context.
        exact: Whether the block's relative stack depth is exact.
        base_depth: The stack values below the block's starting stack.

    Returns:
        A context with the same bindings and a zero starting depth.
    """
    return Ctx(
        depth=0,
        locals=dict(ctx.locals),
        next_local=ctx.next_local,
        local_sizes=dict(ctx.local_sizes),
        state=ctx.state,
        in_definition=ctx.in_definition,
        maybe_bound=set(ctx.maybe_bound),
        allocations=ctx.allocations,
        local_closures=dict(ctx.local_closures),
        parent_bound=set(ctx.parent_bound),
        literal_locals=set(ctx.literal_locals),
        forbid_def_reason=ctx.forbid_def_reason,
        exact=ctx.exact and exact,
        base_depth=base_depth,
    )


def _is_empty_parens(item: Expr) -> bool:
    """Tell whether an item is the parser's ``()`` empty-list literal."""
    return (
        item.base == "link"
        and not is_builtin_composite(item)
        and item.head is not None
        and item.head.base == "symbol"
        and item.head.value == "'"
        and (item.tail is None or item.tail is NIL)
    )


def _items_for_expr(expr: Expr) -> List[Expr]:
    """Return the chain items of a body expression.

    A body that is itself a quote expression or the ``()`` empty-list
    literal is one item, not a chain holding the quote marker and its inner
    expression.

    Args:
        expr: The body expression.

    Returns:
        The items in evaluation order.
    """
    if _quote_inner(expr) is not None or _is_empty_parens(expr):
        return [expr]
    return chain_items(expr)


def _branch_block(
    value: _BranchValue,
    ctx: Ctx,
    forbid_def_reason: Optional[str] = None,
    exact: bool = True,
    base_depth: int = 0,
) -> Tuple[Optional[list], int]:
    """Compile the re-evaluation block of one branch or loop operand.

    Args:
        value: The walked operand.
        ctx: The outer compilation context.
        forbid_def_reason: When not None, overrides the context's
            ``forbid_def_reason`` for the compiled quote block.

    Returns:
        The block ops (None means the interpreter re-pushes the popped
        value) and the block's depth delta.

    Raises:
        NonConforming: If the operand is not block-capable, if a provably
            env-dependent value would use the runtime re-evaluator, or if
            its block cannot be compiled.
    """
    if value.kind == "quote":
        block_ctx = _block_ctx(ctx, exact=exact, base_depth=base_depth)
        if forbid_def_reason is not None:
            block_ctx.forbid_def_reason = forbid_def_reason
        block = compile_chain(_items_for_expr(value.expr), block_ctx)
        return block, block_ctx.depth
    if value.kind == "literal":
        return [("push", value.expr, value.expr.size())], 1
    if value.kind in ("scalar", "compare"):
        return None, 1
    if value.kind in ("tagged", "if_result"):
        if value.reeval_safe is False:
            raise NonConforming(
                "branch operand cannot be re-evaluated faithfully: "
                "env-dependent or non-leaf symbol"
            )
        return REEVAL_BLOCK, 1
    raise NonConforming(f"operand is not a quoted chain or literal: {value!r}")


def chain_items(expr: Expr) -> List[Expr]:
    """Return the items of a right-linked chain.

    Args:
        expr: The chain expression.

    Returns:
        The items in chain order. A lone literal is a one-item chain.

    Raises:
        NonConforming: If the expression is not a chain.
    """
    if expr is NIL:
        return []
    if expr.base != "link" or is_builtin_composite(expr):
        return [expr]

    items: List[Expr] = []
    current = expr
    while current is not None and current is not NIL:
        if (
            current.base != "link"
            or is_builtin_composite(current)
            or current.head is None
            or current.head_hash is not None
        ):
            raise NonConforming(f"not a chain element: {current!r}")
        items.append(current.head)
        current = current.tail
    if current is None:
        raise NonConforming("chain does not end in nil")
    return items


def _expand_plain_links(items: List[Expr]) -> List[Expr]:
    """Flatten plain nested chains into the enclosing item sequence.

    The evaluator evaluates a non-quote, non-literal link item as an inline
    chain against the same stack, environment and locals frame. Splitting
    the nested chain into its items preserves that order and every charge.

    Args:
        items: The chain items in evaluation order.

    Returns:
        The items with every plain nested chain expanded in place.
    """
    expanded: List[Expr] = []
    for item in items:
        if (
            item.base == "link"
            and not is_builtin_composite(item)
            and _quote_inner(item) is None
            and not _is_empty_parens(item)
        ):
            expanded.extend(_expand_plain_links(chain_items(item)))
        else:
            expanded.append(item)
    return expanded


def _quote_inner(item: Expr) -> Optional[Expr]:
    """Return the quoted expression of a quote item.

    A quote is ``link(symbol("'"), link(inner, NIL))``. The evaluator pushes
    ``inner`` and charges ``inner.size()``. The compiler supports a quote in
    front of ``def`` (a name binding) and in value position (a data push).

    Args:
        item: The chain item.

    Returns:
        The quoted expression, or None if the item is not a quote.
    """
    if item.base != "link" or is_builtin_composite(item):
        return None
    if item.head is None or item.head.base != "symbol" or item.head.value != "'":
        return None
    if item.tail is None or item.tail is NIL or item.tail.head is None:
        return None
    if item.tail.tail is not NIL:
        raise NonConforming(f"quote of several items is not supported: {item!r}")
    return item.tail.head


def _is_symbol(item: Expr, name: str) -> bool:
    """Tell whether an item is the named symbol."""
    return item.base == "symbol" and item.value == name


def _provably_non_symbol(note: _BranchValue) -> bool:
    """Tell whether a stack note is statically known not to be a symbol.

    The ``def`` operator binds only a run-time symbol name. A name value that
    is a quoted chain or literal, NIL, or the unbound marker can never be a
    symbol, so the evaluator always takes the ``def`` error path. Any other
    note could be a symbol at run time and must tier instead of compiling to
    ``def_fail``.

    Args:
        note: The stack note for the top value.

    Returns:
        True when the value cannot be a symbol.
    """
    if note.kind == "unbound":
        return True
    if note.kind == "literal":
        return note.expr is not None
    if note.kind == "quote":
        return note.expr is not None and note.expr.base != "symbol"
    if note.kind == "scalar":
        return note.expr is NIL
    return False


def _call_param_names(params_expr: Expr) -> Tuple[str, ...]:
    """Read the parameter names of a call from its quoted parameter chain.

    The loop mirrors ``handle_stack_apply``'s parameter walk: a link with a
    symbol head yields one name and the walk follows the tail; any other
    value ends the walk.

    Args:
        params_expr: The expression inside the parameter quote.

    Returns:
        The parameter names in call order (the first name is the lowest
        argument on the stack).

    Raises:
        NonConforming: If a parameter is not a symbol or a name repeats.
    """
    names: List[str] = []
    node = params_expr
    while (
        node is not None
        and get_expr_builtin_tag(node) == "link"
        and node.head is not None
    ):
        if node.head.base != "symbol":
            raise NonConforming(f"call parameter is not a symbol: {node.head!r}")
        names.append(node.head.value)
        node = node.tail
    if len(set(names)) != len(names):
        raise NonConforming(f"call repeats a parameter name: {names!r}")
    return tuple(names)


def _match_call_items(items: List[Expr]) -> Optional[Tuple[Expr, Expr]]:
    """Match the six items of a ``dyn`` call idiom.

    Args:
        items: A window of chain items starting at the candidate name.

    Returns:
        ``(params_expr, dyn_expr)`` when the window is
        ``NAME '(params) link 'dyn link apply``; otherwise None.
    """
    if len(items) != 6:
        return None
    if items[0].base != "symbol":
        return None
    params_inner = _quote_inner(items[1])
    if params_inner is None or not _is_symbol(items[2], "link"):
        return None
    dyn_inner = _quote_inner(items[3])
    if dyn_inner is None or not _is_symbol(dyn_inner, "dyn"):
        return None
    if not _is_symbol(items[4], "link") or not _is_symbol(items[5], "apply"):
        return None
    return params_inner, dyn_inner


def _record_signature(state: _ProgramState, name: str, params: Tuple[str, ...]) -> None:
    """Record one call signature and reject a conflicting one.

    Args:
        state: The program state.
        name: The definition name.
        params: The parameter names of this call site.

    Returns:
        None

    Raises:
        NonConforming: If another call site named a different parameter list.
    """
    known = state.signatures.get(name)
    if known is not None and known != params:
        raise NonConforming(
            f"conflicting call parameters for {name}: {known!r} vs {params!r}"
        )
    state.signatures[name] = params


def _ensure_block(
    state: _ProgramState,
    name: str,
    params: Tuple[str, ...],
    initial_stack: Optional[List["_BranchValue"]] = None,
) -> None:
    """Compile the block of one definition if it is not compiled yet.

    Args:
        state: The program state, updated with the new block.
        name: The definition name.
        params: The parameter names the block binds to locals 0..n-1.
        initial_stack: Optional branch notes for values already on the stack
            when the block starts (a fold step runs on ``[acc, elem]``).

    Returns:
        None

    Raises:
        NonConforming: If the call signature conflicts with another call,
            if a static call cycle is found, or if the definition body does
            not compile.
    """
    _record_signature(state, name, params)
    if name in state.blocks:
        return
    if name in state.compiling:
        raise NonConforming(f"cyclic definition call: {name}")
    state.compiling.add(name)
    try:
        block_ctx = Ctx(
            depth=0,
            locals={param: index for index, param in enumerate(params)},
            next_local=len(params),
            local_sizes={index: None for index in range(len(params))},
            state=state,
            in_definition=True,
        )
        body = state.definitions[name]
        ops = compile_chain(
            _items_for_expr(body), block_ctx, initial_stack=initial_stack
        )
        state.blocks[name] = ops
        state.block_depths[name] = block_ctx.depth
    finally:
        state.compiling.discard(name)


def _compile_synthetic_block(
    state: _ProgramState,
    prefix: str,
    items: List[Expr],
    params: Tuple[str, ...],
    outer_ctx: Optional[Ctx],
    forbid_def_reason: Optional[str] = None,
    initial_stack: Optional[List["_BranchValue"]] = None,
) -> Tuple[str, List[int], Ctx]:
    """Compile a synthetic body block with parameters and lexical captures.

    Args:
        state: The program state, updated with the new block.
        prefix: The prefix of the synthetic block name.
        items: The body chain items.
        params: The parameter names bound to locals 0..n-1.
        outer_ctx: The compiling context whose locals the body captures, or
            None when the block captures nothing.
        forbid_def_reason: When not None, a quoted-name def in this block
            raises NonConforming.

    Returns:
        ``(block_name, capture_sources, block_ctx)``. ``capture_sources``
        lists the caller local indices copied after the parameters.
    """
    callee_locals: Dict[str, int] = {}
    callee_sizes: Dict[int, Optional[int]] = {}
    for index, param in enumerate(params):
        callee_locals[param] = index
        callee_sizes[index] = None
    next_local = len(params)
    capture_sources: List[int] = []
    local_closures: Dict[str, _ClosureInfo] = {}
    parent_bound: Set[str] = set()
    literal_locals: Set[str] = set()
    if outer_ctx is not None:
        for name, source in outer_ctx.locals.items():
            if name in callee_locals:
                continue
            if name in outer_ctx.maybe_bound:
                continue
            callee_locals[name] = next_local
            callee_sizes[next_local] = outer_ctx.local_sizes.get(source)
            capture_sources.append(source)
            parent_bound.add(name)
            if name in outer_ctx.local_closures:
                local_closures[name] = outer_ctx.local_closures[name]
            if name in outer_ctx.literal_locals:
                literal_locals.add(name)
            next_local += 1
    block_ctx = Ctx(
        depth=0,
        locals=callee_locals,
        next_local=next_local,
        local_sizes=callee_sizes,
        state=state,
        in_definition=True,
        maybe_bound=set(),
        allocations=None,
        local_closures=local_closures,
        parent_bound=parent_bound,
        literal_locals=literal_locals,
        forbid_def_reason=forbid_def_reason,
    )
    ops = compile_chain(items, block_ctx, initial_stack=initial_stack)
    state.next_block_id += 1
    name = f"#{prefix}#{state.next_block_id}"
    state.blocks[name] = ops
    state.block_depths[name] = block_ctx.depth
    return name, capture_sources, block_ctx


def _scan_signatures(expr: Expr, state: _ProgramState) -> None:
    """Find every call idiom in an expression tree and record its signature.

    The walk checks each chain suffix for the six-item dyn-call idiom and
    the four-item closure-call idiom, and recurses into heads and tails, so
    calls inside quoted branch blocks are found. Conservative: quoted data
    that is never executed is scanned too, so a quoted pseudo-idiom can
    still record a signature and tier the verifier.

    Args:
        expr: The expression to scan.
        state: The program state, updated with the call signatures.

    Returns:
        None

    Raises:
        NonConforming: If two call sites disagree on a definition's
            parameter names.
    """
    seen: Set[int] = set()
    stack: List[Expr] = [expr]
    while stack:
        node = stack.pop()
        if node is None or node is NIL or id(node) in seen:
            continue
        seen.add(id(node))
        if node.base == "link":
            window: List[Expr] = []
            current = node
            while (
                len(window) < 6
                and current is not None
                and current is not NIL
                and current.base == "link"
                and not is_builtin_composite(current)
                and current.head is not None
                and current.head_hash is None
            ):
                window.append(current.head)
                current = current.tail
            if (
                len(window) == 6
                and window[0].base == "symbol"
                and window[0].value in state.definitions
            ):
                try:
                    match = _match_call_items(window)
                    if match is not None:
                        params = _call_param_names(match[0])
                    else:
                        params = None
                except NonConforming:
                    params = None
                if params is not None:
                    _record_signature(state, window[0].value, params)
            if len(window) >= 4 and _is_symbol(window[2], "closure"):
                params_inner = _quote_inner(window[0])
                if (
                    params_inner is not None
                    and _quote_inner(window[1]) is None
                    and window[1].base == "symbol"
                    and window[1].value in state.definitions
                ):
                    try:
                        params = _call_param_names(params_inner)
                    except NonConforming:
                        params = None
                    if params is not None:
                        _record_signature(state, window[1].value, params)
            if node.head is not None:
                stack.append(node.head)
            if node.tail is not None and node.tail is not NIL:
                stack.append(node.tail)


def _parse_verifier_definitions(verifier: Expr) -> Dict[str, Expr]:
    """Validate a verifier's definition cells and return their bodies.

    The cell shape mirrors ``_parse_definitions``: the verifier is a
    non-empty list of cells, and each cell is a three-item chain ending in
    the symbol ``def``. The name and duplicate checks mirror
    ``definition_env``.

    Args:
        verifier: The verifier expression.

    Returns:
        A mapping from definition name to definition body, in cell order.

    Raises:
        NonConforming: If the verifier is empty, holds a malformed cell, a
            name is not a symbol, a name is bound twice, or a name collides
            with an operator.
    """
    cells = chain_items(verifier)
    if not cells:
        raise NonConforming("verifier script holds no definitions")
    definitions: Dict[str, Expr] = {}
    for cell in cells:
        items = chain_items(cell)
        if (
            len(items) != 3
            or get_expr_builtin_tag(items[2]) != "symbol"
            or items[2].value != "def"
        ):
            raise NonConforming(
                "verifier script holds a form that is not a definition"
            )
        value, name, _marker = items
        if get_expr_builtin_tag(name) != "symbol":
            raise NonConforming("definition name is not a symbol")
        if name.value in OPERATOR_LIST or name.value in ARITY:
            raise NonConforming(
                f"definition name collides with an operator: {name.value}"
            )
        if name.value in definitions:
            raise NonConforming(f"definition bound twice: {name.value}")
        definitions[name.value] = value
    return definitions


def _ops_define_local(ops: list, state: _ProgramState) -> bool:
    """Tell whether a block binds a local in its own evaluation frame.

    A nested ``if`` or ``match`` arm runs in the same frame, so its embedded
    ops are scanned. A closure, call or definition block runs in a fresh
    frame and is not followed through its block name.

    Args:
        ops: The block ops to scan.
        state: The program state that holds embedded block names.

    Returns:
        True when a def binds a local in this frame.
    """
    seen: Set[int] = set()
    stack: List[list] = [ops]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        for op in current:
            tag = op[0]
            if tag in (
                "local.set",
                "local.set_dynamic",
                "def_dup",
                "def_dup_dynamic",
            ):
                return True
            if tag == "iff":
                for block in op[1:4]:
                    if isinstance(block, list):
                        stack.append(block)
            elif tag == "match":
                for block in op[2:4]:
                    if isinstance(block, list):
                        stack.append(block)
            elif tag == "rec":
                for block in op[1:5]:
                    if isinstance(block, list):
                        stack.append(block)
            elif tag == "fold":
                block = state.blocks.get(op[1])
                if block is not None:
                    stack.append(block)
    return False


def _emit_if(ops: list, recent: List[_BranchValue], ctx: Ctx) -> None:
    """Append an ``iff`` for the three values before an ``if``.

    The three item pushes already sit in ``ops`` and already carry their
    walk charges. The blocks are the operands' re-evaluations.

    Args:
        ops: The IR ops emitted so far.
        recent: The most recent walked items, oldest first.
        ctx: The compilation context, updated to the post-join depth.

    Returns:
        None

    Raises:
        NonConforming: If fewer than three single-value operands precede
            ``if``, if the condition block does not leave one value, or if
            the arms cannot share a join depth.
    """
    if len(recent) < 3:
        raise NonConforming("if needs three single-value operands")

    cond_value, then_value, else_value = recent[-3:]
    del recent[-3:]
    base_total = ctx.base_depth + ctx.depth - 3
    cond_block, cond_delta = _branch_block(
        cond_value,
        ctx,
        forbid_def_reason=ctx.forbid_def_reason or "if condition",
        exact=ctx.exact,
        base_depth=base_total,
    )
    if cond_delta != 1:
        raise NonConforming(f"if cond must leave one value: got {cond_delta:+d}")
    allocations = ctx.allocations
    if allocations is None:
        allocations = _Allocation(next_local=ctx.next_local)
    then_block, then_delta, then_ctx = _compile_if_arm(
        then_value, ctx, allocations, exact=ctx.exact, base_depth=base_total
    )
    else_block, else_delta, else_ctx = _compile_if_arm(
        else_value, ctx, allocations, exact=ctx.exact, base_depth=base_total
    )

    # Join check. Both arms may leave extra dead values below their top
    # result (the artifact's scalar_decode32 relies on this), but an arm
    # that consumes values cannot match one that leaves fewer; keep the
    # conservative lower depth for later compilation.
    if max(then_delta, 0) != max(else_delta, 0) and not (
        then_delta >= 1 and else_delta >= 1
    ):
        raise NonConforming(
            f"if arms disagree: then {then_delta:+d}, else {else_delta:+d}"
        )
    arm_delta = min(then_delta, else_delta)

    ops.append(("iff", cond_block, then_block, else_block))
    ctx.depth += arm_delta - 3
    ctx.next_local = allocations.next_local
    _merge_match_bindings(ctx, allocations, then_ctx, else_ctx)
    if arm_delta > 0:
        recent.append(_BranchValue("if_result", None, arm_delta - 3))
    elif arm_delta < 0:
        if len(recent) < -arm_delta:
            raise NonConforming(
                "if arms consume more values than the known stack"
            )
        del recent[-(-arm_delta):]
    ctx.exact = (
        ctx.exact
        and then_delta == else_delta
        and then_ctx.exact
        and else_ctx.exact
    )


def _compile_if_arm(
    value: _BranchValue,
    ctx: Ctx,
    allocations: _Allocation,
    exact: bool = True,
    base_depth: int = 0,
) -> Tuple[list, int, Ctx]:
    """Compile one ``if`` arm and return its block, depth delta and context.

    A quoted arm binds its defs into the caller's frame like the evaluator:
    slots come from the shared branch allocation table so a later join can
    see which names were bound. A literal, computed or re-evaluated operand
    binds nothing and uses a snapshot context.

    Args:
        value: The walked arm operand.
        ctx: The outer compilation context.
        allocations: The slot table shared by both arms.

    Returns:
        The arm block ops, its depth delta and its final context.

    Raises:
        NonConforming: If the arm does not compile.
    """
    arm_ctx = Ctx(
        depth=0,
        locals=dict(ctx.locals),
        next_local=allocations.next_local,
        local_sizes=dict(ctx.local_sizes),
        state=ctx.state,
        in_definition=ctx.in_definition,
        maybe_bound=set(ctx.maybe_bound),
        allocations=allocations,
        local_closures=dict(ctx.local_closures),
        parent_bound=set(ctx.parent_bound),
        literal_locals=set(ctx.literal_locals),
        forbid_def_reason=ctx.forbid_def_reason,
        exact=ctx.exact and exact,
        base_depth=base_depth,
    )
    if value.kind == "quote" and value.expr is not None:
        try:
            block = compile_chain(_items_for_expr(value.expr), arm_ctx)
        except NonConforming as exc:
            raise NonConforming(f"if arm does not compile: {exc}") from exc
        return block, arm_ctx.depth, arm_ctx
    block, delta = _branch_block(
        value, ctx, exact=exact, base_depth=base_depth
    )
    arm_ctx.depth = delta
    return block, delta, arm_ctx


def _allocate_local(ctx: Ctx, name: str) -> int:
    """Return the local slot for a new def name.

    Inside a match the slot table is shared by both arms, so two arms that
    bind the same name reach the same slot and a later read sees one index.
    Outside a match the next free index is used.

    Args:
        ctx: The compilation context, updated with any new allocation.
        name: The def name.

    Returns:
        The local index for the name.
    """
    if ctx.allocations is None:
        local = ctx.next_local
        ctx.next_local += 1
        return local
    local = ctx.allocations.slots.get(name)
    if local is None:
        local = ctx.allocations.next_local
        ctx.allocations.next_local += 1
        ctx.allocations.slots[name] = local
    ctx.next_local = ctx.allocations.next_local
    return local


def _match_tag(value: _BranchValue) -> str:
    """Return the static tag value of a ``match`` operand.

    The machine compares ``get_expr_tag(val)`` with ``succ_tag.value``. A
    quoted symbol pushes a symbol expression; a string literal pushes a str
    expression whose ``value`` is the string. Both expose the tag text.

    Args:
        value: The walked operand before ``match``.

    Returns:
        The tag text.

    Raises:
        NonConforming: If the operand is neither a quoted symbol nor a
            string literal.
    """
    if (
        value.kind == "quote"
        and value.expr is not None
        and value.expr.base == "symbol"
    ):
        return value.expr.value
    if (
        value.kind == "literal"
        and value.expr is not None
        and get_expr_builtin_tag(value.expr) == "str"
    ):
        return value.expr.value
    raise NonConforming(
        "match succ_tag must be a quoted symbol or string literal"
    )


def _binding_states(ctx: Ctx) -> Dict[str, int]:
    """Return the binding state of every known local.

    Args:
        ctx: A compiled match arm context.

    Returns:
        A mapping from name to 2 when the name is definitely bound and 1
        when it is only maybe bound.
    """
    return {
        name: (1 if name in ctx.maybe_bound else 2) for name in ctx.locals
    }


def _compile_match_arm(
    value: _BranchValue,
    ctx: Ctx,
    allocations: _Allocation,
    exact: bool = True,
    base_depth: int = 0,
) -> Tuple[list, Ctx]:
    """Compile one quoted match arm and return its block and final context.

    The arm starts from the caller's bindings. New defs allocate slots in the
    shared match allocation table, and the arm's final context records which
    names it bound so the join can merge both arms.

    Args:
        value: The walked closure operand.
        ctx: The outer compilation context.
        allocations: The slot table shared by both arms.

    Returns:
        The arm block ops and the arm's final context.

    Raises:
        NonConforming: If the operand is not a quoted chain, or if the arm's
            ops do not compile.
    """
    if value.kind != "quote" or value.expr is None:
        raise NonConforming("match arms must be quoted chains")
    arm_ctx = Ctx(
        depth=0,
        locals=dict(ctx.locals),
        next_local=allocations.next_local,
        local_sizes=dict(ctx.local_sizes),
        state=ctx.state,
        in_definition=ctx.in_definition,
        maybe_bound=set(ctx.maybe_bound),
        allocations=allocations,
        local_closures=dict(ctx.local_closures),
        parent_bound=set(ctx.parent_bound),
        literal_locals=set(ctx.literal_locals),
        forbid_def_reason=ctx.forbid_def_reason,
        exact=ctx.exact and exact,
        base_depth=base_depth,
    )
    try:
        block = compile_chain(
            _items_for_expr(value.expr),
            arm_ctx,
            initial_stack=[_BranchValue("value", None, 1, size=None)],
        )
    except NonConforming as exc:
        raise NonConforming(f"match arm does not compile: {exc}") from exc
    return block, arm_ctx


def _merge_match_bindings(
    ctx: Ctx,
    allocations: _Allocation,
    succ_ctx: Ctx,
    fail_ctx: Ctx,
) -> None:
    """Merge the binding states of both match arms into the outer context.

    A name both arms definitely bind stays definitely bound, so later reads
    use a static or runtime-size local get. A name that only one arm binds
    (or that a nested match only maybe binds) becomes maybe bound, so later
    reads check the slot at run time.

    Args:
        ctx: The outer compilation context, updated with the join bindings.
        allocations: The match slot table.
        succ_ctx: The succ arm's final context.
        fail_ctx: The fail arm's final context.

    Returns:
        None
    """
    succ_states = _binding_states(succ_ctx)
    fail_states = _binding_states(fail_ctx)
    prior_definite = set(ctx.locals) - ctx.maybe_bound
    names = (
        set(ctx.locals)
        | set(succ_ctx.locals)
        | set(fail_ctx.locals)
        | set(allocations.slots)
    )
    for name in names:
        slot = ctx.locals.get(name)
        if slot is None:
            slot = allocations.slots.get(name)
        if slot is None:
            slot = succ_ctx.locals.get(name, fail_ctx.locals.get(name))
        if slot is None:
            continue
        if name in prior_definite:
            ctx.locals[name] = slot
            ctx.maybe_bound.discard(name)
            continue
        succ_state = succ_states.get(name, 0)
        fail_state = fail_states.get(name, 0)
        if succ_state == 2 and fail_state == 2:
            ctx.locals[name] = slot
            ctx.maybe_bound.discard(name)
            succ_size = succ_ctx.local_sizes.get(slot)
            fail_size = fail_ctx.local_sizes.get(slot)
            if succ_size is not None and succ_size == fail_size:
                ctx.local_sizes[slot] = succ_size
            else:
                # Both arms bind, but the live value size varies. The read
                # charges the run-time size, like a call parameter read.
                ctx.local_sizes[slot] = None
            succ_closure = succ_ctx.local_closures.get(name)
            fail_closure = fail_ctx.local_closures.get(name)
            if succ_closure is not None and succ_closure == fail_closure:
                ctx.local_closures[name] = succ_closure
            else:
                ctx.local_closures.pop(name, None)
            if name in succ_ctx.literal_locals and name in fail_ctx.literal_locals:
                ctx.literal_locals.add(name)
            else:
                ctx.literal_locals.discard(name)
        elif succ_state or fail_state:
            ctx.locals[name] = slot
            ctx.maybe_bound.add(name)
            ctx.local_sizes[slot] = None
            ctx.local_closures.pop(name, None)
            ctx.literal_locals.discard(name)


def _emit_match(ops: list, recent: List[_BranchValue], ctx: Ctx) -> None:
    """Append a ``match`` for the tag and two closures before a ``match``.

    The three operand pushes already sit in ``ops`` and carry their walk
    charges. The val is whatever the earlier walk left on the stack. The
    interpreter pops four values, compares the live val's tag with the baked
    tag, pushes the payload or the val, and runs the chosen arm.

    Args:
        ops: The IR ops emitted so far.
        recent: The most recent walked items, oldest first.
        ctx: The compilation context, updated to the post-join depth and
            bindings.

    Returns:
        None

    Raises:
        NonConforming: If fewer than three operands precede ``match``, if the
            tag is not a quoted symbol or string literal, if an arm is not a
            quoted chain, if an arm does not compile, or if the arms cannot
            share a join depth.
    """
    if len(recent) < 3:
        raise NonConforming("match needs a tag and two closures")
    tag_value = _match_tag(recent[-3])
    succ_value, fail_value = recent[-2], recent[-1]
    total = ctx.base_depth + ctx.depth
    underflow = total < 4
    if underflow:
        if not ctx.exact:
            raise NonConforming(
                "match underflow with a non-exact stack depth"
            )
        operands = recent[-3:]
        base_total = total - 3
        del recent[-3:]
    else:
        if len(recent) < 4:
            raise NonConforming(
                "match value is not a known stack value"
            )
        base_total = total - 4
        del recent[-4:]

    allocations = ctx.allocations
    if allocations is None:
        allocations = _Allocation(next_local=ctx.next_local)
    succ_block, succ_ctx = _compile_match_arm(
        succ_value, ctx, allocations, exact=ctx.exact, base_depth=base_total
    )
    fail_block, fail_ctx = _compile_match_arm(
        fail_value, ctx, allocations, exact=ctx.exact, base_depth=base_total
    )

    if underflow:
        # match checks arity before popping. It leaves the three operands in
        # place, charges 1 and pushes NIL; neither arm runs.
        ops.append(("match", tag_value, succ_block, fail_block))
        recent.extend(operands)
        recent.append(_nil_note())
        ctx.depth += 1
        return

    # Both arms start with the one value match pushes (the payload or the
    # val), so compare their effects beyond that shared base. This is iff's
    # `max(delta, 0)` rule after removing the shared base value.
    if max(succ_ctx.depth - 2, 0) != max(fail_ctx.depth - 2, 0):
        raise NonConforming(
            f"match arms disagree: succ {succ_ctx.depth - 1:+d}, "
            f"fail {fail_ctx.depth - 1:+d}"
        )
    arm_delta = min(succ_ctx.depth, fail_ctx.depth)

    ops.append(("match", tag_value, succ_block, fail_block))
    # match pops four values and pushes one before the arm runs; the arm
    # contexts start at depth one for that shared value.
    ctx.depth += arm_delta - 4
    ctx.next_local = allocations.next_local
    _merge_match_bindings(ctx, allocations, succ_ctx, fail_ctx)
    if arm_delta > 0:
        # The result is a computed value, so it cannot feed a later branch.
        recent.append(_BranchValue("other", None, arm_delta - 4))
    ctx.exact = False
def _emit_rec(ops: list, recent: List[_BranchValue], ctx: Ctx) -> None:
    """Append a ``rec`` loop for the four values before a ``rec``.

    The four item pushes already sit in ``ops`` and carry their walk
    charges. ``rec`` pops rec2, rec1, then and pred, and re-evaluates each
    one. The loop charges an operand's size before each re-evaluation; a
    quoted operand and a literal both have a static size, so the compiler
    bakes the four sizes in.

    Args:
        ops: The IR ops emitted so far.
        recent: The most recent walked items, oldest first.
        ctx: The compilation context, updated to the post-loop depth.

    Returns:
        None

    Raises:
        NonConforming: If fewer than four operands precede ``rec``, if an
            operand is not a quoted chain or a literal, or if the predicate
            does not leave exactly one value.
    """
    if len(recent) < 4:
        raise NonConforming("rec needs four quoted-chain or literal operands")
    values = recent[-4:]
    # Every walked item records one note, so four quote or literal notes are
    # the four items before `rec`. Their order is the push order, which is
    # the reverse of the machine's pop order: pred, then, rec1, rec2.
    if any(value.kind not in ("quote", "literal") for value in values):
        raise NonConforming(
            f"rec operand is not a quoted chain or literal: {values!r}"
        )
    del recent[-4:]
    base_total = ctx.base_depth + ctx.depth - 4

    rec_forbid = ctx.forbid_def_reason or "rec operand"
    pred_block, pred_delta = _branch_block(
        values[0],
        ctx,
        forbid_def_reason=rec_forbid,
        exact=ctx.exact,
        base_depth=base_total,
    )
    if pred_delta != 1:
        raise NonConforming(f"rec pred must leave one value: got {pred_delta:+d}")
    then_block, then_delta = _branch_block(
        values[1],
        ctx,
        forbid_def_reason=rec_forbid,
        exact=ctx.exact,
        base_depth=base_total,
    )
    rec1_block, rec1_delta = _branch_block(
        values[2],
        ctx,
        forbid_def_reason=rec_forbid,
        exact=ctx.exact,
        base_depth=base_total,
    )
    rec2_block, rec2_delta = _branch_block(
        values[3],
        ctx,
        forbid_def_reason=rec_forbid,
        exact=ctx.exact,
        base_depth=base_total,
    )

    sizes = tuple(value.expr.size() for value in values)
    ops.append(("rec", pred_block, then_block, rec1_block, rec2_block, sizes))

    # `rec` consumes the four pushed operands. `then` runs once, and rec1
    # and rec2 run once per iteration. The iteration count is data-
    # dependent, so the final depth is exact only when the mapping and
    # unwind deltas cancel. A positive sum grows the stack per iteration,
    # so the count-zero value is a lower bound; a negative sum can shrink
    # it without bound, so the floor is zero. Understating the depth only
    # makes a later branch operand tier: it never mis-classifies an
    # operator result.
    prior = ctx.depth
    if rec1_delta + rec2_delta >= 0:
        ctx.depth = max(-ctx.base_depth, prior - 4 + then_delta)
    else:
        ctx.depth = -ctx.base_depth
    # The loop body can rewrite the stack values, so keep only unknown notes
    # for the guaranteed final depth. The old values' notes are stale.
    total_final = ctx.depth + ctx.base_depth
    recent.clear()
    recent.extend(
        _BranchValue("other", None, 1, size=None)
        for _ in range(total_final)
    )
    ctx.exact = False
def compile_chain(
    items: List[Expr],
    ctx: Ctx,
    initial_stack: Optional[List[_BranchValue]] = None,
) -> list:
    """Compile one chain of items into IR ops.

    Args:
        items: The chain items in evaluation order.
        ctx: The compilation context. The walk updates ``ctx.depth`` and
            records new locals in ``ctx.locals``.
        initial_stack: Branch notes for values already on the runtime stack
            when the chain starts (match arm payloads and fold steps).

    Returns:
        The IR op list.

    Raises:
        NonConforming: If an item is not supported, if a def name is not a
            quoted symbol, or if an ``if`` operand or join does not conform.
    """
    items = _expand_plain_links(items)
    ops: list = []
    recent: List[_BranchValue] = list(initial_stack or [])
    if initial_stack:
        ctx.depth = len(recent)
    index = 0
    # Active inline ``NAME eval`` splices: [definition name, exclusive end
    # index in the mutable items list]. A nested splice of a name already in
    # flight is a cycle; a repeated sibling splice is allowed.
    splice_frames: List[list] = []
    steps = 0

    while index < len(items):
        while splice_frames and splice_frames[-1][1] <= index:
            splice_frames.pop()
        steps += 1
        if steps > 100_000:
            raise NonConforming(
                "compile step limit exceeded: possible eval splice cycle"
            )
        _check_note_invariant(ctx, recent)
        item = items[index]
        inner = _quote_inner(item)

        if _is_empty_parens(item):
            # `()` evaluates to NIL with a one-byte charge.
            ops.append(("push", NIL, 1))
            ctx.depth += 1
            recent.append(
                _BranchValue(
                    "scalar", NIL, 1, size=NIL.size(), reeval_safe=True
                )
            )
            index += 1
            continue

        if inner is not None:
            if (
                index + 1 < len(items)
                and _is_symbol(items[index + 1], "def")
                and inner.base == "symbol"
            ):
                # `<value> 'name def`. The value is the current stack top.
                if ctx.forbid_def_reason is not None:
                    raise NonConforming(
                        f"def inside {ctx.forbid_def_reason} is not supported"
                    )
                if not recent:
                    raise NonConforming("def value is not a literal")
                if ctx.depth + ctx.base_depth < 1:
                    raise NonConforming(
                        "def value is not backed by a known stack value"
                    )
                value = recent[-1]
                name = inner
                local = ctx.locals.get(name.value)
                if local is not None and name.value in ctx.parent_bound:
                    raise NonConforming(
                        f"def shadows captured name {name.value!r}: "
                        "not supported"
                    )
                if local is not None and name.value in ctx.maybe_bound:
                    raise NonConforming(
                        f"def of maybe-bound name {name.value!r} is not supported"
                    )
                static_value = (
                    value.expr
                    if value.kind in ("literal", "quote") and value.expr is not None
                    else None
                )
                quote_charge = name.size()
                if static_value is not None:
                    def_charge = name.size() + static_value.size()
                if local is None:
                    local = _allocate_local(ctx, name.value)
                    ctx.locals[name.value] = local
                    ctx.maybe_bound.discard(name.value)
                    recent.pop()
                    if static_value is not None:
                        ctx.local_sizes[local] = static_value.size()
                        ops.append(
                            ("local.set", local, quote_charge + def_charge)
                        )
                        ctx.depth -= 1
                        if value.kind == "literal":
                            ctx.literal_locals.add(name.value)
                        else:
                            ctx.literal_locals.discard(name.value)
                    else:
                        ctx.local_sizes[local] = None
                        ops.append(
                            ("local.set_dynamic", local, 2 * name.size())
                        )
                        ctx.depth -= 1
                        ctx.literal_locals.discard(name.value)
                        if value.kind == "closure" and value.closure is not None:
                            ctx.local_closures[name.value] = value.closure
                        else:
                            ctx.local_closures.pop(name.value, None)
                else:
                    # The first binding stays; the evaluator charges the
                    # quote, the def cost and the failure, then pushes NIL.
                    if static_value is not None:
                        ops.append(
                            ("def_dup", quote_charge + def_charge + 1)
                        )
                    else:
                        ops.append(("def_dup_dynamic", 2 * name.size()))
                    recent.pop()
                    recent.append(
                        _BranchValue(
                            "scalar",
                            NIL,
                            1,
                            size=NIL.size(),
                            reeval_safe=True,
                        )
                    )
                index += 2
                continue

            # Closure creation: `'(params) '(body) closure` or
            # `'(params) NAME closure`.
            if (
                index + 2 < len(items)
                and _is_symbol(items[index + 2], "closure")
            ):
                target = items[index + 1]
                body_inner = _quote_inner(target)
                target_is_def = (
                    ctx.state is not None
                    and target.base == "symbol"
                    and target.value in ctx.state.definitions
                    and target.value not in ctx.locals
                )
                if body_inner is not None or target_is_def:
                    if ctx.state is None:
                        raise NonConforming(
                            "closure requires a verifier context"
                        )
                    params_inner = inner
                    params = _call_param_names(params_inner)
                    if body_inner is not None:
                        body_expr = body_inner
                        block_items = _expand_plain_links(
                            _items_for_expr(body_expr)
                        )
                        block_name, capture_sources, block_ctx = (
                            _compile_synthetic_block(
                                ctx.state, "closure", block_items, params, ctx
                            )
                        )
                        body_value = body_expr
                        target_charge = body_expr.size()
                        ops.append(
                            ("push", params_inner, params_inner.size())
                        )
                        ops.append(
                            ("push", body_expr, target_charge)
                        )
                        returns = block_ctx.depth != 0
                    else:
                        name_expr = target
                        name = name_expr.value
                        _ensure_block(ctx.state, name, params)
                        body_value = ctx.state.definitions[name]
                        target_charge = name_expr.size() + body_value.size()
                        ops.append(
                            ("push", params_inner, params_inner.size())
                        )
                        ops.append(
                            ("push", body_value, target_charge)
                        )
                        block_name = name
                        capture_sources = []
                        depth = ctx.state.block_depths.get(name)
                        returns = True if depth is None else depth != 0
                    ctx.depth += 2
                    ops.append(
                        ("make_closure", block_name, len(params), capture_sources)
                    )
                    ctx.depth -= 1
                    info = _ClosureInfo(block_name, len(params), returns)
                    size = 38 + body_value.size() + params_inner.size()
                    recent.append(
                        _BranchValue("closure", None, 1, size=size, closure=info)
                    )
                    index += 3
                    continue

            # A quote in value position pushes the inner expression and
            # charges its size.
            ops.append(("push", inner, inner.size()))
            ctx.depth += 1
            recent.append(
                _BranchValue(
                    "quote",
                    inner,
                    1,
                    size=inner.size(),
                    reeval_safe=_is_reeval_safe(inner),
                )
            )
            index += 1
            continue

        if item.base == "bytes" or is_builtin_composite(item):
            # The evaluator charges expr.size() when it pushes a literal.
            ops.append(("push", item, item.size()))
            ctx.depth += 1
            recent.append(
                _BranchValue(
                    "literal", item, 1, size=item.size(), reeval_safe=True
                )
            )
        elif _is_symbol(item, "def"):
            # A name that is not a quoted symbol reaches def at run time. The
            # compiler emits def_fail only when the name value is provably not
            # a symbol; a value that could be a symbol would bind in the
            # evaluator and must tier instead.
            total = ctx.depth + ctx.base_depth
            if total < 2:
                if not ctx.exact:
                    raise NonConforming(
                        "def underflow with a non-exact stack depth"
                    )
                # The evaluator's def checks arity first, so it leaves the
                # stack unchanged, charges 1 and pushes NIL.
                ops.append(("def_fail",))
                ctx.depth += 1
                recent.append(_nil_note())
            else:
                if not recent:
                    raise NonConforming(
                        "def name is not a known stack value"
                    )
                if not _provably_non_symbol(recent[-1]):
                    raise NonConforming(
                        "def name is not provably a non-symbol: "
                        f"{recent[-1]!r}"
                    )
                ops.append(("def_fail",))
                ctx.depth -= 1
                if len(recent) >= 2:
                    del recent[-2:]
                else:
                    recent.pop()
                recent.append(_nil_note())
        elif _is_symbol(item, "if"):
            _emit_if(ops, recent, ctx)
        elif _is_symbol(item, "rec"):
            _emit_rec(ops, recent, ctx)
        elif _is_symbol(item, "match"):
            _emit_match(ops, recent, ctx)
        elif _is_symbol(item, "fold"):
            if len(recent) < 3:
                raise NonConforming(
                    "fold needs a value, an accumulator and a program"
                )
            program = recent[-1]
            if program.kind != "quote" or program.expr is None:
                raise NonConforming("fold program must be a quote")
            program_items = _items_for_expr(program.expr)
            del recent[-3:]
            optimized = (
                len(program_items) == 2
                and program_items[0].base == "symbol"
                and _is_symbol(program_items[1], "eval")
            )
            if optimized:
                name_expr = program_items[0]
                name = name_expr.value
                if (
                    ctx.state is None
                    or name not in ctx.state.definitions
                    or name in ctx.locals
                ):
                    raise NonConforming(
                        f"fold program names no definition: {name!r}"
                    )
                params = ctx.state.signatures.get(name, ())
                if params:
                    raise NonConforming(
                        f"fold step definition {name} takes parameters: "
                        "not supported"
                    )
                _ensure_block(
                    ctx.state,
                    name,
                    (),
                    initial_stack=[
                        _BranchValue("other", None, 1, size=None),
                        _BranchValue("other", None, 1, size=None),
                    ],
                )
                if _ops_define_local(state=ctx.state, ops=ctx.state.blocks[name]):
                    raise NonConforming(
                        "def inside fold program is not supported"
                    )
                body = ctx.state.definitions[name]
                # Per element the evaluator charges the NAME lookup
                # (symbol size plus bound body size) and eval's body-size
                # charge.
                step_charge = name_expr.size() + 2 * body.size()
                ops.append(("fold", name, step_charge, []))
            else:
                if ctx.state is None:
                    raise NonConforming(
                        "fold program requires a verifier context"
                    )
                block_name, capture_sources, _block_ctx = (
                    _compile_synthetic_block(
                        ctx.state,
                        "fold",
                        program_items,
                        (),
                        ctx,
                        forbid_def_reason=ctx.forbid_def_reason or "fold program",
                        initial_stack=[
                            _BranchValue("other", None, 1, size=None),
                            _BranchValue("other", None, 1, size=None),
                        ],
                    )
                )
                ops.append(("fold", block_name, 0, capture_sources))
            ctx.depth -= 2
            recent.append(_BranchValue("other", None, 1, size=None))
        elif _is_symbol(item, "apply"):
            if (
                not recent
                or recent[-1].kind != "closure"
                or recent[-1].closure is None
            ):
                raise NonConforming(
                    "apply of a value that is not a known closure is not supported"
                )
            info = recent[-1].closure
            if ctx.depth + ctx.base_depth < 1 + info.nargs:
                raise NonConforming(
                    "apply of a closure with fewer known values than arguments"
                )
            recent.pop()
            ops.append(("apply_closure",))
            if info.nargs:
                if len(recent) >= info.nargs:
                    del recent[-info.nargs:]
                else:
                    recent.clear()
            ctx.depth += (1 if info.returns else 0) - 1 - info.nargs
            if info.returns:
                recent.append(_BranchValue("other", None, 1, size=None))
        elif _is_symbol(item, "result"):
            if not recent or ctx.depth + ctx.base_depth < 1:
                raise NonConforming("result requires a known stack value")
            ops.append(("result",))
            recent.pop()
            recent.append(_BranchValue("other", None, 1, size=None))
        elif _is_symbol(item, "closure"):
            raise NonConforming(
                "closure without a quoted parameter and body idiom is not supported"
            )
        elif _is_symbol(item, "eval"):
            raise NonConforming(
                "eval without a definition name is not supported"
            )
        elif (
            item.base == "symbol"
            and ctx.state is not None
            and item.value in ctx.state.definitions
            and item.value not in ctx.locals
        ):
            body = ctx.state.definitions[item.value]
            if index + 1 < len(items) and _is_symbol(items[index + 1], "eval"):
                # `NAME eval` evaluates the definition body in the caller's
                # environment. Splice its items inline so caller locals
                # resolve like the evaluator's env hit. Track the names whose
                # bodies are currently spliced so a recursive splice cannot
                # loop forever before the meter charges anything.
                if any(frame[0] == item.value for frame in splice_frames):
                    raise NonConforming(
                        f"cyclic eval splice: {item.value}"
                    )
                ops.append(("charge", item.size() + body.size()))
                ops.append(("charge", body.size()))
                replacement = _expand_plain_links(_items_for_expr(body))
                delta = len(replacement) - 2
                for frame in splice_frames:
                    if frame[1] > index:
                        frame[1] += delta
                items[index:index + 2] = replacement
                if replacement:
                    splice_frames.append(
                        [item.value, index + len(replacement)]
                    )
                continue
            match = _match_call_items(items[index:index + 6])
            if match is None and get_expr_builtin_tag(body) != "link":
                # A bare read of a constant-valued definition pushes the
                # bound body raw. In auth mode the evaluator charges the
                # symbol size plus the bound body size and pushes it.
                ops.append(("push", body, item.size() + body.size()))
                ctx.depth += 1
                recent.append(
                    _BranchValue("literal", body, 1, size=body.size())
                )
                index += 1
                continue
            if match is None:
                raise NonConforming(
                    f"definition name is not in a call idiom: {item!r}"
                )
            params_inner, dyn_inner = match
            params = _call_param_names(params_inner)
            _ensure_block(ctx.state, item.value, params)
            nargs = len(params)
            static_charge = (
                item.size()
                + body.size()
                + params_inner.size()
                + 1
                + dyn_inner.size()
                + 1
            )
            total = ctx.depth + ctx.base_depth
            if total < nargs:
                if not ctx.exact:
                    raise NonConforming(
                        "call underflow with a non-exact stack depth"
                    )
                # apply underflow charges 1 and pushes NIL without popping.
                ops.append(("charge", static_charge))
                ops.append(("call", item.value, nargs))
                recent.append(_nil_note())
                ctx.depth += 1
                index += 6
                continue
            ops.append(("charge", static_charge))
            ops.append(("call", item.value, nargs))
            depth = ctx.state.block_depths.get(item.value)
            # A cyclic call reaches a block still being compiled, so its
            # final depth is unknown here. Assume it returns one value.
            returns = True if depth is None else depth != 0
            net = (1 if returns else 0) - nargs
            ctx.depth += net
            if nargs > 0:
                if len(recent) >= nargs:
                    del recent[-nargs:]
                else:
                    recent.clear()
            if returns:
                recent.append(_BranchValue("other", None, 1, size=None))
            index += 6
            continue
        elif item.base == "symbol" and item.value in ARITY:
            pops, pushes = ARITY[item.value]
            ops.append(("op", item.value))
            total = ctx.depth + ctx.base_depth
            if total < pops:
                if not ctx.exact:
                    raise NonConforming(
                        f"operator {item.value} underflow with a "
                        "non-exact stack depth"
                    )
                # The evaluator raises or catches an arity/tag error, charges
                # 1 and pushes NIL. swap and rot check arity before popping,
                # so they keep the existing stack values. The other allowed
                # operators consume the remaining operands (if any) and leave
                # a single NIL value.
                if item.value in ("swap", "rot"):
                    recent.append(_nil_note())
                    ctx.depth += 1
                else:
                    recent.clear()
                    recent.append(_nil_note())
                    ctx.depth = 1 - ctx.base_depth
            elif len(recent) < pops:
                # The consumed operands include untracked base values. The
                # operator has enough values, so its net effect is the normal
                # pushes-pops and its result is unknown.
                recent.clear()
                if pushes:
                    if item.value in _LITERAL_RESULT_OPS:
                        kind = "compare"
                        safe = True
                    elif item.value in _SCALAR_RESULT_OPS:
                        kind = "scalar"
                        safe = True
                    elif item.value in ("ok", "err"):
                        kind = "tagged"
                        safe = None
                    else:
                        kind = "other"
                        safe = None
                    for _ in range(pushes):
                        recent.append(
                            _BranchValue(
                                kind, None, 1, size=None, reeval_safe=safe
                            )
                        )
                ctx.depth += pushes - pops
            elif item.value == "dup":
                if recent:
                    top = recent.pop()
                    recent.append(top)
                    recent.append(
                        _BranchValue(
                            top.kind,
                            top.expr,
                            top.walk_delta,
                            top.size,
                            top.closure,
                            top.reeval_safe,
                        )
                    )
                ctx.depth += 1
            elif item.value == "swap":
                if len(recent) >= 2:
                    a, b = recent[-2], recent[-1]
                    del recent[-2:]
                    recent.extend((b, a))
                else:
                    del recent[-min(pops, len(recent)):]
                    for _ in range(pushes):
                        recent.append(_BranchValue("other"))
                ctx.depth += pushes - pops
            elif item.value == "rot":
                if len(recent) >= 3:
                    a, b, c = recent[-3], recent[-2], recent[-1]
                    del recent[-3:]
                    recent.extend((b, c, a))
                else:
                    del recent[-min(pops, len(recent)):]
                    for _ in range(pushes):
                        recent.append(_BranchValue("other"))
                ctx.depth += pushes - pops
            else:
                payload = None
                if item.value in ("ok", "err") and recent:
                    payload = recent[-1]
                if pops > 0:
                    del recent[-min(pops, len(recent)):]
                if pushes:
                    if item.value in _LITERAL_RESULT_OPS:
                        kind = "compare"
                        safe = True
                    elif item.value in _SCALAR_RESULT_OPS:
                        kind = "scalar"
                        safe = True
                    elif item.value in ("ok", "err"):
                        kind = "tagged"
                        safe = None if payload is None else payload.reeval_safe
                    else:
                        kind = "other"
                        safe = None
                    for _ in range(pushes):
                        recent.append(
                            _BranchValue(
                                kind, None, 1, size=None, reeval_safe=safe
                            )
                        )
                ctx.depth += pushes - pops
        elif item.base == "symbol" and item.value in OPERATOR_LIST:
            raise NonConforming(f"operator is not supported yet: {item!r}")
        elif item.base == "symbol":
            local = ctx.locals.get(item.value)
            if local is None:
                if ctx.in_definition:
                    # A dyn call parent-chains the caller's environment, so
                    # an unresolved read would silently capture from another
                    # frame.
                    raise NonConforming(
                        f"definition body reads unbound name "
                        f"{item.value!r}: capture is not supported"
                        f" (item {index + 1}/{len(items)})"
                    )
                # The evaluator charges expr.size() + 1 and pushes the
                # unbound marker.
                ops.append(("push_unbound", item))
                ctx.depth += 1
                recent.append(_BranchValue("unbound", None, 1, size=None))
            elif item.value in ctx.maybe_bound:
                if ctx.in_definition:
                    raise NonConforming(
                        f"definition body reads maybe-bound name "
                        f"{item.value!r}: capture is not supported"
                    )
                # A hoisted match binding: the slot may be unset.
                ops.append(("maybe_get", local, item.size()))
                ctx.depth += 1
                recent.append(_BranchValue("other", None, 1, size=None))
            else:
                # A bound read pushes the value raw. The evaluator charges
                # expr.size() + bound.size().
                size = ctx.local_sizes[local]
                if size is None:
                    ops.append(("param.get", local, item.size()))
                else:
                    ops.append(("local.get", local, item.size() + size))
                ctx.depth += 1
                if item.value in ctx.local_closures:
                    recent.append(
                        _BranchValue(
                            "closure",
                            None,
                            1,
                            size=None,
                            closure=ctx.local_closures[item.value],
                        )
                    )
                elif item.value in ctx.literal_locals:
                    recent.append(
                        _BranchValue(
                            "scalar", None, 1, size=size, reeval_safe=True
                        )
                    )
                else:
                    # A local may hold a link expression or a symbol, which
                    # the evaluator would re-evaluate rather than re-push.
                    recent.append(
                        _BranchValue(
                            "local", None, 1, size=size, reeval_safe=False
                        )
                    )
        else:
            raise NonConforming(f"cannot compile item: {item!r}")
        index += 1
    _check_note_invariant(ctx, recent)
    return ops


def _compile_program(
    entry_items: List[Expr],
    definitions: Dict[str, Expr],
    *,
    source: Expr,
    scan_expr: Optional[Expr] = None,
    initial_stack: Optional[List[_BranchValue]] = None,
    forbid_entry_def: bool = False,
) -> CompiledProgram:
    """Compile one entry chain and every reachable definition block.

    Args:
        entry_items: The chain items of the entry expression.
        definitions: The definition body of each name.
        source: The source expression the compiled program records.
        scan_expr: The expression whose call idioms are scanned first, or
            None when the entry items hold no calls outside them.
        initial_stack: Branch notes for values already on the runtime stack
            when the entry chain starts.
        forbid_entry_def: When True, a def that binds a local in the entry
            frame raises NonConforming.

    Returns:
        The compiled program.

    Raises:
        NonConforming: If any item or definition body does not compile, a
            call signature conflicts, a static call cycle is found, or
            ``forbid_entry_def`` is set and the entry binds a local.
    """
    state = _ProgramState(definitions=definitions)
    if scan_expr is not None:
        _scan_signatures(scan_expr, state)
    for body in definitions.values():
        _scan_signatures(body, state)
    entry_ops = compile_chain(
        entry_items, Ctx(state=state), initial_stack=initial_stack
    )
    if forbid_entry_def and _ops_define_local(entry_ops, state):
        raise NonConforming(
            "top-level def binds in the caller environment: not supported"
        )
    for name, params in list(state.signatures.items()):
        if name in definitions and name not in state.blocks:
            _ensure_block(state, name, params)
    return CompiledProgram(
        entry_ops=entry_ops,
        blocks=state.blocks,
        source=source,
    )


def env_definitions(env: Env) -> Dict[str, Expr]:
    """Read the definition bodies bound in an environment chain.

    The nearest binding wins when a name is bound in more than one env
    level, like ``Env.get``.

    Args:
        env: The environment to read.

    Returns:
        A mapping from definition name to body, in binding order.

    Raises:
        NonConforming: If the parent chain has a cycle, a name is not a
            ``str``, a value is not an ``Expr``, or a name collides with an
            operator.
    """
    definitions: Dict[str, Expr] = {}
    current = env
    seen: Set[int] = set()
    while current is not None:
        marker = id(current)
        if marker in seen:
            raise NonConforming("environment parent chain is cyclic")
        seen.add(marker)
        for name, value in current.data.items():
            if not isinstance(name, str) or not isinstance(value, Expr):
                raise NonConforming(
                    f"environment binding is not a definition: {name!r}"
                )
            if name in definitions:
                continue
            if name in OPERATOR_LIST or name in ARITY:
                raise NonConforming(
                    f"definition name collides with an operator: {name}"
                )
            definitions[name] = value
        current = current.parent
    return definitions


def compile_expr(expr: Expr, env: Env) -> CompiledProgram:
    """Compile one expression evaluated against a definition environment.

    The expression is compiled as the entry chain, so it starts on an empty
    stack. Every binding in ``env`` is a definition body compiled to a block
    when the expression calls it.

    Args:
        expr: The expression chain to compile, as ``Machine.run`` receives
            it.
        env: The environment that holds definition bindings.

    Returns:
        The compiled program with the entry ops and definition blocks.

    Raises:
        NonConforming: If the expression is not an ``Expr``, if the
            environment is not a valid definition map, if a def binds a
            local in the entry frame (the evaluator would mutate the
            caller's environment), or if any item does not compile.
    """
    if not isinstance(expr, Expr):
        raise NonConforming(
            f"expression to compile is not an Expr: {type(expr).__name__}"
        )
    definitions = env_definitions(env)
    return _compile_program(
        chain_items(expr),
        definitions,
        source=expr,
        scan_expr=expr,
        forbid_entry_def=True,
    )


def compile_source(source: str) -> list:
    """Compile one source program into IR ops.

    Args:
        source: The source text of one chain program.

    Returns:
        The IR op list.

    Raises:
        NonConforming: If tokens remain after the program, or if the
            program does not compile.
    """
    expr, rest = parse(tokenize(source))
    if rest:
        raise NonConforming(f"trailing tokens after the program: {rest!r}")
    return compile_chain(chain_items(expr), Ctx())


def compile_verifier(verifier: Expr) -> CompiledProgram:
    """Compile a verifier's definition cells and the ABI entry call.

    Args:
        verifier: The verifier expression: a chain of ``(value NAME def)``
            cells.

    Returns:
        The compiled program with the entry call ops and one block per
        definition.

    Raises:
        NonConforming: If a definition cell is malformed, a name collides
            with an operator or repeats, a bare definition name appears,
            a definition body reads an unbound bare name (cross-frame
            capture is unsupported), or the entry or a definition body does
            not compile.
    """
    from astreum.consensus.transaction.auth import ED25519_CALL

    definitions = _parse_verifier_definitions(verifier)
    return _compile_program(
        chain_items(ED25519_CALL),
        definitions,
        source=verifier,
        scan_expr=ED25519_CALL,
        initial_stack=[
            _BranchValue("other", None, 1, size=None) for _ in range(3)
        ],
    )
