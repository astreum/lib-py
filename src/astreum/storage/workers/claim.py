from __future__ import annotations

import sys
import time
from fractions import Fraction
from typing import TYPE_CHECKING, Callable, Optional

from blake3 import blake3

from astreum.consensus.block.rate import (
    calculate_discount_rate,
    calculate_rate_fraction,
    storage_fee,
)
from astreum.consensus.block.previous import get_previous_block
from astreum.consensus.block.base_fee import estimate_transaction_base_fee
from astreum.consensus.constants import (
    PROVIDERS_PER_RECORD,
    STORAGE_ADDRESS,
    TREASURY_ADDRESS,
)
from astreum.consensus.transaction.treasury.bonds import load_user_bonds
from astreum.consensus.transaction.treasury.record import BondType, load_user_record
from astreum.consensus.transaction.treasury.utils import (
    bond_price,
    default_premium,
)
from astreum.consensus.transaction.apply import _claim_bond_terms
from astreum.consensus.transaction import create_transaction
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.storage.model import StorageRecord, storage_record_from_storage
from astreum.consensus.transaction.auth import (
    credential_sender,
    validator_account_address,
)
from astreum.consensus.transaction.storage.initial import _single_cell
from astreum.consensus.transaction.storage.difficulty import fair_interval, shared_prefix_bits
from astreum.consensus.transaction.storage.payment import (
    _leading_zero_bits,
    challenge_index as _challenge_index,
)
from astreum.crypto.merkle import create_merkle_tree, generate_merkle_tree_proof
from astreum.expression import Expr, NIL, int_, bytes_, link, ZERO32
from astreum.expression.helpers import bytes_list_to_expr
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.expression.expr import _encode_int
from astreum.storage.cold import get_exprs_from_cold_storage
from astreum.storage.exprs.hot import get_expr_from_hot_storage
from astreum.storage.records import get_records_from_cold_storage, iter_records_in_cold_storage
from astreum.storage.radix import get_from_radix_tree, get_from_radix_tree_with_block
from astreum.storage.workers.claim_flow import (
    CapacityLog,
    InFlight,
    band_after_inclusion,
    band_after_loss,
    capacity_min,
    capacity_record,
    confirm_inclusion,
    in_flight_status,
    lane_value,
    lanes_to_release,
    need,
)
from astreum.storage.workers.claim_schedule import (
    _RECEIPT_OVERHEAD_BYTES,
    CLAIM_PLAN_STALENESS_BLOCKS,
    DEFAULT_BLOCKS_PER_DAY,
    ClaimQueue,
    LaneChoice,
    affordable_bits,
    claim_cost,
    claim_service,
    payout_due,
    plan_record,
    pow_budget,
    queue_add,
    queue_pop_due,
    queue_push,
    r_you_per_block,
    seconds_per_block,
)
from astreum.storage.workers.profitability import (
    build_bond_book,
    profitability_snapshot,
    update_blocks_per_day,
)

if TYPE_CHECKING:
    from astreum.node import Node


# A claim: (storage_id, slot_expr_bytes, proof, nonce, lane, mode).
Claim = tuple[bytes, bytes, list[bytes], int, int, int]

# A claim with its payout, the lane terms used to price it at send, and the
# plan height: (storage_id, slot_expr_bytes, proof, nonce, lane, mode, payout,
# new_size, base_height, plan_height).
Entry = tuple[
    bytes, bytes, list[bytes], int, int, int, int, int, int, int
]

# A claim tx is cut at about this many bytes, well under one STORAGE_FOUND page
# (PAGE_ENTRY_BUDGET), so a peer can fetch it in one response.
MAX_CLAIM_TX_BYTES = 60_000

# A plan older than CLAIM_PLAN_STALENESS_BLOCKS blocks is stale: the lane
# state may have changed while the proof was being built, so the batch is
# dropped and re-planned instead of broadcast.

# A transaction still pending after this many blocks is treated as lost, so
# one unreadable receipt or scan cannot wedge the single in-flight slot.
IN_FLIGHT_PENDING_BLOCKS = 128

_EMA_WEIGHT = 0.2


def _status(node) -> dict:
    """Return this node's claim status dict, creating it when missing."""
    status = getattr(node, "storage_claim_status", None)
    if status is None:
        status = {}
        node.storage_claim_status = status
    return status


def _update_status(node, **fields) -> dict:
    """Merge fields into the node's claim status and return it."""
    status = _status(node)
    status.update(fields)
    return status


def _update_ema(node, name: str, observed: float) -> None:
    """Update an EMA attribute on the node with one observation."""
    if observed is None or observed < 0:
        return
    current = getattr(node, name, None)
    if current is None:
        value = float(observed)
    else:
        value = (1 - _EMA_WEIGHT) * current + _EMA_WEIGHT * float(observed)
    setattr(node, name, value)


def _estimate_claim_seconds(node, bits: int) -> float:
    """Return the expected time to build one claim with these work bits."""
    overhead = (
        (getattr(node, "storage_claim_record_ema", None) or 0.0)
        + (getattr(node, "storage_claim_read_ema", None) or 0.0)
        + (getattr(node, "storage_claim_proof_ema", None) or 0.0)
    )
    if bits <= 0:
        return overhead
    rate = getattr(node, "storage_claim_hash_rate", None) or 0.0
    if rate <= 0:
        return overhead
    return (2 ** bits) / rate + overhead


def measure_hash_rate() -> float:
    """Measure the blake3 hash rate of this machine.

    Hashes ``bytes(160)`` for ``sys.getswitchinterval()`` seconds.

    Returns:
        Hashes per second.
    """
    data = bytes(160)
    interval = sys.getswitchinterval()
    count = 0
    start = time.perf_counter()
    now = start
    while now - start < interval:
        blake3(data).digest()
        count += 1
        now = time.perf_counter()
    return count / max(now - start, 1e-9)


def _find_nonce(
    node: Node,
    prefix: bytes,
    lane: int,
    bits: int,
    max_nonces: int,
    should_stop: Callable[[], bool],
    start_nonce: int = 0,
    on_progress: Callable[[int], None] | None = None,
) -> int | None:
    """Search for a PoW nonce in chunks, pausing between them.

    The work hash is ``blake3(prefix + nonce + lane)``. A chunk is
    ``node.storage_claim_hash_rate × sys.getswitchinterval()`` nonces, at least
    one. After each chunk the hash rate is updated from the chunk's speed, the
    stop check runs and the thread yields.

    Args:
        node: A Node instance holding ``storage_claim_hash_rate``.
        prefix: The work-hash input before the nonce.
        lane: The lane number being claimed.
        bits: The leading zero bits the work hash needs.
        max_nonces: The most nonces to try.
        should_stop: Returns True to give up.
        start_nonce: Resume the search at this nonce instead of zero.
        on_progress: Called after each chunk with the next nonce to try.

    Returns:
        The nonce, or None if the budget ran out or the search was stopped.
    """
    lane_byte = bytes([lane])
    nonce = max(0, int(start_nonce))
    while nonce < max_nonces:
        chunk = max(1, int(node.storage_claim_hash_rate * sys.getswitchinterval()))
        end = min(nonce + chunk, max_nonces)
        tried = end - nonce
        start = time.perf_counter()
        while nonce < end:
            work_hash = blake3(prefix + _encode_int(nonce) + lane_byte).digest()
            if _leading_zero_bits(work_hash) >= bits:
                return nonce
            nonce += 1
        node.storage_claim_hash_rate = tried / max(time.perf_counter() - start, 1e-9)
        if on_progress is not None:
            on_progress(nonce)
        if should_stop():
            return None
        time.sleep(0)
    return None


