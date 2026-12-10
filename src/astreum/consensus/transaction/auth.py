"""The auth gate: an account's verifier decides whether a transaction holds.

An account names its verifier by content hash (``auth_algo``) and the block
whose record holds it (``auth_algo_block``). The chain runs that verifier in
``auth`` mode with three values: the body hash, the proof, and the account's
key. The transaction holds only when the verifier returns exactly ``0x01``.
"""

from __future__ import annotations

from typing import Any, Optional

from astreum.consensus.constants import STORAGE_ADDRESS
from astreum.consensus.transaction.code import TransactionCode
from astreum.consensus.transaction.deferred import TransactionDeferred
from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH
from astreum.expression import (
    Expr,
    NIL,
    ZERO32,
    bytes_,
    get_expr_builtin_tag,
    link,
    resolve_inner_exprs,
)
from astreum.expression.expr import TAG_BYTE_DECODINGS
from astreum.expression.helpers import is_nil
from astreum.expression.refs import ref_expr, stored_ref_target
from astreum.machine import tokenize
from astreum.machine.environment import Env
from astreum.machine.main import Machine
from astreum.machine.parser import parse
from astreum.storage.exprs import get_expr


def _parse_one(text: str) -> Expr:
    """Parse one expression and reject trailing tokens."""
    expr, rest = parse(tokenize(text))
    if rest:
        raise ValueError(f"trailing tokens: {rest}")
    return expr


# The fixed ABI call: apply the definition named ``ed25519_auth`` to the three
# values on the stack. It is a convention of this module, not part of the hashed
# artifact.
ED25519_CALL = _parse_one("(ed25519_auth '(n m o) link 'dyn link apply)")


def _list_items(cell: Expr) -> list:
    """Return the items of a list cell, head first.

    Args:
        cell: The expression to read as a list.

    Returns:
        The items of the list, without the trailing nil.

    Raises:
        ValueError: If a cell of the list is malformed.
    """
    items: list = []
    node = cell
    while get_expr_builtin_tag(node) == "link":
        if node.head is None and node.tail is None:
            break
        if node.head is None or node.tail is None:
            raise ValueError("malformed list")
        items.append(node.head)
        node = node.tail
    return items


def credential_expr(auth_algo: bytes, auth_key: bytes) -> Expr:
    """Return the credential of an account: its algorithm and its key.

    Args:
        auth_algo: The verifier content hash.
        auth_key: The key material.

    Returns:
        ``link(bytes_(auth_algo), link(bytes_(auth_key), NIL))``.
    """
    return link(bytes_(auth_algo), link(bytes_(auth_key), NIL))


def auth_program_address(auth_algo: bytes, auth_key: bytes) -> bytes:
    """Return the address an account with this credential sits at.

    Args:
        auth_algo: The verifier content hash.
        auth_key: The key material.

    Returns:
        The hash of the credential expression.
    """
    return credential_expr(auth_algo, auth_key).hash()


def validator_account_address(public_key: bytes) -> bytes:
    """Return the account address of an Ed25519 validator key.

    Args:
        public_key: The 32-byte Ed25519 public key.

    Returns:
        The hash of the key's credential with the shipped verifier.
    """
    return auth_program_address(ED25519_AUTH_HASH, public_key)


def credential_sender(auth_ref: Expr, auth_key: bytes) -> Expr:
    """Return the wire sender cell for a first transaction.

    Args:
        auth_ref: The ``(auth_algo_block auth_algo ref)`` expression.
        auth_key: The key material.

    Returns:
        ``link(auth_ref, link(bytes_(auth_key), NIL))``.
    """
    return link(auth_ref, link(bytes_(auth_key), NIL))


def parse_credential_sender(
    cell: Expr,
    max_auth_key_bytes: Optional[int] = None,
) -> Optional[tuple[bytes, bytes, bytes]]:
    """Read a credential sender cell back to its credential.

    Args:
        cell: The candidate wire sender cell.
        max_auth_key_bytes: Reject a key longer than this when not None.

    Returns:
        ``(auth_algo, auth_algo_block, auth_key)``, or None when the cell
        holds no valid credential.
    """
    if cell is None or get_expr_builtin_tag(cell) != "link":
        return None
    tail = cell.tail
    if tail is None or get_expr_builtin_tag(tail) != "link":
        return None
    if is_nil(tail):
        return None
    key_leaf = tail.head
    if key_leaf is None or get_expr_builtin_tag(key_leaf) != "bytes":
        return None
    if not _is_empty_tail(tail.tail):
        return None
    if cell.head is None:
        return None
    target = stored_ref_target(cell.head)
    if target is None:
        return None
    auth_algo_block, auth_algo = target
    if len(auth_algo) != 32 or auth_algo == ZERO32:
        return None
    auth_key = key_leaf.value
    if not auth_key:
        return None
    if max_auth_key_bytes is not None and len(auth_key) > max_auth_key_bytes:
        return None
    return auth_algo, auth_algo_block, auth_key


