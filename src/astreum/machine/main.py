from queue import Queue
import threading
import time
from typing import Dict, Optional

from astreum.machine.environment import Env, env_to_radix_tree
from astreum.expression import Expr, NIL
from astreum.machine.meter import Meter, MeterExceededError
from astreum.machine.evaluator import evaluation
from astreum.machine.terminal import TerminalBuffer


_STOP_SENTINEL = object()


class _MachineStopped(Exception):
    """Internal unwind exception raised when an actor endpoint is stopped."""


class Actor:
    """Internal record for one machine actor endpoint."""

    def __init__(
        self,
        name: str,
        mailbox: Optional[Queue] = None,
        thread: Optional[threading.Thread] = None,
        closed: bool = False,
        stop_event: Optional[threading.Event] = None,
    ):
        self.name = name
        self.mailbox = mailbox if mailbox is not None else Queue()
        self.thread = thread
        self.closed = closed
        self.stop_event = stop_event


def _stdin_reader(mailbox: Queue, stop_event: threading.Event):
    """Forward stdin lines to a console actor queue until stopped."""
    import sys
    from astreum.expression import str_

    while not stop_event.is_set():
        try:
            line = sys.stdin.readline()
        except EOFError:
            break
        if not line:
            stop_event.set()
            break
        line = line.rstrip("\n")
        if stop_event.is_set():
            break
        mailbox.put(str_(line))


class Machine():
    def __init__(
        self,
        node: "Node",
        *,
        meter_limit: int = None,
        mode: str = "dynamic",
        auto_compilation: bool = None,
        console_stream=None,
    ):
        """Initialize a machine instance.

        Args:
            node: The Astreum Node instance.
            meter_limit: Optional metering limit for resource tracking.
            mode: Execution mode - 'dynamic', 'deterministic', or 'auth'.
            auto_compilation: When True, ``run`` tries the compiled route
                for each expression and falls back to the reference
                evaluator. When None, the node config setting
                ``machine_auto_compilation`` decides (False without one).
            console_stream: Optional stream with callable ``write(str)``
                and ``flush()`` used by ``print`` and ``println``. When
                None, the handlers write to the current ``sys.stdout`` at
                write time.

        Returns: None
        """
        if mode not in ("dynamic", "deterministic", "auth"):
            raise ValueError(
                f"Invalid mode: {mode!r}. Must be 'dynamic', 'deterministic', or 'auth'."
            )
        self.node = node
        self.actors: Dict[str, Actor] = {}
        self._stopped = False
        self.lock = threading.Lock()
        self.mode = mode
        if auto_compilation is None:
            config = getattr(node, "config", None)
            auto_compilation = bool(
                getattr(config, "machine_auto_compilation", False)
            )
        self.auto_compilation = bool(auto_compilation)
        self.meter = Meter(limit=meter_limit)
        self.nested_call_depth: int = 0
        self.tx: Optional[object] = None
        self.block: Optional[object] = None
        self.logs: list[Expr] = []
        self.library: Dict[bytes, Env] = {}
        self.console_stream = console_stream
        self.terminal: Optional[TerminalBuffer] = None

    def snapshot_env(self, env: Env) -> bytes:
        """Create a hash snapshot of an environment.

        Args:
            env: The environment to snapshot.

        Returns:
            The hash of the snapshot environment.
        """
        if env is None:
            env = Env()
        parent_hash = self.snapshot_env(env.parent) if env.parent else None
        env_expr = env_to_radix_tree(env, self.node, parent_hash)
        env_hash = env_expr.hash()
        if env_hash not in self.library:
            self.library[env_hash] = Env(
                data=dict(env.data),
                parent=self.library.get(parent_hash),
            )
        return env_hash

    def run(self, expr: "Expr", env: "Env" = None):
        """Run an expression in the machine.

        When ``auto_compilation`` is set, the expression goes through the
        acceleration gate. The gate falls back to the reference evaluator
        for any expression it cannot prove faithful, and for any mode other
        than ``auth`` or ``deterministic``.

        Args:
            expr: The expression to evaluate.
            env: The environment for evaluation.

        Returns:
            The result expression from the stack.
        """
        if env is None:
            env = Env()
        if self.auto_compilation:
            from astreum.accel.api import run_eval

            return run_eval(self, expr, env)
        return self._run_reference(expr, env)

    def _run_reference(self, expr: "Expr", env: "Env"):
        """Run an expression through the reference evaluator.

        Args:
            expr: The expression to evaluate.
            env: The environment for evaluation.

        Returns:
            The result expression from the stack.
        """
        stack = []
        evaluation(self, expr, stack, env)
        return stack[-1] if stack else NIL

    def spawn_actor(self, body: "Expr", actor_name: str, parent_env: "Env"):
        """Spawn a new actor with its own endpoint record.

        Args:
            body: The expression to execute as the actor's body.
            actor_name: Unique name for the actor's endpoint.
            parent_env: The parent environment for the actor.

        Returns:
            True if the actor was spawned, False if the machine is stopped or
                the name already exists.
        """
        with self.lock:
            if self._stopped or actor_name in self.actors:
                return False

            actor = Actor(actor_name)
            thread = threading.Thread(
                target=self.run_actor,
                args=(actor, body, actor_name, parent_env),
                daemon=True,
            )
            actor.thread = thread
            self.actors[actor_name] = actor
            try:
                thread.start()
            except Exception:
                if self.actors.get(actor_name) is actor:
                    del self.actors[actor_name]
                raise
        return True

    def run_actor(
        self,
        actor: Actor,
        body: "Expr",
        actor_name: str,
        parent_env: "Env",
    ):
        """Run an actor's body in a separate thread.

        Args:
            actor: The actor endpoint record for this thread.
            body: The expression to evaluate.
            actor_name: The actor's identifier.
            parent_env: The parent environment for the actor.

        Returns: None
        """
        env = Env(parent=parent_env)
        try:
            self.run(body, env)
        except (MeterExceededError, _MachineStopped):
            pass
        finally:
            with self.lock:
                stored = self.actors.get(actor_name)
                if stored is actor and stored.mailbox is actor.mailbox:
                    del self.actors[actor_name]

    def enable_console(self):
        """Enable console input handling via the @pipe actor endpoint."""
        with self.lock:
            if self._stopped:
                return
            stop_event = threading.Event()
            actor = Actor("@pipe", stop_event=stop_event)
            thread = threading.Thread(
                target=_stdin_reader,
                args=(actor.mailbox, stop_event),
                daemon=True,
            )
            actor.thread = thread
            self.actors["@pipe"] = actor
            thread.start()

    def disable_console(self):
        """Disable console input handling."""
        with self.lock:
            actor = self.actors.get("@pipe")
            stop_event = actor.stop_event if actor is not None else None
        if stop_event is not None:
            stop_event.set()

    def attach_terminal(
        self, buffer: Optional[TerminalBuffer]
    ) -> Optional[TerminalBuffer]:
        """Attach or detach the host-visible terminal buffer.

        Args:
            buffer: A TerminalBuffer to attach, or None to detach.

        Returns:
            The supplied buffer or None.
        """
        if buffer is not None and not isinstance(buffer, TerminalBuffer):
            raise TypeError("terminal must be a TerminalBuffer or None")
        self.terminal = buffer
        return buffer

    def resize_terminal(self, rows: int, cols: int) -> TerminalBuffer:
        """Swap in a new blank terminal buffer with the given dimensions.

        Args:
            rows: Positive row count for the new buffer.
            cols: Positive column count for the new buffer.

        Returns:
            The newly attached TerminalBuffer.
        """
        buffer = TerminalBuffer(rows, cols)
        self.terminal = buffer
        return buffer


