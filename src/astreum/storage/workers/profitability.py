"""Aggregate storage profitability: income, loan service and growth.

The model is the one the chain applies. One lane pays one astre per byte
per block, so income is the sum of the held records' ``new_size``. Service
is the per-block payment of every open ``CLAIM_COST`` loan. Growth is the
net of the two against the account balance, which is measured on chain and
never entered.
"""

from __future__ import annotations

import math

from astreum.consensus.transaction.treasury.record import LoanType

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


def profitability_snapshot(
    *,
    records: dict,
    ranks: dict,
    losses: tuple[int, int],
    loans: list,
    balance: int,
    head,
    quote,
    target_return: float,
    blocks_per_day: float,
    proofs_budget: int,
) -> dict:
    """Build the profitability snapshot for one pass.

    Args:
        records: ``storage_id -> (new_size, lane_height, due, holding)``.
        ranks: ``storage_id -> rank`` among known peers. A missing rank is 0.
        losses: ``(lane_losses, lane_blocks_held)`` lifetime exposure.
        loans: ``(loan_id, TreasuryLoanRecord)`` pairs for the account.
        balance: The storage account's balance, measured on chain.
        head: The latest block. Its height prices the arrears.
        quote: The block's storage quote ``r_q``.
        target_return: The wanted growth, percent per day.
        blocks_per_day: The measured blocks in a day.
        proofs_budget: The PoW budget for one claim this pass.

    Returns:
        The snapshot dictionary. Income is split by rank: a lane at rank
        three or worse is at risk of a nearer challenger.
    """
    lane_losses, lane_blocks_held = losses
    held = [
        (storage_id, record[0], ranks.get(storage_id, 0))
        for storage_id, record in records.items()
        if record[3]
    ]
    held_bytes = sum(size for _, size, _ in held)
    income_block = held_bytes
    stable_block = sum(size for _, size, rank in held if rank <= 2)
    at_risk_block = income_block - stable_block

    service_block = 0
    principal = 0
    arrears = 0
    open_loans = 0
    for _, loan in loans:
        if loan.loan_type != LoanType.CLAIM_COST:
            continue
        if loan.paid_until_block <= 0:
            continue
        open_loans += 1
        service_block += loan.payment_amount
        principal += loan.discounted_amount
        arrears += loan.payment_amount * max(0, head.height - loan.paid_until_block)

    buyout = 0
    if open_loans and quote and quote > 0:
        buyout = math.ceil(principal / quote)

    if balance > 0:
        growth = (income_block - service_block) * blocks_per_day / balance * 100
        bytes_needed = math.ceil(target_return / 100 * balance)
        if growth >= target_return:
            verdict = "hitting"
        else:
            verdict = f"short by {target_return - growth:.4f} %/day"
    else:
        growth = 0.0
        bytes_needed = 0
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
        "balance": balance,
        "growth": growth,
        "target_return": target_return,
        "verdict": verdict,
        "bytes_needed": bytes_needed,
        "principal": principal,
        "arrears": arrears,
        "buyout": buyout,
        "proofs_budget": proofs_budget,
    }
