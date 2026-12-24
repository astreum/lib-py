import sys
from typing import List

from astreum.expression import Expr, NIL, link, str_, symbol
from astreum.machine import OpError


def handle_stack_println(machine, stack: List[Expr], env) -> None:
    if not stack:
        stream = machine.console_stream if machine.console_stream is not None else sys.stdout
        stream.write("\n")
        stream.flush()
        return
    val = stack.pop()
    stream = machine.console_stream if machine.console_stream is not None else sys.stdout
    stream.write(repr(val) + "\n")
    stream.flush()


def handle_stack_println_with_result(machine, stack, env):
    try:
        handle_stack_println(machine, stack, env)
        stack.append(link(NIL, symbol("ok")))
    except OpError as e:
        stack.append(link(str_(str(e)), symbol("err")))
    except IndexError:
        stack.append(link(str_("stack underflow"), symbol("err")))
