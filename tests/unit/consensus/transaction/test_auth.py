"""The auth gate and the create rule."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.account import create_account  # noqa: E402
from astreum.consensus.block.encoding.expr import get_block_expr  # noqa: E402
from astreum.consensus.constants import STORAGE_ADDRESS  # noqa: E402
from astreum.consensus.transaction.accounts.create import (  # noqa: E402
    handle_expression_account_create,
)
from astreum.consensus.transaction.auth import (  # noqa: E402
    auth_program_address,
    credential_expr,
    credential_sender,
    parse_credential_sender,
    validator_account_address,
    verify_transaction,
)
from astreum.consensus.transaction.code import TransactionCode  # noqa: E402
from astreum.consensus.transaction.model import Transaction  # noqa: E402
from astreum.consensus.verification.ed25519 import (  # noqa: E402
    ED25519_AUTH_HASH,
    ED25519_VERIFIER,
)
from astreum.expression import NIL, ZERO32, Expr, bytes_, link, symbol  # noqa: E402
from astreum.expression.refs import ref_expr  # noqa: E402
from astreum.machine import parse, tokenize  # noqa: E402
from tests.unit.consensus.validation._helpers import (  # noqa: E402
    _FakeNode,
    make_block,
    make_previous_block,
    seed_storage_account,
    store_expr_tree,
)

KEY = b"\x2a" * 32
OTHER_KEY = b"\x3b" * 32
RECIPIENT = b"\x77" * 32

# RFC 8032 vector 1.
RFC_SECRET = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
)
RFC_KEY = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
)
RFC_SIGNATURE = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
    "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
)
# The encoding of the identity point: a small-order key.
SMALL_ORDER_KEY = bytes.fromhex("01" + "00" * 31)


def parse_one(text: str) -> Expr:
    expr, rest = parse(tokenize(text))
    if rest:
        raise ValueError(f"trailing tokens: {rest}")
    return expr


def constant_verifier(value: bytes) -> Expr:
    return parse_one(f"(((drop drop drop 0x{value.hex()}) ed25519_auth def))")


def body_hash_verifier(expected: bytes) -> Expr:
    return parse_one(
        "(((drop drop dup "
        f"0x{expected.hex()} is_eq '(0x01) '(0x00) if) ed25519_auth def))"
    )


def make_auth_block(node, height=1):
    block = make_block(node, make_previous_block(height=0), height=height)
    seed_storage_account(block)
    return block


def seed_account(block, auth_algo, auth_key, *, balance=10_000_000, auth_algo_block=ZERO32):
    address = auth_program_address(auth_algo, auth_key)
    block.accounts.set_account(
        address,
        create_account(
            balance=balance,
            auth_algo=auth_algo,
            auth_algo_block=auth_algo_block,
            auth_key=auth_key,
        ),
    )
    return address


def make_tx(sender, *, signature=b"\x01" * 64, amount=0, cost_limit=1_000_000):
    return Transaction(
        chain_id=1,
        amount=amount,
        code=TransactionCode.TRANSFER,
        counter=0,
        cost_limit=cost_limit,
        base_fee=1,
        data=NIL,
        recipient=RECIPIENT,
        sender=sender,
        signature=signature,
    )


class TestVerifyTransaction(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.verifier = constant_verifier(b"\x01")
        store_expr_tree(self.node, self.verifier)
        self.block = make_auth_block(self.node)
        self.address = seed_account(self.block, self.verifier.hash(), KEY)

    def test_valid_proof_is_accepted(self):
        valid, cost = verify_transaction(self.node, self.block, make_tx(self.address))
        self.assertTrue(valid)
        self.assertGreater(cost, 0)

    def test_zero_result_is_rejected(self):
        node = _FakeNode()
        verifier = constant_verifier(b"\x00")
        store_expr_tree(node, verifier)
        block = make_auth_block(node)
        address = seed_account(block, verifier.hash(), KEY)
        valid, cost = verify_transaction(node, block, make_tx(address))
        self.assertFalse(valid)
        self.assertGreater(cost, 0)

    def test_missing_sender_is_rejected(self):
        valid, cost = verify_transaction(
            self.node, self.block, make_tx(b"\x99" * 32)
        )
        self.assertFalse(valid)
        self.assertEqual(cost, 0)

    def test_auth_algo_zero_is_rejected(self):
        block = make_auth_block(self.node)
        block.accounts.set_account(b"\x91" * 32, create_account(balance=10_000_000))
        valid, _ = verify_transaction(self.node, block, make_tx(b"\x91" * 32))
        self.assertFalse(valid)

    def test_auth_algo_wrong_length_is_rejected(self):
        short = b"\x01" * 31
        block = make_auth_block(self.node)
        address = seed_account(block, short, KEY)
        valid, _ = verify_transaction(self.node, block, make_tx(address))
        self.assertFalse(valid)

    def test_credential_mismatch_is_rejected(self):
        block = make_auth_block(self.node)
        claimed = b"\x55" * 32
        block.accounts.set_account(
            claimed,
            create_account(
                balance=10_000_000,
                auth_algo=self.verifier.hash(),
                auth_key=KEY,
            ),
        )
        valid, _ = verify_transaction(self.node, block, make_tx(claimed))
        self.assertFalse(valid)

    def test_negative_cost_limit_is_rejected(self):
        valid, _ = verify_transaction(
            self.node, self.block, make_tx(self.address, cost_limit=-1)
        )
        self.assertFalse(valid)

    def test_insufficient_balance_is_rejected(self):
        block = make_auth_block(self.node)
        address = seed_account(block, self.verifier.hash(), KEY, balance=0)
        valid, _ = verify_transaction(self.node, block, make_tx(address))
        self.assertFalse(valid)

    def test_an_unreadable_account_verifier_defers(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred

        unknown = b"\x66" * 32
        block = make_auth_block(self.node)
        address = seed_account(block, unknown, KEY)
        with self.assertRaises(TransactionDeferred):
            verify_transaction(self.node, block, make_tx(address))

    def test_a_deferral_inside_the_verifier_run_is_not_swallowed(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred

        with mock.patch(
            "astreum.consensus.transaction.auth.run_verifier",
            side_effect=TransactionDeferred("cell not found"),
        ):
            with self.assertRaises(TransactionDeferred):
                verify_transaction(self.node, self.block, make_tx(self.address))

    def test_body_hash_is_recomputed(self):
        tx = make_tx(self.address)
        tx.body_hash = b"\xaa" * 32  # stale: must not be trusted
        seen = {}

        def _run(machine, verifier, body_hash, proof, auth_key):
            seen["body_hash"] = body_hash
            return bytes_(b"\x01")

        with mock.patch(
            "astreum.consensus.transaction.auth.run_verifier", side_effect=_run
        ):
            valid, _ = verify_transaction(self.node, self.block, tx)

        self.assertTrue(valid)
        self.assertEqual(seen["body_hash"], tx.signing_hash())
        self.assertNotEqual(seen["body_hash"], tx.body_hash)


class TestFirstClaim(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.verifier = constant_verifier(b"\x01")
        store_expr_tree(self.node, self.verifier)
        self.block = make_auth_block(self.node)
        self.algo = self.verifier.hash()
        self.address = auth_program_address(self.algo, KEY)
        self.sender_node = credential_sender(ref_expr(ZERO32, self.algo), KEY)

    def _claim(self, **overrides):
        fields = dict(
            chain_id=1,
            amount=0,
            code=TransactionCode.STORAGE_PAYMENT,
            counter=0,
            cost_limit=60_000_000,
            base_fee=1,
            data=NIL,
            recipient=STORAGE_ADDRESS,
            sender=self.address,
            sender_node=self.sender_node,
            auth_algo=self.algo,
            auth_algo_block=ZERO32,
            auth_key=KEY,
            signature=b"\x01" * 64,
        )
        fields.update(overrides)
        return Transaction(**fields)

    def test_a_claim_from_a_new_key_is_accepted(self):
        valid, _ = verify_transaction(self.node, self.block, self._claim())
        self.assertTrue(valid)

    def test_a_claim_from_a_new_key_without_a_credential_is_rejected(self):
        tx = self._claim(
            sender_node=None,
            auth_algo=None,
            auth_algo_block=None,
            auth_key=None,
        )
        valid, cost = verify_transaction(self.node, self.block, tx)
        self.assertFalse(valid)
        self.assertEqual(cost, 0)

    def test_a_transfer_from_a_new_key_is_rejected(self):
        tx = self._claim(
            code=TransactionCode.TRANSFER,
            recipient=RECIPIENT,
            sender_node=None,
            auth_algo=None,
            auth_algo_block=None,
            auth_key=None,
        )
        valid, _ = verify_transaction(self.node, self.block, tx)
        self.assertFalse(valid)

    def test_a_claim_from_a_zero_balance_account_is_accepted(self):
        seed_account(self.block, self.algo, KEY, balance=0)
        tx = self._claim(
            sender_node=None,
            auth_algo=None,
            auth_algo_block=None,
            auth_key=None,
        )
        valid, _ = verify_transaction(self.node, self.block, tx)
        self.assertTrue(valid)

    def test_a_claim_with_an_unknown_verifier_is_rejected(self):
        unknown = b"\x66" * 32
        tx = self._claim(
            auth_algo=unknown,
            sender_node=credential_sender(ref_expr(ZERO32, unknown), KEY),
            sender=auth_program_address(unknown, KEY),
        )
        valid, _ = verify_transaction(self.node, self.block, tx)
        self.assertFalse(valid)

    def test_a_claim_from_an_account_with_an_unreadable_verifier_defers(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred

        unknown = b"\x66" * 32
        block = make_auth_block(self.node)
        address = seed_account(block, unknown, KEY)
        tx = self._claim(sender=address)
        with self.assertRaises(TransactionDeferred):
            verify_transaction(self.node, block, tx)


class TestShippedVerifier(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        store_expr_tree(self.node, ED25519_VERIFIER)
        self.block = make_auth_block(self.node)
        self.address = seed_account(
            self.block, ED25519_AUTH_HASH, RFC_KEY, balance=70_000_000
        )

    def test_wrong_key_length_is_rejected(self):
        block = make_auth_block(self.node)
        address = seed_account(block, ED25519_AUTH_HASH, b"\x11" * 31)
        valid, _ = verify_transaction(self.node, block, make_tx(address))
        self.assertFalse(valid)

    def test_small_order_key_is_rejected(self):
        block = make_auth_block(self.node)
        address = seed_account(block, ED25519_AUTH_HASH, SMALL_ORDER_KEY)
        valid, _ = verify_transaction(
            self.node, block, make_tx(address, signature=RFC_SIGNATURE)
        )
        self.assertFalse(valid)

    def test_slow_tampered_signature_is_rejected(self):
        """The full crypto run: about 47M eval units, minutes of wall clock."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        tx = make_tx(self.address, cost_limit=60_000_000)
        tx.sign(Ed25519PrivateKey.from_private_bytes(RFC_SECRET))
        tampered = bytes([tx.signature[0] ^ 0x01]) + tx.signature[1:]
        tx.signature = tampered

        valid, cost = verify_transaction(self.node, self.block, tx)
        self.assertFalse(valid)
        self.assertGreater(cost, 40_000_000)


