from typing import TYPE_CHECKING, List

from astreum.expression import Expr, NIL
from astreum.machine.operators.terminal.helpers import (
    decode_text,
    read_int,
)

if TYPE_CHECKING:
    from astreum.machine.main import Machine


def handle_stack_write(
    machine: "Machine", stack: List[Expr], env
) -> List[Expr]:
    terminal = machine.terminal
    text_expr = stack.pop()
    col_expr = stack.pop()
    row_expr = stack.pop()
    if terminal is None:
        stack.append(NIL)
        return stack
    text = decode_text(text_expr, "terminal.write")
    row = read_int(row_expr, "terminal.write", "row")
    col = read_int(col_expr, "terminal.write", "col")
    terminal.write(text, row, col)
    return stack
