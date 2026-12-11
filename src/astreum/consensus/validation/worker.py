from __future__ import annotations

import time
from queue import Empty
from typing import Any, Callable

from astreum.consensus.account import create_account
from astreum.consensus.models.statistics import BlockStatistics
from astreum.consensus.block.reward import fee_income, validator_reward
from astreum.expression import link_list_to_expr, resolve_inner_exprs, resolve_list_exprs
from astreum.storage.exprs import put_expr_in_hot_storage
from astreum.storage.cold import put_expr_in_cold_storage
from astreum.consensus.models.accounts import compute_total_balance
from astreum.consensus.models.block import Block
from astreum.consensus.block.create import create_block
from astreum.consensus.block.difficulty import calculate_block_difficulty
from astreum.consensus.block.nonce import generate_block_nonce
from astreum.consensus.block.encoding.decode import (
    get_block_from_storage,
    get_previous_block_hash_local,
)
from astreum.consensus.transaction import (
    Transaction,
    TransactionCode,
    apply_transaction_obj,
)
from astreum.consensus.transaction.deferred import TransactionDeferred
from astreum.consensus.transaction.from_storage import get_block_transaction_senders
from astreum.consensus.transaction.auth import verify_transaction
from astreum.consensus.transaction.storage.initial import block_scope
from astreum.consensus.transaction.storage.payment import _parse_header
from astreum.consensus.account.model import ACCOUNT_SHAPE
from astreum.consensus.block.verify.transactions import _fetch_new_nodes
from astreum.consensus.transaction.storage.difficulty import next_storage_difficulty
from astreum.consensus.transaction.storage.model import (
    STORAGE_RECORD_SHAPE,
    storage_record_to_expr,
)
from astreum.consensus.transaction.storage.initial import (
    UnresolvedRecordExpr,
    generate_initial_storage_record,
)
from astreum.storage.radix import get_radix_node_expr, put_in_radix_tree
from astreum.storage.records import put_record_in_cold_storage
from astreum.consensus.constants import STORAGE_ADDRESS, TREASURY_ADDRESS
from astreum.consensus.validation.validator import (
    current_validator,
    estimate_build_seconds,
    next_block_time,
)
from astreum.consensus.validation.ads import flush_ads, queue_ads
from astreum.consensus.validation.peers import validator_peers
from astreum.consensus.block.holders import block_holder, get_ping_holder
from astreum.consensus.block.message import encode_block_message
from astreum.expression import Expr, ZERO32
from astreum.communication.models.message import Message, MessageTopic
from astreum.communication.models.ping import Ping
from astreum.communication.difficulty import message_difficulty
from astreum.communication.outgoing_queue import enqueue_outgoing
from astreum.storage.cold import put_expr_in_cold_storage
from astreum.crypto.bloom_tree import BloomTree
from astreum.consensus.models.accounts import extract_accounts_exprs
from astreum.crypto.bloom_search import make_search_variants, ERA_SIZE



def _store_block_cells(
    node: Any, block_expr: Expr, pending_exprs: list[Expr]
) -> int:
    """Persist a new block's cells and return how many writes failed.

    Args:
        node: The node whose cold store receives the cells.
        block_expr: The encoded block expression.
        pending_exprs: The expressions the block includes.

    Returns:
        The number of cells that were not stored.
    """
    if not node.config.cold_storage_path:
        return 0
    failed = 0
    if not put_expr_in_cold_storage(node, block_expr):
        failed += 1
    for pending_expr in pending_exprs:
        if not put_expr_in_cold_storage(node, pending_expr):
            failed += 1
    return failed


def _transaction_shape_ok(transaction: Any) -> bool:
    """Check the parts of a transaction the queue can check without state.

    Args:
        transaction: The transaction to check.

    Returns:
        True when the proof and the sender have their fixed sizes and the
        base fee is at least 1.
    """
    signature = transaction.signature
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
        return False
    if (
        not isinstance(transaction.sender, (bytes, bytearray))
        or len(transaction.sender) != 32
    ):
        return False
    return transaction.base_fee >= 1