def _build_claims(
    node: Node,
    head,
    plans: list[tuple[bytes, StorageRecord, LaneChoice]],
    max_nonces: int,
    should_stop: Callable[[], bool],
) -> list[Entry]:
    """Build the claims for the planned records, reading storage in batches.

    The slot lists come from one records-table read and the missing slots from
    one exprs read. For each record this builds the proof and runs the PoW,
    then pauses. A record that fails a step gives no entry.

    Args:
        node: A Node instance for storage access.
        head: The latest block.
        plans: ``(storage_id, record, choice)`` for each record to claim.
        max_nonces: The most PoW nonces to try for each record.
        should_stop: Returns True to stop the PoW.

    Returns:
        ``(storage_id, slot_bytes, proof, nonce, lane, mode, payout,
        new_size, base_height, plan_height)`` entries. A claim that cannot be
        built gives no entry.
    """
    started = time.perf_counter()
    status = _update_status(
        node,
        build_total=0,
        build_done=0,
        build_elapsed_s=0.0,
        build_built=0,
        build_no_slot=0,
        build_stopped=0,
        build_exhausted=0,
        build_max_nonces=max_nonces,
    )
    read_started = started
    blobs = get_records_from_cold_storage(node, [plan[0] for plan in plans]) if plans else {}

    ready = []
    for storage_id, record, choice in plans:
        if not 0 <= choice.lane < len(record.lanes) or record.new_count <= 0:
            continue
        lane_state = record.lanes[choice.lane]
        if len(lane_state.block_hash) != 32:
            continue
        blob = blobs.get(storage_id)
        if blob is None or len(blob) != record.new_count * 32:
            continue
        slot_ids = [blob[i : i + 32] for i in range(0, len(blob), 32)]
        tree = create_merkle_tree(slot_ids)
        if tree.root != record.slots_root:
            continue
        index = _challenge_index(lane_state.block_hash, storage_id, record.new_count, choice.lane)
        ready.append((storage_id, record, choice, tree, index, slot_ids[index]))

    slots: dict[bytes, Expr] = {}
    missing = []
    for item in ready:
        slot_id = item[5]
        expr = get_expr_from_hot_storage(node, slot_id)
        if expr is None:
            missing.append(slot_id)
        else:
            slots[slot_id] = expr
    if missing:
        slots.update(get_exprs_from_cold_storage(node, missing))
    read_seconds = time.perf_counter() - read_started
    if ready:
        _update_ema(node, "storage_claim_read_ema", read_seconds / len(ready))
    status["build_total"] = len(ready)

    me = validator_account_address(node.storage_public_key_bytes)
    entries: list[Entry] = []
    logger = getattr(node, "logger", None)
    hash_rate = getattr(node, "storage_claim_hash_rate", None) or 0.0
    cursors = getattr(node, "storage_claim_nonce_cursors", None)
    if not isinstance(cursors, dict):
        cursors = {}
        node.storage_claim_nonce_cursors = cursors
    for index_in_batch, (storage_id, record, choice, tree, index, slot_id) in enumerate(
        ready, 1
    ):
        data_expr = slots.get(slot_id)
        if data_expr is None:
            status["build_no_slot"] += 1
            status["build_done"] = index_in_batch
            status["build_elapsed_s"] = time.perf_counter() - started
            continue
        slot_bytes = encode_expr_to_bytes(_single_cell(data_expr, node, None))
        proof_started = time.perf_counter()
        proof = generate_merkle_tree_proof(tree, index)
        proof_seconds = time.perf_counter() - proof_started
        _update_ema(node, "storage_claim_proof_ema", proof_seconds)

        lane_state = record.lanes[choice.lane]
        prefix = lane_state.block_hash + me + storage_id + slot_id + slot_bytes
        cursor_key = (prefix, choice.lane)
        if cursor_key not in cursors:
            if len(cursors) >= 4096:
                cursors.pop(next(iter(cursors)), None)
            cursors[cursor_key] = 0
        start_nonce = int(cursors.get(cursor_key, 0) or 0)

        def _progress(next_nonce: int, key=cursor_key) -> None:
            cursors[key] = next_nonce

        pow_started = time.perf_counter()
        nonce = _find_nonce(
            node,
            prefix,
            choice.lane,
            choice.bits,
            max_nonces,
            should_stop,
            start_nonce=start_nonce,
            on_progress=_progress,
        )
        pow_seconds = time.perf_counter() - pow_started
        _update_ema(node, "storage_claim_pow_ema", pow_seconds)
        if nonce is None:
            if should_stop():
                status["build_stopped"] += 1
                reason = "deadline"
            else:
                status["build_exhausted"] += 1
                reason = "nonce budget"
                cursors.pop(cursor_key, None)
            if logger is not None:
                logger.debug(
                    "Claim worker: claim %s PoW failed (%s) after %.1fs for %d bits "
                    "(start_nonce=%d, max_nonces=%d, hash_rate=%.0f)",
                    storage_id.hex(),
                    reason,
                    pow_seconds,
                    choice.bits,
                    start_nonce,
                    max_nonces,
                    hash_rate,
                )
        else:
            cursors.pop(cursor_key, None)
            if choice.bits > 0 and hash_rate > 0:
                budget_seconds = max(1, max_nonces) / hash_rate
                if pow_seconds > 2 * budget_seconds and logger is not None:
                    logger.info(
                        "Claim worker: claim %s PoW took %.1fs for %d bits",
                        storage_id.hex(),
                        pow_seconds,
                        choice.bits,
                    )
        status["build_done"] = index_in_batch
        status["build_elapsed_s"] = time.perf_counter() - started
        if nonce is not None:
            payout = record.new_size * (head.height - lane_state.height)
            # The mode is a batch decision: _send_batch pays cash when the
            # balance covers the fee and finances it when it does not.
            entries.append(
                (
                    storage_id,
                    slot_bytes,
                    proof,
                    nonce,
                    choice.lane,
                    1,
                    payout,
                    record.new_size,
                    lane_state.height,
                    head.height,
                )
            )
        time.sleep(0)
    status["build_elapsed_s"] = time.perf_counter() - started
    status["build_built"] = len(entries)
    if logger is not None:
        logger.info(
            "Claim worker: built %d/%d claim(s) in %.1fs "
            "(stopped %d, exhausted %d, no slot %d, max nonces %d)",
            len(entries),
            len(ready),
            status["build_elapsed_s"],
            status["build_stopped"],
            status["build_exhausted"],
            status["build_no_slot"],
            max_nonces,
        )
    return entries


def _chain_counter(node: Node, block=None) -> int | None:
    """Read the chain counter of the storage account at a block.

    A missing account means 0, its first counter. A missing block or a
    failed read returns None, so the caller defers instead of signing with a
    counter it did not measure.

    Args:
        node: A Node instance with account access.
        block: The block to read. Defaults to ``node.latest_block``.

    Returns:
        The account counter at the block, or None when it cannot be read.
    """
    latest_block = block if block is not None else node.latest_block
    if latest_block is None:
        return None
    try:
        account = latest_block.accounts.get_account(
            address=validator_account_address(node.storage_public_key_bytes),
            node=node,
        )
        return account.counter if account is not None else 0
    except Exception:
        return None


# A counter reservation older than this many blocks is treated as lost and
# released. It is a liveness bound, not a price: a transaction that has not
# landed in this many blocks is resent with a fresh counter.
COUNTER_RESERVATION_BLOCKS = 64


def _reserve_counter(node: Node, height: int) -> int | None:
    """Take the next unused transaction counter for this account.

    Coupons and claims share one key. A counter stays reserved until the
    chain counter passes it, so a coupon payment sent earlier in the same or a later
    pass cannot collide with the claim that follows.

    Args:
        node: A Node instance with account access.
        height: The block height at which the reservation is taken.

    Returns:
        The counter to sign the next transaction with, or None when the
        chain counter cannot be read.
    """
    chain = _chain_counter(node)
    if chain is None:
        return None
    reserved = getattr(node, "storage_counter_reserved_at", None)
    if reserved is None:
        reserved = {}
    outstanding = [
        counter
        for counter in getattr(node, "storage_outstanding_counters", None) or ()
        if counter >= chain
    ]
    counter = max([chain] + [value + 1 for value in outstanding])
    node.storage_outstanding_counters = outstanding + [counter]
    reserved[counter] = height
    node.storage_counter_reserved_at = reserved
    return counter


def _release_counter(node: Node, counter: int) -> None:
    """Drop a reservation for a transaction that was never broadcast.

    Args:
        node: A Node instance holding the reservations.
        counter: The counter to release.

    Returns:
        None.
    """
    reserved = getattr(node, "storage_counter_reserved_at", None)
    if reserved is not None:
        reserved.pop(counter, None)
    outstanding = getattr(node, "storage_outstanding_counters", None)
    if outstanding is None:
        return
    node.storage_outstanding_counters = [
        value for value in outstanding if value != counter
    ]


def _prune_counters(node: Node, head) -> None:
    """Release consumed and timed-out counter reservations.

    A consumed counter is below the chain counter. A timed-out one has not
    landed within ``COUNTER_RESERVATION_BLOCKS``; it is released so the
    worker can reserve a reachable counter again.

    Args:
        node: A Node instance holding the reservations.
        head: The latest block, whose height ages the reservations.

    Returns:
        None.
    """
    outstanding = getattr(node, "storage_outstanding_counters", None)
    if not outstanding:
        return
    chain = _chain_counter(node)
    if chain is None:
        return
    reserved = getattr(node, "storage_counter_reserved_at", None) or {}
    kept: list[int] = []
    for counter in outstanding:
        if counter < chain:
            reserved.pop(counter, None)
            continue
        sent_at = reserved.get(counter)
        if sent_at is not None and head.height - sent_at >= COUNTER_RESERVATION_BLOCKS:
            reserved.pop(counter, None)
            continue
        kept.append(counter)
    node.storage_outstanding_counters = kept
    node.storage_counter_reserved_at = reserved


def _target_runway(node: Node) -> int | None:
    """Return the measured target depth, or None before the first gap.

    The target is the mean gap between included claims plus the measured
    inclusion delay. Both are recomputed on every pass.

    Args:
        node: A Node instance with the measured claim gap.

    Returns:
        The target runway in blocks, or None.
    """
    gap = getattr(node, "storage_claim_gap", None)
    if gap is None:
        return None
    delay = getattr(node, "storage_claim_inclusion_delay", 0) or 0
    return gap + max(0, delay)


