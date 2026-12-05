"""Aggregate storage profitability: income, loan service and growth.

The model is the one the chain applies. One lane pays one astre per byte
per block, so income is the sum of the held records' ``new_size``. Service
is the per-block payment of every open ``CLAIM_COST`` loan. Growth is the
net of the two against the account balance, which is measured on chain and
never entered.
"""

from __future__ import annotations

import math
from fractions import Fraction

from astreum.consensus.transaction.treasury.record import LoanType
from astreum.consensus.transaction.treasury.utils import buyout_price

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


def build_loan_book(
    *,
    loans: list,
    head,
    rate,
    losses: tuple[int, int],
    target_runway: int | None,
) -> dict:
    """Build the loan book from the measured state of this pass.

    The target runway is measured elsewhere; this function reads the open
    loans, their runway and their close price against the break-even. Before
    the account has lost a lane the lifetime is unknown, so no row reports a
    close.

    Args:
        loans: ``(loan_id, TreasuryLoanRecord)`` pairs for the account.
        head: The latest block. Its height prices the runway.
        rate: The block's settlement rate ``r``.
        losses: ``(lane_losses, lane_blocks_held)`` lifetime exposure.
        target_runway: The measured target depth, or None before the first
            claim gap is measured.

    Returns:
        A dictionary with ``target_runway``, ``worst_runway`` and the
        per-loan ``rows``. ``worst_runway`` is None when no loan is open.
    """
    lane_losses, lane_blocks_held = losses
    expected_life = (
        lane_blocks_held // lane_losses if lane_losses > 0 else None
    )
    worst_runway = None
    rows: list[dict] = []
    for loan_id, loan in loans:
        if loan.loan_type != LoanType.CLAIM_COST:
            continue
        if loan.paid_until_block <= 0:
            continue
        runway = loan.paid_until_block - head.height
        if worst_runway is None or runway < worst_runway:
            worst_runway = runway
        price = buyout_price(loan.payment_amount, rate)
        premium = getattr(loan, "insurance_interval_fee", 0) or 0
        service = loan.payment_amount + premium
        break_even = (
            Fraction(price, service)
            if price is not None and service > 0
            else None
        )
        rows.append(
            {
                "loan_id": loan_id,
                "principal": loan.discounted_amount,
                "payment_per_block": loan.payment_amount,
                "paid_until_block": loan.paid_until_block,
                "premium": premium,
                "runway": runway,
                "close_price": price,
                "close_break_even": break_even,
                "expected_life": expected_life,
                "close": (
                    break_even is not None
                    and expected_life is not None
                    and expected_life > break_even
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
    loans: list,
    balance: int,
    head,
    rate,
    target_return: float,
    blocks_per_day: float,
    proofs_budget: int,
    loan_book: dict | None = None,
) -> dict:
    """Build the profitability snapshot for one pass.

    Args:
        records: ``storage_id -> (new_size, lane_height, due, holding)``.
        ranks: ``storage_id -> rank`` among known peers. A missing rank is 0.
        losses: ``(lane_losses, lane_blocks_held)`` lifetime exposure.
        loans: ``(loan_id, TreasuryLoanRecord)`` pairs for the account.
        balance: The storage account's balance, measured on chain.
        head: The latest block. Its height prices the arrears.
        rate: The block's settlement rate ``r``.
        target_return: The wanted growth, percent per day.
        blocks_per_day: The measured blocks in a day.
        proofs_budget: The PoW budget for one claim this pass.
        loan_book: The loan book already built this pass, or None to build
            it from ``loans``, ``head``, ``rate`` and ``losses``.

    Returns:
        The snapshot dictionary. Income is split by rank: a lane at rank
        three or worse is at risk of a nearer challenger.
    """
    if loan_book is None:
        loan_book = build_loan_book(
            loans=loans,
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
    principal = 0
    arrears = 0
    open_loans = 0
    buyout = 0
    for _, loan in loans:
        if loan.loan_type != LoanType.CLAIM_COST:
            continue
        if loan.paid_until_block <= 0:
            continue
        open_loans += 1
        service_block += loan.payment_amount
        principal += loan.discounted_amount
        arrears += loan.payment_amount * max(0, head.height - loan.paid_until_block)
        if rate and rate > 0:
            price = buyout_price(loan.payment_amount, rate)
            if price is not None:
                buyout += price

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
        "principal": principal,
        "arrears": arrears,
        "buyout": buyout,
        "target_runway": loan_book["target_runway"],
        "worst_runway": loan_book["worst_runway"],
        "loan_rows": loan_book["rows"],
        "proofs_budget": proofs_budget,
    }
