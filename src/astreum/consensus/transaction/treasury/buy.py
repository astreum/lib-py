from __future__ import annotations

from dataclasses import replace
from typing import Any

from astreum.expression import resolve_inner_exprs
from astreum.expression import ZERO32
from astreum.storage.radix import RadixTree, put_in_radix_tree
from astreum.consensus.block.rate import calculate_rate_fraction
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.models.receipt import STATUS_FAILED, STATUS_SUCCESS
from astreum.consensus.transaction.model import Transaction
from astreum.consensus.transaction.from_storage import get_transaction_from_storage
from astreum.consensus.transaction.treasury.record import (
    load_bond_record,
    load_user_record,
)
from astreum.consensus.transaction.treasury.utils import _trie_exprs, bond_price
from astreum.expression.helpers import get_expr_builtin_tag


BOND_TRANSACTION_ID_SIZE = 32


def handle_treasury_buy(
    *,
    node: Any,
    block: object,
    transaction: Transaction,
    transaction_hash: bytes,
) -> int:
    if (
        transaction.recipient != TREASURY_ADDRESS
        or transaction.sender == TREASURY_ADDRESS
        or transaction.amount <= 0
    ):
        return STATUS_FAILED

    if get_expr_builtin_tag(transaction.data) != "link" or transaction.data.head is None:
        return STATUS_FAILED
    data_head = transaction.data.head
    if get_expr_builtin_tag(data_head) != "bytes":
        return STATUS_FAILED
    bond_transaction_id = data_head.value
    if len(bond_transaction_id) != BOND_TRANSACTION_ID_SIZE:
        return STATUS_FAILED

    issuer_tx = get_transaction_from_storage(node, bond_transaction_id, contact=block.contact)
    if issuer_tx is None:
        return STATUS_FAILED
    issuer = issuer_tx.sender

    treasury_account = block.accounts.get_account(address=TREASURY_ADDRESS, node=node)
    if treasury_account is None:
        return STATUS_FAILED

    issuer_record = load_user_record(node, treasury_account.data, issuer, contact=block.contact)
    if issuer_record is None or issuer_record.bonds_root_hash == ZERO32:
        return STATUS_FAILED

    bonds_trie = RadixTree(
        root_hash=issuer_record.bonds_root_hash,
        contact=block.contact,
        root_block=issuer_record.bonds_root_block,
    )
    bond = load_bond_record(node, bonds_trie, bond_transaction_id, contact=block.contact)
    if bond is None or bond.coupon_paid_until == 0:
        return STATUS_FAILED

    if bond.holder == transaction.sender:
        return STATUS_FAILED

    price = bond_price(
        coupon=bond.coupon,
        rate=calculate_rate_fraction(block),
    )
    if price is None or price <= 0 or transaction.amount < price:
        return STATUS_FAILED

    buyer_account = block.accounts.get_account(address=transaction.sender, node=node)
    if buyer_account is None or buyer_account.balance < price:
        return STATUS_FAILED

    # Resolve the payee before any balance moves. A missing holder account is a
    # failure, and it must leave the buyer's balance untouched.
    if bond.holder == TREASURY_ADDRESS:
        payee_account = treasury_account
    else:
        payee_account = block.accounts.get_account(address=bond.holder, node=node)
        if payee_account is None:
            return STATUS_FAILED

    # ``TREASURY_BUY`` has no core transfer (``apply`` sets its transfer to
    # zero), so the handler moves the money. The buyer pays the price; the
    # plan's refund is the ``transaction.amount - price`` excess, which never
    # leaves the buyer's account.
    buyer_account.balance -= price
    block.accounts.set_account(transaction.sender, buyer_account)

    payee_account.balance += price
    block.accounts.set_account(bond.holder, payee_account)

    updated_bond = replace(bond, holder=transaction.sender)
    updated_bond_head = updated_bond.expr().hash()
    put_in_radix_tree(bonds_trie, node, bond_transaction_id, updated_bond_head)
    bond_exprs, _ = resolve_inner_exprs(node, updated_bond.expr(), contact=block.contact)

    updated_issuer_record = replace(
        issuer_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
    )
    updated_issuer_record_head = updated_issuer_record.expr().hash()
    put_in_radix_tree(treasury_account.data, node, issuer, updated_issuer_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    issuer_record_exprs, _ = resolve_inner_exprs(node, updated_issuer_record.expr(), contact=block.contact)

    pending_exprs = bond_exprs + _trie_exprs(bonds_trie) + issuer_record_exprs
    block.pending_exprs.extend(pending_exprs)
    block.accounts.set_account(TREASURY_ADDRESS, treasury_account)

    return STATUS_SUCCESS