def _next_signed_transaction(node: Any) -> Transaction:
    """Take the next transaction with a well-formed proof from the queue.

    A transaction whose proof or sender has the wrong size, or whose base fee
    is below 1, is dropped. The proof itself needs block state, so the block
    verifier and the block producer are the ones that check it.

    Args:
        node: The node that holds the transaction queue.

    Returns:
        The next well-formed transaction.

    Raises:
        queue.Empty: If the queue holds no well-formed transaction.
    """
    while True:
        transaction = node._validation_transaction_queue.get_nowait()
        if not _transaction_shape_ok(transaction):
            node.logger.debug("Dropped queued transaction: invalid shape")
            continue
        return transaction


def _drain_pending_transactions(
    node: Any, block: Any = None
) -> list[Transaction]:
    """Take every valid queued transaction, highest base fee first.

    The sort is stable, so equal bids keep arrival order. A transaction that
    does not fit the node's block caps goes back to the queue.

    Args:
        node: The node that holds the transaction queue.
        block: The block being built, or None when there is none. It gives the
            claim count a scope to read the payload.

    Returns:
        The valid transactions, highest base fee first.
    """
    pending: list[Transaction] = []
    while True:
        try:
            pending.append(_next_signed_transaction(node))
        except Empty:
            break
    pending.sort(key=lambda tx: -tx.base_fee)
    return _select_pending(node, block, pending)


def _label(transaction: Any) -> str:
    """Return a short transaction name for a log line.

    Args:
        transaction: The transaction to name.

    Returns:
        The hex hash, or ``unknown`` when the transaction has no hash yet.
    """
    tx_hash = getattr(transaction, "hash", None)
    if isinstance(tx_hash, (bytes, bytearray)):
        return tx_hash.hex()
    return "unknown"


def _transaction_claim_count(node: Any, block: Any, transaction: Transaction) -> int:
    """Return how many storage claims a transaction carries.

    Every other code carries no claims. A claims list this node cannot read
    raises ``TransactionDeferred``, so the producer can hold the transaction
    instead of paying for its auth run.

    Args:
        node: The node that resolves the payload cells.
        block: The block being built, or None when there is none.
        transaction: The transaction to inspect.

    Returns:
        The number of claim items in the payload.

    Raises:
        TransactionDeferred: A claim cell is not resolvable on this node.
    """
    if (
        block is None
        or transaction.code != TransactionCode.STORAGE_PAYMENT
        or transaction.recipient != STORAGE_ADDRESS
    ):
        return 0
    header = _parse_header(transaction.data, node, block)
    if header is None:
        return 0
    _prepay_blocks, claims_head = header
    claims, missed = resolve_list_exprs(
        node,
        claims_head,
        contact=getattr(block, "contact", None),
        block_hash=block_scope(block),
    )
    if missed:
        raise TransactionDeferred(f"claim list has {len(missed)} unresolved cell(s)")
    return len(claims)


def _select_pending(
    node: Any, block: Any, pending: list[Transaction]
) -> list[Transaction]:
    """Take the highest bids that fit the block's transaction and claim caps.

    Transactions that do not fit go back to the queue in their sorted order,
    except one whose claims exceed the whole block budget: it can never be
    included, so it is dropped with a warning.

    Args:
        node: The node that holds the caps and the queue.
        block: The block being built, or None when there is none.
        pending: The drained transactions, highest base fee first.

    Returns:
        The transactions to apply.
    """
    tx_limit = node.config.max_tx_per_block
    claim_limit = node.config.max_storage_proofs_per_block
    if not tx_limit and not claim_limit:
        return pending
    chosen: list[Transaction] = []
    held: list[Transaction] = []
    claims_used = 0
    for transaction in pending:
        if tx_limit and len(chosen) >= tx_limit:
            held.append(transaction)
            continue
        if not claim_limit:
            chosen.append(transaction)
            continue
        try:
            claims = _transaction_claim_count(node, block, transaction)
        except TransactionDeferred as exc:
            node.logger.info("Transaction %s deferred: %s", _label(transaction), exc)
            held.append(transaction)
            continue
        if claims > claim_limit:
            node.logger.warning(
                "Dropped queued transaction %s: %d claim(s) exceed the block limit of %d",
                _label(transaction),
                claims,
                claim_limit,
            )
            continue
        if claims_used + claims > claim_limit:
            held.append(transaction)
            continue
        chosen.append(transaction)
        claims_used += claims
    for transaction in held:
        node._validation_transaction_queue.put(transaction)
    return chosen


