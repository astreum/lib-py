"""Aggregate storage profitability: income, bond service and growth.

The model is the one the chain applies. One lane pays one astre per byte
per block, so income is the sum of the held records' ``new_size``. Service
is the per-block payment of every open ``CLAIM_COST`` bond. Growth is the
net of the two against the account balance, which is measured on chain and
never entered.
"""

from __future__ import annotations

import math
from fractions import Fraction

from astreum.consensus.transaction.treasury.record import BondType
from astreum.consensus.transaction.treasury.utils import bond_price

SECONDS_PER_DAY = 86_400
# Last measured block interval on 2026-11-28, before the worker measures its
# own cadence.
DEFAULT_BLOCK_SECONDS = 55.0
EMA_WEIGHT = 0.2


def update_blocks_per_day(blocks_per_day: float, observed_seconds: float | None) -> float:
    """Return the EMA of blocks per day after one measured block interval.

    Args:
        blocks_per_day: The current estimate, or 0/None before the first
            measurement. It starts from the last measured cadence.
        observed_seconds: Seconds since the previous head change, or None
            when the head did not move.

    Returns:
        The new estimate. A stalled head leaves it unchanged.
    """
    if not observed_seconds or observed_seconds <= 0:
        return blocks_per_day
    current = (
        blocks_per_day
        if blocks_per_day and blocks_per_day > 0
        else SECONDS_PER_DAY / DEFAULT_BLOCK_SECONDS
    )
    old_seconds = SECONDS_PER_DAY / current
    seconds = (1 - EMA_WEIGHT) * old_seconds + EMA_WEIGHT * observed_seconds
    return SECONDS_PER_DAY / seconds


def build_bond_book(
    *,
    bonds: list,
    head,
    rate,
    losses: tuple[int, int],
    target_runway: int | None,
    redeem_cost: int | None = None,
) -> dict:
    """Build the bond book from the measured state of this pass.

    The target runway is measured elsewhere; this function reads the open
    bonds, their runway and their redemption price against the break-even. Before
    the account has lost a lane the lifetime is unknown, so no row reports a
    redemption.

    A redemption pays one transaction, and that transaction carries the sender's
    auth run. The saving is the service still due over the lane's expected life,
    after the prepaid runway is spent. A redemption is marked only when that
    saving exceeds the price and the message cost.

    Args:
        bonds: ``(bond_id, TreasuryBondRecord)`` pairs for the account.
        head: The latest block. Its height prices the runway.
        rate: The block's discount rate ``r``.
        losses: ``(lane_losses, lane_blocks_held)`` lifetime exposure.
        target_runway: The measured target depth, or None before the first
            claim gap is measured.
        redeem_cost: What one redemption transaction costs to send, including
            the auth run, or None when it cannot be priced. An unpriced cost
            keeps every bond.

    Returns:
        A dictionary with ``target_runway``, ``worst_runway`` and the
        per-bond ``rows``. ``worst_runway`` is None when no bond is open.
    """
    lane_losses, lane_blocks_held = losses
    expected_life = (
        lane_blocks_held // lane_losses if lane_losses > 0 else None
    )
    worst_runway = None
    rows: list[dict] = []
    for bond_id, bond in bonds:
        if bond.bond_type != BondType.CLAIM_COST:
            continue
        if bond.coupon_paid_until <= 0:
            continue
        runway = bond.coupon_paid_until - head.height
        if worst_runway is None or runway < worst_runway:
            worst_runway = runway
        price = bond_price(bond.coupon, rate)
        premium = getattr(bond, "default_premium", 0) or 0
        service = bond.coupon + premium
        break_even = (
            Fraction(price, service)
            if price is not None and service > 0
            else None
        )
        net_gain = None
        if expected_life is not None and price is not None:
            # The prepaid runway buys no coupon, so only the blocks after it
            # are saved by a redemption.
            saved = max(0, expected_life - runway) * service
            net_gain = saved - price
        rows.append(
            {
                "bond_id": bond_id,
                "face_value": bond.face_value,
                "coupon_per_block": bond.coupon,
                "coupon_paid_until": bond.coupon_paid_until,
                "premium": premium,
                "runway": runway,
                "redemption_price": price,
                "redemption_break_even": break_even,
                "expected_life": expected_life,
                "redeem_cost": redeem_cost,
                "net_gain": net_gain,
                "redeem": (
                    net_gain is not None
                    and redeem_cost is not None
                    and net_gain > redeem_cost
                ),
            }
        )
    return {
        "target_runway": target_runway,
        "worst_runway": worst_runway,
        "rows": rows,
    }


