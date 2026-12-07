from __future__ import annotations

import math
import random
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from astreum.expression import resolve_inner_exprs
from astreum.storage.radix import get_all_from_radix_tree_with_blocks, put_in_radix_tree
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.account import create_account
from astreum.consensus.transaction.auth import validator_account_address
from astreum.consensus.transaction.treasury.loans import (
    apply_treasury_loan_payments_from_stake_return,
)
from astreum.consensus.transaction.treasury.record import (
    USER_RECORD_SHAPE,
    TreasuryUserRecord,
    load_user_record,
)
from astreum.consensus.models.accounts import Accounts
from astreum.consensus.block.encoding.decode import get_block_from_storage
from astreum.expression import RESOLUTION_FULL, ZERO32
from astreum.storage.exprs import get_radix_all_from_network, prefetch_exprs_from_network


SLOT_DURATION_SECONDS = 2
BUILD_MARGIN_SECONDS = 1


def estimate_build_seconds(last_ms: int, previous_ms: int) -> float:
    """Estimate how long the next block build takes.

    The estimate is the last build time, plus the growth since the build before
    it, plus a fixed margin. Only positive growth counts, because a build that
    ran too long costs a whole block and a build that waits costs only time.

    Args:
        last_ms: Time of the last build in milliseconds. 0 when unknown.
        previous_ms: Time of the build before the last one in milliseconds.
            0 when unknown.

    Returns:
        The estimated build time in seconds.
    """
    growth = max(0, last_ms - previous_ms) if previous_ms > 0 else 0
    return (last_ms + growth) / 1000 + BUILD_MARGIN_SECONDS


def next_block_time(
    parent_timestamp: int,
    now: float,
    estimate_seconds: float,
    slot: int = SLOT_DURATION_SECONDS,
) -> int:
    """Pick the end of the first slot in which a block can be ready.

    Slot ``k`` ends ``k * slot`` seconds after the parent block. Every
    timestamp inside one slot draws the same validator.

    Args:
        parent_timestamp: Timestamp of the parent block.
        now: The current time in seconds.
        estimate_seconds: Estimated build time in seconds.
        slot: Slot length in seconds.

    Returns:
        A timestamp at least one slot after the parent and not before
        ``now + estimate_seconds``.
    """
    slots = max(1, math.ceil((now + estimate_seconds - parent_timestamp) / slot))
    return parent_timestamp + slots * slot


