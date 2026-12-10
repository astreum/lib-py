from __future__ import annotations

from collections import ChainMap
from fractions import Fraction
from typing import Any

from astreum.storage.radix import RadixTree, get_radix_node_expr
from astreum.expression import Expr
from astreum.consensus.transaction.treasury.record import TreasuryBondRecord
from astreum.expression.helpers import get_expr_builtin_tag


def _current_height(block: object) -> int:
    """Return the height of the block being applied.

    Args:
        block: The block.

    Returns:
        The block height.
    """
    return block.height


class _PendingNodes:
    """A node view that reads a block's pending exprs before storage.

    A block applies its transactions before it writes their exprs. A later
    transaction in the same block must still see what an earlier one wrote
    into the treasury tries, so this view answers a hash from the pending
    list first and falls back to the node.
    """

    def __init__(self, node: Any, exprs: list[Expr]):
        self._node = node
        self._by_hash = {expr.hash(): expr for expr in exprs or () if expr is not None}

    @property
    def hot_storage(self):
        """The node's hot storage with the pending exprs in front."""
        return ChainMap(self._by_hash, getattr(self._node, "hot_storage", {}))

    def __getattr__(self, name: str):
        """Delegate every other storage attribute to the wrapped node."""
        return getattr(self._node, name)


def _data_nodes(data) -> list:
    """Flatten a transaction's ``data`` link chain into its elements.

    Args:
        data: The head of the transaction's data chain.

    Returns:
        The chain's elements in order, as a list of ``Expr`` heads.
    """
    result = []
    current = data
    while current is not None and get_expr_builtin_tag(current) == "link":
        if current.head is not None:
            result.append(current.head)
        current = current.tail
    return result


def _collect_sub_exprs(expr: Expr) -> list:
    """Walk an expr tree and collect all sub-expressions without resolving hashes.

    Args:
        expr: The expression to walk.

    Returns:
        List of all expressions.
    """
    result = [expr]
    if get_expr_builtin_tag(expr) == "link":
        if expr.head is not None:
            result.extend(_collect_sub_exprs(expr.head))
        if expr.tail is not None:
            result.extend(_collect_sub_exprs(expr.tail))
    return result


def _trie_exprs(trie: RadixTree) -> list:
    """Extract all expressions from a radix trie.

    Args:
        trie: The radix trie.

    Returns:
        List of expressions.
    """
    emitted: list = []
    if not trie.nodes:
        return emitted
    for node_hash in sorted(trie.nodes.keys()):
        trie_node = trie.nodes[node_hash]
        expr = get_radix_node_expr(trie_node)
        if expr.hash() != node_hash:
            continue
        emitted.extend(_collect_sub_exprs(expr))
    return emitted


def default_premium(
    *,
    principal: int,
    issued: int,
    defaulted: int,
    block: object,
) -> int | None:
    """Return the measured per-interval insurance premium for *principal*.

    One estimator prices every insured bond. The smoothed rate ``p`` blends
    the issuer's own history with the all-time global counters:

    ``p = (defaulted * gc + gd) / (issued * gc + gl)``

    and the premium is ``ceil(principal * p)``. The all-time counters live
    in the block statistics: ``total_bond_count`` (``gc``),
    ``total_defaulted`` (``gd``), and ``total_issued`` (``gl``).

    Args:
        principal: The insured principal, ``L`` for an issue or the
            claim-cost principal (the financed fee plus the prepaid
            service).
        issued: The issuer's own cumulative unsecured principal.
        defaulted: The issuer's own cumulative default.
        block: The block whose global counters are read.

    Returns:
        The premium, or `None` when a counter is positive but the blend's
        denominator is not. With no global bonds the premium is `0`.

    Raises:
        ValueError: If the block has no statistics.
    """
    stats = block.statistics
    if stats is None:
        raise ValueError("block statistics are required for the premium")
    gc = stats.total_bond_count
    gd = stats.total_defaulted
    gl = stats.total_issued
    if gc <= 0:
        return 0
    denominator = issued * gc + gl
    if denominator <= 0:
        return None
    numerator = principal * (defaulted * gc + gd)
    return (numerator + denominator - 1) // denominator


def bond_price(
    coupon: int,
    rate: Fraction | None,
) -> int | None:
    """Price a perpetual bond at the discount rate.

    The formula is ``ceil(coupon / r)`` with ``r`` the exact
    discount-rate fraction from ``calculate_rate_fraction``.

    Args:
        coupon: The bond's coupon per block.
        rate: The discount rate ``r`` of the buying block, or None when the
            rate cannot be measured.

    Returns:
        The bond price, or ``None`` when the coupon is not positive or the
        rate is absent or not positive.
    """
    if coupon <= 0 or rate is None or rate <= 0:
        return None
    return (coupon * rate.denominator + rate.numerator - 1) // rate.numerator


def _overdue_blocks(*, bond: TreasuryBondRecord, current_height: int) -> int:
    """Return the number of unpaid blocks after the settled pointer.

    Convention: ``coupon_paid_until`` is the last block whose payment is
    settled. Every block after it is due, so at
    ``coupon_paid_until == current_height`` the bond is exactly current
    (zero overdue), and at ``coupon_paid_until == current_height - 1`` it
    has one block of arrears. A prepaid pointer (greater than
    ``current_height``) has no arrears. This is the plan's
    ``max(0, current_height - coupon_paid_until)``.

    Args:
        bond: The open bond record.
        current_height: The block height the transaction runs in.

    Returns:
        The count of overdue blocks, never negative.
    """
    return max(0, current_height - bond.coupon_paid_until)