class TestKeylessAccount(unittest.TestCase):
    def test_a_keyless_account_cannot_authorize_a_transaction(self):
        node = _FakeNode()
        block = make_auth_block(node)
        address = b"\x12" * 32
        block.accounts.set_account(
            address, create_account(balance=10_000_000, auth_key=None)
        )
        valid, cost = verify_transaction(node, block, make_tx(address))
        self.assertFalse(valid)
        self.assertEqual(cost, 0)


class TestCreateRule(unittest.TestCase):
    def setUp(self):
        self.node = _FakeNode()
        self.verifier = constant_verifier(b"\x01")
        store_expr_tree(self.node, self.verifier)
        self.block = make_auth_block(self.node)
        self.block_expr = get_block_expr(self.block)
        store_expr_tree(self.node, self.block_expr)

    def _transaction(self, auth_ref, auth_key=KEY, amount=5_000, code=NIL):
        return SimpleNamespace(
            amount=amount,
            recipient=b"",
            data=link(auth_ref, link(bytes_(auth_key), link(code, NIL))),
        )

    def test_the_create_rule_writes_the_credential(self):
        tx = self._transaction(ref_expr(ZERO32, self.verifier.hash()))
        self.assertTrue(
            handle_expression_account_create(
                self.node, self.block, tx, b"\x99" * 32
            )
        )
        account = self.block.accounts.get_account(
            auth_program_address(self.verifier.hash(), KEY), self.node
        )
        self.assertIsNotNone(account)
        self.assertEqual(account.balance, 5_000)
        self.assertEqual(account.counter, 0)
        self.assertEqual(account.code_hash, ZERO32)
        self.assertEqual(account.auth_algo, self.verifier.hash())
        self.assertEqual(account.auth_algo_block, ZERO32)
        self.assertEqual(account.auth_key, KEY)

    def test_the_keyless_create_rule_writes_no_credential(self):
        program = symbol("hello")
        store_expr_tree(self.node, program)
        code_ref = Expr("link", head_hash=program.hash())
        tx = SimpleNamespace(
            amount=5_000,
            recipient=b"",
            data=link(code_ref, NIL),
        )
        address = b"\x99" * 32
        self.assertTrue(
            handle_expression_account_create(self.node, self.block, tx, address)
        )
        account = self.block.accounts.get_account(address, self.node)
        self.assertIsNotNone(account)
        self.assertEqual(account.balance, 5_000)
        self.assertEqual(account.code_hash, program.hash())
        self.assertEqual(account.counter, 0)
        self.assertEqual(account.auth_algo, ZERO32)
        self.assertIsNone(account.auth_algo_block)
        self.assertIsNone(account.auth_key)

    def test_the_create_rule_rejects_a_missing_expression(self):
        tx = self._transaction(ref_expr(ZERO32, b"\x66" * 32))
        self.assertFalse(
            handle_expression_account_create(
                self.node, self.block, tx, b"\x99" * 32
            )
        )

    def test_the_create_rule_rejects_this_block(self):
        tx = self._transaction(ref_expr(self.block_expr.hash(), self.verifier.hash()))
        self.assertFalse(
            handle_expression_account_create(
                self.node, self.block, tx, b"\x99" * 32
            )
        )

    def test_the_create_rule_rejects_a_missing_block(self):
        tx = self._transaction(ref_expr(b"\x44" * 32, self.verifier.hash()))
        self.assertFalse(
            handle_expression_account_create(
                self.node, self.block, tx, b"\x99" * 32
            )
        )

    def test_the_create_rule_accepts_an_earlier_block(self):
        earlier = make_block(
            self.node, make_previous_block(height=0), height=1
        )
        earlier_expr = get_block_expr(earlier)
        store_expr_tree(self.node, earlier_expr)
        self.block.height = 2
        tx = self._transaction(ref_expr(earlier_expr.hash(), self.verifier.hash()))
        self.assertTrue(
            handle_expression_account_create(
                self.node, self.block, tx, b"\x99" * 32
            )
        )


