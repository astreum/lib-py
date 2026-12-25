from typing import TYPE_CHECKING, List

from astreum.expression import Expr, NIL

if TYPE_CHECKING:
    from astreum.machine.main import Machine


def handle_stack_clear(
    machine: "Machine", stack: List[Expr], env
) -> List[Expr]:
    terminal = machine.terminal
    if terminal is None:
        stack.append(NIL)
        return stack
    terminal.clear()
    return stack
