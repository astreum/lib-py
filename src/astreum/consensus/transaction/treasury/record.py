from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Optional

from astreum.expression import Expr, NIL, resolve_list_exprs, link, int_, bytes_, get_expr_tag, get_expr_builtin_tag, get_expr_value
from astreum.expression import ZERO32
from astreum.expression.refs import pointer_item
from astreum.consensus.account.model import ROOT_POINTER_SHAPE
from astreum.expression.shape import HOLD, INT, pair
from astreum.storage.exprs import get_expr_list
from astreum.storage.pointers import read_field
from astreum.storage.radix import get_from_radix_tree_with_block
from astreum.consensus.constants import TREASURY_ADDRESS



ISSUE_REQUEST_VERSION = 1
ISSUE_REQUEST_SIZE = 2


# The record of an account in the treasury data trie: balance, bonds root,
# total coupons paid, issued, defaulted. A record of no more than these five
# fields is the whole shape; the chain restarts, so no older shape decodes.
USER_RECORD_SHAPE = pair(
    INT,
    pair(
        ROOT_POINTER_SHAPE,
        pair(INT, pair(INT, pair(INT, HOLD))),
    ),
)


class BondType(IntEnum):
    SECURED = 0
    UNSECURED = 1
    CLAIM_COST = 2


def _root_item(root_hash: bytes, block: Optional[bytes]) -> Expr:
    """Create a root item expression.

    Args:
        root_hash: The root hash.
        block: Optional block identifier.

    Returns:
        A link expression.
    """
    if root_hash == ZERO32:
        return Expr("link", head_hash=ZERO32)
    return pointer_item(root_hash, block)


@dataclass
class TreasuryUserRecord:
    """Per-account state stored in the treasury account's data trie.

    Keyed by the account's own address.

    Attributes:
        balance: Staked ASTR balance backing this account's secured bonds.
        bonds_root_hash: Root hash of a `RadixTree` of this account's
            bonds of every type, keyed by the transaction hash that created
            each one. `ZERO32` if empty.
        total_coupons_paid: Cumulative coupons paid across this account's
            bonds, including the bond service collected when a claim's
            payout is netted at settlement.
        issued: Cumulative unsecured principal (`face_value`) this
            account has issued, across all its unsecured bonds. Feeds the
            insurance rate `p` (see `treasury/issue.py`).
        defaulted: Cumulative amount permanently written off across this
            account's own unsecured bonds, as an issuer. Never reversed.
            Feeds `p`.
    """

    balance: int = 0
    bonds_root_hash: bytes = ZERO32
    total_coupons_paid: int = 0
    issued: int = 0
    defaulted: int = 0
    # The block whose record holds the bonds trie root's cell, when it is
    # older than the block writing this record: the root is written as a
    # stored ref.
    bonds_root_block: Optional[bytes] = field(default=None, compare=False)
    _expr: Optional[Expr] = field(default=None, init=False, repr=False, compare=False)

    def to_expr(self) -> Expr:
        """Build (without caching) this record's canonical `Expr` encoding.

        Args:
            None.

        Returns:
            A `link`-list `Expr` of the record's fields in storage order.
        """
        if self._expr is not None:
            return self._expr
        detail: Expr = link(int_(self.defaulted), NIL)
        detail = link(int_(self.issued), detail)
        detail = link(int_(self.total_coupons_paid), detail)
        detail = link(_root_item(self.bonds_root_hash, self.bonds_root_block), detail)
        detail = link(int_(self.balance), detail)
        return detail

    def expr(self) -> Expr:
        """Return this record's `Expr` encoding, computing and caching it on first use.

        Args:
            None.

        Returns:
            The cached (or freshly built) `Expr` from `to_expr`.
        """
        if self._expr is not None:
            return self._expr
        self._expr = self.to_expr()
        return self._expr

    @classmethod
    def from_storage(
        cls, node: Any, head_hash: bytes, contact=None, block_hash=None
    ) -> TreasuryUserRecord | None:
        """Decode a `TreasuryUserRecord` from its stored `Expr` encoding.

        Args:
            node: Storage node used to resolve any hash-only sub-exprs.
            head_hash: The 32-byte hash of the record's `link`-list head, as
                produced by `to_expr`/`expr`.
            contact: The node contact used to resolve hash-only sub-exprs,
                or `None` to use the node's default contact.
            block_hash: The block whose record holds the record's cells. Its
                provider is asked for them, and a trie root held by a plain
                hash is in it. A root written as a stored ref names its own.

        Returns:
            The decoded `TreasuryUserRecord`, or `None` if *head_hash* is
            empty/`ZERO32`, unresolvable, or doesn't decode to exactly five
            fields. The chain restarts, so no older shape is decoded.
        """
        if not head_hash or head_hash == ZERO32:
            return None
        scope = {} if block_hash is None else {"block_hash": block_hash}
        header = get_expr_list(node, head_hash, contact=contact, **scope)
        if header is None or not get_expr_builtin_tag(header) == "link":
            return None
        nodes, missed = resolve_list_exprs(node, header, contact=contact, **scope)
        if missed:
            return None
        if len(nodes) != 5:
            return None
        fields = []
        blocks: dict[int, Optional[bytes]] = {}
        for i, n in enumerate(nodes):
            if i == 1:  # the bonds trie root
                root = read_field(node, n, block_hash, contact)
                if root is None:
                    return None
                fields.append(root[0])
                blocks[i] = root[1] if root[0] != ZERO32 else None
                continue
            tag = get_expr_tag(n, node, contact, block_hash)
            if tag == "int":
                fields.append(get_expr_value(n, node, contact, block_hash))
            else:
                return None
        if len(fields) != 5:
            return None
        return cls(
            bonds_root_block=blocks.get(1),
            balance=fields[0],
            bonds_root_hash=fields[1],
            total_coupons_paid=fields[2],
            issued=fields[3],
            defaulted=fields[4],
        )


