from typing import TYPE_CHECKING, List

from astreum.expression import Expr, NIL
from astreum.machine.operators.terminal.helpers import (
    parse_bold,
    parse_color,
    read_int,
)

if TYPE_CHECKING:
    from astreum.machine.main import Machine


def handle_stack_style(
    machine: "Machine", stack: List[Expr], env
) -> List[Expr]:
    terminal = machine.terminal
    bold_expr = stack.pop()
    bg_expr = stack.pop()
    fg_expr = stack.pop()
    col_expr = stack.pop()
    row_expr = stack.pop()
    if terminal is None:
        stack.append(NIL)
        return stack
    row = read_int(row_expr, "terminal.style", "row")
    col = read_int(col_expr, "terminal.style", "col")
    fg = parse_color(fg_expr, "terminal.style")
    bg = parse_color(bg_expr, "terminal.style")
    bold = parse_bold(bold_expr)
    terminal.style(row, col, fg, bg, bold)
    return stack
