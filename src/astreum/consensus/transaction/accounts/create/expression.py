from __future__ import annotations

from typing import Any, Optional

from astreum.consensus.account import create_account
from astreum.consensus.transaction.auth import auth_program_address, load_verifier
from astreum.expression import NIL, ZERO32, get_expr_builtin_tag, get_referenced_hash
from astreum.expression.helpers import is_nil
from astreum.expression.refs import stored_ref_target


def _data_items(data: Any) -> Optional[list]:
    """Return the data list items, or None when the data is malformed."""
    items: list = []
    node = data
    while get_expr_builtin_tag(node) == "link":
        if node.head is None and node.tail is None:
            break
        if node.head is None or node.tail is None:
            return None
        items.append(node.head)
        node = node.tail
    return items


def _create_keyless(
    node: Any,
    block: Any,
    transaction: Any,
    transaction_hash: bytes,
    code_node: Any,
) -> bool:
    """Create a code account with no credential.

    The address is the create transaction hash. The account has no verifier,
    no key, and no locator: its code is its only controller.

    Args:
        node: The node that holds the account state.
        block: The block that will hold the account.
        transaction: The create transaction.
        transaction_hash: The transaction hash. It addresses the account.
        code_node: The data cell that names the code expression.

    Returns:
        True when the account was created.
    """
    if get_expr_builtin_tag(code_node) != "link":
        return False
    code_hash = get_referenced_hash(code_node)
    if len(code_hash) != 32:
        return False
    address = transaction_hash
    if len(address) != 32:
        return False
    if block.accounts.get_account(address, node) is not None:
        return False

    block.accounts.set_account(
        address,
        create_account(
            balance=int(transaction.amount),
            counter=0,
            code_hash=code_hash,
            auth_key=None,
        ),
    )
    return True


def _create_with_credential(
    node: Any,
    block: Any,
    transaction: Any,
    items: list,
) -> bool:
    """Create an account addressed by its credential.

    Args:
        node: The node to load the verifier from.
        block: The block that will hold the account.
        transaction: The create transaction.
        items: The ``(auth_ref auth_key code_ref)`` data items.

    Returns:
        True when the account was created.
    """
    auth_ref, auth_key_node, code_node = items

    target = stored_ref_target(auth_ref)
    if target is None:
        return False
    auth_algo_block, auth_algo = target
    if len(auth_algo) != 32:
        return False

    if get_expr_builtin_tag(auth_key_node) != "bytes":
        return False
    auth_key = auth_key_node.value
    if len(auth_key) > node.config.max_auth_key_bytes:
        return False

    if auth_algo_block != ZERO32:
        from astreum.consensus.block.encoding.decode import get_block_from_storage

        try:
            origin = get_block_from_storage(node, auth_algo_block, load_bloom=False)
        except ValueError:
            return False
        if origin.height >= block.height:
            return False

    if load_verifier(node, block, auth_algo, auth_algo_block) is None:
        return False

    if is_nil(code_node):
        code_hash = ZERO32
    elif get_expr_builtin_tag(code_node) == "link":
        code_hash = get_referenced_hash(code_node)
    else:
        return False

    address = auth_program_address(auth_algo, auth_key)
    if block.accounts.get_account(address, node) is not None:
        return False

    block.accounts.set_account(
        address,
        create_account(
            balance=int(transaction.amount),
            counter=0,
            code_hash=code_hash,
            auth_algo=auth_algo,
            auth_algo_block=auth_algo_block,
            auth_key=auth_key,
        ),
    )
    return True


def handle_expression_account_create(
    node: Any,
    block: Any,
    transaction: Any,
    transaction_hash: bytes,
) -> bool:
    """Create an account from its code or from its credential.

    The data holds either ``(code_ref)`` for a keyless code account or
    ``(auth_ref auth_key code_ref)`` for a credential account.

    A keyless code account has no credential. Its address is the create
    transaction hash. Its code is its only controller.

    A credential account has its address equal to the hash of
    ``(auth_algo auth_key)``. Its verifier authorizes its transactions.

    Args:
        node: The node to load the verifier from.
        block: The block that will hold the account.
        transaction: The create transaction.
        transaction_hash: The transaction hash. It addresses a keyless
            account and does not address a credential account.

    Returns:
        True when the account was created.
    """
    if transaction.recipient != b"":
        return False

    items = _data_items(transaction.data)
    if items is None:
        return False
    if len(items) == 1:
        return _create_keyless(
            node, block, transaction, transaction_hash, items[0]
        )
    if len(items) != 3:
        return False
    return _create_with_credential(node, block, transaction, items)
