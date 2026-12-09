"""Block validation runs the auth gate before it applies a transaction."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import (  # noqa: E402
    Encoding,
    PublicFormat,
)

from astreum.consensus.block.verify import transactions as verify_module  # noqa: E402
from astreum.consensus.block.verify.transactions import (  # noqa: E402
    verify_block_transactions,
)
from astreum.consensus.constants import (  # noqa: E402
    STORAGE_ADDRESS,
    TREASURY_ADDRESS,
)
from astreum.consensus.models.statistics import BlockStatistics  # noqa: E402
from astreum.consensus.transaction import Transaction, TransactionCode  # noqa: E402
from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH  # noqa: E402
from astreum.expression import ZERO32, bytes_, link_list_to_expr  # noqa: E402
from astreum.storage.radix import RadixTree, put_in_radix_tree  # noqa: E402


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _signed(
    key: Ed25519PrivateKey,
    amount: int = 5,
    counter: int = 0,
    base_fee: int = 1,
) -> Transaction:
    tx = Transaction(
        chain_id=0,
        amount=amount,
        code=TransactionCode.TRANSFER,
        counter=counter,
        base_fee=base_fee,
        recipient=os.urandom(32),
        sender=_public(key),
    )
    tx.sign(key)
    return tx


class TestBlockVerify(unittest.TestCase):
    """A block that holds an unauthorized transaction is rejected."""

    def _run(
        self,
        transactions: list[Transaction],
        valid: bool = True,
        cost: int = 5,
        calls: list | None = None,
        apply_raises: Exception | None = None,
    ) -> tuple[tuple, mock.Mock]:
        tx_hashes = [os.urandom(32) for _ in transactions]
        by_hash = dict(zip(tx_hashes, transactions))
        head = link_list_to_expr(tx_hashes).hash()
        validator = os.urandom(32)

        prev_block = SimpleNamespace(
            accounts_hash=os.urandom(32),
            bloom_hash=None,
            expr_id=os.urandom(32),
            height=3,
            statistics=BlockStatistics(1, 1, 1, 0, 0, 0, 0),
        )
        block = SimpleNamespace(
            expr_id=os.urandom(32),
            transactions_hash=head,
            receipts_hash=os.urandom(32),
            accounts_hash=os.urandom(32),
            previous_block_hash=prev_block.expr_id,
            previous_block=prev_block,
            validator_address=validator,
            chain_id=0,
            height=4,
            timestamp=0,
            validation_difficulty=1,
            contact=None,
        )
        # A list read from storage ends in None, not in NIL.
        stored_list = link_list_to_expr(tx_hashes)
        cell = stored_list
        while cell.tail is not None and cell.tail.head_hash is not None:
            cell = cell.tail
        cell.tail = None
        accounts = mock.Mock()
        accounts.get_account.return_value = None
        accounts.start_supply_tracking = mock.Mock()
        accounts.stop_supply_tracking = mock.Mock()
        accounts.supply_snapshot = mock.Mock(return_value={})
        accounts.supply_restore = mock.Mock()
        accounts._cache = {}
        accounts._trie = SimpleNamespace(root_hash=None)
        work_block = SimpleNamespace(
            accounts=accounts,
            bloom_tree=None,
            total_balance=1,
            total_transaction_fee=0,
            storage_claim_count=0,
            transactions=[],
        )
        node = SimpleNamespace(logger=mock.Mock())

        verify = mock.Mock(return_value=(valid, cost))
        if apply_raises is not None:
            apply = mock.Mock(side_effect=apply_raises)
        elif calls is None:
            apply = mock.Mock()
        else:
            verify = mock.Mock(
                side_effect=lambda *_a, **_kw: calls.append("verify") or (valid, cost)
            )
            apply = mock.Mock(side_effect=lambda *_a, **_kw: calls.append("apply"))

        with mock.patch.object(verify_module, "get_expr_list", return_value=stored_list), \
             mock.patch.object(verify_module, "current_validator", return_value=(validator, accounts)), \
             mock.patch.object(verify_module, "create_block", return_value=work_block), \
             mock.patch.object(verify_module, "BloomTree"), \
             mock.patch.object(verify_module, "prefetch_exprs_from_network"), \
             mock.patch.object(
                 verify_module,
                 "get_transaction_from_storage",
                 side_effect=lambda _node, tx_hash, **_kw: by_hash[tx_hash],
             ), \
             mock.patch.object(verify_module, "verify_transaction", verify), \
             mock.patch.object(verify_module, "apply_transaction_obj", apply), \
             mock.patch.object(verify_module, "get_block_expr"):
            try:
                result = verify_block_transactions(node, block)
            except Exception:
                # Past the transaction loop the mocks end. The loop is what counts.
                result = None
        return result, apply

    def test_a_block_with_an_invalid_transaction_is_rejected(self) -> None:
        result, apply = self._run(
            [_signed(Ed25519PrivateKey.generate())], valid=False, cost=0
        )
        self.assertIsNotNone(result)
        ok, reason = result
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("invalid transaction tx="))
        self.assertNotIn("signature", reason)
        apply.assert_not_called()

    def test_a_block_with_a_valid_transaction_applies_it(self) -> None:
        _, apply = self._run(
            [_signed(Ed25519PrivateKey.generate())], valid=True, cost=5
        )
        apply.assert_called_once()

    def test_the_gate_runs_before_apply(self) -> None:
        calls: list = []
        self._run([_signed(Ed25519PrivateKey.generate())], calls=calls)
        self.assertEqual(calls[:2], ["verify", "apply"])

    def test_a_first_claim_that_fails_apply_rejects_the_block(self) -> None:
        """A gate-valid claim can still fail apply; that must not raise."""
        result, _ = self._run(
            [_signed(Ed25519PrivateKey.generate())],
            apply_raises=ValueError("new sender claim failed"),
        )
        self.assertIsNotNone(result)
        ok, reason = result
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("failed applying transaction tx="))


class TestGenesisVerify(unittest.TestCase):
    """Genesis must carry the pre-genesis record and its verifier."""

    def _run(self, seed_record: bool) -> tuple:
        record_expr = bytes_(b"\x01")
        storage = SimpleNamespace(data=RadixTree())
        node = SimpleNamespace(logger=mock.Mock())
        if seed_record:
            put_in_radix_tree(storage.data, node, ZERO32, record_expr)
        treasury = SimpleNamespace()

        genesis_accounts = mock.Mock()
        genesis_accounts.get_account.side_effect = lambda address, _node: (
            treasury
            if address == TREASURY_ADDRESS
            else storage
            if address == STORAGE_ADDRESS
            else None
        )
        accounts_cls = mock.Mock(return_value=genesis_accounts)
        block = SimpleNamespace(
            expr_id=os.urandom(32),
            previous_block_hash=ZERO32,
            previous_block=None,
            transactions_hash=ZERO32,
            receipts_hash=ZERO32,
            accounts_hash=os.urandom(32),
            total_transaction_fee=0,
            total_base_fee=0,
            transaction_count=0,
            total_storage_fee=0,
            total_fee=0,
            storage_difficulty=0,
            statistics=BlockStatistics(0, 1, 1, 0),
            contact=None,
        )
        verifier = bytes_(b"\x02")
        with mock.patch.object(verify_module, "Accounts", accounts_cls), \
             mock.patch.object(
                 verify_module, "get_expr", return_value=verifier
             ) as get_expr:
            result = verify_block_transactions(node, block)
        if seed_record:
            get_expr.assert_any_call(node, ED25519_AUTH_HASH, block_hash=None)
        return result

    def test_genesis_expects_the_pre_genesis_record(self) -> None:
        self.assertEqual(self._run(seed_record=True), (True, None))

    def test_genesis_rejects_a_missing_pre_genesis_record(self) -> None:
        result = self._run(seed_record=False)
        self.assertEqual(result[0], False)
        self.assertEqual(result[1], "genesis missing pre-genesis record")


if __name__ == "__main__":
    unittest.main()
