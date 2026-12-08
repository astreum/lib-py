from __future__ import annotations

from dataclasses import replace
from typing import Any

from astreum.expression import Expr, resolve_inner_exprs
from astreum.expression import ZERO32
from astreum.storage.radix import RadixTree, get_all_from_radix_tree_with_blocks, get_from_radix_tree, put_in_radix_tree
from astreum.consensus.account import create_account
from astreum.consensus.constants import TREASURY_ADDRESS
from astreum.consensus.transaction.treasury.record import (
    load_bond_record,
    load_user_record,
    BondType,
    TreasuryBondRecord,
    TreasuryUserRecord,
)
from astreum.consensus.transaction.treasury.utils import (
    _PendingNodes,
    _overdue_blocks,
    _trie_exprs,
)


def load_user_bond(
    *,
    node: Any,
    treasury_account: Any,
    issuer: bytes,
    bond_transaction_id: bytes,
    contact=None,
) -> TreasuryBondRecord | None:
    """Load one bond from an issuer's treasury user record.

    Every bond type, including `CLAIM_COST`, is stored in the same bonds
    trie, keyed by the transaction that created it.

    Args:
        node: Storage node used to resolve trie and expr data.
        treasury_account: The `TREASURY_ADDRESS` account. Its ``data`` trie
            holds the issuer's `TreasuryUserRecord`.
        issuer: The issuer's 32-byte address.
        bond_transaction_id: The bond's trie key.
        contact: Optional node contact for hash-only reads.

    Returns:
        The bond, or None if the issuer has no record, has no bonds, or
        the key is absent.
    """
    user_record = load_user_record(
        node, treasury_account.data, issuer, contact=contact
    )
    if user_record is None or user_record.bonds_root_hash == ZERO32:
        return None
    bonds_trie = RadixTree(
        root_hash=user_record.bonds_root_hash,
        contact=contact,
        root_block=user_record.bonds_root_block,
    )
    return load_bond_record(node, bonds_trie, bond_transaction_id, contact=contact)


def load_user_bonds(
    *,
    node: Any,
    treasury_account: Any,
    issuer: bytes,
    user_record: TreasuryUserRecord | None = None,
    contact=None,
) -> list[tuple[bytes, TreasuryBondRecord]]:
    """Load every bond in an issuer's treasury user record.

    Every bond type lives in the same bonds trie, keyed by the transaction
    that created it, so one enumeration covers `SECURED`, `UNSECURED`, and
    `CLAIM_COST` bonds.

    Args:
        node: Storage node used to resolve trie and expr data.
        treasury_account: The `TREASURY_ADDRESS` account. Its ``data`` trie
            holds the issuer's `TreasuryUserRecord`.
        issuer: The issuer's 32-byte address.
        user_record: The issuer's current record, or None to load it from
            the treasury data trie.
        contact: Optional node contact for hash-only reads.

    Returns:
        ``(bond_transaction_id, bond)`` pairs, empty if the issuer has no
        record, has no bonds, or a bond cannot be decoded.
    """
    if user_record is None:
        user_record = load_user_record(
            node, treasury_account.data, issuer, contact=contact
        )
    if user_record is None or user_record.bonds_root_hash == ZERO32:
        return []
    bonds_trie = RadixTree(
        root_hash=user_record.bonds_root_hash,
        contact=contact,
        root_block=user_record.bonds_root_block,
    )
    bonds: list[tuple[bytes, TreasuryBondRecord]] = []
    for bond_transaction_id, (bond_head, bond_block) in (
        get_all_from_radix_tree_with_blocks(bonds_trie, node).items()
    ):
        bond = TreasuryBondRecord.from_storage(
            node, bond_head, contact=contact, block_hash=bond_block
        )
        if bond is not None:
            bonds.append((bond_transaction_id, bond))
    return bonds


