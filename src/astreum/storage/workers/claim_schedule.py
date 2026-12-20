from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field

from astreum.consensus.block.rate import storage_fee
from astreum.consensus.transaction.storage.difficulty import distance_delta, required_bits

# Walk size of an 8-field claim receipt (models/receipt.py) with mint=10**12,
# storage_fee=70_000, data_fee=500: 725 bytes, rounded up to the next multiple
# of 10 so the claim cost estimate is not low for real claims.
_RECEIPT_OVERHEAD_BYTES = 730

SECONDS_PER_DAY = 86_400
# Last measured block interval on 2026-11-28. The worker replaces it with
# the measured cadence once the head moves.
DEFAULT_BLOCK_SECONDS = 55.0
DEFAULT_BLOCKS_PER_DAY = SECONDS_PER_DAY / DEFAULT_BLOCK_SECONDS
# A plan older than this many blocks is stale. The worker builds claims only
# inside this window, and sizes each PoW budget to the work one device can do
# in the window.
CLAIM_PLAN_STALENESS_BLOCKS = 8


def r_you_per_block(target_return: float, blocks_per_day: float) -> float:
    """Return the wanted account growth per block as a fraction.

    Args:
        target_return: The wanted growth, percent per day.
        blocks_per_day: The measured blocks in a day.

    Returns:
        The fraction of the balance wanted per block.
    """
    return (target_return / 100) / max(1.0, blocks_per_day)


def payout_due(lane_height: int, new_size: int, r_you_per_block: float) -> int:
    """Return the height at which a lane's accrued payout covers its tail.

    A financed claim's cost is its per-block service tail. At the wanted
    rate that tail is worth ``1 / r_you``, so the lane waits until its payout
    has accrued that much.

    Args:
        lane_height: The height the lane's payout accrues from.
        new_size: The record's bytes, its payout per block.
        r_you_per_block: The wanted growth per block as a fraction.

    Returns:
        The due height, at least one block after ``lane_height``.
    """
    rate = r_you_per_block * new_size
    if rate <= 0:
        return lane_height + 1
    return lane_height + max(1, math.ceil(1 / rate))


def seconds_per_block(blocks_per_day: float | None) -> float:
    """Return the measured seconds in one block.

    Args:
        blocks_per_day: The measured blocks in a day, or None before the
            cadence is known.

    Returns:
        The seconds per block, falling back to the last measured cadence.
    """
    return SECONDS_PER_DAY / max(1.0, blocks_per_day or DEFAULT_BLOCKS_PER_DAY)


def pow_budget(
    hash_rate: float,
    fair_interval: int | None = None,
    held: int = 1,
    block_seconds: float = DEFAULT_BLOCK_SECONDS,
    window_blocks: int = CLAIM_PLAN_STALENESS_BLOCKS,
) -> int:
    """Return the PoW nonce budget for one claim in the build window.

    The budget is the work the device can do before the lane state goes
    stale, not its notional share of the global fair interval. ``fair_interval``
    and ``held`` remain accepted for callers that still pass them, but no
    longer widen the budget.

    Args:
        hash_rate: The measured hashes per second.
        fair_interval: Deprecated; ignored.
        held: Deprecated; ignored.
        block_seconds: The measured seconds per block.
        window_blocks: The usable build window in blocks.

    Returns:
        The most nonces to try for one claim, at least one.
    """
    del fair_interval, held
    if hash_rate <= 0 or block_seconds <= 0 or window_blocks <= 0:
        return 1
    return max(1, int(hash_rate * window_blocks * block_seconds))


def affordable_bits(budget: int) -> int:
    return budget.bit_length() - 1


def claim_cost(base_fee: int, bytes_per_claim: int, band: int) -> int:
    overhead = base_fee + storage_fee(_RECEIPT_OVERHEAD_BYTES)
    return storage_fee(bytes_per_claim) + -(-overhead // band)


def profit_floor(new_size: int, service: int) -> int:
    """Return the blocks a lane must accrue to cover its bond service.

    Args:
        new_size: The record's bytes, its payout per block.
        service: The per-block service of the new bond.

    Returns:
        The first whole block count at which the payout covers the service,
        never less than one.
    """
    return max(1, -(-service // new_size))


def claim_service(cost: int, rate) -> int:
    """Return the per-block service a claim bond pays for a claim cost.

    This is ``ceil(cost * r)``, the same ceiling ``apply.py`` writes when
    it issues a ``CLAIM_COST`` bond. The rate is an exact `Fraction`,
    so the ceiling is integer arithmetic.

    Args:
        cost: The claim's cash cost ``C``.
        rate: The block's discount rate ``r``.

    Returns:
        The per-block service. Zero when either input is not positive.
    """
    if cost <= 0 or rate <= 0:
        return 0
    return (cost * rate.numerator + rate.denominator - 1) // rate.denominator


def holder_due(lane_height: int, fair_interval: int | None, inclusion_delay: int) -> int:
    if fair_interval is None:
        return lane_height
    return lane_height + fair_interval - inclusion_delay


def takeover_due(lane_height: int, storage_difficulty: int, delta: int, affordable: int) -> int:
    return lane_height + (1 << max(0, storage_difficulty - delta - affordable))


@dataclass(frozen=True)
class LaneChoice:
    lane: int
    bits: int


def plan_record(
    record,
    me: bytes,
    storage_id: bytes,
    head_height: int,
    storage_difficulty: int,
    fair_interval: int | None,
    inclusion_delay: int,
    affordable: int,
    payout_rate: float | None = None,
) -> tuple[LaneChoice | None, int]:
    for index, lane in enumerate(record.lanes):
        if lane.winner == me:
            if payout_rate is not None:
                due = payout_due(lane.height, record.new_size, payout_rate)
            else:
                due = holder_due(lane.height, fair_interval, inclusion_delay)
            if fair_interval is not None:
                due = max(due, lane.height + 1)
            return (LaneChoice(index, 0) if due <= head_height else None), due

    best: tuple[int, int, int] | None = None
    due = None
    for index, lane in enumerate(record.lanes):
        elapsed = head_height + 1 - lane.height
        bits = required_bits(
            sender=me,
            winner=lane.winner,
            storage_id=storage_id,
            elapsed=elapsed,
            storage_difficulty=storage_difficulty,
        )
        delta = distance_delta(sender=me, winner=lane.winner, storage_id=storage_id)
        lane_due = takeover_due(lane.height, storage_difficulty, delta, affordable)
        if bits <= affordable and lane_due <= head_height:
            key = (bits, -elapsed, index)
            if best is None or key < best:
                best = key
        due = lane_due if due is None else min(due, lane_due)
    choice = None if best is None else LaneChoice(best[2], best[0])
    return choice, due


@dataclass
class ClaimQueue:
    heap: list[tuple[int, bytes]] = field(default_factory=list)
    known: set[bytes] = field(default_factory=set)
    released: set[bytes] = field(default_factory=set)


def queue_add(queue: ClaimQueue, storage_id: bytes, due: int) -> bool:
    if storage_id in queue.known:
        return False
    queue.known.add(storage_id)
    heapq.heappush(queue.heap, (due, storage_id))
    return True


def queue_push(queue: ClaimQueue, storage_id: bytes, due: int) -> None:
    heapq.heappush(queue.heap, (due, storage_id))


def queue_pop_due(queue: ClaimQueue, head_height: int, limit: int) -> list[bytes]:
    ids: list[bytes] = []
    while queue.heap and len(ids) < limit and queue.heap[0][0] <= head_height:
        _, storage_id = heapq.heappop(queue.heap)
        if storage_id not in queue.released:
            ids.append(storage_id)
    return ids
