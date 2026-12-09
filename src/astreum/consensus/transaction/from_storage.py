from __future__ import annotations

from typing import TYPE_CHECKING, Any

from astreum.expression import Expr, ZERO32, get_expr_tag, get_expr_builtin_tag, get_expr_value, resolve_inner_exprs, resolve_list_exprs
from astreum.storage.exprs import get_expr_list
from astreum.consensus.transaction.auth import (
    auth_program_address,
    parse_credential_sender,
    sender_id_from_cell,
)
from astreum.consensus.transaction.code import TransactionCode

if TYPE_CHECKING:
    from astreum.consensus.transaction.model import Transaction


def get_transaction_from_storage(
    node: Any,
    transaction_id: bytes,
    contact=None,
    block_hash=None,
) -> "Transaction":
    from astreum.consensus.transaction.model import Transaction as TxModel

    scope = {} if block_hash is None else {"block_hash": block_hash}
    header = get_expr_list(node, transaction_id, contact=contact, **scope)
    if header is None:
        raise ValueError("unable to load transaction from storage")
    if not get_expr_builtin_tag(header) == "link":
        raise ValueError("transaction header must be a Link")
    if header.tail is None or get_expr_builtin_tag(header.tail) != "symbol" or header.tail.value != "transaction":
        raise ValueError(
            f"invalid transaction type tag (got {header.tail!r})"
        )

    inner = header.head
    if inner is None or get_expr_builtin_tag(inner) != "link":
        raise ValueError("transaction inner header must be a Link")

    inner_nodes, missed = resolve_list_exprs(node, inner, contact=contact, **scope)
    if missed:
        raise ValueError(
            f"unable to resolve transaction header (missed={[h.hex()[:8] for h in missed]})"
        )
    if len(inner_nodes) != 2:
        raise ValueError(
            f"malformed transaction header length (got={len(inner_nodes)}, expected=2)"
        )

    body, sig = inner_nodes
    if not get_expr_builtin_tag(sig) == "bytes":
        raise ValueError("invalid transaction signature: expected Bytes")
    signature_bytes = sig.value
    if not get_expr_builtin_tag(body) == "link":
        raise ValueError("transaction body must be a Link chain")

    body_nodes, missed = resolve_list_exprs(node, body, contact=contact, **scope)
    if missed:
        raise ValueError(
            f"unable to resolve transaction body (missed={[h.hex()[:8] for h in missed]})"
        )
    if len(body_nodes) != 9:
        raise ValueError(
            f"malformed transaction body length (got={len(body_nodes)}, expected=9)"
        )

    (
        amount_node,
        chain_id_node,
        code_node,
        cost_limit_node,
        base_fee_node,
        counter_node,
        data_node,
        recipient_node,
        sender_node,
    ) = body_nodes

    if not get_expr_tag(amount_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for amount")
    if not get_expr_tag(chain_id_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for chain_id")
    if not get_expr_tag(code_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for code")
    if not get_expr_tag(cost_limit_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for cost_limit")
    if not get_expr_tag(base_fee_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for base_fee")
    if not get_expr_tag(counter_node, node, contact, block_hash) == "int":
        raise ValueError("expected Int for counter")
    if not get_expr_builtin_tag(recipient_node) == "bytes":
        raise ValueError("expected Bytes for recipient")

    auth_algo = None
    auth_algo_block = None
    auth_key = None
    wire_sender = None
    sender_id = sender_id_from_cell(sender_node)
    if sender_id is not None:
        # Id form: only the account id is carried. Its head names the
        # canonical credential expr by content hash; that expr is not in
        # the transaction tree.
        sender = sender_id
    else:
        # Credential form: the transaction carries the verifier ref and the
        # key, and the account id is derived from them.
        _, missed = resolve_inner_exprs(
            node, sender_node, contact=contact, **scope
        )
        if missed:
            raise ValueError("invalid sender credential")
        credential = parse_credential_sender(sender_node)
        if credential is None:
            raise ValueError("invalid sender credential")
        auth_algo, auth_algo_block, auth_key = credential
        sender = auth_program_address(auth_algo, auth_key)
        wire_sender = sender_node

    # The handlers read the data whole: a transaction fetched cell by cell has
    # children by hash, which are in the transaction's block. What cannot be
    # fetched stays a hash; the handler for its code fails the transaction.
    resolve_inner_exprs(node, data_node, contact=contact, **scope)

    tx = TxModel(
        chain_id=get_expr_value(chain_id_node, node, contact, block_hash),
        amount=get_expr_value(amount_node, node, contact, block_hash),
        code=TransactionCode(get_expr_value(code_node, node, contact, block_hash)),
        counter=get_expr_value(counter_node, node, contact, block_hash),
        cost_limit=get_expr_value(cost_limit_node, node, contact, block_hash),
        base_fee=get_expr_value(base_fee_node, node, contact, block_hash),
        data=data_node,
        recipient=recipient_node.value,
        sender=sender,
        sender_node=wire_sender,
        auth_algo=auth_algo,
        auth_algo_block=auth_algo_block,
        auth_key=auth_key,
        signature=signature_bytes,
        body_hash=body.hash(),
        expr_id=transaction_id,
        hash=transaction_id,
    )
    tx._expr = header
    return tx


def get_block_transaction_senders(
    node: Any, block: Any, *, contact=None
) -> set[bytes]:
    """Return the senders of the transactions whose cells *block* carries.

    The block storage-record walk treats a sender id as an opaque pointer, so
    the builder, the verifier and the record replay each need the same set.
    They derive it here from the same block: the in-memory transaction list
    when it is populated, else the hashes named by ``transactions_hash``.

    Args:
        node: The node to read storage through.
        block: The block whose expression is walked.
        contact: Optional relay endpoint for the fetches. Defaults to the
            block's own contact.

    Returns:
        The set of sender ids. Empty when the block has no transactions.
    """
    transactions = getattr(block, "transactions", None)
    if transactions:
        return {transaction.sender for transaction in transactions}

    transactions_hash = getattr(block, "transactions_hash", None)
    if not transactions_hash or transactions_hash == ZERO32:
        return set()

    if contact is None:
        contact = getattr(block, "contact", None)
    block_hash = getattr(block, "expr_id", None)
    if block_hash == ZERO32:
        block_hash = None

    root = get_expr_list(
        node, transactions_hash, contact=contact, block_hash=block_hash
    )
    if root is None:
        return set()

    senders: set[bytes] = set()
    current = root
    while current is not None and get_expr_builtin_tag(current) == "link":
        transaction_id = current.head_hash
        if transaction_id is None and current.head is not None:
            transaction_id = current.head.hash()
        if transaction_id is None or transaction_id == ZERO32:
            break
        transaction = get_transaction_from_storage(
            node, transaction_id, contact=contact, block_hash=block_hash
        )
        senders.add(transaction.sender)
        current = current.tail
    return senders
