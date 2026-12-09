"""Tests for validator queue processing.

These tests verify that a validator node enqueues a signed transaction via
``enqueue_transaction_hash`` and the validation worker picks it up from its
own ``_validation_transaction_queue`` (the *process their own queue only*
property — there is no shared mempool).
"""

import sys
import socket
import time
import unittest
import os
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parents[4]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.node import Node
from astreum.consensus.validation.node import validate_blockchain
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction import Transaction, TransactionCode
from astreum.communication.node import connect_node
from astreum.communication.disconnect import disconnect_node
from astreum.consensus.account import create_account
from astreum.expression import resolve_inner_exprs, ZERO32
from astreum.consensus.transaction.auth import auth_program_address
from astreum.consensus.verification.ed25519 import (
    ED25519_AUTH_HASH,
    ED25519_VERIFIER,
    ed25519_verifier_cells,
)
from astreum.consensus.validation.genesis import create_genesis_block
from astreum.consensus.models.accounts import extract_accounts_exprs
from astreum.storage.exprs import put_expr_in_hot_storage


class TestValidationQueue(unittest.TestCase):

    @staticmethod
    def _get_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_validator_sends_funds_via_own_queue(self) -> None:
        """Validator enqueues a TRANSFER tx → worker includes it in the next
        block, confirming that the local per-node queue is the mechanism by
        which transactions reach the block producer."""
        port = self._get_free_port()
        node = Node(config={
            "port": port,
            "default_seed": None,
            "additional_seeds": [],
            "storage_index_interval": 1,
            "atom_fetch_interval": 1,
            "verbose": False,
        })
        try:
            secret_key = Ed25519PrivateKey.generate()
            validator_pk = secret_key.public_key().public_bytes(
                Encoding.Raw, PublicFormat.Raw,
            )

            # --- custom genesis with a pre-funded validator ----------------
            genesis = create_genesis_block(node, validator_pk, chain_id=0)

            # An account authorizes with a verifier, so it sits at the hash of
            # its credential, not at its raw key.
            sender = auth_program_address(ED25519_AUTH_HASH, validator_pk)
            validator_account = create_account(
                balance=100_000_000,
                auth_algo=ED25519_AUTH_HASH,
                auth_algo_block=ZERO32,
                auth_key=validator_pk,
            )
            genesis.accounts.set_account(sender, validator_account)

            # The verifier is content addressed and held from genesis.
            put_expr_in_hot_storage(node, ED25519_VERIFIER)
            for cell in ed25519_verifier_cells():
                put_expr_in_hot_storage(node, cell)

            # Inflate the cumulative fee so the storage-fee denominator
            # keeps storage fees near zero, and seed the demand pair so
            # the measured byte price exists.
            genesis.statistics = BlockStatistics(10_000_000, genesis.statistics.total_balance, genesis.statistics.cumulative_total_balance, 0)
            genesis.accounts_hash = (
                genesis.accounts.update_trie(node) or ZERO32
            )

            from astreum.consensus.block.encoding.expr import get_block_expr
            for expr in resolve_inner_exprs(node, get_block_expr(genesis))[0]:
                put_expr_in_hot_storage(node, expr)
            for expr in extract_accounts_exprs(genesis.accounts):
                put_expr_in_hot_storage(node, expr)

            node.latest_block_hash = get_block_expr(genesis).hash()
            node.latest_block = genesis

            # --- build the transfer tx ------------------------------------
            recipient = os.urandom(32)
            tx = Transaction(
                chain_id=node.config.chain_id,
                amount=1,
                code=TransactionCode.TRANSFER,
                counter=0,
                cost_limit=50_000_000,
                recipient=recipient,
                sender=sender,
            )
            tx.sign(secret_key)
            tx_hash = tx.expr().hash()

            tx_exprs, missed = resolve_inner_exprs(node, tx.expr())
            # The id pointer is opaque: the sender is the one expected miss.
            self.assertEqual(missed, [sender])
            for expr in tx_exprs:
                put_expr_in_hot_storage(node, expr)

            # --- start validation & enqueue --------------------------------
            # The real auth run costs about 47M eval units (~minutes here).
            # This test proves the queue path: enqueue, drain, include, receipt.
            # The verifier itself is covered in
            # tests/unit/consensus/transaction/test_auth.py.
            patcher = mock.patch(
                "astreum.consensus.validation.worker.verify_transaction",
                return_value=(True, 0),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

            validate_blockchain(node, secret_key)
            node.enqueue_transaction_hash(tx_hash)

            # --- wait for a block that includes our transaction ------------
            deadline = time.time() + 25
            while time.time() < deadline:
                current = node.latest_block
                if current is not None and current.transactions:
                    if any(t.hash == tx_hash for t in current.transactions):
                        break
                time.sleep(0.1)
            else:
                self.fail(
                    "transaction was not included in any block within timeout"
                )

            # --- verify the receipt ---------------------------------------
            latest = node.latest_block
            receipt = latest.receipts[0]
            self.assertEqual(receipt.transaction_hash, tx_hash)

            # The queue should have been drained by the worker.
            self.assertTrue(
                node._validation_transaction_queue.empty(),
                "the worker should have drained the queue",
            )

        finally:
            disconnect_node(node)


if __name__ == "__main__":
    unittest.main()