def profitability_snapshot(
    *,
    records: dict,
    ranks: dict,
    losses: tuple[int, int],
    bonds: list,
    balance: int,
    head,
    rate,
    target_return: float,
    blocks_per_day: float,
    proofs_budget: int,
    bond_book: dict | None = None,
) -> dict:
    """Build the profitability snapshot for one pass.

    Args:
        records: ``storage_id -> (new_size, lane_height, due, holding)``.
        ranks: ``storage_id -> rank`` among known peers. A missing rank is 0.
        losses: ``(lane_losses, lane_blocks_held)`` lifetime exposure.
        bonds: ``(bond_id, TreasuryBondRecord)`` pairs for the account.
        balance: The storage account's balance, measured on chain.
        head: The latest block. Its height prices the arrears.
        rate: The block's discount rate ``r``.
        target_return: The wanted growth, percent per day.
        blocks_per_day: The measured blocks in a day.
        proofs_budget: The PoW budget for one claim this pass.
        bond_book: The bond book already built this pass, or None to build
            it from ``bonds``, ``head``, ``rate`` and ``losses``.

    Returns:
        The snapshot dictionary. Income is split by rank: a lane at rank
        three or worse is at risk of a nearer challenger.
    """
    if bond_book is None:
        bond_book = build_bond_book(
            bonds=bonds,
            head=head,
            rate=rate,
            losses=losses,
            target_runway=None,
        )
    lane_losses, lane_blocks_held = losses
    held = [
        (storage_id, record[0], ranks.get(storage_id, 0))
        for storage_id, record in records.items()
        if record[3]
    ]
    avg_lane_lifetime = (
        lane_blocks_held // lane_losses if lane_losses > 0 else 0
    )
    avg_lane_lifetime_seconds = (
        round(avg_lane_lifetime * SECONDS_PER_DAY / blocks_per_day)
        if avg_lane_lifetime > 0 and blocks_per_day > 0
        else 0
    )
    held_bytes = sum(size for _, size, _ in held)
    income_block = held_bytes
    stable_block = sum(size for _, size, rank in held if rank <= 2)
    at_risk_block = income_block - stable_block

    service_block = 0
    face_value = 0
    arrears = 0
    open_bonds = 0
    bond_value = 0
    for _, bond in bonds:
        if bond.bond_type != BondType.CLAIM_COST:
            continue
        if bond.coupon_paid_until <= 0:
            continue
        open_bonds += 1
        service_block += bond.coupon
        face_value += bond.face_value
        arrears += bond.coupon * max(0, head.height - bond.coupon_paid_until)
        if rate and rate > 0:
            price = bond_price(bond.coupon, rate)
            if price is not None:
                bond_value += price

    if balance > 0:
        growth = (income_block - service_block) * blocks_per_day / balance * 100
        target_gap = math.ceil(target_return / 100 * balance)
        if growth >= target_return:
            verdict = "hitting"
        else:
            verdict = f"short by {target_return - growth:.4f} %/day"
    else:
        growth = 0.0
        target_gap = 0
        verdict = "no balance yet"

    return {
        "held_records": len(held),
        "held_bytes": held_bytes,
        "income_block": income_block,
        "service_block": service_block,
        "income_day": int(income_block * blocks_per_day),
        "service_day": int(service_block * blocks_per_day),
        "stable_income_day": int(stable_block * blocks_per_day),
        "at_risk_income_day": int(at_risk_block * blocks_per_day),
        "lanes_at_risk": sum(1 for _, _, rank in held if rank > 2),
        "lane_losses": lane_losses,
        "avg_lane_lifetime": (
            lane_blocks_held // lane_losses if lane_losses > 0 else 0
        ),
        "avg_lane_lifetime_seconds": avg_lane_lifetime_seconds,
        "balance": balance,
        "growth": growth,
        "discount_rate": float(rate),
        "target_return": target_return,
        "verdict": verdict,
        "target_gap": target_gap,
        "face_value": face_value,
        "arrears": arrears,
        "bond_price": bond_value,
        "target_runway": bond_book["target_runway"],
        "worst_runway": bond_book["worst_runway"],
        "bond_rows": bond_book["rows"],
        "proofs_budget": proofs_budget,
    }
