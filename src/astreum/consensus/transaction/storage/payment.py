from __future__ import annotations

from dataclasses import replace
from typing import Any

from blake3 import blake3

from astreum.expression import Expr, get_expr_tag, get_expr_builtin_tag, get_expr_value, resolve_list_exprs, int_, bytes_, link
from astreum.expression.expr import _encode_int
from astreum.expression.encoding import decode_expr_from_bytes
from astreum.expression import ZERO32, NIL
from astreum.storage.radix import get_from_radix_tree_with_block, put_in_radix_tree
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.deferred import TransactionDeferred
from astreum.consensus.transaction.storage.initial import block_scope, storage_walk_size
from astreum.consensus.constants import PROVIDERS_PER_RECORD, TREASURY_ADDRESS
from astreum.consensus.transaction.storage.difficulty import (
    distance_delta,
    fair_interval,
    parent_storage_difficulty,
    required_bits,
    takeover_position,
    takeover_vote,
)
from astreum.consensus.transaction.storage.model import (
    StorageRecord,
    storage_record_cells,
    storage_record_from_storage,
    storage_record_to_expr,
)
from astreum.crypto.merkle import MerkleTree, verify_merkle_tree_proof
from astreum.consensus.transaction.treasury.bonds import settle_claim_payout

# A proof has one sibling per tree level; 64 levels cover 2**64 slots.
MAX_PROOF_LEN = 64


def _leading_zero_bits(buf: bytes) -> int:
    """Count leading zero bits in a buffer.

    Args:
        buf: The buffer.

    Returns:
        Number of leading zero bits.
    """
    zeros = 0
    for byte in buf:
        if byte == 0:
            zeros += 8
            continue
        zeros += 8 - byte.bit_length()
        break
    return zeros


# A claim: (storage_id, slot_expr_bytes, proof, nonce, lane, mode).
# `mode` 0 finances the claim's fee share; 1 pays it in cash.
Claim = tuple[bytes, bytes, list[bytes], int, int, int]


def _is_nil(e: Expr | None) -> bool:
    """Check if an expression is nil.

    Args:
        e: The expression.

    Returns:
        True if nil, else False.
    """
    return e is None or e is NIL or (
        get_expr_builtin_tag(e) == "link" and e.head is None and e.tail is None
        and e.head_hash in (None, ZERO32) and e.tail_hash in (None, ZERO32)
    )


def _list_items(e: Expr | None, limit: int) -> list[Expr] | None:
    """Items of a loaded link list, or None if not one or too long.

    Args:
        e: The expression.
        limit: The length limit.

    Returns:
        List of items or None.
    """
    items: list[Expr] = []
    while not _is_nil(e):
        if get_expr_builtin_tag(e) != "link" or e.head is None:
            return None
        items.append(e.head)
        if len(items) > limit:
            return None
        e = e.tail
    return items


def _parse_claim(
    claim_expr: Expr, node: Any = None, contact=None, block_hash=None
) -> Claim | None:
    """Parse a single claim from its Expr representation.

    Claim format::

        Link(Bytes(storage_id),
          Link(Bytes(slot_expr_bytes),
            Link(<proof: list of Bytes(sibling hash), leaf to root>,
              Link(Int(nonce),
                Link(Int(lane),
                  Link(Int(mode), NIL))))))

    The proof carries no index: the challenge fixes it. The lane is 0 up to
    ``PROVIDERS_PER_RECORD - 1``. ``mode`` is 0 (finance) or 1 (cash).
    Returns ``(storage_id, slot_expr_bytes, proof, nonce, lane, mode)``.
    """
    items = _list_items(claim_expr, 6)
    if items is None or len(items) != 6:
        return None
    storage_id_e, slot_e, proof_e, nonce_e, lane_e, mode_e = items
    if get_expr_builtin_tag(storage_id_e) != "bytes" or get_expr_builtin_tag(slot_e) != "bytes":
        return None
    try:
        # A fetched int holds its payload by hash.
        if get_expr_tag(nonce_e, node, contact, block_hash) != "int":
            return None
        nonce = get_expr_value(nonce_e, node, contact, block_hash)
        if get_expr_tag(lane_e, node, contact, block_hash) != "int":
            return None
        lane = get_expr_value(lane_e, node, contact, block_hash)
        if get_expr_tag(mode_e, node, contact, block_hash) != "int":
            return None
        mode = get_expr_value(mode_e, node, contact, block_hash)
    except ValueError:
        return None
    if not 0 <= lane < PROVIDERS_PER_RECORD:
        return None
    if mode not in (0, 1):
        return None
    proof_items = _list_items(proof_e, MAX_PROOF_LEN)
    if proof_items is None or any(get_expr_builtin_tag(i) != "bytes" for i in proof_items):
        return None
    proof = [i.value for i in proof_items]
    return storage_id_e.value, slot_e.value, proof, nonce, lane, mode


