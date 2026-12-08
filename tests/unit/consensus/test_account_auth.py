"""The account carries the auth fields at indexes 5 and 6."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.account import create_account  # noqa: E402
from astreum.expression import ZERO32, resolve_list_exprs  # noqa: E402
from astreum.expression.helpers import (  # noqa: E402
    get_expr_builtin_tag,
    get_expr_tag,
    is_nil,
)
from astreum.expression.refs import stored_ref_target  # noqa: E402


class TestAccountAuthFields(unittest.TestCase):
    def test_to_expr_writes_seven_items(self):
        account = create_account(
            balance=5,
            counter=2,
            auth_algo=b"\xa1" * 32,
            auth_algo_block=ZERO32,
            auth_key=b"\xa2" * 32,
        )
        items, missed = resolve_list_exprs(None, account.to_expr())
        self.assertEqual(missed, [])
        self.assertEqual(len(items), 7)
        self.assertEqual(get_expr_tag(items[4]), "int")
        self.assertEqual(get_expr_tag(items[5]), "link")
        self.assertEqual(get_expr_builtin_tag(items[6]), "bytes")
        self.assertEqual(items[6].value, b"\xa2" * 32)

    def test_a_none_auth_key_writes_nil(self):
        account = create_account(auth_key=None)
        items, missed = resolve_list_exprs(None, account.to_expr())
        self.assertEqual(missed, [])
        self.assertEqual(len(items), 7)
        self.assertTrue(is_nil(items[6]))

    def test_the_default_auth_key_is_nil(self):
        account = create_account()
        items, missed = resolve_list_exprs(None, account.to_expr())
        self.assertEqual(missed, [])
        self.assertEqual(len(items), 7)
        self.assertTrue(is_nil(items[6]))

    def test_auth_algo_is_a_stored_ref_with_the_locator(self):
        account = create_account(
            auth_algo=b"\xa1" * 32,
            auth_algo_block=ZERO32,
            auth_key=b"\xa2" * 32,
        )
        cell = resolve_list_exprs(None, account.to_expr())[0][5]
        self.assertEqual(stored_ref_target(cell), (ZERO32, b"\xa1" * 32))

    def test_state_key_carries_the_auth_fields(self):
        a = create_account(auth_algo=b"\xa1" * 32, auth_key=b"\xa2" * 32)
        b = create_account(auth_algo=b"\xa1" * 32, auth_key=b"\xa3" * 32)
        self.assertNotEqual(a.state_key(), b.state_key())

    def test_clone_copies_the_auth_fields(self):
        account = create_account(
            auth_algo=b"\xa1" * 32,
            auth_algo_block=ZERO32,
            auth_key=b"\xa2" * 32,
        )
        clone = account.clone()
        self.assertEqual(
            (clone.auth_algo, clone.auth_algo_block, clone.auth_key),
            (account.auth_algo, account.auth_algo_block, account.auth_key),
        )


if __name__ == "__main__":
    unittest.main()
