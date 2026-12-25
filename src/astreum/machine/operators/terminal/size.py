from typing import TYPE_CHECKING, List

from astreum.expression import Expr, NIL, int_, link

if TYPE_CHECKING:
    from astreum.machine.main import Machine


def handle_stack_size(
    machine: "Machine", stack: List[Expr], env
) -> List[Expr]:
    terminal = machine.terminal
    if terminal is None:
        stack.append(NIL)
        return stack
    stack.append(link(int_(terminal.rows), int_(terminal.cols)))
    return stack