def challenge_index(
    last_payment_block_hash: bytes, storage_id: bytes, new_count: int, lane: int
) -> int:
    """Index of the slot a lane of a record is challenged on.

    Args:
        last_payment_block_hash: The block hash of the lane.
        storage_id: The storage identifier.
        new_count: The count of new items.
        lane: The lane number.

    Returns:
        The challenge index.
    """
    seed = blake3(last_payment_block_hash + storage_id + bytes([lane])).digest()
    return int.from_bytes(seed[:8], "little", signed=False) % new_count


def _check_claim(
    node: Any,
    block: object,
    transaction: Transaction,
    storage_account: Any,
    claim: Claim,
) -> tuple[StorageRecord, int] | None:
    """Verify one claim against its record. Returns ``(record, payout)`` or None.

    Fetches nothing but the record: the claim carries the challenged slot and
    its proof, and the record carries the root they are checked against.
    """
    storage_id, slot_bytes, proof, nonce, lane_number, _mode = claim

    # 1. The record, from the storage trie
    record_head, record_block = get_from_radix_tree_with_block(
        storage_account.data, node, storage_id
    )
    if not record_head or record_head == ZERO32:
        return None
    record = storage_record_from_storage(
        node, record_head.hash(), contact=block.contact, block_hash=record_block
    )
    if record is None:
        return None

    if len(record.lanes) != PROVIDERS_PER_RECORD or not 0 <= lane_number < len(record.lanes):
        return None
    lane = record.lanes[lane_number]
    sender_bytes = transaction.sender
    # One key cannot hold two lanes.
    if any(
        other.winner == sender_bytes
        for i, other in enumerate(record.lanes)
        if i != lane_number
    ):
        return None

    last_payment_block_hash = lane.block_hash
    if len(last_payment_block_hash) != 32:
        return None
    if record.new_count <= 0 or len(record.slots_root) != 32:
        return None

    # 2. The challenged slot is in the record: its proof reaches slots_root at
    #    the index the challenge fixes
    index = challenge_index(last_payment_block_hash, storage_id, record.new_count, lane_number)
    try:
        slot_id = decode_expr_from_bytes(slot_bytes).hash()
    except Exception:
        return None
    tree = MerkleTree(root=record.slots_root, count=record.new_count)
    if not verify_merkle_tree_proof(tree, index, slot_id, proof):
        return None

    # 3. Proof of work over the slot's bytes
    work_hash = blake3(
        last_payment_block_hash
        + sender_bytes
        + storage_id
        + slot_id
        + slot_bytes
        + _encode_int(nonce)
        + bytes([lane_number])
    ).digest()
    needed_bits = required_bits(
        sender=sender_bytes,
        winner=lane.winner,
        storage_id=storage_id,
        elapsed=block.height - lane.height,
        storage_difficulty=parent_storage_difficulty(block),
    )
    if _leading_zero_bits(work_hash) < needed_bits:
        return None

    # 4. Payout
    if record.new_size <= 0 or block.height <= lane.height:
        return None
    payout = record.new_size * (block.height - lane.height)
    if payout <= 0:
        return None
    return record, payout


def _parse_header(
    payload: Expr, node: Any, block: object
) -> tuple[int, Expr] | None:
    """Split the transaction data into its prepayment and its claims list.

    The data is a two-item list::

        Link(Int(prepay_blocks), Link(<claims list>, NIL))

    Returns ``(prepay_blocks, claims_head)`` or None. A negative or
    non-integer prepayment fails the whole transaction. A header cell the
    node cannot fetch raises ``TransactionDeferred``.

    Raises:
        TransactionDeferred: A header cell is not resolvable on this node.
    """
    scope = block_scope(block)
    header, missed = resolve_list_exprs(
        node, payload, contact=block.contact, block_hash=scope
    )
    if missed:
        raise TransactionDeferred(
            f"claim header has {len(missed)} unresolved cell(s)"
        )
    if len(header) != 2:
        return None
    prepay_node, claims_node = header
    try:
        if get_expr_tag(prepay_node, node, block.contact, scope) != "int":
            return None
        prepay_blocks = get_expr_value(prepay_node, node, block.contact, scope)
    except ValueError:
        return None
    if prepay_blocks < 0:
        return None
    return prepay_blocks, claims_node