def _apply_pending_transactions(
    node: Any, block: Any, pending: list[Transaction]
) -> None:
    """Apply the drained transactions in order.

    A transaction whose account verifier does not return 0x01 is dropped
    without effects. On NotImplementedError, the current transaction and the
    unapplied tail go back to the queue, in order. On TransactionDeferred,
    the node could not read a cell the transaction names: the transaction is
    put back and retried on a later pass, with no receipt and no fee.

    Args:
        node: The node that holds the queue.
        block: The block being built.
        pending: The drained transactions, highest base fee first.

    Returns:
        None
    """
    for index, current_tx in enumerate(pending):
        try:
            valid, auth_eval = verify_transaction(node, block, current_tx)
            if not valid:
                node.logger.debug(
                    "Dropped queued transaction: authorization failed",
                )
                continue
            apply_transaction_obj(node, block, current_tx, auth_eval=auth_eval)
        except TransactionDeferred as exc:
            node.logger.info(
                "Transaction %s deferred: %s", current_tx.hash.hex(), exc
            )
            for rest in pending[index:]:
                node._validation_transaction_queue.put(rest)
            time.sleep(0.5)
            break
        except NotImplementedError:
            tx_hex = current_tx.hash
            node.logger.warning("Transaction %s unsupported; re-queued", tx_hex)
            for rest in pending[index:]:
                node._validation_transaction_queue.put(rest)
            time.sleep(0.5)
            break
        except Exception:
            tx_hex = current_tx.hash
            node.logger.exception("Failed applying transaction %s", tx_hex)

def included_transaction_exprs(node: Any, transactions: list) -> list:
    """Every expr of the given transactions' trees, each once.

    The trees are fully linked in memory, so nothing is fetched. Transactions
    that cannot be collected are logged and skipped.

    Args:
        node: The node.
        transactions: List of transactions.

    Returns:
        List of all expressions from transactions.
    """
    collected: list = []
    seen: set[bytes] = set()
    for tx in transactions:
        try:
            tx_exprs, missed = resolve_inner_exprs(node, tx.expr())
        except Exception:
            node.logger.exception("Unable to collect exprs for transaction %s", tx.hash)
            continue
        # The sender id is an opaque pointer; its head is not in the tree.
        if [expr_hash for expr_hash in missed if expr_hash != tx.sender]:
            node.logger.warning(
                "Transaction %s has unresolved exprs; peers may not be able to fetch it",
                tx.hash,
            )
        for expr in tx_exprs:
            h = expr.hash()
            if h in seen:
                continue
            seen.add(h)
            collected.append(expr)
    return collected


def _walk_back(node: Any, failed_hash: bytes, last_good_head: bytes | None) -> bytes | None:
    """Move the head off a block whose state cannot be loaded.

    The new head is the parent of the failed block when the header is in
    local storage. Otherwise it is ``last_good_head``. Nothing changes when
    the failed block is genesis, when no earlier block is known, or when
    the head is no longer the failed block.

    Args:
        node: The node.
        failed_hash: The head hash that failed to load.
        last_good_head: The last head that loaded, or None.

    Returns:
        The new head hash, or None when the head did not change.
    """
    new_head = get_previous_block_hash_local(node, failed_hash)
    if new_head is None:
        new_head = last_good_head
    if new_head is None or new_head == ZERO32 or new_head == failed_hash:
        return None
    with node.latest_block_lock:
        if node.latest_block_hash != failed_hash:
            return None
        node.latest_block_hash = new_head
        node.latest_block = None
    return new_head