def write_user_bond(
    *,
    node: Any,
    treasury_account: Any,
    issuer: bytes,
    user_record: TreasuryUserRecord | None,
    bond_transaction_id: bytes,
    bond: TreasuryBondRecord,
    pending_exprs: list[Expr],
    contact=None,
) -> TreasuryUserRecord | None:
    """Store one bond in an issuer's treasury user record.

    The bond goes into the issuer's bonds trie, keyed by
    *bond_transaction_id* like every other bond. The user record's bonds
    root is updated and written back to the treasury data trie.

    Args:
        node: Storage node used to resolve and persist trie/expr data.
        treasury_account: The `TREASURY_ADDRESS` account. Its ``data`` trie
            receives the updated user record.
        issuer: The issuer's 32-byte address.
        user_record: The issuer's current user record, or None to load it
            from the treasury data trie. A default record is created only
            when storage has none.
        bond_transaction_id: The bond's trie key.
        bond: The bond record to store.
        pending_exprs: Pending expressions to extend with the bond, the
            bonds trie nodes, and the updated user record. They are also read
            back, so a record written by an earlier transaction of the same
            block is visible.
        contact: Optional node contact for hash-only reads.

    Returns:
        The updated user record, or None if the key already exists.
    """
    # Earlier transactions of this block may have written the record and the
    # bonds trie; their exprs are pending, not stored yet.
    lookup = _PendingNodes(node, pending_exprs)
    if user_record is None:
        user_record = load_user_record(
            lookup, treasury_account.data, issuer, contact=contact
        )
    if user_record is None:
        user_record = TreasuryUserRecord()
    bonds_root_hash = user_record.bonds_root_hash or ZERO32
    bonds_trie = RadixTree(
        root_hash=None if bonds_root_hash == ZERO32 else bonds_root_hash,
        contact=contact,
        root_block=user_record.bonds_root_block,
    )
    if get_from_radix_tree(bonds_trie, lookup, bond_transaction_id) is not None:
        return None

    bond_expr = bond.expr()
    put_in_radix_tree(bonds_trie, lookup, bond_transaction_id, bond_expr.hash())
    updated_user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
    )
    put_in_radix_tree(
        treasury_account.data,
        lookup,
        issuer,
        updated_user_record.expr().hash(),
    )
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32

    trie_exprs = _trie_exprs(bonds_trie)
    # The new record names the new bonds root, whose nodes are pending only.
    resolved = _PendingNodes(node, list(pending_exprs) + trie_exprs + [bond_expr])
    bond_exprs, _ = resolve_inner_exprs(resolved, bond_expr, contact=contact)
    user_record_exprs, _ = resolve_inner_exprs(
        resolved, updated_user_record.expr(), contact=contact
    )
    pending_exprs.extend(bond_exprs + trie_exprs + user_record_exprs)
    return updated_user_record


