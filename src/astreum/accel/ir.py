"""The point-free IR vocabulary shared by the compiler and the interpreter.

The IR is a flat list of tuples. Each tuple starts with an op tag:

- ``("push", expr, charge)`` appends ``expr`` to the stack and charges
  ``charge``. The compiler bakes in the evaluator's literal charge.
- ``("charge", amount)`` charges ``amount`` with no stack effect.
- ``("op", name)`` calls the machine operator ``name``.
- ``("local.set", index, charge)`` charges ``charge``, pops one value and
  stores it in the locals slot ``index``. The def name never reaches the
  stack: the compiler folds its push into the charge.
- ``("local.set_dynamic", index, static_charge)`` is the same for a value
  whose size is known only at run time: it pops the value, charges
  ``static_charge + value.size()`` and stores it.
- ``("local.get", index, charge)`` charges ``charge`` and pushes the value
  in the locals slot ``index``.
- ``("maybe_get", index, name_size)`` pushes a hoisted match binding whose
  slot may be unset. A set slot charges ``name_size + value.size()`` and
  pushes the value; an unset slot charges ``name_size + 1`` and pushes the
  unbound marker (a link with no head and no tail).
- ``("param.get", index, name_size)`` charges ``name_size`` plus the
  run-time size of the locals slot ``index`` and pushes that value. It
  reproduces a call parameter read, whose bound argument is not static.
- ``("def_dup", charge)`` charges ``charge``, pops the value and pushes NIL.
  It reproduces a def of a live name: the first binding stays.
- ``("def_dup_dynamic", static_charge)`` is the duplicate-def case for a
  run-time value size: it charges ``static_charge + value.size() + 1``,
  pops the value and pushes NIL.
- ``("def_fail",)`` charges 1, pops both operands when present and pushes
  NIL. It reproduces a def that fails on a non-symbol name.
- ``("make_closure", block, nargs, capture_sources)`` pops the body and
  parameter quote, charges their sizes, snapshots the named caller locals
  and pushes a compiled closure value.
- ``("apply_closure",)`` pops a compiled closure, charges the argument
  sizes, binds the arguments and captured locals in a fresh frame, runs the
  closure block on a fresh stack and pushes its top result.
- ``("result",)`` mirrors the machine's ``result`` operator for ok/err
  tagged values and raw continuations.
- ``("reeval",)`` as a branch block evaluates the popped operand value as a
  runtime expression (literals, links and operator symbols).
- ``("push_unbound", expr)`` charges ``expr.size() + 1`` and pushes the
  unbound marker, a link with no head and no tail.
- ``("iff", cond_block, then_block, else_block)`` pops else, then and cond,
  re-evaluates the condition, charges ``condition.size()`` and runs the
  chosen arm's block. A ``None`` block re-pushes the popped value and
  charges its size.
- ``("match", tag, succ_block, fail_block)`` pops fail_cl, succ_cl,
  succ_tag then val. It charges nothing itself. When ``get_expr_tag(val)``
  equals ``tag`` it pushes ``val.head`` and runs ``succ_block``; otherwise
  it pushes ``val`` and runs ``fail_block``. Underflow and an escaping
  ``OpError``/``IndexError`` charge 1 and push NIL.
- ``("rec", pred_block, then_block, rec1_block, rec2_block, sizes)`` pops
  rec2, rec1, then and pred. Each iteration runs the predicate block,
  charges the condition size, and runs ``then`` on truth or rec1 otherwise.
  After the loop it runs rec2 once per unwind. ``sizes`` holds the four
  operand sizes, charged before each block run. Underflow and an escaping
  ``OpError``/``IndexError`` charge 1 and push NIL.
- ``("fold", block_name, step_charge, capture_sources)`` pops fn, acc and
  value, charges ``acc.size()`` once, and folds over a bytes, str or link
  value with the machine's per-element charges. For each element it charges
  the live acc and element sizes plus one and the baked lookup/eval
  ``step_charge``, then runs the named block on a copy of ``[acc, elem]``
  with the named caller locals copied into its frame. A bad value type or
  underflow charges 1 and pushes NIL.
- ``("call", block_name, nargs)`` pops ``nargs`` arguments, charges their
  sizes, binds them to a fresh locals frame (the first argument is local
  0), runs the named block on a fresh stack, and pushes the block's top if
  it left one. Underflow before the argument charge charges 1 and pushes
  NIL. An escaping ``OpError``/``IndexError`` from the block charges 1 and
  pushes NIL. The call-site static charges (definition-name lookup, the
  two quotes and the two links) are a preceding ``charge`` op.

``ARITY`` gives the stack effect of each leaf operator as
``(pops, pushes)``. The compiler uses it to track the static depth and to
drop stale branch notes for the values an operator consumes. The console
operators are here because the interpreter must reproduce their auth-mode
abort, not their stack effect. The ``(1, 0)`` entry for ``print`` and
``println`` is correct for their auth/dynamic handlers, but in deterministic
mode ``apply_operator`` blocks them and instead charges 1 and pushes NIL.
That blocked path is a net ``+1`` effect, so the ``(1, 0)`` entry understates
the deterministic-mode stack effect. Compiled ops call ``apply_operator``, so
they still match the evaluator in deterministic mode.
"""

from typing import Dict, Tuple


ARITY: Dict[str, Tuple[int, int]] = {
    "+": (2, 1),
    "-": (2, 1),
    "*": (2, 1),
    "/": (2, 1),
    "%": (2, 1),
    "&": (2, 1),
    "|": (2, 1),
    "^": (2, 1),
    "<": (2, 1),
    ">": (2, 1),
    "<=": (2, 1),
    ">=": (2, 1),
    "~": (1, 1),
    "<<": (2, 1),
    "is_eq": (2, 1),
    "ok": (1, 1),
    "err": (1, 1),
    "dup": (1, 2),
    "drop": (1, 0),
    "swap": (2, 2),
    "rot": (3, 3),
    "head": (1, 1),
    "tail": (1, 1),
    "link": (2, 1),
    "concat": (2, 1),
    "split": (2, 1),
    "index": (2, 1),
    "count": (1, 1),
    "reverse": (1, 1),
    "bytes": (1, 1),
    "int": (1, 1),
    "type": (1, 1),
    "print": (1, 0),
    "println": (1, 0),
}


class NonConforming(Exception):
    """Raised when a program cannot compile to the IR."""