class TestCredentialSender(unittest.TestCase):
    def test_it_round_trips_the_credential(self):
        cell = credential_sender(ref_expr(ZERO32, ED25519_AUTH_HASH), KEY)
        self.assertEqual(
            parse_credential_sender(cell), (ED25519_AUTH_HASH, ZERO32, KEY)
        )

    def test_it_derives_the_account_address(self):
        algo, _block, key = parse_credential_sender(
            credential_sender(ref_expr(ZERO32, ED25519_AUTH_HASH), KEY)
        )
        self.assertEqual(
            auth_program_address(algo, key), validator_account_address(key)
        )

    def test_a_plain_address_is_not_a_credential(self):
        self.assertIsNone(parse_credential_sender(bytes_(KEY)))

    def test_a_missing_key_is_rejected(self):
        cell = link(ref_expr(ZERO32, ED25519_AUTH_HASH), NIL)
        self.assertIsNone(parse_credential_sender(cell))

    def test_an_oversized_key_is_rejected(self):
        cell = credential_sender(ref_expr(ZERO32, ED25519_AUTH_HASH), b"\x2a" * 33)
        self.assertIsNone(parse_credential_sender(cell, max_auth_key_bytes=32))

    def test_a_wire_round_trip_is_parsed(self):
        from astreum.expression import resolve_inner_exprs
        from astreum.expression.encoding.decoder import decode_expr_from_bytes
        from astreum.expression.encoding.encoder import encode_expr_to_bytes
        from astreum.storage.exprs import put_expr_in_hot_storage

        cell = credential_sender(ref_expr(ZERO32, ED25519_AUTH_HASH), KEY)
        node = _FakeNode()
        exprs, missed = resolve_inner_exprs(node, cell)
        self.assertEqual(missed, [])
        for expr in exprs:
            put_expr_in_hot_storage(node, expr)

        decoded = decode_expr_from_bytes(encode_expr_to_bytes(cell))
        _exprs, missed = resolve_inner_exprs(node, decoded)
        self.assertEqual(missed, [])
        self.assertEqual(
            parse_credential_sender(decoded), (ED25519_AUTH_HASH, ZERO32, KEY)
        )