def handle_storage_payment_contract(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    sender_account: Any,
    storage_account: Any,
    payload: Expr,
) -> tuple[int, int, list[tuple[int, int]]]:
    """Handle a storage-payment contract transaction.

    ``payload`` is the transaction's ``data``: a two-item header with the
    prepayment in blocks and the claims list. Each claim item is
    ``(storage_id, slot_expr_bytes, proof, nonce, lane, mode)``.

    Multi-claim: each claim is verified independently. Invalid claims are
    silently skipped. The transaction succeeds if at least one claim is valid.
    A valid claim pays the sender and rewrites its record at once, so a second
    claim on the same record in the same transaction no longer pays.

    Settlement: a valid claim's payout nets against every accrued bond service
    of the sender. Each bond's holder receives its share, every settled bond's
    ``coupon_paid_until`` advances to this block, and the sender receives the
    remainder. When the payout cannot cover the whole service, nothing is
    settled and the sender keeps the whole payout; the service stays owed on
    the bonds.

    Returns ``(minted, prepay_blocks, items)``. ``minted`` is the sum of the
    gross payouts of the valid claims; 0 means no claim was valid. ``items``
    is ``(mode, weight)`` for every payload item in payload order. An item
    that does not parse is recorded as cash, ``(1, weight)``. A malformed
    header returns ``(0, 0, [])``, which fails the transaction. A cell the
    node cannot fetch raises ``TransactionDeferred``: the transaction is not
    included and the sender is not charged.

    Raises:
        TransactionDeferred: A claim cell is not resolvable on this node.
    """
    try:
        header = _parse_header(payload, node, block)
        if header is None:
            return 0, 0, []
        prepay_blocks, claims_head = header

        claims_nodes, missed = resolve_list_exprs(
            node, claims_head, contact=block.contact, block_hash=block_scope(block)
        )
        if missed:
            raise TransactionDeferred(
                f"claim list has {len(missed)} unresolved cell(s)"
            )

        parsed_claims: list[Claim] = []
        items: list[tuple[int, int]] = []
        for claim_node in claims_nodes:
            weight = storage_walk_size(node, block, claim_node)
            if weight is None:
                raise TransactionDeferred("claim cell is not resolved")
            parsed = _parse_claim(claim_node, node, block.contact, block_scope(block))
            if parsed is None:
                items.append((1, weight))
                continue
            items.append((parsed[5], weight))
            parsed_claims.append(parsed)

        if not parsed_claims:
            return 0, prepay_blocks, items

        minted = 0
        for claim in parsed_claims:
            checked = _check_claim(node, block, transaction, storage_account, claim)
            if checked is None:
                continue
            record, payout = checked
            storage_id = claim[0]

            # Settlement nets the claim's payout against every accrued bond
            # service of the sender. Each bond's holder receives its share
            # and every settled pointer advances to this block. A payout
            # smaller than the service pays no holder and settles nothing:
            # the sender keeps the whole payout and the service stays owed.
            treasury_account = block.accounts.get_account(TREASURY_ADDRESS, node)
            if treasury_account is None:
                credited = payout
            else:
                credited = settle_claim_payout(
                    node=node,
                    block=block,
                    accounts=block.accounts,
                    treasury_account=treasury_account,
                    issuer=transaction.sender,
                    payout=payout,
                )

            sender_account.balance += credited
            minted += payout

            lane_number = claim[4]
            previous_winner = record.lanes[lane_number].winner
            elapsed = block.height - record.lanes[lane_number].height
            claimed = replace(
                record.lanes[lane_number],
                block_hash=block.previous_block_hash,
                height=block.height,
                winner=transaction.sender,
            )
            lanes = tuple(
                claimed if i == lane_number else lane
                for i, lane in enumerate(record.lanes)
            )
            updated = StorageRecord(
                creation_block_hash=record.creation_block_hash,
                lanes=lanes,
                new_size=record.new_size,
                new_count=record.new_count,
                slots_root=record.slots_root,
            )
            put_in_radix_tree(
                storage_account.data, node, storage_id, storage_record_to_expr(updated)
            )
            storage_account.data_hash = storage_account.data.root_hash
            block.pending_exprs.extend(storage_record_cells(updated))
            block.storage_claim_count += 1
            if transaction.sender != previous_winner:
                delta = distance_delta(
                    sender=transaction.sender, winner=previous_winner, storage_id=storage_id
                )
                block.storage_votes += takeover_vote(
                    takeover_position(elapsed, delta), fair_interval(block.previous_block)
                )

        return minted, prepay_blocks, items
    except TransactionDeferred:
        raise
    except Exception:
        return 0, 0, []
