"""The auth machine mode: no writes, no actors, no console, no clock."""

import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.machine import tokenize, parse
from astreum.machine.main import Machine
from astreum.consensus.account import create_account
from astreum.expression import symbol
from astreum.expression.helpers import get_expr_tag

SENDER = b"\x01" * 32
RECIPIENT = b"\x02" * 32


class _HotStorageNode:
    """A node that holds one cell in hot storage, for ``ref`` and ``load``."""

    def __init__(self, cell):
        self.hot_storage = {cell.hash(): cell}
        self.hot_storage_timestamps = {}
        self.hot_storage_lock = threading.Lock()


class _RecordingAccounts:
    def __init__(self, account):
        self.account = account
        self.lookups = []

    def get_account(self, address, node=None):
        self.lookups.append(address)
        return self.account


class TestAuthMode(unittest.TestCase):
    def _run(self, source, tx=None):
        expr, _ = parse(tokenize(source))
        machine = Machine(node=None, mode="auth")
        machine.tx = tx
        return machine.run(expr=expr)

    def test_mode_is_accepted(self):
        Machine(node=None, mode="auth")

    def test_arithmetic_is_allowed(self):
        self.assertEqual(self._run("(2 3 +)").value, 5)

    def test_if_and_match_are_allowed(self):
        self.assertEqual(self._run("(0x01 '(0x07) '(0x08) if)").value, b"\x07")

    def test_the_allow_list_runs(self):
        """Every read-only operator in the plan runs in auth mode."""
        cases = (
            ("(2 3 +)", "int", 5),
            ("(0x01 '(0x07) '(0x08) if)", "bytes", b"\x07"),
            ("((42 ok) 'ok '(1 +) '(drop -1) match)", "int", 43),
            ("(42 ok result)", "int", 42),
            ("((42 'x def) x)", "int", 42),
            ("(5 '(dup 0 is_eq) '(drop 0) '(dup 1 -) '(+) rec)", "int", 15),
            ("((('(a) '(a 1 +) closure) 'f def) 5 (f apply))", "int", 6),
            ("('(1 2 +) eval)", "int", 3),
            ("(3 'point init)", "point", None),
            ("(42 type)", "symbol", "int"),
        )
        for source, tag, value in cases:
            with self.subTest(source=source):
                result = self._run(source)
                self.assertEqual(get_expr_tag(result), tag)
                if value is not None:
                    self.assertEqual(result.value, value)

    def test_parse_returns_the_expression(self):
        result = self._run('("(1 2 +)" parse)')
        expected, _ = parse(tokenize("(1 2 +)"))
        self.assertEqual(result.hash(), expected.hash())

    def test_ref_and_load_read_a_cell(self):
        cell = symbol("hello")
        node = _HotStorageNode(cell)
        for op in ("ref", "load"):
            with self.subTest(op=op):
                expr, _ = parse(
                    tokenize(f"(0x{'00' * 32} 0x{cell.hash().hex()} {op})")
                )
                machine = Machine(node=node, mode="auth")
                result = machine.run(expr=expr)
                self.assertEqual(get_expr_tag(result), "symbol")
                self.assertEqual(result.value, "hello")

    def test_each_blocked_operator_ends_the_run(self):
        for source in (
            "(0x acc.put)",
            "(0 tx.new)",
            "(0x tx.log)",
            "(1 spawn)",
            "(0x 0x send)",
            "(receive)",
            "(print)",
            "(println)",
            "(time)",
            "(clock)",
            "(0x block.bloom.insert)",
            "(0x block.bloom.insert?)",
            "(1 spawn?)",
            "(0x 0x send?)",
            "(receive?)",
        ):
            with self.subTest(source=source):
                with self.assertRaises(RuntimeError):
                    self._run(source)

    def test_the_lookup_uses_the_sender(self):
        accounts = _RecordingAccounts(create_account(balance=11))
        machine = Machine(node=None, mode="auth")
        machine.block = SimpleNamespace(accounts=accounts)
        machine.tx = SimpleNamespace(sender=SENDER, recipient=RECIPIENT)

        expr, _ = parse(tokenize("(0x acc.get)"))
        machine.run(expr=expr)
        expr, _ = parse(tokenize("(acc.balance)"))
        result = machine.run(expr=expr)

        self.assertEqual(accounts.lookups, [SENDER, SENDER])
        self.assertEqual(result.value, 11)


if __name__ == "__main__":
    unittest.main()
