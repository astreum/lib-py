"""A transaction the node cannot evaluate yet."""

from __future__ import annotations


class TransactionDeferred(Exception):
    """The node cannot read state the transaction names.

    A deferral is not an outcome. It means this node could not fetch a cell
    from hot storage, cold storage, or a peer, so it cannot compute the
    transaction's effect. The transaction must not enter a block: no
    receipt is written, no counter is consumed, and no fee is taken.

    A block builder puts the transaction back in its queue and tries it on a
    later pass. A verifier retries the block. The condition is local, so it
    must never decide the transaction's status or the block's validity.
    """
