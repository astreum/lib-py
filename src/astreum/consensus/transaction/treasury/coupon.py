from __future__ import annotations

from dataclasses import replace
from typing import Any

from astreum.expression import resolve_inner_exprs
from astreum.expression import ZERO32
from astreum.storage.radix import RadixTree, get_from_radix_tree, put_in_radix_tree
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.treasury.record import (
    load_bond_record,
    load_user_record,
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.consensus.transaction.treasury.utils import (
    _overdue_blocks,
    _trie_exprs,
    _current_height,
)
from astreum.expression.helpers import get_expr_builtin_tag


BOND_TRANSACTION_ID_SIZE = 32


def handle_treasury_coupon(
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
    if bond.coupon <= 0 or transaction.amount % bond.coupon != 0:
        return STATUS_FAILED
    if bond.coupon_paid_until < bond.issue_block:
        return STATUS_FAILED

    current_height = _current_height(block)
    blocks_paid = transaction.amount // bond.coupon

    # One interval premium per block of service settled, collected on top of
    # the payment and credited to the treasury as income. A secured bond is
    # not insured; a zero-fee bond collects nothing.
    premium = 0
    payer_account = None
    if bond.bond_type != BondType.SECURED and bond.default_premium > 0:
        premium = blocks_paid * bond.default_premium
        payer_account = block.accounts.get_account(
            address=transaction.sender, node=node
        )
        if payer_account is None or payer_account.balance < premium:
            return STATUS_FAILED

    # Unsecured arrears default and are never collected. Advancing the pointer
    # to ``current_height`` books every overdue block at that face value and
    # records the default. SECURED bonds have no default branch.
    coupon_paid_until = bond.coupon_paid_until
    defaulted_delta = 0
    defaulted_amount = 0
    if bond.bond_type == BondType.UNSECURED:
        defaulted_delta = _overdue_blocks(bond=bond, current_height=current_height)
        defaulted_amount = defaulted_delta * bond.coupon
        coupon_paid_until = max(coupon_paid_until, current_height)

    # A whole number of blocks is prepaid, so the pointer may pass
    # ``current_height`` and run ahead of the chain.
    coupon_paid_until += blocks_paid

    updated_bond = replace(
        bond,
        coupon_paid_until=coupon_paid_until,
        defaulted_blocks=bond.defaulted_blocks + defaulted_delta,
    )
    updated_bond_head = updated_bond.expr().hash()
    put_in_radix_tree(bonds_trie, node, bond_transaction_id, updated_bond_head)
    bond_exprs, _ = resolve_inner_exprs(node, updated_bond.expr(), contact=block.contact)

    # The whole payment is a coupon under the perpetual shape: it buys blocks,
    # not principal, and the plan credits it to ``total_coupons_paid``.
    updated_user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
        total_coupons_paid=user_record.total_coupons_paid + transaction.amount,
        defaulted=user_record.defaulted + defaulted_amount,
    )
    updated_user_record_head = updated_user_record.expr().hash()
    put_in_radix_tree(treasury_account.data, node, transaction.sender, updated_user_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32

    if bond.holder == TREASURY_ADDRESS:
        treasury_account.balance += transaction.amount
    else:
        owner_account = block.accounts.get_account(address=bond.holder, node=node)
        if owner_account is None:
            return STATUS_FAILED
        owner_account.balance += transaction.amount
        block.accounts.set_account(bond.holder, owner_account)

    if premium:
        payer_account.balance -= premium
        block.accounts.set_account(transaction.sender, payer_account)
        # Premiums are treasury income, like fees: no ledger, no fund.
        treasury_account.balance += premium

    user_record_exprs, _ = resolve_inner_exprs(node, updated_user_record.expr(), contact=block.contact)

    pending_exprs = bond_exprs + _trie_exprs(bonds_trie) + user_record_exprs

    if defaulted_amount:
        block.statistics = (
            block.statistics or BlockStatistics()
        ).with_defaulted(defaulted_amount)

    block.pending_exprs.extend(pending_exprs)
    block.accounts.set_account(TREASURY_ADDRESS, treasury_account)
    return STATUS_SUCCESS