def load_from_tree(cls: Any, node: Any, tree: Any, key: bytes, contact=None):
    """Load the record of type *cls* stored at *key* in *tree*.

    Args:
        cls: The class to load.
        node: The node.
        tree: The tree to read from.
        key: The key to look up.
        contact: Optional contact.

    Returns:
        The loaded record or None.
    """
    head, block = get_from_radix_tree_with_block(tree, node, key)
    return cls.from_storage(node, head or ZERO32, contact=contact, block_hash=block)


def load_user_record(
    node: Any, tree: Any, key: bytes, contact=None
) -> TreasuryUserRecord | None:
    """Return the `TreasuryUserRecord` stored at *key* in *tree*.

    The tree is the treasury account's data trie. Read from the block that holds it.
    """
    return load_from_tree(TreasuryUserRecord, node, tree, key, contact)


def load_bond_record(
    node: Any, tree: Any, key: bytes, contact=None
) -> TreasuryBondRecord | None:
    """The `TreasuryBondRecord` stored at *key* in a bonds trie."""
    return load_from_tree(TreasuryBondRecord, node, tree, key, contact)


@dataclass(frozen=True)
class TreasuryIssueRequest:
    """A perpetual issue request.

    The request carries only the bond type. The face value is
    ``transaction.amount``. There is no interval and no count.

    Attributes:
        bond_type: `SECURED` or `UNSECURED`. `CLAIM_COST` exists in
            `BondType` but is written only by the chain at claim apply, and
            the issue handler rejects it.
    """

    bond_type: BondType


