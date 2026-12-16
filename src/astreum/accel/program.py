"""Compiled expression program representation.

A compiled program holds the entry ops, the block compiled for each
definition, and the source expression the ops came from.
"""

from dataclasses import dataclass, field
from typing import Dict, Optional

from astreum.expression import Expr


@dataclass
class CompiledProgram:
    """A compiled expression program.

    Attributes:
        entry_ops: The IR ops of the entry expression, which run on an
            empty stack.
        blocks: The compiled blocks, keyed by definition name or by the
            synthetic name of a compiled closure/fold body.
        source: The source expression the ops came from: the expression
            for ``compile_expr``, or the verifier for ``compile_verifier``.
    """

    entry_ops: list
    blocks: Dict[str, list] = field(default_factory=dict)
    source: Optional[Expr] = None
