from typing import Optional, Tuple

from astreum.expression import Expr, get_expr_tag, get_int_from_expr
from astreum.expression.helpers import get_str_from_expr, is_nil
from astreum.machine import OpError
from astreum.machine.operators._if import is_truthy


def decode_text(expr: Expr, op_name: str) -> str:
    try:
        tag = get_expr_tag(expr)
    except ValueError:
        raise OpError(f"{op_name}: text must be str or bytes")
    if tag == "str":
        try:
            return get_str_from_expr(expr)
        except (TypeError, ValueError, UnicodeDecodeError):
            raise OpError(f"{op_name}: text must be str or bytes")
    if tag == "bytes":
        value = expr.value
        if not isinstance(value, bytes):
            raise OpError(f"{op_name}: bytes are not valid UTF-8")
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            raise OpError(f"{op_name}: bytes are not valid UTF-8")
    raise OpError(f"{op_name}: text must be str or bytes")


def read_int(expr: Expr, op_name: str, name: str) -> int:
    try:
        tag = get_expr_tag(expr)
    except ValueError:
        raise OpError(f"{op_name}: {name} must be an integer")
    if tag != "int":
        raise OpError(f"{op_name}: {name} must be an integer")
    try:
        value = get_int_from_expr(expr)
    except (TypeError, ValueError):
        raise OpError(f"{op_name}: {name} must be an integer")
    if isinstance(value, bool) or not isinstance(value, int):
        raise OpError(f"{op_name}: {name} must be an integer")
    return value


def parse_color(expr: Expr, op_name: str = "terminal.style") -> Optional[Tuple[int, int, int]]:
    if is_nil(expr):
        return None
    try:
        tag = get_expr_tag(expr)
    except ValueError:
        raise OpError(f"{op_name}: invalid color")
    if tag != "bytes":
        raise OpError(f"{op_name}: invalid color")
    value = expr.value
    if not isinstance(value, bytes) or len(value) != 3:
        raise OpError(f"{op_name}: invalid color")
    return (value[0], value[1], value[2])


def parse_bold(expr: Expr) -> bool:
    return is_truthy(expr)