def _is_empty_tail(cell: Optional[Expr]) -> bool:
    """Return True when *cell* is the empty list in any codebase form.

    An in-memory cell uses ``None``, the ``NIL`` singleton, or a link with no
    head and an empty tail hash. A link decoded from the wire names the empty
    list by hash only.

    Args:
        cell: The candidate list tail.

    Returns:
        True when the cell holds no items.
    """
    if cell is None or is_nil(cell):
        return True
    return (
        get_expr_builtin_tag(cell) == "link"
        and cell.head is None
        and cell.tail is None
        and cell.head_hash in (None, ZERO32)
        and cell.tail_hash in (None, ZERO32)
    )


def _sender_tail_is_empty(cell: Expr) -> bool:
    """Return True when the last cell of *cell* is the empty list.

    A tail that was not fetched yet names the empty list by the ``ZERO32``
    hash, so it counts as empty without a read.

    Args:
        cell: The wire sender cell.

    Returns:
        True when the cell's tail holds no items.
    """
    if cell.tail is not None:
        return _is_empty_tail(cell.tail)
    return cell.tail_hash in (None, ZERO32)


def sender_id_from_cell(cell: Optional[Expr]) -> Optional[bytes]:
    """Return the account id named by a wire sender cell.

    The wire sender is a union. An id pointer is ``Link(head_hash=id)`` with
    an empty tail. A credential is ``Link(auth_ref, Link(Bytes(key), NIL))``
    and has a non-empty tail. The cell shape decides, not the load state: an
    id pointer whose head was resolved in place is the same expression with
    the same hash, so its head's hash is the id.

    Args:
        cell: The candidate wire sender cell.

    Returns:
        The 32-byte account id, or None when the cell is not an id pointer.
    """
    if cell is None or get_expr_builtin_tag(cell) != "link":
        return None
    if not _sender_tail_is_empty(cell):
        return None
    digest = cell.head_hash
    if digest is not None and digest != ZERO32 and len(digest) == 32:
        return digest
    if cell.head is not None:
        digest = cell.head.hash()
        if digest != ZERO32 and len(digest) == 32:
            return digest
    return None


def _normalize_typed_cells(root: Expr) -> int:
    """Rewrite decoded typed cells to the parser's in-memory shape.

    A cell decoded from storage carries its payload in ``head`` as a bytes
    cell and leaves ``value`` unset. The parser builds the same cell with the
    Python value in ``value`` and no head. The hashes are equal either way.
    The auth machine compares values through ``value``, so the storage shape
    must be normalised before a program runs.

    Args:
        root: The resolved expression tree to rewrite in place.

    Returns:
        The number of cells rewritten.
    """
    seen: set[int] = set()
    stack = [root]
    changed = 0
    while stack:
        expr = stack.pop()
        if id(expr) in seen:
            continue
        seen.add(id(expr))
        if expr.base != "link":
            continue
        if expr.tail is not None and expr.tail.base == "symbol" and expr.value is None:
            decoder = TAG_BYTE_DECODINGS.get(expr.tail.value)
            if decoder is not None and expr.head is not None and expr.head.base == "bytes":
                try:
                    expr.value = decoder(expr.head.value)
                except Exception:
                    pass
                else:
                    expr.head = None
                    expr.head_hash = None
                    changed += 1
        if expr.head is not None:
            stack.append(expr.head)
        if expr.tail is not None:
            stack.append(expr.tail)
    return changed


def load_verifier(
    node: Any,
    block: Any,
    auth_algo: bytes,
    auth_algo_block: bytes,
) -> Optional[Expr]:
    """Resolve ``(auth_algo_block auth_algo ref)`` to the verifier expression.

    The root cell is fetched, every inner cell is resolved, and decoded typed
    cells are rewritten to the parser's shape. A shallow root binds no
    definitions, and a decoded number keeps its payload behind a hash, so both
    steps are needed before the auth machine can run the program.

    Args:
        node: The node to fetch from.
        block: The block being executed.
        auth_algo: The verifier content hash.
        auth_algo_block: The block whose record holds the verifier.

    Returns:
        The verifier expression, or None when the ref does not resolve or a
        cell below it cannot be read. A miss here does not say whose fault it
        is: the caller decides. A locator the chain supplied is read locally
        and deferred; a locator a transaction supplied is the sender's.
    """
    target = stored_ref_target(ref_expr(auth_algo_block, auth_algo))
    if target is None:
        return None
    block_id, expr_id = target
    if block_id == ZERO32:
        verifier = get_expr(node, expr_id, local=True)
        if verifier is None:
            verifier = get_expr(node, expr_id)
        scope = {}
    else:
        verifier = get_expr(node, expr_id, block_hash=block_id)
        scope = {"block_hash": block_id}
    if verifier is None:
        return None
    _, missed = resolve_inner_exprs(node, verifier, **scope)
    if missed:
        node.logger.debug(
            "Verifier read missed %d cell(s) (algo=%s)",
            len(missed),
            auth_algo.hex(),
        )
        return None
    _normalize_typed_cells(verifier)
    return verifier


