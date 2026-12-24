from typing import Any, List

from astreum.expression import Expr, NIL, get_expr_tag, link, str_, symbol
from astreum.machine import OpError


def handle_stack_receive(machine: Any, stack: List[Expr]) -> List[Expr]:
    from astreum.machine.main import _MachineStopped, _STOP_SENTINEL

    target = stack.pop()
    if get_expr_tag(target) != "symbol":
        machine.meter.charge_bytes(1)
        raise OpError("receive target must be a symbol")
    actor_name = target.value

    with machine.lock:
        if machine._stopped:
            raise _MachineStopped()
        actor = machine.actors.get(actor_name)
        if actor is not None and actor.closed:
            raise _MachineStopped()

    if actor is not None:
        msg = actor.mailbox.get()
        with machine.lock:
            stopped = machine._stopped
            closed = actor.closed
        if msg is _STOP_SENTINEL or stopped or closed:
            raise _MachineStopped()
        machine.meter.charge_bytes(target.size() + msg.size())
        stack.append(msg)
    else:
        machine.meter.charge_bytes(target.size() + 1)
        stack.append(NIL)

    return stack


def handle_stack_receive_with_result(machine, stack):
    try:
        stack = handle_stack_receive(machine, stack)
        top = stack.pop()
        stack.append(link(top, symbol("ok")))
        return stack
    except OpError as e:
        stack.append(link(str_(str(e)), symbol("err")))
        return stack
    except IndexError:
        stack.append(link(str_("stack underflow"), symbol("err")))
        return stack