class TestColdVerifier(unittest.TestCase):
    """A verifier read cell by cell must still authorize."""

    @staticmethod
    def _store_cold(node, expr):
        """Store every cell of *expr* the way a cold-storage read returns it."""
        from astreum.expression.encoding import (
            decode_expr_from_bytes,
            encode_expr_to_bytes,
        )
        from astreum.expression.helpers import builtin_composite_payload

        def walk(cell):
            if cell.base == "link":
                for child in (cell.head, cell.tail):
                    if child is not None:
                        walk(child)
                payload = builtin_composite_payload(cell)
                if payload is not None:
                    node.hot_storage[payload.hash()] = payload
            shallow = decode_expr_from_bytes(encode_expr_to_bytes(cell))
            node.hot_storage[shallow.hash()] = shallow

        walk(expr)
        return expr.hash()

    def test_a_shallow_verifier_authorizes(self):
        node = _FakeNode()
        algo = self._store_cold(node, constant_verifier(b"\x01"))
        block = make_auth_block(node)
        address = seed_account(block, algo, KEY)
        valid, _ = verify_transaction(node, block, make_tx(address))
        self.assertTrue(valid)

    def test_a_shallow_verifier_that_does_arithmetic_authorizes(self):
        node = _FakeNode()
        verifier = parse_one(
            "(((drop drop drop 2 2 + 4 is_eq '(0x01) '(0x00) if)"
            " ed25519_auth def))"
        )
        algo = self._store_cold(node, verifier)
        block = make_auth_block(node)
        address = seed_account(block, algo, KEY)
        valid, _ = verify_transaction(node, block, make_tx(address))
        self.assertTrue(valid)

    def test_a_verifier_with_a_missing_inner_cell_defers(self):
        from astreum.consensus.transaction.deferred import TransactionDeferred
        from astreum.expression.encoding import (
            decode_expr_from_bytes,
            encode_expr_to_bytes,
        )

        node = _FakeNode()
        verifier = constant_verifier(b"\x01")
        shallow = decode_expr_from_bytes(encode_expr_to_bytes(verifier))
        node.hot_storage[shallow.hash()] = shallow
        block = make_auth_block(node)
        address = seed_account(block, shallow.hash(), KEY)
        with self.assertRaises(TransactionDeferred):
            verify_transaction(node, block, make_tx(address))


if __name__ == "__main__":
    unittest.main()