def settle_claim_payout(
    *,
    node: Any,
    block: Any,
    accounts: Any,
    treasury_account: Any,
    issuer: bytes,
    payout: int,
) -> int:
    """Net a claim payout against every accrued bond service of the issuer.

    Sums ``overdue_blocks * coupon`` over every open bond in the
    issuer's bonds trie, using the canonical ``coupon_paid_until``
    convention. When the payout covers the total, every holder receives its
    bond's service, every settled bond's ``coupon_paid_until`` advances to the
    current height, and the sender keeps the remainder. An insured bond also
    pays one ``default_premium`` per settled block, taken from the
    payout after the service and credited to the treasury as income; the holder
    still receives the whole service. When the payout does not cover the
    service and the premiums, nothing is settled and no holder is paid: the
    sender keeps the whole payout, and the accrued service stays owed on the
    bonds for the holder to collect later.

    A prepaid bond (``coupon_paid_until`` above the current height) has no
    accrued service and keeps its pointer. A redeemed bond
    (``coupon_paid_until == 0``) is not settled. A bond whose pointer is below
    its ``issue_block`` is malformed and is skipped, like the coupon payment
    handlers' defensive guard.

    Args:
        node: Storage node used to resolve and persist trie/expr data.
        block: The block whose height, contact, and pending exprs apply.
        accounts: The block's accounts cache. Owner balances are credited
            through it so supply tracking sees the movement.
        treasury_account: The `TREASURY_ADDRESS` account. Its ``data`` trie
            holds the issuer's `TreasuryUserRecord`; its balance receives
            the premium income.
        issuer: The issuer's 32-byte address.
        payout: The claim's gross payout ``R``.

    Returns:
        The amount to credit to the sender: ``payout - service - premiums``
        when the payout covers both, possibly ``0``; otherwise the whole
        ``payout``.
    """
    current_height = int(block.height)
    # Earlier transactions of this block may have written the bonds without
    # flushing their exprs; read them from the pending list first.
    lookup = _PendingNodes(node, block.pending_exprs)
    user_record = load_user_record(
        lookup, treasury_account.data, issuer, contact=block.contact
    )
    if user_record is None or user_record.bonds_root_hash == ZERO32:
        return payout

    overdue_bonds: list[tuple[bytes, TreasuryBondRecord, int, int]] = []
    service_total = 0
    premium_total = 0
    for bond_transaction_id, bond in load_user_bonds(
        node=lookup,
        treasury_account=treasury_account,
        issuer=issuer,
        user_record=user_record,
        contact=block.contact,
    ):
        if bond.coupon_paid_until <= 0 or bond.coupon <= 0:
            continue
        if bond.coupon_paid_until < bond.issue_block:
            continue
        overdue_blocks = _overdue_blocks(
            bond=bond, current_height=current_height
        )
        if overdue_blocks <= 0:
            continue
        service = overdue_blocks * bond.coupon
        premium = (
            overdue_blocks * bond.default_premium
            if bond.bond_type != BondType.SECURED
            else 0
        )
        overdue_bonds.append((bond_transaction_id, bond, service, premium))
        service_total += service
        premium_total += premium

    if service_total == 0:
        return payout
    if payout < service_total + premium_total:
        # The payout is the provider's own money: it keeps the whole payout.
        # Nothing is settled, so every pointer stays and the accrued service
        # and premium remain owed on the bonds, to be collected later.
        return payout

    bonds_trie = RadixTree(
        root_hash=user_record.bonds_root_hash,
        contact=block.contact,
        root_block=user_record.bonds_root_block,
    )
    bond_exprs: list[Expr] = []
    for bond_transaction_id, bond, service, _premium in overdue_bonds:
        updated_bond = replace(bond, coupon_paid_until=current_height)
        put_in_radix_tree(
            bonds_trie, lookup, bond_transaction_id, updated_bond.expr().hash()
        )
        resolved_bond, _ = resolve_inner_exprs(
            lookup, updated_bond.expr(), contact=block.contact
        )
        bond_exprs.extend(resolved_bond)

        if bond.holder == TREASURY_ADDRESS:
            treasury_account.balance += service
        else:
            owner_account = accounts.get_account(bond.holder, node)
            if owner_account is None:
                owner_account = create_account()
            owner_account.balance += service
            accounts.set_account(bond.holder, owner_account)

    updated_user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
        total_coupons_paid=user_record.total_coupons_paid + service_total,
    )
    put_in_radix_tree(
        treasury_account.data,
        lookup,
        issuer,
        updated_user_record.expr().hash(),
    )
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    # The premium rides with the service: the holder keeps the whole service
    # and the treasury takes one interval premium per settled block from the
    # payout as income. There is no fund.
    if premium_total:
        treasury_account.balance += premium_total
    accounts.set_account(TREASURY_ADDRESS, treasury_account)

    trie_exprs = _trie_exprs(bonds_trie)
    # The new record names the new bonds root, whose nodes and bonds are
    # pending only.
    resolved = _PendingNodes(node, list(block.pending_exprs) + trie_exprs + bond_exprs)
    user_record_exprs, _ = resolve_inner_exprs(
        resolved, updated_user_record.expr(), contact=block.contact
    )
    block.pending_exprs.extend(bond_exprs + trie_exprs + user_record_exprs)
    return payout - service_total - premium_total


def _apply_treasury_coupon_payment(
    *,
    node: Any,
    pending_exprs: list[Expr],
    treasury_account: Any,
    accounts: Any,
    issuer: bytes,
    bonds_trie: RadixTree,
    user_record: TreasuryUserRecord,
    bond_transaction_id: bytes,
    bond: TreasuryBondRecord,
    amount: int,
) -> TreasuryUserRecord | None:
    """Apply one whole-block payment to an open perpetual bond.

    The pointer moves by ``amount // coupon`` blocks, exactly as in
    ``TREASURY_COUPON``. The stake-return path only feeds `SECURED` bonds, so
    there is no write-off branch here.

    Args:
        node: Storage node used to resolve and persist trie/expr data.
        pending_exprs: Pending expressions to extend.
        treasury_account: The `TREASURY_ADDRESS` account.
        accounts: The block's accounts cache.
        issuer: The issuer's 32-byte address.
        bonds_trie: The issuer's bonds trie.
        user_record: The issuer's treasury user record.
        bond_transaction_id: The bond's trie key.
        bond: The open bond record.
        amount: The value to settle, a whole multiple of ``coupon``.

    Returns:
        The updated user record, or None if the payment cannot apply.
    """
    if amount <= 0 or bond.coupon <= 0:
        return None
    if bond.coupon_paid_until == 0:
        return None
    if amount % bond.coupon != 0:
        return None
    if bond.coupon_paid_until < bond.issue_block:
        return None

    blocks_paid = amount // bond.coupon
    coupon_paid_until = bond.coupon_paid_until + blocks_paid

    if bond.holder == TREASURY_ADDRESS:
        treasury_account.balance += amount
    else:
        owner_account = accounts.get_account(bond.holder, node)
        if owner_account is None:
            return None
        owner_account.balance += amount
        accounts.set_account(bond.holder, owner_account)

    updated_bond = replace(bond, coupon_paid_until=coupon_paid_until)
    updated_bond_head = updated_bond.expr().hash()
    put_in_radix_tree(bonds_trie, node, bond_transaction_id, updated_bond_head)
    bond_exprs, _ = resolve_inner_exprs(node, updated_bond.expr(), contact=accounts.contact)

    updated_user_record = replace(
        user_record,
        bonds_root_hash=bonds_trie.root_hash or ZERO32,
        bonds_root_block=bonds_trie.root_block,
        total_coupons_paid=user_record.total_coupons_paid + amount,
    )
    updated_user_record_head = updated_user_record.expr().hash()

    put_in_radix_tree(treasury_account.data, node, issuer, updated_user_record_head)
    treasury_account.data_hash = treasury_account.data.root_hash or ZERO32
    user_record_exprs, _ = resolve_inner_exprs(node, updated_user_record.expr(), contact=accounts.contact)
    pending_exprs.extend(
        bond_exprs + _trie_exprs(bonds_trie) + user_record_exprs
    )
    return updated_user_record


