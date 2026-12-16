from queue import Queue
import threading
from typing import Dict, Optional

from astreum.machine.environment import Env, env_to_radix_tree
from astreum.expression import Expr, NIL
from astreum.machine.meter import Meter, MeterExceededError
from astreum.machine.evaluator import evaluation

class Machine():
    def __init__(
        self,
        node: "Node",
        *,
        meter_limit: int = None,
        mode: str = "dynamic",
        auto_compilation: bool = None,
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

        Returns: None
        """
        if mode not in ("dynamic", "deterministic", "auth"):
            raise ValueError(
                f"Invalid mode: {mode!r}. Must be 'dynamic', 'deterministic', or 'auth'."
            )
        self.node = node
        self.mailboxes: Dict[str, Queue] = {}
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
        """Spawn a new actor with its own mailbox.

        Args:
            body: The expression to execute as the actor's body.
            actor_name: Unique name for the actor's mailbox.
            parent_env: The parent environment for the actor.

        Returns:
            True if the actor was spawned, False if name already exists.
        """
        with self.lock:
            if actor_name in self.mailboxes:
                return False
        
        q = Queue()
        with self.lock:
            self.mailboxes[actor_name] = q
        
        thread = threading.Thread(
            target=self.run_actor,
            args=(body, actor_name, parent_env),
            daemon=True
        )
        thread.start()
        return True

    def run_actor(self, body: "Expr", actor_name: str, parent_env: "Env"):
        """Run an actor's body in a separate thread.

        Args:
            body: The expression to evaluate.
            actor_name: The actor's identifier.
            parent_env: The parent environment for the actor.

        Returns: None
        """
        env = Env(parent=parent_env)
        try:
            self.run(body, env)
        except MeterExceededError:
            pass
        finally:
            with self.lock:
                self.mailboxes.pop(actor_name, None)

    def enable_console(self):
        """Enable console input handling via the @pipe mailbox."""
        self._stdin_stop = threading.Event()
        q = Queue()
        with self.lock:
            self.mailboxes["@pipe"] = q
        t = threading.Thread(target=self._stdin_reader, daemon=True)
        t.start()

    def disable_console(self):
        """Disable console input handling."""
        self._stdin_stop.set()

    def _stdin_reader(self):
        import sys
        from astreum.expression import str_
        while not self._stdin_stop.is_set():
            try:
                line = sys.stdin.readline()
            except EOFError:
                break
            if not line:
                self._stdin_stop.set()
                break
            line = line.rstrip("\n")
            mbox = self.mailboxes.get("@pipe")
            if mbox is not None:
                mbox.put(str_(line))