def definition_env(verifier: Expr) -> Env:
    """Bind each ``(value name def)`` element of the verifier.

    The values are bound, never evaluated: a definition is a body with its
    parameters, and evaluating it here would run it.

    Args:
        verifier: The verifier expression: a list of definition cells.

    Returns:
        An environment holding one binding per definition.

    Raises:
        ValueError: If an element is not a definition, a name is not a symbol,
            or a name is bound twice.
    """
    env = Env()
    for element in _list_items(verifier):
        parts = _list_items(element)
        if len(parts) != 3:
            raise ValueError("verifier element is not a definition")
        value, name, marker = parts
        if get_expr_builtin_tag(marker) != "symbol" or marker.value != "def":
            raise ValueError("verifier element does not end in def")
        if get_expr_builtin_tag(name) != "symbol":
            raise ValueError("definition name is not a symbol")
        if env.get(name.value) is not None:
            raise ValueError(f"definition bound twice: {name.value}")
        env.put(name.value, value)
    return env


def run_verifier(
    machine: Machine,
    verifier: Expr,
    body_hash: bytes,
    proof: bytes,
    auth_key: bytes,
) -> Expr:
    """Run ``ed25519_auth`` with the three ABI values.

    Args:
        machine: An ``auth`` mode machine.
        verifier: The verifier expression.
        body_hash: The hash the proof signs.
        proof: The proof bytes.
        auth_key: The account's key material.

    Returns:
        The result expression of the run.
    """
    env = definition_env(verifier)
    run = link(
        bytes_(body_hash),
        link(bytes_(proof), link(bytes_(auth_key), ED25519_CALL)),
    )
    return machine.run(run, env)


def _is_claim(transaction: Any) -> bool:
    """Return True when the transaction is a storage claim.

    Args:
        transaction: The transaction to test.

    Returns:
        True when the code is a storage payment to the storage account.
    """
    return (
        transaction.code == TransactionCode.STORAGE_PAYMENT
        and transaction.recipient == STORAGE_ADDRESS
    )


def verify_transaction(node: Any, block: Any, transaction: Any) -> tuple:
    """Run the auth gate for one transaction.

    The checks run in the order the spec gives. The body hash is recomputed
    from the fields; a stored ``body_hash`` is never trusted.

    Args:
        node: The node to load accounts and the verifier from.
        block: The block that holds the account state.
        transaction: The transaction to authorize.

    Returns:
        ``(valid, auth_eval)``: whether the transaction holds, and the eval
        units the verifier run used.

    Raises:
        TransactionDeferred: The account's own verifier cannot be read on this
            node. That is not an outcome: no receipt is written, no fee is
            taken, and the caller retries.
    """
    account = block.accounts.get_account(transaction.sender, node)
    if account is None:
        if not _is_claim(transaction):
            return False, 0
        auth_algo = transaction.auth_algo
        auth_key = transaction.auth_key
        if auth_algo is None or auth_key is None:
            return False, 0
        if len(auth_algo) != 32 or auth_algo == ZERO32:
            return False, 0
        if auth_program_address(auth_algo, auth_key) != transaction.sender:
            return False, 0
        if transaction.cost_limit < 0:
            return False, 0
        auth_algo_block = transaction.auth_algo_block
    else:
        auth_algo = account.auth_algo
        auth_key = account.auth_key
        auth_algo_block = account.auth_algo_block
        if auth_algo == ZERO32 or len(auth_algo) != 32:
            return False, 0
        if auth_program_address(auth_algo, auth_key) != transaction.sender:
            return False, 0
        if transaction.cost_limit < 0:
            return False, 0
        if (
            not _is_claim(transaction)
            and account.balance
            < transaction.base_fee + transaction.amount + transaction.cost_limit
        ):
            return False, 0
    if auth_algo_block is None:
        return False, 0
    verifier = load_verifier(node, block, auth_algo, auth_algo_block)
    if verifier is None:
        if account is not None:
            # The locator came from chain state: the account committed to this
            # verifier in an earlier block. A miss is this node's, not the
            # sender's, so the transaction is retried, never charged.
            raise TransactionDeferred(
                f"account verifier {auth_algo.hex()} is not readable"
            )
        # The transaction named its own credential. A cell it names and this
        # node cannot fetch is the sender's fault, as for any other tx cell.
        return False, 0
    machine = Machine(
        node=node,
        mode="auth",
        meter_limit=min(transaction.cost_limit, node.config.max_auth_cost),
    )
    machine.tx = transaction
    machine.block = block
    try:
        result = run_verifier(
            machine,
            verifier,
            transaction.signing_hash(),
            transaction.signature or b"",
            auth_key,
        )
    except TransactionDeferred:
        raise
    except Exception:
        return False, machine.meter.eval
    valid = get_expr_builtin_tag(result) == "bytes" and result.value == b"\x01"
    return valid, machine.meter.eval
