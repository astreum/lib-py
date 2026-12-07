"""The shipped Ed25519 verifier, read from ``ed25519.aex``.

The ``.aex`` file is the canonical runtime source. It holds the definition
cells only. The entry point ``ed25519_auth`` is an ABI convention: it is not a
cell of the artifact and it is not part of the hash.

The definitions are parsed once at import and are never evaluated. The auth
machine binds each one into an environment and calls ``ed25519_auth``.
"""

from __future__ import annotations

import pkgutil

from astreum.expression import Expr, exprs_to_linked_expr, get_expr_builtin_tag
from astreum.machine.parser import parse
from astreum.machine.tokenizer import tokenize

PACKAGE = "astreum.consensus.verification"
SCRIPT_NAME = "ed25519.aex"


def _chain_items(cell: Expr) -> list:
    """Return the items of a list cell, head first.

    Args:
        cell: The expression to read as a list.

    Returns:
        The items of the list, without the trailing nil.

    Raises:
        ValueError: If the cell is a malformed list.
    """
    items: list = []
    node = cell
    while get_expr_builtin_tag(node) == "link":
        if node.head is None and node.tail is None:
            break
        if node.head is None or node.tail is None:
            raise ValueError("verifier script holds a malformed list")
        items.append(node.head)
        node = node.tail
    return items


def _parse_definitions(text: str) -> list:
    """Parse every ``(value name def)`` form in *text*.

    Args:
        text: The script source.

    Returns:
        One parsed expression per definition, in file order.

    Raises:
        ValueError: If the script is empty or holds a form that is not a
            definition.
    """
    remaining = tokenize(text)
    cells: list = []
    while remaining:
        cell, remaining = parse(remaining)
        items = _chain_items(cell)
        if (
            len(items) != 3
            or get_expr_builtin_tag(items[2]) != "symbol"
            or items[2].value != "def"
        ):
            raise ValueError("verifier script holds a form that is not a definition")
        cells.append(cell)
    if not cells:
        raise ValueError("verifier script holds no definitions")
    return cells


def _children(cell: Expr) -> list:
    """Return the loaded children of *cell*, head before tail."""
    if get_expr_builtin_tag(cell) != "link":
        return []
    return [child for child in (cell.head, cell.tail) if child is not None]


ED25519_SCRIPT_TEXT = pkgutil.get_data(PACKAGE, SCRIPT_NAME).decode("utf-8")
ED25519_SCRIPT_CELLS = _parse_definitions(ED25519_SCRIPT_TEXT)
ED25519_VERIFIER = exprs_to_linked_expr(ED25519_SCRIPT_CELLS)
ED25519_AUTH_HASH = ED25519_VERIFIER.hash()


def ed25519_verifier_cells() -> list:
    """Return one expression per distinct cell below the verifier root.

    The walk is depth-first, head before tail, and skips the root. This is the
    slot order a record of the verifier uses.

    Args:
        None.

    Returns:
        The distinct cells below :data:`ED25519_VERIFIER`, root excluded.
    """
    cells: list = []
    seen = {ED25519_VERIFIER.hash()}
    stack = list(reversed(_children(ED25519_VERIFIER)))
    while stack:
        cell = stack.pop()
        cell_hash = cell.hash()
        if cell_hash in seen:
            continue
        seen.add(cell_hash)
        cells.append(cell)
        stack.extend(reversed(_children(cell)))
    return cells