def _announce_block(node: Any, block: Block) -> None:
    """Send the new block's header to every validator (``BLOCK``).

    The block's other exprs exist only on this node until a later block
    commits them. The announcement carries this node's contact so the
    receivers fetch them from here. The validators relay it to each other,
    because the next validator is picked at random by stake and may not be
    connected to us.

    Args:
        node: The node announcing.
        block: The block to announce.

    Returns: None
    """
    try:
        from astreum.consensus.block.encoding.expr import get_block_expr
        from astreum.storage.exprs.network import build_provider_payload

        payload = encode_block_message(build_provider_payload(node), get_block_expr(block))
    except Exception as exc:
        node.logger.error("Unable to build BLOCK announcement for block #%s: %s", block.height, exc)
        return

    sent = 0
    for validator in validator_peers(node).values():
        try:
            message = Message(
                topic=MessageTopic.BLOCK,
                content=payload,
                sender_public_key_bytes=node.storage_public_key_bytes,
            )
            message.encrypt(validator.shared_key_bytes)
            if enqueue_outgoing(
                node,
                validator.address,
                message=message,
                difficulty=validator.difficulty,
            ):
                sent += 1
        except Exception as exc:
            node.logger.debug("BLOCK announcement to %s failed: %s", validator.address, exc)
    node.logger.debug("Announced block #%s to %d validators", block.height, sent)


def _block_is_unadoptable(block: Any, now: float, max_stale: int) -> bool:
    """Return True when peers would refuse this block for its age.

    A fork whose timestamp is older than the adoption window is skipped, so a
    block past that point cannot be adopted by anyone. Until then it still
    can, even when its slot has already passed.

    Args:
        block: The block just built.
        now: The current time in seconds.
        max_stale: The age peers tolerate in seconds, or a negative value to
            disable the check.

    Returns:
        True when the block is too old to propagate.
    """
    if max_stale < 0:
        return False
    return now > (block.timestamp + max_stale)