def current_validator(
    node: Any,
    block_hash: bytes,
    target_time: Optional[int] = None,
    contact=None,
) -> Tuple[bytes, Accounts]:
    """Return the scheduled validator for the block after *block_hash*.

    Also returns the accounts to build it on (that validator's stake halved).
    *target_time* is the time the block is drawn for. It is the current time
    when it is None. Each 2 seconds after the parent block is one slot.
    *contact* is the ``RelayEndpoint`` of the peer holding
    *block_hash*'s uncommitted state. Every fetch made here goes to it.
    """
    block = get_block_from_storage(astreum_node=node, block_hash=block_hash, contact=contact)

    if block.timestamp is None:
        raise ValueError("block timestamp missing")

    block_timestamp = block.timestamp
    target_timestamp = int(target_time) if target_time is not None else int(time.time())
    if target_timestamp <= block_timestamp:
        target_timestamp = block_timestamp + 1

    accounts_hash = block.accounts_hash
    if not accounts_hash:
        raise ValueError("block missing accounts hash")
    accounts = Accounts(root_hash=accounts_hash, contact=contact, block_hash=block_hash)

    treasury_account = accounts.get_account(TREASURY_ADDRESS, node)
    if treasury_account is None:
        raise ValueError("treasury account missing from accounts trie")

    stake_trie = treasury_account.data

    stakes: Dict[bytes, int] = {}
    treasury_user_records: Dict[bytes, TreasuryUserRecord] = {}
    # Fetch the stake trie and the stake records in rounds of batched requests,
    # not one request per node. The reads below then find them in local storage.
    if stake_trie.root_hash and stake_trie.root_hash != ZERO32:
        get_radix_all_from_network(
            node,
            stake_trie.root_hash,
            USER_RECORD_SHAPE,
            contact=contact,
            block_hash=stake_trie.root_block,
        )
    stake_entries = get_all_from_radix_tree_with_blocks(stake_trie, node)
    # Fetch the missing stake records in one batch per block, not one request
    # per account.
    by_block: Dict[Optional[bytes], List[bytes]] = {}
    for account_key, (record_head, record_block) in stake_entries.items():
        if account_key and record_head and record_head != ZERO32:
            by_block.setdefault(record_block, []).append(record_head.hash())
    for record_block, record_hashes in by_block.items():
        prefetch_exprs_from_network(
            node,
            record_hashes,
            RESOLUTION_FULL,
            contact=contact,
            **({} if record_block is None else {"block_hash": record_block}),
        )
    for account_key, (record_head, record_block) in stake_entries.items():
        if not account_key:
            continue
        if not record_head or record_head == ZERO32:
            continue
        record = TreasuryUserRecord.from_storage(
            node, record_head.hash(), contact=contact, block_hash=record_block
        )
        if record is None:
            continue
        stakes[account_key] = record.balance
        treasury_user_records[account_key] = record

    if not stakes:
        raise ValueError("no validator stakes found in treasury trie")

    seed_value = int.from_bytes(bytes(block_hash or block.previous_block_hash), "big", signed=False)
    rng = random.Random(seed_value)

    def pick_validator() -> bytes:
        """Pick a validator by weighted random choice.

        Args:
            None.

        Returns:
            The chosen validator's public key.
        """
        positive_weights = [(key, weight) for key, weight in stakes.items() if weight > 0]
        if not positive_weights:
            raise ValueError("no validators with positive stake")
        total_weight = sum(weight for _, weight in positive_weights)
        choice = rng.randrange(total_weight)
        cumulative = 0
        for key, weight in sorted(positive_weights, key=lambda item: item[0]):
            cumulative += weight
            if choice < cumulative:
                return key
        return positive_weights[-1][0]

    def halve_stake(validator_key: bytes) -> None:
        """Halve the stake of a validator.

        Args:
            validator_key: The validator's public key.

        Returns: None
        """
        current_amount = stakes.get(validator_key, 0)
        if current_amount <= 0:
            raise ValueError("validator stake must be positive")
        new_amount = current_amount // 2
        if new_amount < 1:
            new_amount = 1
        returned_amount = current_amount - new_amount
        if returned_amount <= 0:
            return

        record = treasury_user_records[validator_key]
        if record.loans_root_hash == ZERO32:
            updated_record = replace(record, balance=new_amount)
            updated_record_head = updated_record.expr().hash()
            put_in_radix_tree(stake_trie, node, validator_key, updated_record_head)
            record_exprs, _ = resolve_inner_exprs(node, updated_record.expr(), contact=contact)
            accounts.pending_exprs.extend(record_exprs)
            treasury_account.data_hash = stake_trie.root_hash or ZERO32
            treasury_account.balance -= returned_amount

            account_address = validator_account_address(validator_key)
            validator_account = accounts.get_account(account_address, node)
            if validator_account is None:
                validator_account = create_account()
            validator_account.balance += returned_amount
            accounts.set_account(account_address, validator_account)
            stakes[validator_key] = new_amount
            treasury_user_records[validator_key] = updated_record
        else:
            account_address = validator_account_address(validator_key)
            if not apply_treasury_loan_payments_from_stake_return(
                node=node,
                accounts=accounts,
                borrower=account_address,
                amount=returned_amount,
            ):
                raise ValueError("failed applying treasury loan payment from stake return")

            updated_record = load_user_record(
                node, treasury_account.data, account_address, contact=contact
            )
            if updated_record is None:
                raise ValueError("validator treasury record missing after loan payment")
            stakes[validator_key] = updated_record.balance
            treasury_user_records[validator_key] = updated_record

        accounts.set_account(TREASURY_ADDRESS, treasury_account)

    delta = target_timestamp - block_timestamp
    slots_to_process = max(1, (delta + SLOT_DURATION_SECONDS - 1) // SLOT_DURATION_SECONDS)

    selected_validator = pick_validator()
    halve_stake(selected_validator)
    for _ in range(1, slots_to_process):
        selected_validator = pick_validator()
        halve_stake(selected_validator)

    return selected_validator, accounts
