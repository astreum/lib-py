from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from typing import Any

from astreum.expression import Expr, resolve_inner_exprs, get_expr_builtin_tag
from astreum.expression import ZERO32
from astreum.storage.radix import (
    RadixTree,
    get_from_radix_tree,
    get_all_from_radix_tree_with_blocks,
    put_in_radix_tree,
)
from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction.treasury.record import (
    load_user_record,
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
    TreasuryIssueRequest,
)
from astreum.consensus.transaction.treasury.utils import (
    _data_nodes,
    _trie_exprs,
    _current_height,
    default_premium as _default_premium,
)


def _extend_pending_exprs(block: object, exprs: list[Expr]) -> None:
    """Extend block's pending expressions.

    Args:
        block: The block.
        exprs: The expressions to add.

    Returns: None
    """
    block.pending_exprs.extend(exprs)


def secured_bond_remaining_total(
    *,
    node: Any,
    bonds_root_hash: bytes,
    contact=None,
    bonds_root_block: bytes | None = None,
) -> int | None:
    """Sum the open principal of an issuer's secured bonds.

    The perpetual record has no remaining payment count. The collateral a
    secured bond consumes is the principal ``face_value`` the treasury
    paid out, and only while the bond is open (``coupon_paid_until > 0``).

    Args:
        node: Storage node used to resolve trie and record exprs.
        bonds_root_hash: Root hash of the issuer's bonds trie.
        contact: Optional contact for storage fetches.
        bonds_root_block: Block that holds the trie root's cell, when older
            than the current block.

    Returns:
        The sum of ``face_value`` over open secured bonds, ``0`` for an
        empty trie, or ``None`` if a record cannot be decoded.
    """
    if not bonds_root_hash or bonds_root_hash == ZERO32:
        return 0

    bonds_trie = RadixTree(root_hash=bonds_root_hash, contact=contact, root_block=bonds_root_block)
    remaining_total = 0
    for bond_record_head, bond_block in get_all_from_radix_tree_with_blocks(bonds_trie, node).values():
        bond = TreasuryBondRecord.from_storage(
            node, bond_record_head, contact=contact, block_hash=bond_block
        )
        if bond is None:
            return None
        if bond.bond_type != BondType.SECURED or bond.coupon_paid_until == 0:
            continue
        remaining_total += bond.face_value
    return remaining_total


def _coupon_at_rate(*, principal: int, rate: Fraction | None) -> int | None:
    """Lock the coupon at the discount rate.

    The formula is ``ceil(L * r)`` with ``r`` the exact discount-rate
    fraction from ``calculate_rate_fraction``.

    Args:
        principal: The principal ``L``.
        rate: The discount rate ``r`` of the issue block, or None when the
            rate cannot be measured.

    Returns:
        The coupon, or ``None`` when the principal is not positive or the
        rate is absent or not positive.
    """
    if principal <= 0 or rate is None or rate <= 0:
        return None
    return (principal * rate.numerator + rate.denominator - 1) // rate.denominator


def _handle_secured_issue(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    transaction_hash: bytes,
    sender_account: Any,
    treasury_account: Any,
    request: TreasuryIssueRequest,
) -> int:
    rate = calculate_rate_fraction(block)

    principal = transaction.amount
    coupon = _coupon_at_rate(principal=principal, rate=rate)
    if coupon is None:
        return STATUS_FAILED

    user_record = load_user_record(node, treasury_account.data, transaction.sender, contact=block.contact)
    existing_secured_total = (
        None
        if user_record is None
        else secured_bond_remaining_total(
            node=node,
            bonds_root_hash=user_record.bonds_root_hash or ZERO32,
            contact=block.contact,
            bonds_root_block=user_record.bonds_root_block,
        )
    )
    if (
        user_record is None
        or existing_secured_total is None
        or user_record.balance - existing_secured_total < principal
        or treasury_account.balance < principal
    ):
        return STATUS_FAILED

    issue_block = _current_height(block)
    bond_record = TreasuryBondRecord(
        issue_block=issue_block,
        bond_type=request.bond_type,
        face_value=principal,
        coupon=coupon,
        coupon_paid_until=issue_block,
        holder=TREASURY_ADDRESS,
    )
    bond_record_head = bond_record.expr().hash()
    bonds_root_hash = user_record.bonds_root_hash or ZERO32
    bonds_trie = RadixTree(
        root_hash=None if bonds_root_hash == ZERO32 else bonds_root_hash,
        contact=block.contact,
        root_block=user_record.bonds_root_block,
    )
    if get_from_radix_tree(bonds_trie, node, transaction_hash) is not None:
        return STATUS_FAILED

    put_in_radix_tree(bonds_trie, node, transaction_hash, bond_record_head)
    bond_exprs, _ = resolve_inner_exprs(node, bond_record.expr(), contact=block.contact)
    user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
    )
    updated_user_record_head = user_record.expr().hash()
    put_in_radix_tree(
        treasury_account.data,
        node,
        transaction.sender,
        updated_user_record_head,
    )
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    treasury_account.balance -= principal
    sender_account.balance += principal
    user_record_exprs, _ = resolve_inner_exprs(node, user_record.expr(), contact=block.contact)
    _extend_pending_exprs(
        block,
        bond_exprs + _trie_exprs(bonds_trie) + user_record_exprs,
    )
    return STATUS_SUCCESS


