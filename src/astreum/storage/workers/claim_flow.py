from __future__ import annotations

from dataclasses import dataclass, field

from astreum.crypto.bloom_search import ERA_SIZE


@dataclass
class InFlight:
    counter: int
    sent_height: int
    entries: list[tuple]
    tx_bytes: int = 0
    tx_hash: bytes = b""
    attempts: int = 0


def confirm_inclusion(
    node, in_flight: InFlight, head, *, counter_moved: bool = False
) -> tuple[str, int | None]:
    """Confirm a sent claim by scanning the chain and reading its receipt.

    The account counter and the height rule only decide *when* to scan. The
    scan is bounded to ``sent_height .. head`` and keyed by the stored claim
    hash. A hit plus a receipt means the claim landed; its block gives the
    inclusion height. A scan that finds nothing never resends a claim whose
    counter already moved, or whose range is not reachable yet.

    Args:
        node: A Node instance with chain access.
        in_flight: The claim transaction in flight.
        head: The latest block.
        counter_moved: True when the account counter triggered this scan.
            An empty scan then stays pending, because another transaction
            may have moved the counter.

    Returns:
        ``("included", height)`` when the claim landed, ``("lost", None)``
        when the reachable range holds no matching transaction, or
        ``("pending", None)`` when the answer is not available yet.
    """
    from astreum.crypto.bloom_search.block_search import find_block_by_height
    from astreum.query import find_transactions, get_receipt

    tx_hash = in_flight.tx_hash
    if not tx_hash:
        return "pending", None
    try:
        hits = list(
            find_transactions(
                node,
                [tx_hash + b"\x00" * 128],
                start_height=head.height,
                end_height=in_flight.sent_height,
                limit=1,
            )
        )
    except Exception:
        return "pending", None
    if hits:
        block_hash = hits[0][0].block_hash
        try:
            receipt = get_receipt(node, block_hash, tx_hash)
        except Exception:
            return "pending", None
        if receipt is None:
            return "pending", None
        try:
            from astreum.consensus.block.encoding.decode import get_block_from_storage

            block = get_block_from_storage(astreum_node=node, block_hash=block_hash)
            height = block.height
        except Exception:
            return "pending", None
        return "included", height
    if counter_moved or head.height < in_flight.sent_height + 2:
        return "pending", None
    try:
        reached = find_block_by_height(
            node, starting_block=head, target_height=in_flight.sent_height
        )
    except Exception:
        return "pending", None
    if reached is None:
        return "pending", None
    return "lost", None


def in_flight_status(
    in_flight: InFlight, chain_counter: int | None, head_height: int
) -> str:
    if chain_counter is None:
        return "pending"
    if chain_counter > in_flight.counter:
        return "included"
    if head_height >= in_flight.sent_height + 2:
        return "lost"
    return "pending"


def band_after_inclusion(band: int, delay: int, learned: int) -> int:
    return band + 1 if delay <= max(2, learned) else band


def band_after_loss(band: int) -> int:
    return max(1, band // 2)


@dataclass
class CapacityLog:
    samples: list[tuple[int, float]] = field(default_factory=list)


def capacity_record(log: CapacityLog, height: int, capacity: float) -> None:
    log.samples.append((height, capacity))


def capacity_min(log: CapacityLog, head_height: int, fair_interval: int) -> float:
    log.samples[:] = [s for s in log.samples if s[0] >= head_height - fair_interval]
    if not log.samples:
        return float("inf")
    return min(capacity for _, capacity in log.samples)


def need(held: int, fair_interval: int) -> float:
    return held / fair_interval


def lane_value(new_size: int, fair_interval: int, rate: float, claim_cost: float) -> float:
    return new_size * fair_interval * (1 - rate) ** (fair_interval / ERA_SIZE) - claim_cost


def lanes_to_release(
    items: list[tuple[bytes, float, int]], fair_interval: int, capacity: float
) -> list[bytes]:
    released: list[bytes] = []
    for storage_id, _, _ in sorted(items, key=lambda item: (item[1], item[2])):
        if need(len(items) - len(released), fair_interval) <= capacity:
            break
        released.append(storage_id)
    return released