# Policy: the first financed claim prepays half its storage fee before the
# claim gap is measured. The chain's fee guard is authoritative.
FIRST_PREPAY_FEE_SHARE = Fraction(1, 2)


def _first_prepay_blocks(claim_fee: int, rate: Fraction) -> int:
    """Return the half-fee prepayment depth for the first financed claim.

    Before the first claim gap is measured, the first bond prepays half
    the claim's storage fee. The depth is the largest whole block count
    whose prepaid service is at most that share of the fee, below the
    chain's convergence wall. The continuous solution is
    ``fee_share / ((1 + fee_share) * rate)``; the integer payment ceiling
    can push the service over the share, so the code bisects below that
    point and checks the exact fixed point.

    Args:
        claim_fee: The claim's storage fee ``C``.
        rate: The block's discount rate.

    Returns:
        The non-negative prepayment in blocks.
    """
    if claim_fee <= 0 or rate <= 0 or rate >= 1:
        return 0
    share_numerator = FIRST_PREPAY_FEE_SHARE.numerator
    share_denominator = FIRST_PREPAY_FEE_SHARE.denominator
    target_service = (
        claim_fee * share_numerator // share_denominator
    )
    if target_service <= 0:
        return 0
    # The continuous half-fee point: share / ((1 + share) * rate), clamped
    # below the convergence wall. ``blocks * payment`` is non-decreasing in
    # ``blocks`` because the coupon fixed point is non-decreasing, so the
    # valid counts are a prefix and the largest one is found by bisection.
    continuous = (
        rate.denominator * share_numerator
        // ((share_numerator + share_denominator) * rate.numerator)
        - 1
    )
    wall = rate.denominator // (2 * rate.numerator) - 1
    low = 0
    high = max(0, min(continuous, wall))
    best = 0
    while low <= high:
        middle = (low + high) // 2
        terms = _claim_bond_terms(
            financed_total=claim_fee,
            rate=rate,
            prepay_blocks=middle,
            claim_fee=claim_fee,
        )
        if terms is not None and middle * terms[1] <= target_service:
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    return best


def _block_rate(node: Node, block) -> Fraction | None:
    """Return the block's discount rate, loading its parent when needed.

    The rate is ``weighted_fees / weighted_balance`` from the previous
    block's statistics. A block that was just loaded often has no parent
    attached, so the parent is fetched on demand. ``None`` means the chain
    cannot price a bond at this block, and a financed claim must not be sent.

    Args:
        node: A Node instance used to load the parent.
        block: The block whose parent's statistics price the rate.

    Returns:
        The exact rate, or None when the parent is not loadable, the parent
        has no statistics, or the rate is not positive.
    """
    if getattr(block, "previous_block", None) is None:
        previous = get_previous_block(node, block)
        if previous is None:
            return None
        block.previous_block = previous
    try:
        rate = calculate_rate_fraction(block)
    except Exception:
        return None
    if rate is None or rate <= 0:
        return None
    return rate