def apply_treasury_coupon_payments_from_stake_return(
    *,
    node: Any,
    accounts: Any,
    issuer: bytes,
    amount: int,
) -> bool:
    """Apply stake-return value to active bonds, leaving any remainder staked."""
    if amount <= 0:
        return False

    treasury_account = accounts.get_account(TREASURY_ADDRESS, node)
    if treasury_account is None:
        return False

    user_record = load_user_record(node, treasury_account.data, issuer, contact=accounts.contact)
    if user_record is None or user_record.balance < amount:
        return False
    if user_record.bonds_root_hash == ZERO32:
        return True

    bonds_trie = RadixTree(
        root_hash=user_record.bonds_root_hash,
        contact=accounts.contact,
        root_block=user_record.bonds_root_block,
    )
    active_bonds: list[tuple[int, bytes, TreasuryBondRecord]] = []
    for bond_transaction_id, (bond_record_head, bond_block) in get_all_from_radix_tree_with_blocks(
        bonds_trie, node
    ).items():
        bond = TreasuryBondRecord.from_storage(
            node, bond_record_head, contact=accounts.contact, block_hash=bond_block
        )
        if (
            bond is None
            or bond.bond_type != BondType.SECURED
            or bond.coupon_paid_until == 0
        ):
            continue
        active_bonds.append(
            (bond.coupon_paid_until, bond_transaction_id, bond)
        )

    if not active_bonds:
        return True

    available_amount = amount
    applied_amount = 0
    current_user_record = user_record
    ordered_bonds = [
        (bond_transaction_id, bond)
        for _, bond_transaction_id, bond in sorted(active_bonds)
    ]
    while available_amount > 0 and ordered_bonds:
        applied_this_pass = False
        next_pass_bonds: list[tuple[bytes, TreasuryBondRecord]] = []
        for bond_transaction_id, bond in ordered_bonds:
            if bond.coupon <= 0:
                continue
            if available_amount < bond.coupon:
                next_pass_bonds.append((bond_transaction_id, bond))
                continue

            next_balance = current_user_record.balance - bond.coupon
            if next_balance < 0:
                return False

            updated_user_record = _apply_treasury_coupon_payment(
                node=node,
                pending_exprs=accounts.pending_exprs,
                treasury_account=treasury_account,
                accounts=accounts,
                issuer=issuer,
                bonds_trie=bonds_trie,
                user_record=replace(current_user_record, balance=next_balance),
                bond_transaction_id=bond_transaction_id,
                bond=bond,
                amount=bond.coupon,
            )
            if updated_user_record is None:
                return False

            current_user_record = updated_user_record
            available_amount -= bond.coupon
            applied_amount += bond.coupon
            applied_this_pass = True

            # Each applied payment settles exactly one block.
            next_pass_bonds.append(
                (
                    bond_transaction_id,
                    replace(bond, coupon_paid_until=bond.coupon_paid_until + 1),
                )
            )

        if not applied_this_pass:
            break
        ordered_bonds = next_pass_bonds

    if applied_amount == 0:
        return True

    accounts.set_account(TREASURY_ADDRESS, treasury_account)
    return True