def stop_machine(machine: "Machine", timeout: Optional[float] = 2.0) -> bool:
    """Permanently stop a machine and its actor endpoints.

    Signaling marks the machine and every actor endpoint closed, wakes each
    actor mailbox with a private sentinel, and signals console stop events
    before any join wait. Spawned actor threads are joined against one shared
    timeout deadline; a timeout of None waits indefinitely. Console reader
    threads are never joined.

    Args:
        machine: The machine to stop.
        timeout: Total seconds to wait for spawned actor threads to exit, or
            None to wait without a deadline.

    Returns:
        True when no spawned actor thread remains alive after the wait, False
        when one or more are still alive at the deadline. Parked console
        reader threads do not affect the result.
    """
    with machine.lock:
        machine._stopped = True
        actors = list(machine.actors.values())
        console_events = []
        for actor in actors:
            actor.closed = True
            actor.mailbox.put(_STOP_SENTINEL)
            if actor.stop_event is not None:
                console_events.append(actor.stop_event)

    for stop_event in console_events:
        stop_event.set()

    current_thread = threading.current_thread()
    deadline = None if timeout is None else time.monotonic() + timeout
    spawned_actors = [actor for actor in actors if actor.stop_event is None]
    for actor in spawned_actors:
        thread = actor.thread
        if thread is None or thread is current_thread:
            continue
        if deadline is None:
            thread.join()
        else:
            remaining = deadline - time.monotonic()
            if remaining < 0:
                remaining = 0.0
            thread.join(remaining)

    for actor in spawned_actors:
        thread = actor.thread
        if thread is not None and thread.is_alive():
            return False
    return True