def make_validation_worker(
    node: Any,
) -> Callable[[], None]:
    """Build the validation worker bound to the given node."""

    def _validation_worker() -> None:
        """The validation worker loop.

        Args:
            None.

        Returns: None
        """
        node.logger.info("Validation worker started")
        stop = node._validation_stop_event

        def _award_validator_reward(block: Block, reward_amount: int) -> None:
            """Award a reward to the validator.

            Args:
                block: The block.
                reward_amount: The reward amount.

            Returns: None
            """
            if reward_amount <= 0:
                return
            accounts = block.accounts
            validator_address = block.validator_address
            if accounts is None or not validator_address:
                node.logger.debug(
                    "Skipping validator reward; accounts snapshot or address missing"
                )
                return
            try:
                validator_account = accounts.get_account(
                    address=validator_address, node=node
                )
            except Exception:
                node.logger.exception("Unable to load validator account for reward")
                return
            if validator_account is None:
                validator_account = create_account()
            validator_account.balance += reward_amount
            accounts.set_account(validator_address, validator_account)

        def step_back(failed_hash: bytes, last_good: bytes | None) -> None:
            """Walk back from a head whose state cannot be loaded, and log it."""
            stepped_to = _walk_back(node, failed_hash, last_good)
            if stepped_to is not None:
                node.logger.warning(
                    "Head %s cannot be loaded; walked back to %s",
                    failed_hash.hex(),
                    stepped_to.hex(),
                )

        # The last head whose state loaded. The walk-back falls to it when the
        # header of a failed head is not in local storage.
        last_good_head = node.latest_block_hash

        while not stop.is_set():
            try:
                flush_ads(node)
            except Exception:
                node.logger.exception("Unable to advertise committed records")

            validation_address = node.config.validation_address

            if not validation_address:
                node.logger.debug("Validation address unavailable; sleeping")
                time.sleep(0.5)
                continue

            latest_block_hash = node.latest_block_hash
            if latest_block_hash is None:
                node.logger.warning("Missing latest_block_hash; retrying")
                time.sleep(0.5)
                continue

            node.logger.debug(
                "Querying current validator for block %s",
                latest_block_hash,
            )

            if last_good_head is None:
                last_good_head = latest_block_hash

            try:
                # The newest block is uncommitted; its state is on the validator
                # that announced it (None when we built it or it is committed).
                head_holder = block_holder(node, latest_block_hash)
                previous_block = get_block_from_storage(
                    astreum_node=node, block_hash=latest_block_hash, contact=head_holder
                )
                # The draw reads the accounts trie of the head next. Fetch what
                # is new in the head in rounds of batched requests, not one
                # request per expr.
                _fetch_new_nodes(
                    node,
                    previous_block.accounts_hash,
                    ACCOUNT_SHAPE,
                    previous_block.expr_id,
                    head_holder,
                )
                # The draw is for the time the block carries, so the verifier
                # draws the same validator from the block timestamp. The time is
                # the end of the first slot the build can finish in.
                block_time = next_block_time(
                    previous_block.timestamp,
                    time.time(),
                    estimate_build_seconds(
                        node.build_time_ms, node.previous_build_time_ms
                    ),
                )
                build_started = time.perf_counter()
                scheduled_validator, accounts_snapshot = current_validator(
                    node,
                    latest_block_hash,
                    target_time=block_time,
                    contact=head_holder,
                )
                drawn_at = time.perf_counter()
            except Exception as exc:
                node.logger.exception("Unable to determine current validator: %s", exc)
                step_back(latest_block_hash, last_good_head)
                time.sleep(0.5)
                continue

            if scheduled_validator != validation_address:
                node.logger.debug("Current validator mismatch; expected %s", scheduled_validator.hex() if isinstance(scheduled_validator, bytes) else scheduled_validator)
                time.sleep(0.5)
                continue

            initial_balance = compute_total_balance(accounts_snapshot, node)
            new_block = create_block(
                chain_id=node.config.chain_id,
                previous_block_hash=latest_block_hash,
                previous_block=previous_block,
                height=previous_block.height + 1,
                timestamp=None,
                accounts_hash=previous_block.accounts_hash,
                bloom_hash=previous_block.bloom_hash,
                total_transaction_fee=0,
                total_base_fee=0,
                transaction_count=0,
                total_storage_fee=0,
                transactions_hash=None,
                receipts_hash=None,
                validation_difficulty=None,
                validator_address=validation_address,
                nonce=0,
                signature=None,
                accounts=accounts_snapshot,
                transactions=[],
                receipts=[],
                total_balance=initial_balance,
                statistics=previous_block.statistics,
                contact=head_holder,
            )
            node.logger.debug(
                "Creating block #%s extending %s",
                new_block.height,
                node.latest_block_hash,
            )

            new_block.transactions = new_block.transactions or []
            new_block.receipts = new_block.receipts or []

            storage_ids: list[bytes] = []

            # The previous block's record is put in the storage trie before any
            # transaction, as the verifier does, so a transaction that reads
            # the trie sees the same one on both.
            storage_account = new_block.accounts.get_account(STORAGE_ADDRESS, node)
            if storage_account is not None:
                from astreum.consensus.block.encoding.expr import get_block_expr

                # The record covers everything new in the previous block,
                # including the tries its header names by root hash. Those
                # were fetched from its holder, so they are stored here too.
                previous_block_exprs: dict[bytes, Any] = {}
                # The walk reads the storage trie next. Fetch what is new in
                # it in rounds of batched requests, as the verifier does.
                _fetch_new_nodes(
                    node,
                    storage_account.data.root_hash,
                    STORAGE_RECORD_SHAPE,
                    storage_account.data.root_block,
                    head_holder,
                )
                try:
                    result = generate_initial_storage_record(
                        node,
                        new_block,
                        get_block_expr(previous_block),
                        follow_refs=True,
                        collected=previous_block_exprs,
                        exclude=get_block_transaction_senders(
                            node, previous_block, contact=head_holder
                        ),
                    )
                except (UnresolvedRecordExpr, ValueError) as exc:
                    # ValueError: a storage trie node could not be read.
                    node.logger.warning(
                        "Cannot build block #%s: %s", new_block.height, exc
                    )
                    step_back(latest_block_hash, last_good_head)
                    time.sleep(0.5)
                    continue
                new_block.pending_exprs.extend(previous_block_exprs.values())
                if result is not None:
                    record, slot_hashes, _, _ = result
                    record_id = previous_block.expr_id
                    put_in_radix_tree(storage_account.data, node, record_id, storage_record_to_expr(record))
                    new_block.pending_exprs.append(storage_record_to_expr(record))
                    storage_account.data_hash = storage_account.data.root_hash
                    storage_ids.append(record_id)
                    try:
                        put_record_in_cold_storage(node, record_id, slot_hashes)
                    except Exception:
                        node.logger.exception(
                            "Records table write failed for record %s", record_id.hex()
                        )

            # The state of the head loaded, so a later failure can walk back to it.
            last_good_head = latest_block_hash
            records_at = time.perf_counter()

            offset = new_block.height % ERA_SIZE
            if offset == 0 and new_block.height > 0:
                new_block.bloom_tree = BloomTree()
                new_block.previous_era_hash = previous_block.expr_id
            else:
                # The era's tree so far: its nodes are in the previous block's
                # record, and the nodes this block leaves alone stay there.
                new_block.bloom_tree = BloomTree(
                    new_block.bloom_hash,
                    node,
                    contact=head_holder,
                    block_hash=previous_block.expr_id,
                )
                new_block.bloom_tree.set_leaf_start_hash(
                    previous_block.height % ERA_SIZE, previous_block.expr_id, node
                )

            pending = _drain_pending_transactions(node, new_block)
            if not pending:
                node.logger.debug(
                    "No pending validation transactions; generating empty block"
                )

            _apply_pending_transactions(node, new_block, pending)

            transactions_at = time.perf_counter()

            # Peers fetch an included transaction's body from this validator
            # (nothing else holds it yet, and the queue only keeps it in
            # memory), so the body goes into pending_exprs with the rest of the
            # block's new exprs and is written to hot and cold storage below.
            new_block.pending_exprs.extend(
                included_transaction_exprs(node, new_block.transactions or [])
            )

            # The storage trie's nodes are stored with the block.
            storage_account = new_block.accounts.get_account(STORAGE_ADDRESS, node)
            if storage_account is not None:
                for trie_node in storage_account.data.nodes.values():
                    new_block.pending_exprs.append(get_radix_node_expr(trie_node))
                storage_account.data_hash = storage_account.data.root_hash

            total_transaction_fee = sum(
                r.base_fee + r.execution_fee for r in new_block.receipts
            )
            total_base_fee = sum(r.base_fee for r in new_block.receipts)
            transaction_count = len(new_block.receipts)
            total_storage_fee = sum(r.storage_fee for r in new_block.receipts)

            new_block.total_transaction_fee = total_transaction_fee
            new_block.total_base_fee = total_base_fee
            new_block.transaction_count = transaction_count
            new_block.total_storage_fee = total_storage_fee

            treasury_account = new_block.accounts.get_account(TREASURY_ADDRESS, node)

            reward_amount = validator_reward(new_block.receipts)
            if new_block.receipts:
                node.logger.debug(
                    "Awarding %d aster in fees for this block (tx=%d storage=%d to the storage account)",
                    reward_amount,
                    total_transaction_fee,
                    total_storage_fee,
                )
            _award_validator_reward(new_block, reward_amount)
            new_block.total_balance += reward_amount

            delta_fee = fee_income(new_block.receipts)
            new_block.statistics = (
                new_block.statistics or BlockStatistics()
            ).updated(
                total_balance=new_block.total_balance,
                fee_income=delta_fee,
                claims=new_block.storage_claim_count,
            )

            transactions = new_block.transactions or []
            tx_hashes = [tx.hash for tx in transactions if tx.hash]
            pending_exprs = list(new_block.pending_exprs)
            if tx_hashes:
                tx_list_expr = link_list_to_expr(tx_hashes)
                new_block.transactions_hash = tx_list_expr.hash()
                new_block.pending_exprs.append(tx_list_expr)
                pending_exprs.append(tx_list_expr)
            else:
                new_block.transactions_hash = ZERO32
            node.logger.debug("Block includes %d transactions", len(transactions))

            # The header names the root by plain hash, so the root is a cell of
            # this block even when nothing was inserted.
            new_block.bloom_tree.rewrite_root()
            for bloom_expr in new_block.bloom_tree.new_exprs():
                new_block.pending_exprs.append(bloom_expr)
                pending_exprs.append(bloom_expr)
            new_block.bloom_hash = (
                new_block.bloom_tree.root.expr().hash()
                if new_block.bloom_tree.root else ZERO32
            )

            pending_seen = {e.hash() for e in pending_exprs}
            for expr in new_block.accounts.pending_exprs:
                h = expr.hash()
                if h not in pending_seen:
                    new_block.pending_exprs.append(expr)
                    pending_exprs.append(expr)
                    pending_seen.add(h)

            new_block.receipts_hash = new_block.receipts_trie.root_hash if new_block.receipts_trie else ZERO32
            node.logger.debug("Block includes %d receipts", len(new_block.receipts or []))

            if new_block.receipts_trie is not None:
                for trie_node in new_block.receipts_trie.nodes.values():
                    new_block.pending_exprs.append(get_radix_node_expr(trie_node))
                    pending_exprs.append(get_radix_node_expr(trie_node))

            try:
                new_block.accounts_hash = new_block.accounts.update_trie(node) or ZERO32

                for trie_node in new_block.accounts._trie.nodes.values():
                    new_block.pending_exprs.append(get_radix_node_expr(trie_node))
                    pending_exprs.append(get_radix_node_expr(trie_node))

                seen = {e.hash() for e in pending_exprs}
                for expr_item in extract_accounts_exprs(new_block.accounts):
                    h = expr_item.hash()
                    if h not in seen:
                        new_block.pending_exprs.append(expr_item)
                        pending_exprs.append(expr_item)
                        seen.add(h)

                node.logger.debug(
                    "Updated trie for %d cached accounts",
                    len(new_block.accounts._cache),
                )
            except Exception:
                node.logger.exception("Failed to update accounts trie for block")

            trie_at = time.perf_counter()

            # The timestamp is the time the scheduled validator was drawn for.
            new_block.timestamp = block_time

            new_block.validation_difficulty = calculate_block_difficulty(
                previous_timestamp=previous_block.timestamp,
                current_timestamp=new_block.timestamp,
                previous_difficulty=previous_block.validation_difficulty,
            )
            new_block.storage_difficulty = next_storage_difficulty(
                previous_block.storage_difficulty,
                new_block.storage_votes,
            )

            try:
                nonce_started = time.perf_counter()
                generate_block_nonce(
                    block=new_block,
                    difficulty=previous_block.validation_difficulty,
                    sign=node.config.validation_secret_key.sign,
                )
                nonce_done = time.perf_counter()
                elapsed_ms = int((nonce_done - nonce_started) * 1000)
                setattr(node, "nonce_time_ms", elapsed_ms)
                node.logger.debug(
                    "Found nonce %s for block #%s at difficulty %s",
                    new_block.nonce,
                    new_block.height,
                    new_block.validation_difficulty,
                )
            except Exception:
                node.logger.exception("Failed while searching for block nonce")
                time.sleep(0.5)
                continue

            # The build time is kept even when the block is dropped below, so
            # the next attempt picks a later slot.
            node.previous_build_time_ms = node.build_time_ms
            node.build_time_ms = int((nonce_done - build_started) * 1000)
            node.logger.info(
                "Built block #%s in %d ms: draw=%d records=%d transactions=%d trie=%d nonce=%d",
                new_block.height,
                node.build_time_ms,
                (drawn_at - build_started) * 1000,
                (records_at - drawn_at) * 1000,
                (transactions_at - records_at) * 1000,
                (trie_at - transactions_at) * 1000,
                elapsed_ms,
            )

            now = time.time()
            if _block_is_unadoptable(
                new_block, now, node.config.verification_max_stale_seconds
            ):
                node.logger.warning(
                    "Skipping block #%s propagation; older than the %ss adoption window (timestamp=%s now=%s)",
                    new_block.height,
                    node.config.verification_max_stale_seconds,
                    new_block.timestamp,
                    now,
                )
                # The block never propagates, so its effects never happen.
                # The transactions were drained from the queue, so put the
                # applied ones back. The next draw uses the build time just
                # recorded and picks a slot that can hold the build.
                for applied_tx in new_block.transactions or []:
                    node._validation_transaction_queue.put(applied_tx)
                continue

            spread_delay = new_block.timestamp - now
            if spread_delay > 0:
                node.logger.debug(
                    "Delaying distribution for %.3fs to reach block timestamp %s",
                    spread_delay,
                    new_block.timestamp,
                )
                time.sleep(spread_delay)
                
            from astreum.consensus.block.encoding.expr import get_block_expr
            new_block_hash = get_block_expr(new_block).hash()
            hot_store_failures = 0

            if not put_expr_in_hot_storage(node, get_block_expr(new_block)):
                hot_store_failures += 1

            for pending_expr in pending_exprs:
                if not put_expr_in_hot_storage(node, pending_expr):
                    hot_store_failures += 1

            if hot_store_failures:
                node.logger.warning(
                    "Block hot storage writes skipped for block #%s: count=%s",
                    new_block.height,
                    hot_store_failures,
                )

            cold_failures = _store_block_cells(
                node, get_block_expr(new_block), pending_exprs
            )
            if cold_failures:
                node.logger.error(
                    "Block #%s dropped: %d cells did not persist; "
                    "cells already written stay on disk",
                    new_block.height,
                    cold_failures,
                )
                continue

            node.logger.info(
                "Created block #%s with hash %s",
                new_block.height,
                new_block_hash.hex(),
            )

            # Another block may have become the head while this one was built.
            # This block extends the old head, so it is dropped then and not
            # announced.
            with node.latest_block_lock:
                still_parent = node.latest_block_hash == latest_block_hash
                if still_parent:
                    node.latest_block_hash = new_block_hash
                    node.latest_block = new_block
            if not still_parent:
                node.logger.warning(
                    "Block #%s dropped; the head moved while it was built",
                    new_block.height,
                )
                continue
            last_good_head = new_block_hash

            _announce_block(node, new_block)
            queue_ads(node, new_block.height, new_block_hash, storage_ids)

            if node.outgoing_queue and node.peers:
                try:
                    with node.peers_lock:
                        peers = list(node.peers.items())
                except Exception:
                    peers = list(node.peers.items())

                if peers:
                    ping_payload = Ping(
                        is_validator=True,
                        difficulty=message_difficulty(node),
                        latest_block=new_block_hash,
                        holder=get_ping_holder(node, new_block_hash, new_block),
                    ).to_bytes()

                    for peer_key, peer in peers:
                        peer_hex = (
                            peer_key.hex()
                            if isinstance(peer_key, (bytes, bytearray))
                            else peer_key
                        )
                        address = getattr(peer, "address", None)
                        if not address:
                            node.logger.debug(
                                "Skipping validator ping to %s; address missing",
                                peer_hex,
                            )
                            continue
                        try:
                            ping_msg = Message(
                                topic=MessageTopic.PING,
                                content=ping_payload,
                                sender_public_key_bytes=node.storage_public_key_bytes,
                            )
                            ping_msg.encrypt(peer.shared_key_bytes)
                            if enqueue_outgoing(
                                node,
                                address,
                                message=ping_msg,
                                difficulty=peer.difficulty,
                            ):
                                node.logger.debug(
                                    "Queued validator ping to %s (%s)",
                                    address,
                                    peer_key.hex()
                                    if isinstance(peer_key, (bytes, bytearray))
                                    else peer_key,
                                )
                            else:
                                node.logger.debug(
                                    "Dropped validator ping to %s (%s); enqueue rejected",
                                    address,
                                    peer_key.hex()
                                    if isinstance(peer_key, (bytes, bytearray))
                                    else peer_key,
                                )
                        except Exception:
                            node.logger.exception("Failed queueing validator ping to %s", address)


        node.logger.info("Validation worker stopped")

    return _validation_worker
