from __future__ import annotations

from dataclasses import replace
from typing import Any

from astreum.expression import resolve_inner_exprs
from astreum.expression import ZERO32
from astreum.storage.radix import RadixTree, get_from_radix_tree, put_in_radix_tree
from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.treasury.record import (
    load_bond_record,
    load_user_record,
    BondType,
    TreasuryUserRecord,
)
from astreum.consensus.transaction.treasury.utils import (
    _overdue_blocks,
    _trie_exprs,
    _current_height,
    bond_price,
)
from astreum.expression.helpers import get_expr_builtin_tag


BOND_TRANSACTION_ID_SIZE = 32


def _refund_excess(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    total_cost: int,
) -> bool:
    """Return the amount above *total_cost* to the sender.

    A redemption transfers the whole transaction amount to the treasury at
    settlement, so the handler returns the excess before it pays the bond.
    Every redemption path shares this refund.

    Args:
        node: Storage node used by the account cache.
        block: The block whose accounts receive the refund.
        transaction: The redemption transaction; the refund goes to its sender.
        total_cost: The price of the redemption.

    Returns:
        True when the refund is done or not needed, False when the sender
        account is missing. A False return fails the handler.
    """
    refund_to_sender = transaction.amount - total_cost
    if not refund_to_sender:
        return True
    sender_account = block.accounts.get_account(
        address=transaction.sender, node=node
    )
    if sender_account is None:
        return False
    sender_account.balance += refund_to_sender
    block.accounts.set_account(transaction.sender, sender_account)
    return True


def handle_treasury_redeem(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
) -> int:
    if (
        transaction.recipient != TREASURY_ADDRESS
        or transaction.sender == TREASURY_ADDRESS
        or transaction.amount <= 0
    ):
        return STATUS_FAILED

    treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
    if treasury_account is None:
        return STATUS_FAILED

    if get_expr_builtin_tag(transaction.data) != "link" or transaction.data.head is None:
        return STATUS_FAILED
    data_head = transaction.data.head
    if get_expr_builtin_tag(data_head) != "bytes":
        return STATUS_FAILED
    bond_transaction_id = data_head.value
    if len(bond_transaction_id) != BOND_TRANSACTION_ID_SIZE:
        return STATUS_FAILED

    user_record = load_user_record(node, treasury_account.data, transaction.sender, contact=block.contact)
    if user_record is None or user_record.bonds_root_hash == ZERO32:
        return STATUS_FAILED

    bonds_trie = RadixTree(
        root_hash=user_record.bonds_root_hash,
        contact=block.contact,
        root_block=user_record.bonds_root_block,
    )
    bond = load_bond_record(node, bonds_trie, bond_transaction_id, contact=block.contact)
    if bond is None or bond.coupon_paid_until == 0:
        return STATUS_FAILED
    if bond.coupon <= 0:
        return STATUS_FAILED
    if bond.coupon_paid_until < bond.issue_block:
        return STATUS_FAILED

    current_height = _current_height(block)
    overdue_blocks = _overdue_blocks(bond=bond, current_height=current_height)

    # Every bond type redeems at the price the buy path charges: the present
    # value of the stored payment stream at this block's discount rate.
    price = bond_price(
        coupon=bond.coupon,
        rate=calculate_rate_fraction(block),
    )
    if price is None or price <= 0:
        return STATUS_FAILED

    if bond.bond_type == BondType.CLAIM_COST:
        # The price is the bond's whole value: nothing of it remains owed,
        # so the redemption records no default on the arrears.
        total_cost = price
        defaulted_amount = 0
        defaulted_delta = 0
        coupon_delta = 0
    elif bond.bond_type == BondType.SECURED:
        # A secured bond pays its arrears at face value; they are coupons.
        catchup_amount = overdue_blocks * bond.coupon
        total_cost = price + catchup_amount
        defaulted_amount = 0
        defaulted_delta = 0
        coupon_delta = catchup_amount
    else:
        # An unsecured bond's arrears default and are never collected.
        total_cost = price
        defaulted_amount = overdue_blocks * bond.coupon
        defaulted_delta = overdue_blocks
        coupon_delta = 0

    if transaction.amount < total_cost:
        return STATUS_FAILED

    # Resolve the payee before any balance moves. The whole redemption cost goes
    # to the bond's holder: the buy path already paid them for the stream.
    if bond.holder == TREASURY_ADDRESS:
        payee_account = treasury_account
    else:
        payee_account = block.accounts.get_account(address=bond.holder, node=node)
        if payee_account is None:
            return STATUS_FAILED

    if not _refund_excess(
        node=node,
        block=block,
        transaction=transaction,
        total_cost=total_cost,
    ):
        return STATUS_FAILED

    payee_account.balance += total_cost
    if bond.holder != TREASURY_ADDRESS:
        block.accounts.set_account(bond.holder, payee_account)

    updated_bond = replace(
        bond,
        coupon_paid_until=0,
        defaulted_blocks=bond.defaulted_blocks + defaulted_delta,
    )
    updated_bond_head = updated_bond.expr().hash()
    put_in_radix_tree(bonds_trie, node, bond_transaction_id, updated_bond_head)
    bond_exprs, _ = resolve_inner_exprs(node, updated_bond.expr(), contact=block.contact)

    updated_user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
        total_coupons_paid=user_record.total_coupons_paid + coupon_delta,
        defaulted=user_record.defaulted + defaulted_amount,
    )
    updated_user_record_head = updated_user_record.expr().hash()
    put_in_radix_tree(treasury_account.data, node, transaction.sender, updated_user_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32

    user_record_exprs, _ = resolve_inner_exprs(node, updated_user_record.expr(), contact=block.contact)
    pending_exprs = bond_exprs + _trie_exprs(bonds_trie) + user_record_exprs

    if defaulted_amount:
        block.statistics = (
            block.statistics or BlockStatistics()
        ).with_defaulted(defaulted_amount)

    block.pending_exprs.extend(pending_exprs)
    block.accounts.set_account(TREASURY_ADDRESS, treasury_account)
    return STATUS_SUCCESS