def _handle_unsecured_issue(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    transaction_hash: bytes,
    sender_account: Any,
    treasury_account: Any,
    request: TreasuryIssueRequest,
) -> int:
    """Open an uncapped unsecured bond and mint its principal.

    An unsecured bond needs no collateral and no third-party backing. The
    treasury mints the principal ``L``: the issuer is credited ``L`` and the
    treasury is not debited, so the supply level grows by ``L``. The measured
    per-interval insurance premium is the whole cost; it is recorded on the
    bond and collected with the service, never deducted at issue.

    Args:
        node: Storage node used to resolve and persist trie/expr data.
        block: The block currently being applied against.
        transaction: The decoded ``TREASURY_ISSUE`` transaction. Its
            ``amount`` is the principal ``L``.
        transaction_hash: The 32-byte hash of *transaction*, used as the
            bond's key in the issuer's bonds trie.
        sender_account: The issuer's account. It is credited ``L``.
        treasury_account: The ``TREASURY_ADDRESS`` account. Its ``data`` trie
            holds the issuer's record.
        request: The decoded issue request; its type is `UNSECURED`.

    Returns:
        ``STATUS_SUCCESS`` after the bond is written and the principal is
        credited, or ``STATUS_FAILED`` when the rate, the principal, or the
        premium cannot price the bond.
    """
    rate = calculate_rate_fraction(block)

    principal = transaction.amount
    coupon = _coupon_at_rate(principal=principal, rate=rate)
    if coupon is None:
        return STATUS_FAILED

    issue_block = _current_height(block)

    issuer_record = load_user_record(node, treasury_account.data, transaction.sender, contact=block.contact)
    if issuer_record is None:
        issuer_record = TreasuryUserRecord()

    # The plan fixes the fee as ceil(L * p), not floor(L * p). The value is a
    # per-interval premium now: it is recorded on the bond and collected with
    # the service, not deducted from the principal at issue.
    default_premium = _default_premium(
        principal=principal,
        issued=issuer_record.issued,
        defaulted=issuer_record.defaulted,
        block=block,
    )
    if default_premium is None:
        return STATUS_FAILED

    if principal <= default_premium:
        return STATUS_FAILED

    bond_record = TreasuryBondRecord(
        issue_block=issue_block,
        bond_type=BondType.UNSECURED,
        face_value=principal,
        coupon=coupon,
        coupon_paid_until=issue_block,
        default_premium=default_premium,
        defaulted_blocks=0,
        holder=TREASURY_ADDRESS,
    )
    bond_record_head = bond_record.expr().hash()

    bonds_root_hash = issuer_record.bonds_root_hash or ZERO32
    bonds_trie = RadixTree(
        root_hash=None if bonds_root_hash == ZERO32 else bonds_root_hash,
        contact=block.contact,
        root_block=issuer_record.bonds_root_block,
    )
    if get_from_radix_tree(bonds_trie, node, transaction_hash) is not None:
        return STATUS_FAILED
    put_in_radix_tree(bonds_trie, node, transaction_hash, bond_record_head)
    bond_exprs, _ = resolve_inner_exprs(node, bond_record.expr(), contact=block.contact)

    updated_issuer_record = replace(
        issuer_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
        issued=issuer_record.issued + principal,
    )
    updated_issuer_record_head = updated_issuer_record.expr().hash()
    put_in_radix_tree(treasury_account.data, node, transaction.sender, updated_issuer_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    issuer_record_exprs, _ = resolve_inner_exprs(node, updated_issuer_record.expr(), contact=block.contact)

    # The treasury mints the principal: credit the issuer and debit nothing.
    # The chain's total_balance is a level and a mint moves it.
    sender_account.balance += principal

    block.statistics = (block.statistics or BlockStatistics()).with_bond(principal)

    _extend_pending_exprs(
        block, bond_exprs + _trie_exprs(bonds_trie) + issuer_record_exprs
    )
    return STATUS_SUCCESS


def handle_treasury_issue(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    transaction_hash: bytes,
    sender_account: Any,
    treasury_account: Any,
) -> int:
    if (
        transaction.recipient != TREASURY_ADDRESS
        or transaction.sender == TREASURY_ADDRESS
        or transaction.amount <= 0
        or treasury_account is None
    ):
        return STATUS_FAILED

    nodes = _data_nodes(transaction.data)
    if len(nodes) != 1:
        return STATUS_FAILED
    bond_type_node = nodes[0]
    if get_expr_builtin_tag(bond_type_node) != "int":
        return STATUS_FAILED
    try:
        bond_type = BondType(bond_type_node.value)
    except ValueError:
        return STATUS_FAILED
    request = TreasuryIssueRequest(bond_type=bond_type)

    if request.bond_type == BondType.SECURED:
        return _handle_secured_issue(
            node=node,
            block=block,
            transaction=transaction,
            transaction_hash=transaction_hash,
            sender_account=sender_account,
            treasury_account=treasury_account,
            request=request,
        )

    if request.bond_type == BondType.UNSECURED:
        return _handle_unsecured_issue(
            node=node,
            block=block,
            transaction=transaction,
            transaction_hash=transaction_hash,
            sender_account=sender_account,
            treasury_account=treasury_account,
            request=request,
        )

    return STATUS_FAILED
