from __future__ import annotations

from dataclasses import replace
from typing import Any

from astreum.expression import resolve_inner_exprs
from astreum.expression import ZERO32
from astreum.storage.radix import RadixTree, put_in_radix_tree
from astreum.consensus.account import create_account
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.from_storage import get_transaction_from_storage
from astreum.consensus.transaction.treasury.record import (
    load_bond_record,
    load_user_record,
    BondType,
)
from astreum.consensus.transaction.treasury.utils import (
    _PendingNodes,
    _data_nodes,
    _overdue_blocks,
    _trie_exprs,
    _current_height,
)
from astreum.expression.helpers import get_expr_builtin_tag


# The claim data entry is the bond transaction hash.
TRANSACTION_ID_SIZE = 32


def handle_treasury_claim(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    transaction_hash: bytes,
) -> int:
    if (
        transaction.recipient != TREASURY_ADDRESS
        or transaction.sender == TREASURY_ADDRESS
        or transaction.amount != 0
    ):
        return STATUS_FAILED

    if get_expr_builtin_tag(transaction.data) != "link" or transaction.data.head is None:
        return STATUS_FAILED
    data_nodes = _data_nodes(transaction.data)
    data_head = data_nodes[0]
    if get_expr_builtin_tag(data_head) != "bytes":
        return STATUS_FAILED
    bond_transaction_id = data_head.value
    if len(bond_transaction_id) != TRANSACTION_ID_SIZE:
        return STATUS_FAILED

    issuer_tx = get_transaction_from_storage(node, bond_transaction_id, contact=block.contact)
    if issuer_tx is None:
        return STATUS_FAILED
    issuer = issuer_tx.sender

    treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
    if treasury_account is None:
        return STATUS_FAILED

    # Earlier transactions of this block may have written the record and the
    # bonds trie; their exprs are pending, not stored yet.
    lookup = _PendingNodes(node, block.pending_exprs)
    issuer_record = load_user_record(lookup, treasury_account.data, issuer, contact=block.contact)
    if issuer_record is None or issuer_record.bonds_root_hash == ZERO32:
        return STATUS_FAILED

    bonds_trie = RadixTree(
        root_hash=issuer_record.bonds_root_hash,
        contact=block.contact,
        root_block=issuer_record.bonds_root_block,
    )
    bond = load_bond_record(lookup, bonds_trie, bond_transaction_id, contact=block.contact)
    if bond is None or bond.coupon_paid_until == 0:
        return STATUS_FAILED

    current_height = _current_height(block)

    # An insured bond takes the holder-initiated insurance claim (Plan C,
    # Task 3). Initiation is permissionless: any sender may claim and pays the
    # claim's own fees, while the payout always goes to the bond's holder. The
    # missed service is simply PAID as new money, like a payout; nothing is
    # transferred from a treasury pot. The payout is the default event that
    # feeds the all-time rate, and the pointer advances to the current height.
    if bond.bond_type != BondType.SECURED:
        if bond.coupon <= 0:
            return STATUS_FAILED
        # A pointer below the creation block is malformed. The insured
        # default paths (coupon payment, redemption, claim netting) fail it closed rather
        # than mint an unbounded payout.
        if bond.coupon_paid_until < bond.issue_block:
            return STATUS_FAILED
        overdue_blocks = _overdue_blocks(bond=bond, current_height=current_height)
        payout = overdue_blocks * bond.coupon
        if payout <= 0:
            return STATUS_FAILED

        if bond.holder == TREASURY_ADDRESS:
            treasury_account.balance += payout
        else:
            owner_account = block.accounts.get_account(address=bond.holder, node=node)
            if owner_account is None:
                owner_account = create_account()
            owner_account.balance += payout
            block.accounts.set_account(bond.holder, owner_account)

        updated_bond = replace(
            bond,
            coupon_paid_until=current_height,
            defaulted_blocks=bond.defaulted_blocks + overdue_blocks,
        )
        updated_bond_head = updated_bond.expr().hash()
        put_in_radix_tree(bonds_trie, lookup, bond_transaction_id, updated_bond_head)
        bond_exprs, _ = resolve_inner_exprs(lookup, updated_bond.expr(), contact=block.contact)

        updated_issuer_record = replace(
            issuer_record,
            bonds_root_hash=bonds_trie.root_hash or ZERO32,
            bonds_root_block=bonds_trie.root_block,
            defaulted=issuer_record.defaulted + payout,
        )
        updated_issuer_record_head = updated_issuer_record.expr().hash()
        put_in_radix_tree(treasury_account.data, lookup, issuer, updated_issuer_record_head)
        treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
        issuer_record_exprs, _ = resolve_inner_exprs(lookup, updated_issuer_record.expr(), contact=block.contact)

        block.statistics = (
            block.statistics or BlockStatistics()
        ).with_defaulted(payout)

        pending_exprs = bond_exprs + _trie_exprs(bonds_trie) + issuer_record_exprs
        block.pending_exprs.extend(pending_exprs)
        block.accounts.set_account(TREASURY_ADDRESS, treasury_account)
        return STATUS_SUCCESS

    # Only the holder collects, and only from a bond the treasury does not own.
    if bond.holder == TREASURY_ADDRESS:
        return STATUS_FAILED
    if bond.holder != transaction.sender:
        return STATUS_FAILED

    # The plan limits a claim to a secured bond. Secured arrears are coupons,
    # not a default, so a claim writes nothing off.
    if bond.coupon <= 0:
        return STATUS_FAILED

    overdue_blocks = _overdue_blocks(bond=bond, current_height=current_height)
    payout = overdue_blocks * bond.coupon
    if payout <= 0:
        return STATUS_FAILED

    owner_account = block.accounts.get_account(address=bond.holder, node=node)
    if owner_account is None:
        return STATUS_FAILED

    if treasury_account.balance < payout:
        return STATUS_FAILED
    treasury_account.balance -= payout
    owner_account.balance += payout
    block.accounts.set_account(bond.holder, owner_account)

    updated_bond = replace(
        bond,
        coupon_paid_until=current_height,
    )
    updated_bond_head = updated_bond.expr().hash()
    put_in_radix_tree(bonds_trie, lookup, bond_transaction_id, updated_bond_head)
    bond_exprs, _ = resolve_inner_exprs(lookup, updated_bond.expr(), contact=block.contact)

    updated_issuer_record = replace(
        issuer_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
    )
    updated_issuer_record_head = updated_issuer_record.expr().hash()
    put_in_radix_tree(treasury_account.data, lookup, issuer, updated_issuer_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    issuer_record_exprs, _ = resolve_inner_exprs(lookup, updated_issuer_record.expr(), contact=block.contact)

    pending_exprs = bond_exprs + _trie_exprs(bonds_trie) + issuer_record_exprs
    block.pending_exprs.extend(pending_exprs)
    block.accounts.set_account(TREASURY_ADDRESS, treasury_account)

    return STATUS_SUCCESS