def _prepay_blocks(node: Node, block, claim_fee: int) -> int | None:
    """Return the prepayment depth for a new claim header.

    The depth is the measured target runway when the claim gap is known.
    Before the first gap, it is the half-fee default, with the measured
    inclusion delay as a floor. The depth is clamped to
    ``floor(1 / (2 * rate)) - 1``. The chain's ``prepaid_service <= C``
    guard is authoritative.

    Args:
        node: A Node instance with the measured target runway.
        block: The block whose rate prices the clamp.
        claim_fee: The claim's storage fee, the cash cost of the batch.

    Returns:
        The prepayment in blocks, or None when the rate cannot be priced.
    """
    rate = _block_rate(node, block)
    if rate is None:
        return None
    limit = max(0, rate.denominator // (2 * rate.numerator) - 1)
    target = _target_runway(node)
    if target is None:
        delay = getattr(node, "storage_claim_inclusion_delay", 0) or 0
        target = max(
            _first_prepay_blocks(claim_fee, rate),
            min(delay, limit),
        )
    if target <= 0:
        return 0
    return max(0, min(target, limit))


def _expected_life_blocks(node: Node) -> int | None:
    """Return the measured lane lifetime, or None before the first loss.

    The lifetime is the mean blocks a lost lane was held. Open lanes add
    blocks held but no loss, so the ratio is a censored mean.

    Args:
        node: A Node instance with the measured lane exposure.

    Returns:
        The mean lifetime in blocks, or None when no lane has been lost.
    """
    losses = getattr(node, "storage_lane_losses", 0) or 0
    held = getattr(node, "storage_lane_blocks_held", 0) or 0
    if losses <= 0:
        return None
    return held // losses


def _default_premium(node: Node, block, principal: int) -> int | None:
    """Return the per-block insurance premium for a would-be claim bond.

    The premium prices the bond's expected default. A failed read returns
    None, so the caller does not finance a bond whose cost it cannot state.

    Args:
        node: A Node instance with the storage account.
        block: The block whose statistics and treasury record price it.
        principal: The bond principal.

    Returns:
        The per-block premium, or None when it cannot be measured.
    """
    try:
        treasury = block.accounts.get_account(TREASURY_ADDRESS, node)
        if treasury is None:
            return None
        record = load_user_record(
            node,
            treasury.data,
            validator_account_address(node.storage_public_key_bytes),
            contact=block.contact,
        )
        issued = record.issued if record is not None else 0
        defaulted = record.defaulted if record is not None else 0
        fee = default_premium(
            principal=principal,
            issued=issued,
            defaulted=defaulted,
            block=block,
        )
        return fee
    except Exception:
        return None


# Policy: the most rate points the estimate fits. The horizon is measured, so
# a long life is subsampled to this many points.
POLICY_RATE_SAMPLES = 64


def estimate_rate(
    node: Node,
    head,
    horizon: int,
    samples: int = POLICY_RATE_SAMPLES,
) -> dict | None:
    """Estimate the rate trend over the measured lane life.

    The horizon is the measured mean lane life in blocks. The function
    walks the horizon, reads each block's rate, and fits a line to the
    points. The slope is the rate derivative; the line at the end of the
    horizon is the projected rate.

    Args:
        node: A Node instance for loading the previous blocks.
        head: The block to start the walk from.
        horizon: The measured mean lane life, in blocks.
        samples: The most points the fit uses.

    Returns:
        A dict with ``samples``, ``mean_rate``, ``derivative`` and
        ``projected_rate``, or None when no block in the walk had a
        positive rate.
    """
    horizon = max(0, int(horizon))
    if horizon <= 0:
        return None
    cached = getattr(node, "storage_rate_estimate", None)
    if (
        cached is not None
        and cached[0] is head
        and cached[1] == horizon
        and cached[2] == samples
    ):
        return cached[3]
    points: list[tuple[int, Fraction]] = []
    block = head
    for _ in range(horizon + 1):
        try:
            rate = calculate_rate_fraction(block)
        except Exception:
            break
        if rate is None or rate <= 0:
            break
        points.append((int(block.height), rate))
        block = get_previous_block(node, block)
        if block is None:
            break
    if not points:
        return None
    step = max(1, len(points) // max(1, samples))
    points = points[::step]
    count = len(points)
    mean_height = Fraction(sum(height for height, _ in points), count)
    mean_rate = sum((rate for _, rate in points), Fraction(0)) / count
    denominator = sum(
        (Fraction(height) - mean_height) ** 2 for height, _ in points
    )
    if denominator == 0:
        derivative = Fraction(0)
    else:
        derivative = sum(
            (Fraction(height) - mean_height) * (rate - mean_rate)
            for height, rate in points
        ) / denominator
    projected_rate = mean_rate + derivative * (
        Fraction(int(head.height) + horizon) - mean_height
    )
    result = {
        "samples": count,
        "mean_rate": mean_rate,
        "derivative": derivative,
        "projected_rate": projected_rate,
    }
    node.storage_rate_estimate = (head, horizon, samples, result)
    return result


def _bond_is_cheaper(node: Node, block, claim_fee: int) -> bool:
    """Return True when the expected bond costs less than cash.

    Cash costs ``claim_fee`` once. The bond costs
    ``coupon_per_block + premium`` for every block of the measured lane
    life, then the redemption price at the estimated rate:

    ``(payment + premium) * expected_life + redemption_price < claim_fee``

    A bond whose pre-ceil per-block coupon_payment ``principal * rate`` is not
    more than one pays the one-unit floor. Its price is then a multiple of
    the principal, so the bond is not taken.

    The estimated rate is the rate projected by the recent trend over the
    measured life. With a flat rate the redemption price is about the principal,
    so the bond is not cheaper. The chain never projects the rate; the
    projection is the slope of blocks that already exist.

    Args:
        node: A Node instance with the measured life.
        block: The block whose rate prices the bond and the redemption.
        claim_fee: The batch's storage fee, the cash cost.

    Returns:
        True when the expected bond costs less than cash.
    """
    expected_life = _expected_life_blocks(node)
    if expected_life is None or expected_life <= 0:
        return False
    rate = _block_rate(node, block)
    if rate is None:
        return False
    estimate = estimate_rate(node, block, expected_life)
    if estimate is None:
        return False
    projected_rate = estimate["projected_rate"]
    if projected_rate <= 0:
        return False
    prepay_blocks = _prepay_blocks(node, block, claim_fee)
    if prepay_blocks is None:
        return False
    terms = _claim_bond_terms(
        financed_total=claim_fee,
        rate=rate,
        prepay_blocks=prepay_blocks,
        claim_fee=claim_fee,
    )
    if terms is None:
        return False
    principal, payment = terms
    if payment <= 1:
        return False
    redemption_price = bond_price(payment, projected_rate)
    if redemption_price is None:
        return False
    premium = _default_premium(node, block, principal)
    if premium is None:
        return False
    return (payment + premium) * expected_life + redemption_price < claim_fee


def _coupon_tx(node: Node, bond_id: bytes, amount: int, counter: int):
    """Build and sign one TREASURY_COUPON transaction.

    Args:
        node: A Node instance with the signing key and chain ID.
        bond_id: The 32-byte key of the bond to pay the coupon on.
        amount: The coupon_payment, a whole number of ``coupon``.
        counter: The transaction counter.

    Returns:
        The signed transaction.
    """
    return create_transaction(
        chain_id=node.config.chain_id,
        sender=validator_account_address(node.storage_public_key_bytes),
        counter=counter,
        recipient=TREASURY_ADDRESS,
        code=TransactionCode.TREASURY_COUPON,
        amount=amount,
        base_fee=node.storage_claim_bid,
        cost_limit=node.config.max_auth_cost,
        bond_transaction_id=bond_id,
        secret_key=node.storage_secret_key,
    )


def _coupon_tx_cost(node: Node, tx) -> int:
    """Return what one coupon payment transaction costs to send.

    Args:
        node: A Node instance carrying the bid and the verify cost.
        tx: The signed coupon payment transaction.

    Returns:
        The bid, the transaction storage fee, the receipt fee and the auth run.
    """
    return (
        node.storage_claim_bid
        + storage_fee(_tree_bytes(tx.expr()))
        + storage_fee(_RECEIPT_OVERHEAD_BYTES)
        + max(0, int(node.config.ed25519_verify_cost))
    )


def _coupon_blocks(cost: int, service: int) -> int:
    """Return the blocks a coupon payment must buy to cover its own transaction cost.

    Args:
        cost: The transaction cost.
        service: The per-block payment plus premium.

    Returns:
        The block count, or 0 when the service is not positive.
    """
    if service <= 0:
        return 0
    return (cost + service - 1) // service


def _send_coupons(
    node: Node,
    head,
    bonds: list,
    balance: int,
    book: dict,
) -> int:
    """Send one coupon payment per open bond when autopay is on and the runway is low.

    A coupon payment is sent only when the worst runway is below half the target.
    Bonds are repaid most overdue first, each up to the target, in whole
    ``coupon`` units. The total spend, including the premium, is
    capped by the balance.

    Args:
        node: A Node instance with the settings and signing key.
        head: The latest block. Its height prices the runway.
        bonds: ``(bond_id, TreasuryBondRecord)`` pairs for the account.
        balance: The storage account's balance, measured on chain.
        book: The bond book built for this pass.

    Returns:
        The number of coupons sent.
    """
    if not getattr(node.config, "storage_bond_autopay", False):
        return 0
    _prune_counters(node, head)
    chain = _chain_counter(node)
    if chain is None:
        return 0
    if any(
        counter >= chain
        for counter in getattr(node, "storage_outstanding_counters", None) or ()
    ):
        return 0
    target = book.get("target_runway")
    worst = book.get("worst_runway")
    if target is None or worst is None or worst * 2 >= target:
        return 0
    open_bonds = sorted(
        (
            (bond_id, bond)
            for bond_id, bond in bonds
            if bond.bond_type == BondType.CLAIM_COST
            and bond.coupon_paid_until > 0
        ),
        key=lambda item: item[1].coupon_paid_until,
    )
    from astreum.consensus.transaction.send import send_transaction

    remaining = balance
    sent = 0
    for bond_id, bond in open_bonds:
        payment = bond.coupon
        premium = bond.default_premium or 0
        service = payment + premium
        if payment <= 0 or service <= 0:
            continue
        runway = bond.coupon_paid_until - head.height
        if runway >= target:
            continue
        cost = _coupon_tx_cost(node, _coupon_tx(node, bond_id, payment, 0))
        minimum = _coupon_blocks(cost, service)
        blocks = max(minimum, target - runway, 1)
        blocks = min(blocks, max(0, remaining - cost) // service)
        if blocks <= 0 or blocks < minimum:
            node.logger.info(
                "Claim worker: cannot fund a worthwhile coupon payment for bond %s "
                "(balance %d, minimum %d blocks)",
                bond_id.hex(),
                remaining,
                minimum,
            )
            continue
        amount = blocks * payment
        counter = _reserve_counter(node, head.height)
        if counter is None:
            break
        try:
            send_transaction(node, _coupon_tx(node, bond_id, amount, counter))
        except Exception as exc:
            _release_counter(node, counter)
            node.logger.exception("Claim worker: coupon payment failed: %s", exc)
            continue
        remaining -= cost + blocks * service
        sent += 1
        node.logger.info(
            "Claim worker: repaid %d block(s) of bond %s (amount %d, runway %d)",
            blocks,
            bond_id.hex(),
            amount,
            runway,
        )
    return sent


def _redeem_tx(node: Node, bond_id: bytes, amount: int, counter: int):
    """Build and sign one TREASURY_REDEEM transaction.

    Args:
        node: A Node instance with the signing key and chain ID.
        bond_id: The 32-byte key of the bond to redeem.
        amount: The redemption price to transfer; the handler refunds any excess.
        counter: The transaction counter.

    Returns:
        The signed transaction.
    """
    return create_transaction(
        chain_id=node.config.chain_id,
        sender=validator_account_address(node.storage_public_key_bytes),
        counter=counter,
        recipient=TREASURY_ADDRESS,
        code=TransactionCode.TREASURY_REDEEM,
        amount=amount,
        base_fee=node.storage_claim_bid,
        cost_limit=node.config.max_auth_cost,
        bond_transaction_id=bond_id,
        secret_key=node.storage_secret_key,
    )


def _redeem_tx_cost(node: Node, tx) -> int:
    """Return what one redemption transaction costs to send.

    Args:
        node: A Node instance carrying the bid and the verify cost.
        tx: The signed redemption transaction.

    Returns:
        The bid, the transaction storage fee, the receipt fee and the auth run.
    """
    return (
        node.storage_claim_bid
        + storage_fee(_tree_bytes(tx.expr()))
        + storage_fee(_RECEIPT_OVERHEAD_BYTES)
        + max(0, int(node.config.ed25519_verify_cost))
    )


def _redeem_cost(node: Node) -> int | None:
    """Return what one redemption message costs to send.

    The probe has the shape of every redemption: a 32-byte bond id and a small
    amount. The fee is linear in the encoded size, so the bond id and the amount
    shift it by a few bytes against an auth run measured in tens of millions.

    Args:
        node: A Node instance with the settings and signing key.

    Returns:
        The cost, or None when the probe cannot be built or priced.
    """
    try:
        return _redeem_tx_cost(node, _redeem_tx(node, ZERO32, 1, 0))
    except Exception:
        return None


def _send_redeems(node: Node, head, balance: int, book: dict) -> int:
    """Redeem the bond whose expected service most exceeds its redemption price.

    A redemption is sent only when autopay is on, the bond book marked the bond
    for redemption, and the balance covers the price and the transaction cost.
    One redemption goes out per pass; the next pass reloads the book, so a
    redemption that the chain rejects costs one transaction and is retried
    with the new price.

    Args:
        node: A Node instance with the settings and signing key.
        head: The latest block. Its height prices the redemption.
        balance: The storage account's balance, measured on chain.
        book: The bond book built for this pass.

    Returns:
        The amount spent on the redemption, including the transaction cost, or 0
        when no redemption was sent.
    """
    if not getattr(node.config, "storage_bond_autopay", False):
        return 0
    _prune_counters(node, head)
    chain = _chain_counter(node)
    if chain is None:
        return 0
    if any(
        counter >= chain
        for counter in getattr(node, "storage_outstanding_counters", None) or ()
    ):
        return 0
    rows = [
        row
        for row in book.get("rows", ())
        if row.get("redeem") and row.get("redemption_price")
    ]
    if not rows:
        return 0
    rows.sort(key=lambda row: row.get("redemption_break_even") or 0)
    from astreum.consensus.transaction.send import send_transaction

    for row in rows:
        price = row["redemption_price"]
        cost = _redeem_tx_cost(node, _redeem_tx(node, row["bond_id"], price, 0))
        if price + cost > balance:
            node.logger.info(
                "Claim worker: cannot fund redemption for bond %s "
                "(balance %d, price %d, cost %d)",
                row["bond_id"].hex(),
                balance,
                price,
                cost,
            )
            continue
        counter = _reserve_counter(node, head.height)
        if counter is None:
            break
        try:
            send_transaction(
                node, _redeem_tx(node, row["bond_id"], price, counter)
            )
        except Exception as exc:
            _release_counter(node, counter)
            node.logger.exception("Claim worker: redemption failed: %s", exc)
            continue
        node.logger.info(
            "Claim worker: redeemed bond %s (price %d)",
            row["bond_id"].hex(),
            price,
        )
        return price + cost
    return 0


def _claim_expr(claim: Claim) -> Expr:
    """Convert a Claim tuple to an S-expression.

    Args:
        claim: A (storage_id, slot_bytes, proof, nonce, lane, mode) tuple.

    Returns:
        An Expr representing the claim.
    """
    storage_id, slot_bytes, proof, nonce, lane, mode = claim
    return link(
        bytes_(storage_id),
        link(
            bytes_(slot_bytes),
            link(
                bytes_list_to_expr(proof),
                link(int_(nonce), link(int_(lane), link(int_(mode), NIL))),
            ),
        ),
    )


def _tree_bytes(expr: Expr) -> int:
    """Return the encoded size of every distinct cell of a loaded expr.

    This is what a peer fetching the whole tree receives.

    Args:
        expr: The expression to measure.

    Returns:
        Total encoded size in bytes.
    """
    seen: set[bytes] = set()
    total = 0
    stack = [expr]
    while stack:
        e = stack.pop()
        if e is None:
            continue
        h = e.hash()
        if h in seen:
            continue
        seen.add(h)
        total += len(encode_expr_to_bytes(e))
        if e.base == "link":
            stack.append(e.tail)
            stack.append(e.head)
    return total


def _split_claims(entries: list[tuple]) -> list[list[tuple]]:
    """Group claim entries greedily into transactions of about ``MAX_CLAIM_TX_BYTES``.

    Each entry is ``(*claim, payout)``, seven items. A claim bigger than the limit on its
    own gets a transaction of its own.

    Args:
        entries: List of claim tuples.

    Returns:
        List of claim groups.
    """
    groups: list[list[tuple]] = []
    current: list[tuple] = []
    size = 0
    for entry in entries:
        entry_size = _tree_bytes(_claim_expr(entry[:6]))
        if current and size + entry_size > MAX_CLAIM_TX_BYTES:
            groups.append(current)
            current, size = [], 0
        current.append(entry)
        size += entry_size
    if current:
        groups.append(current)
    return groups


def _build_multi_claim_tx(
    node: Node,
    claims: list[Claim],
    secret_key,
    counter: int,
    base_fee: int,
    prepay_blocks: int = 0,
    sender_node: Optional[Expr] = None,
) -> object:
    """Build a signed STORAGE_PAYMENT transaction with the given claims.

    Args:
        node: A Node instance with chain ID.
        claims: List of Claim tuples.
        secret_key: The signing key.
        counter: The transaction counter.
        base_fee: The bid to carry and pay.
        prepay_blocks: The service paid ahead, in blocks. The worker sends
            the measured target runway, clamped to keep the prepayment under
            the claim's storage fee.
        sender_node: The inline credential for a sender account that does
            not exist yet, or None when the account exists.

    Returns:
        The signed transaction object.
    """
    claims_expr = NIL
    for claim in reversed(claims):
        claims_expr = link(_claim_expr(claim), claims_expr)

    return create_transaction(
        chain_id=node.config.chain_id,
        sender=validator_account_address(node.storage_public_key_bytes),
        counter=counter,
        recipient=b"\x00" * 32,
        code=TransactionCode.STORAGE_PAYMENT,
        amount=0,
        cost_limit=node.config.max_auth_cost,
        base_fee=base_fee,
        data=link(int_(prepay_blocks), link(claims_expr, NIL)),
        secret_key=secret_key,
        sender_node=sender_node,
    )


def _with_mode(entries: list[Entry], mode: int) -> list[Entry]:
    """Return the entries with their payment mode set.

    Args:
        entries: The claim entries with their payouts.
        mode: The payment mode: 0 finances the fee, 1 pays cash.

    Returns:
        The same entries with the mode replaced.
    """
    return [(*entry[:5], mode, *entry[6:]) for entry in entries]


def _with_payout(entries: list[Entry], height: int) -> list[Entry]:
    """Return the entries with their payout measured at the send height.

    Entries built by this worker carry ``new_size`` and ``base_height`` after
    the payout, so a long proof build still prices the batch at the block
    where it is sent. Older seven-item entries keep their stored payout.

    Args:
        entries: The claim entries with their payouts.
        height: The block height at which the transaction is sent.

    Returns:
        The entries with their payout updated where the lane terms exist.
    """
    updated = []
    for entry in entries:
        if len(entry) >= 9:
            payout = entry[7] * max(0, height - entry[8])
            updated.append((*entry[:6], payout, *entry[7:]))
        else:
            updated.append(entry)
    return updated


def _send_bid(node: Node, sent) -> int:
    """Return the base fee to bid, refreshed at the send height."""
    factor = getattr(node, "storage_claim_bid_factor", 1) or 1
    try:
        bid = max(1, estimate_transaction_base_fee(node, sent) * factor)
    except Exception:
        bid = getattr(node, "storage_claim_bid", 1) or 1
    node.storage_claim_bid = bid
    return bid


def _send_batch(
    node: Node,
    head,
    entries: list[Entry],
    counter: int | None,
    balance: int,
) -> tuple[InFlight | None, int]:
    """Build one claim transaction and send it when it pays.

    The batch goes out only when its summed payout exceeds the bid, the
    transaction storage fee and the receipt storage fee. The per-lane gate
    in ``_claim_step`` already dropped lanes whose payout cannot service their
    bond. The send height, and the counter when ``counter`` is None, come
    from ``node.latest_block`` at the send, not from ``head``, because the
    PoW can take many blocks.

    Cash is cheaper than a bond at one rate, so the batch pays its fee in
    cash when the account balance covers it. When the balance is short, the
    whole batch finances its fee as one bond and prepays the measured
    runway. The mode is one batch decision because a transaction has one
    bond.

    A first claim from a key with no account must carry the inline
    credential, because the chain has no account to hold the verifier. The
    account read at the send height decides: a missing account sends the
    credential, an existing one sends only the sender address.

    Args:
        node: A Node instance for sending transactions.
        head: The latest block when the pass began, used for the payout.
        entries: The claim entries with their payouts.
        counter: The transaction counter, or None to read it at the send height.
        balance: The storage account balance at the head, in units.

    Returns:
        The in-flight record, or None if the batch is not worth sending or the
        send failed, and the size of the built transaction in bytes, or 0 if
        the build failed. The size is given for a dropped batch too, so the
        caller can plan the next batch with the real cost.
    """
    tx_bytes = 0
    try:
        sent = node.latest_block or head
        if sent.height - head.height > CLAIM_PLAN_STALENESS_BLOCKS:
            _update_status(node, last_drop_reason="plan stale")
            node.logger.info(
                "Claim worker: plan stale by %d blocks; dropping %d claim(s)",
                sent.height - head.height,
                len(entries),
            )
            return None, tx_bytes
        bid = _send_bid(node, sent)
        own = sent.accounts.get_account(
            validator_account_address(node.storage_public_key_bytes), node
        )
        sender_node = (
            None
            if own is not None
            else credential_sender(
                node.config.storage_key_algo, node.storage_public_key_bytes
            )
        )
        _prune_counters(node, sent)
        if counter is None:
            counter = _reserve_counter(node, sent.height)
            if counter is None:
                node.logger.info(
                    "Claim worker: cannot read the chain counter; deferring"
                )
                return None, tx_bytes
        # Measure the cash build first: the mode is one small integer either
        # way, so its encoded size is the same as the financed build.
        cash_entries = _with_mode(entries, 1)
        tx = _build_multi_claim_tx(
            node,
            [entry[:6] for entry in cash_entries],
            node.storage_secret_key,
            counter,
            bid,
            prepay_blocks=0,
            sender_node=sender_node,
        )
        tx_bytes = _tree_bytes(tx.expr())
        cash_share = storage_fee(tx_bytes) + storage_fee(_RECEIPT_OVERHEAD_BYTES)
        financed = balance < cash_share
        reason = "balance"
        if not financed and _bond_is_cheaper(node, sent, cash_share):
            financed = True
            reason = "expected rate"
        if financed:
            prepay_blocks = _prepay_blocks(node, sent, cash_share)
            if prepay_blocks is None or prepay_blocks <= 0:
                if balance < cash_share:
                    _release_counter(node, counter)
                    _update_status(node, last_drop_reason="bond unpriced")
                    node.logger.info(
                        "Claim worker: cannot price the claim bond; "
                        "deferring %d claim(s)",
                        len(entries),
                    )
                    return None, tx_bytes
                financed = False
            else:
                entries = _with_mode(entries, 0)
                tx = _build_multi_claim_tx(
                    node,
                    [entry[:6] for entry in entries],
                    node.storage_secret_key,
                    counter,
                    bid,
                    prepay_blocks=prepay_blocks,
                    sender_node=sender_node,
                )
                tx_bytes = _tree_bytes(tx.expr())
        if not financed:
            entries = cash_entries
        entries = _with_payout(entries, sent.height)
        # The validator charges the auth run for this transaction, and the
        # payout must cover it. The fee is the configured verify cost.
        auth_cost = max(0, int(node.config.ed25519_verify_cost))
        cost = (
            bid
            + storage_fee(tx_bytes)
            + storage_fee(_RECEIPT_OVERHEAD_BYTES)
            + auth_cost
        )
        total_payout = sum(entry[6] for entry in entries)
        if total_payout <= cost:
            _release_counter(node, counter)
            _update_status(node, last_drop_reason="payout below cost")
            node.logger.info(
                "Claim worker: batch payout %d does not exceed cost %d; "
                "dropping %d claim(s)",
                total_payout,
                cost,
                len(entries),
            )
            return None, tx_bytes
        from astreum.consensus.transaction.send import send_transaction
        tx_hash = tx.hash or tx.expr().hash()
        send_transaction(node, tx)
        _update_status(node, last_drop_reason="")
        node.logger.info(
            "Claim worker: submitted %d claim(s) in tx %s (payout %d, cost %d, %s)",
            len(entries),
            tx_hash.hex(),
            total_payout,
            cost,
            f"financed ({reason})" if financed else "cash",
        )
        return InFlight(
            counter, sent.height, entries, tx_bytes=tx_bytes, tx_hash=tx_hash
        ), tx_bytes
    except Exception as exc:
        if counter is not None:
            _release_counter(node, counter)
        node.logger.exception("Claim worker: failed to submit claims: %s", exc)
        return None, tx_bytes


def _lane_base_height(record, me: bytes) -> int:
    """Return the lane height the claim's payout accrues from.

    The winning lane's height when this node holds a lane, else the earliest
    lane height in the record.

    Args:
        record: The storage record.
        me: This node's 32-byte storage key.

    Returns:
        The base height for the net estimate.
    """
    for lane in record.lanes:
        if lane.winner == me:
            return lane.height
    return min((lane.height for lane in record.lanes), default=0)


def _claim_step(
    node: Node,
    head,
    storage_tree,
    ids: list[bytes],
    queue: ClaimQueue,
    held: dict[bytes, tuple[int, int]],
    bytes_per_claim: int,
    should_stop: Callable[[], bool],
) -> list[Entry]:
    """Plan and build the claims for the given records.

    Each record is read from the storage tree and planned. A record with no
    claim now goes back on the queue at its due height. The records with a
    lane choice are built in one batch. A record that gave an entry is not
    queued, because the loop queues it when its transaction is resolved.

    Args:
        node: A Node instance for storage access.
        head: The latest block.
        storage_tree: The radix tree of storage records.
        ids: The storage ids to look at.
        queue: The claim queue.
        held: ``storage_id -> (new_size, shared prefix bits)`` for each held lane.
        bytes_per_claim: The bytes one claim adds to a transaction.
        should_stop: Returns True to stop planning and the PoW.

    Returns:
        The claim entries built.
    """
    me = validator_account_address(node.storage_public_key_bytes)
    band = node.storage_claim_band
    interval = fair_interval(head)
    retry = head.height + (interval or 1)
    rate = _block_rate(node, head)
    if rate is None:
        for storage_id in ids:
            queue_push(queue, storage_id, retry)
        return []
    cost = claim_cost(node.storage_claim_bid, bytes_per_claim, band)
    service = claim_service(cost, rate)
    records: list[tuple[bytes, StorageRecord]] = []
    lost: set[bytes] = set()
    build_budget_seconds = getattr(
        node, "storage_claim_build_budget_seconds", None
    )
    planning_deadline = (
        time.monotonic() + build_budget_seconds / 2
        if build_budget_seconds
        else None
    )
    for index, storage_id in enumerate(ids):
        if should_stop() or (
            planning_deadline is not None
            and time.monotonic() > planning_deadline
        ):
            for remaining_id in ids[index:]:
                queue_push(queue, remaining_id, head.height + 1)
            break
        read_started = time.perf_counter()
        record = None
        try:
            record_head, record_block = get_from_radix_tree_with_block(
                storage_tree, node, storage_id
            )
            if record_head is not None:
                record = storage_record_from_storage(
                    node, record_head.hash(), block_hash=record_block
                )
        except Exception as exc:
            node.logger.warning(
                "Claim worker: could not read record %s: %s",
                storage_id.hex(),
                exc,
            )
        _update_ema(
            node, "storage_claim_record_ema", time.perf_counter() - read_started
        )
        if record is None:
            held.pop(storage_id, None)
            node.storage_profit_records.pop(storage_id, None)
            queue_push(queue, storage_id, retry)
            continue
        if record.new_size <= 0:
            held.pop(storage_id, None)
            node.storage_profit_records.pop(storage_id, None)
            queue_push(queue, storage_id, retry)
            continue
        if any(lane.winner == me for lane in record.lanes):
            held[storage_id] = (record.new_size, shared_prefix_bits(me, storage_id))
        else:
            was_holding = held.pop(storage_id, None) is not None
            previous = node.storage_profit_records.get(storage_id)
            if was_holding or (previous is not None and previous[3]):
                node.logger.info(
                    "Claim worker: lane lost for %s", storage_id.hex()
                )
                node.storage_lane_losses = (
                    getattr(node, "storage_lane_losses", 0) + 1
                )
                lost.add(storage_id)
                node.storage_profit_records.pop(storage_id, None)
        records.append((storage_id, record))

    # Scarce proofs go to the lane that contributes the most net: payout per
    # block times the blocks it has accrued. The sort is stable on ties.
    records.sort(
        key=lambda item: item[1].new_size * (head.height - _lane_base_height(item[1], me)),
        reverse=True,
    )

    blocks_per_day = (
        getattr(node, "storage_blocks_per_day", None) or DEFAULT_BLOCKS_PER_DAY
    )
    budget = pow_budget(
        node.storage_claim_hash_rate,
        block_seconds=seconds_per_block(blocks_per_day),
        window_blocks=CLAIM_PLAN_STALENESS_BLOCKS,
    )
    affordable = affordable_bits(budget)
    r_you = r_you_per_block(node.config.storage_target_return, blocks_per_day)
    margin = max(1, node.storage_claim_inclusion_delay)
    urgent = False
    plans: list[tuple[bytes, StorageRecord, LaneChoice]] = []
    for storage_id, record in records:
        choice, due = plan_record(
            record,
            me,
            storage_id,
            head.height,
            head.storage_difficulty,
            interval,
            node.storage_claim_inclusion_delay,
            affordable,
            payout_rate=r_you,
        )
        if interval is None:
            # Bootstrap: no claim rhythm on chain yet. Wait until the lane's
            # accrued payout covers its service tail at the wanted rate.
            due = max(
                due,
                payout_due(
                    _lane_base_height(record, me), record.new_size, r_you
                ),
            )
            if choice is not None and due > head.height:
                choice = None
        holding = any(lane.winner == me for lane in record.lanes)
        lane_height = (
            next(lane.height for lane in record.lanes if lane.winner == me)
            if holding
            else min(lane.height for lane in record.lanes)
        )
        if storage_id not in lost:
            node.storage_profit_records[storage_id] = (
                record.new_size,
                lane_height,
                due,
                holding,
            )
        if choice is None:
            queue_push(queue, storage_id, due)
        elif record.new_size <= service:
            node.logger.debug(
                "Claim worker: %s payout %d does not cover bond service %d; waiting",
                storage_id.hex(),
                record.new_size,
                service,
            )
            queue_push(queue, storage_id, retry)
        else:
            plans.append((storage_id, record, choice))
            if interval is not None:
                urgent = urgent or due - head.height <= margin

    build_budget_seconds = getattr(
        node, "storage_claim_build_budget_seconds", None
    )
    if build_budget_seconds is not None and len(plans) > 1:
        selected = []
        used_seconds = 0.0
        for plan in plans:
            estimate = _estimate_claim_seconds(node, plan[2].bits)
            if selected and used_seconds + estimate > build_budget_seconds:
                queue_push(queue, plan[0], head.height + 1)
                continue
            selected.append(plan)
            used_seconds += estimate
        plans = selected

    if not plans:
        return []
    node.storage_claim_bid_factor = 2 if urgent else 1
    try:
        node.storage_claim_bid = (
            estimate_transaction_base_fee(node, head)
            * node.storage_claim_bid_factor
        )
    except Exception:
        node.logger.debug(
            "Claim worker: base fee estimate failed; keeping bid %d",
            node.storage_claim_bid,
            exc_info=True,
        )
    _update_status(
        node,
        build_total=len(plans),
        build_done=0,
        build_elapsed_s=0.0,
    )
    entries = _build_claims(node, head, plans, budget, should_stop)
    built = {entry[0] for entry in entries}
    for storage_id, _, _ in plans:
        if storage_id not in built:
            # A build stopped by the deadline keeps its nonce cursor. Retry
            # on the next pass so the search resumes, not after a fair
            # interval that can be years long.
            queue_push(queue, storage_id, head.height + 1)
    return entries


def claim_storage(node: Node) -> None:
    """Run the claim worker as a stream of batched claim transactions.

    Returns at once when ``node.is_storage_provider`` is false. Otherwise it
    loops until ``communication_stop_event`` is set. Each pass reads the head,
    queues new and stored records, resolves the transaction in flight, releases
    lanes the node cannot serve, then builds and sends the next batch. One
    transaction is in flight at a time. The records of a transaction that
    landed are read again before the queued backlog, so the snapshot counts a
    lane as soon as the claim wins it.

    Args:
        node: A Node instance with ``communication_stop_event``.

    Returns:
        None.
    """
    if not node.is_storage_provider:
        return

    stop = node.communication_stop_event
    if node.storage_claim_hash_rate is None:
        node.storage_claim_hash_rate = measure_hash_rate()

    queue = ClaimQueue()
    held: dict[bytes, tuple[int, int]] = {}
    in_flight: InFlight | None = None
    pending: list[Entry] = []
    carry_entries: list[Entry] = []
    capacity = CapacityLog()
    scan = iter_records_in_cold_storage(node, batch=node.storage_claim_band)
    refresh: list[bytes] = []
    bytes_per_claim = 0
    node.storage_claim_bytes_per_claim = 0
    tree_head = None
    storage_tree = None
    balance = 0
    bonds: list = []
    last_head_time: float | None = None
    in_flight_state: str | None = None
    last_reported_action: str | None = None

    def report(action: str, **fields) -> None:
        nonlocal last_reported_action
        if action != "idle":
            fields["idle_reason"] = None
        status = _update_status(node, last_action=action, **fields)
        if action == last_reported_action:
            return
        last_reported_action = action
        if action == "idle":
            node.logger.info(
                "Claim worker: idle until #%s "
                "(reason %s; fair %s, held %s, queue %s, band %s; "
                "built %s/%s in %.1fs, stopped %s, exhausted %s, no slot %s)",
                status.get("queue_min_due"),
                status.get("idle_reason") or status.get("stall") or "unspecified",
                status.get("fair_interval"),
                status.get("held"),
                status.get("queue_len"),
                status.get("band"),
                status.get("build_built"),
                status.get("build_total"),
                status.get("build_elapsed_s") or 0.0,
                status.get("build_stopped"),
                status.get("build_exhausted"),
                status.get("build_no_slot"),
            )
        elif action == "confirm":
            flight = status.get("in_flight") or {}
            node.logger.info(
                "Claim worker: waiting on claim sent at #%s (%s, age %s blocks)",
                flight.get("sent_height"),
                flight.get("status"),
                flight.get("age_blocks"),
            )
        elif action == "build":
            node.logger.info(
                "Claim worker: building %s claim(s) "
                "(band %s, fair %s, affordable bits %s, queue %s)",
                status.get("build_total"),
                status.get("band"),
                status.get("fair_interval"),
                status.get("affordable_bits"),
                status.get("queue_len"),
            )
        elif action == "send":
            node.logger.info(
                "Claim worker: sending claim batch (band %s, queue %s)",
                status.get("band"),
                status.get("queue_len"),
            )

    while not stop.is_set():
        head = node.latest_block
        popped: list[bytes] = []
        fair = None
        try:
            if head is None:
                _update_status(
                    node,
                    head_height=None,
                    in_flight=None,
                    idle_reason="no head block",
                )
                report("idle")
                stop.wait(node.storage_claim_poll_seconds)
                continue
            if head is not tree_head:
                now = time.monotonic()
                if tree_head is not None and last_head_time is not None:
                    node.storage_blocks_per_day = update_blocks_per_day(
                        node.storage_blocks_per_day, now - last_head_time
                    )
                    held_count = sum(
                        1
                        for record in node.storage_profit_records.values()
                        if record[3]
                    )
                    node.storage_lane_blocks_held += (
                        max(0, head.height - tree_head.height) * held_count
                    )
                last_head_time = now
                account = head.accounts.get_account(STORAGE_ADDRESS, node)
                try:
                    node.storage_claim_bid = estimate_transaction_base_fee(
                        node, head
                    ) * (getattr(node, "storage_claim_bid_factor", 1) or 1)
                except Exception:
                    node.logger.debug(
                        "Claim worker: base fee estimate failed; bidding 1",
                        exc_info=True,
                    )
                    node.storage_claim_bid = 1
                storage_tree = account.data if account is not None else None
                tree_head = head
                try:
                    treasury = head.accounts.get_account(TREASURY_ADDRESS, node)
                    if treasury is not None:
                        bonds = load_user_bonds(
                            node=node,
                            treasury_account=treasury,
                            issuer=validator_account_address(
                                node.storage_public_key_bytes
                            ),
                        )
                except Exception:
                    node.logger.debug(
                        "Claim worker: bond book read failed", exc_info=True
                    )
                try:
                    own = head.accounts.get_account(
                        validator_account_address(node.storage_public_key_bytes),
                        node,
                    )
                    balance = own.balance if own is not None else 0
                except Exception:
                    node.logger.debug(
                        "Claim worker: balance read failed", exc_info=True
                    )

            band = node.storage_claim_band
            while node.new_record_ids:
                queue_add(queue, node.new_record_ids.popleft(), head.height)
            if scan is not None:
                try:
                    for storage_id in scan:
                        if storage_id == ZERO32:
                            # The pre-genesis record has no lane to claim.
                            continue
                        queue_add(queue, storage_id, head.height)
                    scan = None
                except Exception as exc:
                    node.logger.exception("Claim worker: record scan failed: %s", exc)
                    scan = iter_records_in_cold_storage(node, batch=band)

            fair = fair_interval(head)
            if fair is not None:
                fair = max(1, fair)
            block_seconds = seconds_per_block(
                getattr(node, "storage_blocks_per_day", None)
            )
            held_count = len(held)
            queue_min_due = queue.heap[0][0] if queue.heap else None
            status_fields = dict(
                head_height=head.height,
                fair_interval=fair,
                held=held_count,
                queue_len=len(queue.heap),
                queue_min_due=queue_min_due,
                next_due_eta_blocks=(
                    max(0, queue_min_due - head.height)
                    if queue_min_due is not None
                    else None
                ),
                band=band,
                affordable_bits=affordable_bits(
                    pow_budget(
                        getattr(node, "storage_claim_hash_rate", 0) or 0,
                        block_seconds=block_seconds,
                        window_blocks=CLAIM_PLAN_STALENESS_BLOCKS,
                    )
                ),
                pending_len=len(pending),
                in_flight=(
                    None
                    if in_flight is None
                    else {
                        "status": in_flight_state,
                        "sent_height": in_flight.sent_height,
                        "age_blocks": max(0, head.height - in_flight.sent_height),
                        "attempts": getattr(in_flight, "attempts", 0),
                    }
                ),
            )
            if in_flight is not None:
                status = in_flight_status(in_flight, _chain_counter(node), head.height)
                in_flight_state = status
                status_fields["in_flight"] = {
                    "status": status,
                    "sent_height": in_flight.sent_height,
                    "age_blocks": max(0, head.height - in_flight.sent_height),
                    "attempts": getattr(in_flight, "attempts", 0),
                }
                if status == "pending":
                    if head.height - in_flight.sent_height < IN_FLIGHT_PENDING_BLOCKS:
                        report("confirm", **status_fields)
                        stop.wait(node.storage_claim_poll_seconds)
                        continue
                    _release_counter(node, in_flight.counter)
                    node.logger.info(
                        "Claim worker: in-flight claim pending for %d blocks; "
                        "requeuing %d claim(s)",
                        head.height - in_flight.sent_height,
                        len(in_flight.entries),
                    )
                    for entry in in_flight.entries:
                        queue_push(queue, entry[0], head.height + 1)
                    in_flight = None
                    in_flight_state = None
                    status_fields["in_flight"] = None
                else:
                    verdict, included_height = confirm_inclusion(
                        node, in_flight, head, counter_moved=(status == "included")
                    )
                    if verdict == "pending":
                        if head.height - in_flight.sent_height < IN_FLIGHT_PENDING_BLOCKS:
                            report("confirm", **status_fields)
                            stop.wait(node.storage_claim_poll_seconds)
                            continue
                        _release_counter(node, in_flight.counter)
                        node.logger.info(
                            "Claim worker: in-flight claim pending for %d blocks; "
                            "requeuing %d claim(s)",
                            head.height - in_flight.sent_height,
                            len(in_flight.entries),
                        )
                        for entry in in_flight.entries:
                            queue_push(queue, entry[0], head.height + 1)
                        in_flight = None
                        in_flight_state = None
                        status_fields["in_flight"] = None
                    elif verdict == "included":
                        delay = max(1, included_height - in_flight.sent_height)
                        capacity_record(capacity, head.height, band / delay)
                        band = band_after_inclusion(
                            band, delay, node.storage_claim_inclusion_delay
                        )
                        node.storage_claim_inclusion_delay = delay
                        node.storage_claim_band = band
                        last_claim = getattr(node, "storage_last_claim_height", None)
                        if last_claim is not None:
                            gap = max(0, included_height - last_claim)
                            count = getattr(node, "storage_claim_gap_count", 0) or 0
                            mean = getattr(node, "storage_claim_gap", 0) or 0
                            node.storage_claim_gap = (
                                mean * count + gap
                            ) // (count + 1)
                            node.storage_claim_gap_count = count + 1
                        node.storage_last_claim_height = included_height
                        for entry in in_flight.entries:
                            refresh.append(entry[0])
                        in_flight = None
                        in_flight_state = None
                        status_fields["in_flight"] = None
                        status_fields["band"] = band
                    else:
                        band = band_after_loss(band)
                        node.storage_claim_band = band
                        status_fields["band"] = band
                        lost = in_flight
                        if getattr(lost, "attempts", 0) >= 1:
                            node.logger.info(
                                "Claim worker: claim lost twice; requeuing %d claim(s)",
                                len(lost.entries),
                            )
                            for entry in lost.entries:
                                queue_push(queue, entry[0], head.height + (fair or 1))
                            in_flight = None
                            in_flight_state = None
                            status_fields["in_flight"] = None
                            status_fields["idle_reason"] = "claim lost twice"
                            report("idle", **status_fields)
                            continue
                        in_flight, tx_bytes = _send_batch(
                            node, head, lost.entries, lost.counter, balance
                        )
                        if tx_bytes:
                            bytes_per_claim = tx_bytes // len(lost.entries)
                            node.storage_claim_bytes_per_claim = bytes_per_claim
                        if in_flight is None:
                            for entry in lost.entries:
                                queue_push(queue, entry[0], head.height + (fair or 1))
                            in_flight_state = None
                            status_fields["in_flight"] = None
                            status_fields["idle_reason"] = "lost claim resend failed"
                            report("idle", **status_fields)
                        else:
                            in_flight.attempts = getattr(lost, "attempts", 0) + 1
                            in_flight_state = "pending"
                            status_fields["in_flight"] = {
                                "status": in_flight_state,
                                "sent_height": in_flight.sent_height,
                                "age_blocks": max(
                                    0, head.height - in_flight.sent_height
                                ),
                                "attempts": in_flight.attempts,
                            }
                            report("send", **status_fields)
                        continue

            if storage_tree is None:
                status_fields["stall"] = "storage tree unavailable"
                status_fields["idle_reason"] = "storage tree unavailable"
                report("idle", **status_fields)
                stop.wait(node.storage_claim_poll_seconds)
                continue

            losses = (node.storage_lane_losses, node.storage_lane_blocks_held)
            try:
                rate = _block_rate(node, head) or Fraction(0)
                book = build_bond_book(
                    bonds=bonds,
                    head=head,
                    rate=rate,
                    losses=losses,
                    target_runway=_target_runway(node),
                    redeem_cost=_redeem_cost(node),
                )
                node.storage_bond_book = book
                publish_fair = fair_interval(head)
                if publish_fair is not None:
                    publish_fair = max(1, publish_fair)
                ranks: dict[bytes, int] = {}
                route = getattr(node, "peer_route", None)
                if route is not None:
                    for storage_id, record in node.storage_profit_records.items():
                        if record[3]:
                            ranks[storage_id] = route.count_nearer(
                                storage_id,
                                node.storage_public_key_bytes,
                                PROVIDERS_PER_RECORD,
                            )
                node.storage_profitability = profitability_snapshot(
                    records=node.storage_profit_records,
                    ranks=ranks,
                    losses=losses,
                    bonds=bonds,
                    balance=balance,
                    head=head,
                    rate=rate,
                    target_return=node.config.storage_target_return,
                    blocks_per_day=(
                        node.storage_blocks_per_day or DEFAULT_BLOCKS_PER_DAY
                    ),
                    proofs_budget=pow_budget(
                        node.storage_claim_hash_rate,
                        block_seconds=block_seconds,
                        window_blocks=CLAIM_PLAN_STALENESS_BLOCKS,
                    ),
                    bond_book=book,
                )
            except Exception:
                node.logger.debug(
                    "Claim worker: profitability snapshot failed", exc_info=True
                )
            else:
                spent = _send_redeems(node, head, balance, book)
                _send_coupons(node, head, bonds, max(0, balance - spent), book)

            discount_rate = calculate_discount_rate(head, node)
            if (
                fair is not None
                and discount_rate is not None
                and need(len(held), fair) > capacity_min(capacity, head.height, fair)
            ):
                cost = claim_cost(
                    node.storage_claim_bid, bytes_per_claim, band
                )
                items = [
                    (storage_id, lane_value(new_size, fair, discount_rate, cost), prefix_bits)
                    for storage_id, (new_size, prefix_bits) in held.items()
                ]
                for storage_id in lanes_to_release(items, fair, capacity_min(capacity, head.height, fair)):
                    queue.released.add(storage_id)
                    held.pop(storage_id)
                    node.storage_profit_records.pop(storage_id, None)

            pending = [entry for entry in pending if entry[0] not in queue.released]
            fresh_carry = []
            for entry in carry_entries:
                plan_height = entry[9] if len(entry) >= 10 else head.height
                if head.height - plan_height > CLAIM_PLAN_STALENESS_BLOCKS:
                    queue_push(queue, entry[0], head.height + 1)
                else:
                    fresh_carry.append(entry)
            carry_entries = fresh_carry
            if not pending:
                popped = queue_pop_due(queue, head.height, band)
                if refresh:
                    popped = [
                        storage_id
                        for storage_id in refresh
                        if storage_id not in queue.released
                    ] + popped
                    refresh = []
                budget_blocks = CLAIM_PLAN_STALENESS_BLOCKS
                build_budget_seconds = budget_blocks * block_seconds
                node.storage_claim_build_budget_seconds = build_budget_seconds
                deadline = time.monotonic() + build_budget_seconds

                def build_should_stop():
                    return stop.is_set() or time.monotonic() > deadline

                if popped:
                    status_fields.update(
                        build_total=len(popped),
                        build_done=0,
                        build_elapsed_s=0.0,
                    )
                    report("build", **status_fields)
                new_entries = _claim_step(
                    node,
                    head,
                    storage_tree,
                    popped,
                    queue,
                    held,
                    bytes_per_claim,
                    build_should_stop,
                )
                if carry_entries and not new_entries:
                    status_fields.update(
                        stall=len(carry_entries),
                        idle_reason="carry waiting; no new entries",
                    )
                    report("idle", **status_fields)
                    stop.wait(node.storage_claim_poll_seconds)
                    continue
                entries = carry_entries + new_entries
                carry_entries = []
            else:
                entries = pending
            queue_min_due = queue.heap[0][0] if queue.heap else None
            status_fields.update(
                band=band,
                held=len(held),
                queue_len=len(queue.heap),
                queue_min_due=queue_min_due,
                next_due_eta_blocks=(
                    max(0, queue_min_due - head.height)
                    if queue_min_due is not None
                    else None
                ),
                pending_len=len(pending),
            )
            if not entries:
                if popped:
                    status_fields["idle_reason"] = "build produced no entries"
                elif pending:
                    status_fields["idle_reason"] = "pending entries released"
                else:
                    status_fields["idle_reason"] = "nothing due"
                report("idle", **status_fields)
                stop.wait(node.storage_claim_poll_seconds)
                continue
            groups = _split_claims(entries)
            pending = [entry for group in groups[1:] for entry in group]
            in_flight, tx_bytes = _send_batch(
                node, head, groups[0], None, balance
            )
            if tx_bytes:
                bytes_per_claim = tx_bytes // len(groups[0])
                node.storage_claim_bytes_per_claim = bytes_per_claim
            if in_flight is None:
                drop_reason = (getattr(node, "storage_claim_status", None) or {}).get(
                    "last_drop_reason"
                )
                if drop_reason == "payout below cost" and all(
                    len(entry) >= 10 for entry in groups[0]
                ):
                    carry_entries.extend(groups[0])
                else:
                    for entry in groups[0]:
                        queue_push(queue, entry[0], head.height + (fair or 1))
                status_fields["in_flight"] = None
                status_fields["idle_reason"] = (
                    f"batch not sent: {drop_reason or 'unknown'}"
                )
                report("idle", **status_fields)
            else:
                in_flight_state = "pending"
                status_fields["in_flight"] = {
                    "status": in_flight_state,
                    "sent_height": in_flight.sent_height,
                    "age_blocks": max(0, head.height - in_flight.sent_height),
                    "attempts": getattr(in_flight, "attempts", 0),
                }
                report("send", **status_fields)
            time.sleep(0)
        except Exception as exc:
            node.logger.exception("Claim worker: pass failed: %s", exc)
            if popped:
                kept = {storage_id for _, storage_id in queue.heap}
                if in_flight is not None:
                    kept.update(entry[0] for entry in in_flight.entries)
                kept.update(entry[0] for entry in pending)
                for storage_id in popped:
                    if storage_id not in kept:
                        queue_push(queue, storage_id, head.height + (fair or 1))
            stop.wait(node.storage_claim_poll_seconds)