@dataclass
class TreasuryBondRecord:
    """A perpetual treasury bond record.

    The bond has no fixed term or payment count. It carries a per-block
    ``coupon`` and tracks how far it is paid through with
    ``coupon_paid_until``.

    Attributes:
        issue_block: Block at which the bond was issued.
        bond_type: `SECURED`, `UNSECURED`, or `CLAIM_COST`.
        face_value: Principal ``L`` the bond is written for. The
            secured handler disburses it; an unsecured principal is minted;
            a claim-cost principal is the financed storage fee. No discount
            applies to the perpetual shape.
        coupon: The coupon owed per block.
        coupon_paid_until: Last block through which the bond is paid.
            Equal to ``issue_block`` at issue and ``0``
            once the bond is redeemed.
        default_premium: The measured premium this bond pays per block
            of settled service. `0` for `SECURED` bonds; priced by the smoothed
            estimator at issue for `UNSECURED` and `CLAIM_COST` bonds.
        missed_coupons: Cumulative count of overdue blocks written off on
            this bond. Always `0` for `SECURED` bonds, which have no
            write-off path.
        holder: Current bond holder (32-byte address). The Treasury initially.
            Bought bonds are transferred to the buyer.
    """

    issue_block: int
    bond_type: BondType
    face_value: int
    coupon: int
    coupon_paid_until: int
    default_premium: int = 0
    missed_coupons: int = 0
    holder: bytes = TREASURY_ADDRESS
    _expr: Optional[Expr] = field(default=None, init=False, repr=False, compare=False)

    def to_expr(self) -> Expr:
        """Convert bond record to expression.

        Args:
            None.

        Returns:
            The expression representation, with the eight fields in the
            order of the Data Model.
        """
        if self._expr is not None:
            return self._expr
        detail: Expr = link(bytes_(self.holder), NIL)
        detail = link(int_(self.missed_coupons), detail)
        detail = link(int_(self.default_premium), detail)
        detail = link(int_(self.coupon_paid_until), detail)
        detail = link(int_(self.coupon), detail)
        detail = link(int_(self.face_value), detail)
        detail = link(int_(int(self.bond_type)), detail)
        detail = link(int_(self.issue_block), detail)
        return detail

    def expr(self) -> Expr:
        """Get cached expression or compute it.

        Args:
            None.

        Returns:
            The expression representation.
        """
        if self._expr is not None:
            return self._expr
        self._expr = self.to_expr()
        return self._expr

    @classmethod
    def from_storage(
        cls, node: Any, head_hash: bytes, contact=None, block_hash=None
    ) -> TreasuryBondRecord | None:
        """Decode a `TreasuryBondRecord` from its stored `Expr` encoding.

        Args:
            node: Storage node used to resolve any hash-only sub-exprs.
            head_hash: The 32-byte hash of the record's `link`-list head, as
                produced by `to_expr`/`expr`.
            contact: The node contact used to resolve hash-only sub-exprs,
                or `None` to use the node's default contact.
            block_hash: The block whose record holds the record's cells.

        Returns:
            The decoded `TreasuryBondRecord`, or `None` if *head_hash* is
            empty/`ZERO32`, unresolvable, or does not decode to exactly
            eight fields. The chain restarts, so no older shape is decoded.
        """
        if not head_hash or head_hash == ZERO32:
            return None
        scope = {} if block_hash is None else {"block_hash": block_hash}
        header = get_expr_list(node, head_hash, contact=contact, **scope)
        if header is None or not get_expr_builtin_tag(header) == "link":
            return None
        nodes, missed = resolve_list_exprs(node, header, contact=contact, **scope)
        if missed:
            return None
        if len(nodes) != 8:
            return None
        int_fields: list[int] = []
        holder = TREASURY_ADDRESS
        for i, n in enumerate(nodes):
            if i == 7:
                if get_expr_builtin_tag(n) != "bytes":
                    return None
                holder = n.value
                continue
            if get_expr_tag(n, node, contact, block_hash) == "int":
                int_fields.append(get_expr_value(n, node, contact, block_hash))
            else:
                return None
        if len(int_fields) != 7:
            return None
        try:
            bond_type = BondType(int_fields[1])
        except ValueError:
            return None
        return cls(
            issue_block=int_fields[0],
            bond_type=bond_type,
            face_value=int_fields[2],
            coupon=int_fields[3],
            coupon_paid_until=int_fields[4],
            default_premium=int_fields[5],
            missed_coupons=int_fields[6],
            holder=holder,
        )


def encode_issue_request(request: TreasuryIssueRequest) -> bytes:
    """Encode a perpetual issue request.

    The payload is ``[version, bond_type]``. The principal is a transaction
    field, so the request carries no interval or count.

    Args:
        request: The issue request.

    Returns:
        The two-byte encoded request.

    Raises:
        ValueError: If ``request.bond_type`` is not a `BondType` member.
    """
    try:
        bond_type = BondType(request.bond_type)
    except ValueError as exc:
        raise ValueError("bond_type must be SECURED, UNSECURED, or CLAIM_COST") from exc
    return bytes([ISSUE_REQUEST_VERSION, int(bond_type)])


def decode_issue_request(payload: bytes) -> TreasuryIssueRequest | None:
    """Decode a perpetual issue request.

    Args:
        payload: The payload bytes.

    Returns:
        The issue request or None if the payload is the wrong size, the
        version differs, or the bond type is unknown.
    """
    payload_bytes = payload
    if len(payload_bytes) != ISSUE_REQUEST_SIZE:
        return None
    if payload_bytes[0] != ISSUE_REQUEST_VERSION:
        return None

    try:
        bond_type = BondType(payload_bytes[1])
    except ValueError:
        return None

    return TreasuryIssueRequest(bond_type=bond_type)
