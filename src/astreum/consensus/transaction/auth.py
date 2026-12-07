"""The auth gate: an account's verifier decides whether a transaction holds.

An account names its verifier by content hash (``auth_algo``) and the block
whose record holds it (``auth_algo_block``). The chain runs that verifier in
``auth`` mode with three values: the body hash, the proof, and the account's
key. The transaction holds only when the verifier returns exactly ``0x01``.
"""

from __future__ import annotations

from typing import Any, Optional

from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH
from astreum.expression import Expr, NIL, ZERO32, bytes_, get_expr_builtin_tag, link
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


def load_verifier(
    node: Any,
    block: Any,
    auth_algo: bytes,
    auth_algo_block: bytes,
) -> Optional[Expr]:
    """Resolve ``(auth_algo_block auth_algo ref)`` to the verifier expression.

    The ref is read locally, then the cell is fetched. A ``ZERO32`` locator
    names the pre-genesis record: its cells are content addressed and every
    node holds them from genesis, so the read needs no block routing.

    Args:
        node: The node to fetch from.
        block: The block being executed.
        auth_algo: The verifier content hash.
        auth_algo_block: The block whose record holds the verifier.

    Returns:
        The verifier expression, or None when it does not resolve.
    """
    target = stored_ref_target(ref_expr(auth_algo_block, auth_algo))
    if target is None:
        return None
    block_id, expr_id = target
    if block_id == ZERO32:
        resolved = get_expr(node, expr_id, local=True)
        if resolved is None:
            resolved = get_expr(node, expr_id)
        return resolved
    return get_expr(node, expr_id, block_hash=block_id)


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
    """
    account = block.accounts.get_account(transaction.sender, node)
    if account is None:
        return False, 0
    if account.auth_algo == ZERO32 or len(account.auth_algo) != 32:
        return False, 0
    if auth_program_address(account.auth_algo, account.auth_key) != transaction.sender:
        return False, 0
    if transaction.cost_limit < 0:
        return False, 0
    if account.balance < transaction.base_fee + transaction.amount + transaction.cost_limit:
        return False, 0
    verifier = load_verifier(node, block, account.auth_algo, account.auth_algo_block)
    if verifier is None:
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
            account.auth_key,
        )
    except Exception:
        return False, machine.meter.eval
    valid = get_expr_builtin_tag(result) == "bytes" and result.value == b"\x01"
    return valid, machine.meter.eval
