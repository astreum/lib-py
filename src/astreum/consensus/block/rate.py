from __future__ import annotations

from fractions import Fraction

from astreum.consensus.models.statistics import (
    BlockStatistics,
    weighted_rate_fraction,
)
from astreum.consensus.constants import PROVIDERS_PER_RECORD


def calculate_rate_fraction(block: object) -> Fraction | None:
    """Return the discount rate fraction of *block*.

    The rate is ``weighted_fees / weighted_balance`` from the previous
    block's statistics. It is the one rate every bond payment and price
    uses.

    Args:
        block: The block whose previous block is read.

    Returns:
        The rate as an exact Fraction, or None when the previous block or
        its statistics are missing, or the weighted balance is zero. A
        positive weighted balance with zero weighted fees is a real rate of
        ``Fraction(0)``, not an unknown one.
    """
    rate_fraction = weighted_rate_fraction(block)
    if rate_fraction is None:
        return None
    weighted_fees, weighted_balance = rate_fraction
    return Fraction(weighted_fees, weighted_balance)


def calculate_discount_rate(block: object, node=None) -> float | None:
    """Calculate the discount rate of *block* as a float.

    The rate is ``r = weighted_fees / weighted_balance`` from the previous
    block's statistics. This is the float view the claim worker's
    ``lane_value`` needs; every payment and price uses the exact fraction
    from ``calculate_rate_fraction``.

    Args:
        block: The block to calculate from.
        node: Optional node for storage access.

    Returns:
        The discount rate as a float, or None when the rate is unavailable.
    """
    if node is not None and block.previous_block is None:
        from astreum.consensus.block.previous import get_previous_block
        block.previous_block = get_previous_block(node, block)

    rate = calculate_rate_fraction(block)
    return None if rate is None else float(rate)


def calculate_storage_fee(block: object, total_bytes: int) -> int:
    """Calculate the storage fee for *total_bytes*.

    The fee is one astre per byte per provider copy. It does not read the
    block's statistics or the discount rate.

    Args:
        block: The block to calculate from.
        total_bytes: Total bytes to store.

    Returns:
        The storage fee in units. The fee covers ``PROVIDERS_PER_RECORD``
        copies of the data. It is zero when the block has no previous block.
    """
    if block.previous_block is None:
        return 0
    return storage_fee(total_bytes)


def storage_fee(walk_size: int) -> int:
    """Return the storage fee for *walk_size* bytes.

    Args:
        walk_size: Total bytes to store.

    Returns:
        The fee in units, one astre per byte per provider copy.
    """
    return PROVIDERS_PER_RECORD * walk_size


def estimate_storage_rate(head: object, window: int) -> Fraction:
    """Return the current all-time storage rate.

    Windowed estimation has been removed with the single-entry statistics
    change; the all-time rate is the only rate available.

    Args:
        head: The head block to estimate from.
        window: Inclusion window in blocks (ignored).

    Returns:
        The all-time storage rate as ``cumulative_total_balance / total_fees``.

    Raises:
        ValueError: If the head total fees are not greater than zero.
    """
    stats = head.statistics
    if not isinstance(stats, BlockStatistics):
        raise ValueError("head statistics are required for the storage rate")
    cumulative_fee = int(stats.total_fees)
    cumulative_total_balance = int(stats.cumulative_total_balance)
    if cumulative_fee <= 0:
        raise ValueError("head cumulative total fees must be greater than zero")

    return Fraction(cumulative_total_balance, cumulative_fee)

