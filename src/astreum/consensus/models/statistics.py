from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True, slots=True)
class BlockStatistics:
    """The all-time figures a block commits to.

    The field order is the wire order. ``cumulative_total_balance`` is the
    only value that adds to itself every block; every other all-time sum uses
    the ``total_`` prefix and grows only when an event happens.

    Attributes:
        total_fees: Fee income, ever.
        total_balance: The supply level ``S(h)`` at this block.
        cumulative_total_balance: The sum of the supply levels, ever.
        total_claims: Storage claims, ever.
        total_loan_count: Loans created, ever.
        total_loaned: Principal minted, ever.
        total_written_off: Money forgiven, ever.
        weighted_fees: Fee income with the older blocks faded.
        weighted_balance: Total balance with the older blocks faded.
    """

    total_fees: int = 0
    total_balance: int = 0
    cumulative_total_balance: int = 0
    total_claims: int = 0
    total_loan_count: int = 0
    total_loaned: int = 0
    total_written_off: int = 0
    weighted_fees: int = 0
    weighted_balance: int = 0

    def __post_init__(self) -> None:
        """Reject a value that is not a non-negative integer.

        Raises:
            ValueError: If a field fails the check.
        """
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
            ):
                raise ValueError(
                    f"statistics {name} must be a non-negative integer, "
                    f"got {value!r}"
                )

    def with_loan(self, principal: int) -> "BlockStatistics":
        """Return the value after one loan is created.

        Args:
            principal: The principal the new loan minted.

        Returns:
            The value with one more loan and its principal.
        """
        return replace(
            self,
            total_loan_count=self.total_loan_count + 1,
            total_loaned=self.total_loaned + principal,
        )

    def with_write_off(self, amount: int) -> "BlockStatistics":
        """Return the value after money is forgiven.

        Args:
            amount: The amount written off.

        Returns:
            The value with the write-off counted.
        """
        return replace(
            self,
            total_written_off=self.total_written_off + amount,
        )

    def updated(
        self,
        *,
        total_balance: int,
        fee_income: int,
        claims: int,
    ) -> "BlockStatistics":
        """Return the value after one block adds its events.

        The level replaces ``total_balance``; the other deltas add to their
        counters. The weighted sums fade the previous value by ``self``'s
        balance over its balance plus its fees, then add this block's own
        fee income and supply level.

        Args:
            total_balance: The supply level ``S(h)`` of this block.
            fee_income: Fee income this block added.
            claims: Storage claims this block added.

        Returns:
            The value for this block.
        """
        weight_numerator = self.cumulative_total_balance
        weight_denominator = self.cumulative_total_balance + self.total_fees
        if weight_denominator == 0:
            # The weight is one, so this block just seeds the sums.
            weighted_fees = fee_income
            weighted_balance = total_balance
        else:
            weighted_fees = (
                self.weighted_fees * weight_numerator
            ) // weight_denominator + fee_income
            weighted_balance = (
                self.weighted_balance * weight_numerator
            ) // weight_denominator + total_balance
        return replace(
            self,
            total_fees=self.total_fees + fee_income,
            total_balance=total_balance,
            cumulative_total_balance=self.cumulative_total_balance + total_balance,
            total_claims=self.total_claims + claims,
            weighted_fees=weighted_fees,
            weighted_balance=weighted_balance,
        )


def all_time_rate_fraction(block: object) -> tuple[int, int] | None:
    """Return the all-time rate fraction of the previous block.

    Args:
        block: The current block, which holds ``previous_block``.

    Returns:
        The ``(total_fees, cumulative_total_balance)`` fraction, or None
        when the previous block or its statistics are missing.
    """
    previous_block = block.previous_block
    if previous_block is None:
        return None
    stats = previous_block.statistics
    if stats is None or stats.cumulative_total_balance <= 0:
        return None
    return stats.total_fees, stats.cumulative_total_balance


def weighted_rate_fraction(block: object) -> tuple[int, int] | None:
    """Return the weighted rate fraction of the previous block.

    Args:
        block: The current block, which holds ``previous_block``.

    Returns:
        The ``(weighted_fees, weighted_balance)`` fraction, or None when
        the previous block or its statistics are missing, or the weighted
        balance is zero.
    """
    previous_block = block.previous_block
    if previous_block is None:
        return None
    stats = previous_block.statistics
    if stats is None or stats.weighted_balance <= 0:
        return None
    return stats.weighted_fees, stats.weighted_balance
