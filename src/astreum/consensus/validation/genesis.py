from __future__ import annotations

from typing import Any

from astreum.consensus.constants import STORAGE_ADDRESS, TREASURY_ADDRESS
from astreum.expression import resolve_inner_exprs
from astreum.consensus.account import create_account
from astreum.consensus.transaction.auth import auth_program_address
from astreum.consensus.transaction.storage.initial import (
    build_genesis_storage_record,
)
from astreum.consensus.transaction.storage.model import (
    storage_record_cells,
    storage_record_to_expr,
)
from astreum.consensus.transaction.treasury.record import (
    TreasuryUserRecord,
)
from astreum.consensus.models.accounts import Accounts
from astreum.consensus.models.block import Block
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.block.create import create_block
from astreum.consensus.verification.ed25519 import (
    ED25519_AUTH_HASH,
    ED25519_VERIFIER,
    ed25519_verifier_cells,
)
from astreum.expression import ZERO32
from astreum.storage.cold import put_expr_in_cold_storage
from astreum.storage.exprs import put_expr_in_hot_storage
from astreum.storage.radix import (
    RadixTree,
    get_radix_node_expr,
    put_in_radix_tree,
)
from time import time


def create_genesis_block(
    node: Any,
    validator_public_key: bytes,
    chain_id: int = 0,
) -> Block:
    validator_pk = validator_public_key

    if len(validator_pk) != 32:
        raise ValueError("validator_public_key must be 32 bytes")

    validator_address = auth_program_address(ED25519_AUTH_HASH, validator_pk)
    stake_trie = RadixTree()
    treasury_record = TreasuryUserRecord(balance=1)
    treasury_record_head = treasury_record.expr()
    put_in_radix_tree(stake_trie, node, validator_address, treasury_record_head)
    stake_root = stake_trie.root_hash or ZERO32

    treasury_account = create_account(
        balance=1,
        data_hash=stake_root,
        counter=0,
        auth_algo=ZERO32,
        auth_algo_block=ZERO32,
        auth_key=b"",
    )
    treasury_account.data = stake_trie
    treasury_account.data_hash = stake_root
    storage_account = create_account(
        balance=0,
        data_hash=ZERO32,
        counter=0,
        auth_algo=ZERO32,
        auth_algo_block=ZERO32,
        auth_key=b"",
    )
    record = build_genesis_storage_record(node, ED25519_VERIFIER)
    put_in_radix_tree(storage_account.data, node, ZERO32, storage_record_to_expr(record))
    storage_account.data_hash = storage_account.data.root_hash or ZERO32

    validator_account = create_account(
        balance=0,
        data_hash=ZERO32,
        counter=0,
        auth_algo=ED25519_AUTH_HASH,
        auth_algo_block=ZERO32,
        auth_key=validator_pk,
    )

    accounts = Accounts()
    treasury_record_exprs, _ = resolve_inner_exprs(node, treasury_record.expr())
    accounts.pending_exprs.extend(treasury_record_exprs)
    accounts.pending_exprs.extend(ed25519_verifier_cells())
    # The record names the cells below the verifier; the verifier root is
    # keyed by its own hash and must be stored too.
    accounts.pending_exprs.append(ED25519_VERIFIER)
    accounts.pending_exprs.extend(storage_record_cells(record))
    accounts.pending_exprs.extend(
        get_radix_node_expr(trie_node)
        for trie_node in storage_account.data.nodes.values()
    )
    accounts.set_account(TREASURY_ADDRESS, treasury_account)
    accounts.set_account(STORAGE_ADDRESS, storage_account)
    accounts.set_account(validator_address, validator_account)

    accounts_root = accounts.update_trie(node)
    if accounts_root is None:
        raise ValueError("genesis accounts trie is empty")

    # The pre-genesis record and its verifier are not referenced by the block
    # expr, so the caller cannot reach them from the block alone. Genesis
    # writes them to local storage here, as the trust root of the chain.
    for pending_expr in accounts.pending_exprs:
        put_expr_in_hot_storage(node, pending_expr)
        if node.config.cold_storage_path:
            put_expr_in_cold_storage(node, pending_expr)

    block = create_block(
        chain_id=chain_id,
        previous_block_hash=ZERO32,
        previous_block=None,
        height=0,
        timestamp=int(time()),
        accounts_hash=accounts_root,
        total_transaction_fee=0,
        total_base_fee=0,
        transaction_count=0,
        total_storage_fee=0,
        statistics=BlockStatistics(0, 1, 1, 0),
        transactions_hash=ZERO32,
        receipts_hash=ZERO32,
        validation_difficulty=0,
        storage_difficulty=0,
        validator_address=validator_address,
        nonce=0,
        signature=b"",
        accounts=accounts,
        transactions=[],
        receipts=[],
    )

    return block
