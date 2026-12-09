from __future__ import annotations

import time
from bisect import bisect_right
from itertools import islice
from typing import TYPE_CHECKING

from astreum.consensus.constants import PROVIDERS_PER_RECORD, STORAGE_ADDRESS
from astreum.communication.models.peer import get_peer
from astreum.communication.self_lookup import SelfLookupTimer, self_lookup_timer_step
from astreum.communication.storage_request.code import StorageRequestCode
from astreum.communication.storage_request.model import StorageRequest
from astreum.communication.models.peer_info import decode_peer_info
from astreum.communication.util import xor_distance
from astreum.expression import RESOLUTION_SINGLE
from astreum.storage.advertisements import advertise_exprs
from astreum.storage.admission import is_expr_in_latest_block
from astreum.storage.exprs.network import (
    _send_storage_put,
    build_provider_payload,
    put_exprs_in_network,
)
from astreum.storage.providers import (
    provider_id_for_payload,
    provider_payload_for_id,
)
from astreum.storage.radix import RadixTree, get_from_radix_tree
from astreum.storage.requests import prune_expired_expr_reqs
from astreum.storage.records import (
    fetch_and_store_record,
    get_record_from_cold_storage,
    iter_records_in_cold_storage,
    parse_record,
)

if TYPE_CHECKING:
    from astreum.node import Node


INDEX_CACHE_TTL = 60.0
INDEX_CACHE_LIMIT = 64
INDEX_REPLY_BACKOFF = 1.0
SWEEP_POLL_INTERVAL = 0.05


_PRICE_MOVEMENT_TABLE: tuple[tuple[float, float], ...] = (
    (0.10, 0.60),  # -40%
    (0.20, 0.70),  # -30%
    (0.30, 0.80),  # -20%
    (0.40, 0.90),  # -10%
    (0.50, 0.96),  # -4%
    (0.60, 1.04),  # +4%
    (0.70, 1.12),  # +12%
    (0.80, 1.30),  # +30%
    (0.90, 1.70),  # +70%
    (1.00, 2.50),  # +150%
)


def _clamp01(value: float) -> float:
    """Clamp a value to the range [0.0, 1.0].

    Args:
        value: The value to clamp.

    Returns:
        The clamped value.
    """
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _incoming_queue_pressure(node: "Node") -> float:
    """Compute the incoming queue pressure as a ratio of size to limit.

    Args:
        node: A Node instance with incoming queue metrics.

    Returns:
        Queue pressure in range [0.0, 1.0].
    """
    with node.incoming_queue_size_lock:
        size = int(node.incoming_queue_size or 0)
        limit = int(node.incoming_queue_size_limit or 0)

    if limit <= 0:
        return 0.0
    return _clamp01(size / limit)


def _price_movement_factor_for_pressure(pressure: float) -> float:
    """Return the price adjustment factor for a given queue pressure.

    Args:
        pressure: Queue pressure in range [0.0, 1.0].

    Returns:
        Price movement factor (e.g., 1.04 for +4%, 0.96 for -4%).
    """
    p = _clamp01(float(pressure))
    for threshold, factor in _PRICE_MOVEMENT_TABLE:
        if p <= threshold:
            return factor
    return _PRICE_MOVEMENT_TABLE[-1][1]


def _update_storage_request_price(node: "Node") -> None:
    """Adjust storage request price based on queue pressure.

    Args:
        node: A Node instance with storage request pricing state.

    Returns: None
    """
    pressure = _incoming_queue_pressure(node)
    factor = _price_movement_factor_for_pressure(pressure)
    previous_price = node.storage_request_current_price
    target_price = max(node.config.storage_request_minimum_price, round(previous_price * factor))

    
    node.storage_request_current_price = target_price
    if previous_price != target_price:
        node.logger.debug(
            "Storage request price updated (price=%s prev=%s min=%s pressure=%.3f factor=%.3f)",
            target_price,
            previous_price,
            pressure,
            factor,
        )


def _long_term_store_one(node: "Node") -> bool:
    """Process one storage-index entry per call.

    Skips if already in the records table, otherwise fetches the data
    and stores it (cold + records).

    Args:
        node: A Node instance with storage and ``is_storage_provider`` enabled.

    Returns:
        True if an entry was processed, False otherwise.
    """
    if not node.is_storage_provider:
        return False

    keys = list(node.storage_index.keys())  # snapshot; UDP thread mutates the dict
    if not keys:
        return False
    cursor = node.long_term_cursor % len(keys)
    node.long_term_cursor = cursor + 1
    storage_id = keys[cursor]

    if get_record_from_cold_storage(node, storage_id) is not None:
        return False  # already stored

    block = node.latest_block
    if block is None:
        return False
    storage_account = block.accounts.get_account(STORAGE_ADDRESS, node)
    if storage_account is None or storage_account.data.root_hash is None:
        return False

    tree = RadixTree(
        root_hash=storage_account.data.root_hash, root_block=storage_account.data.root_block
    )  # fresh per expr: bounded memory
    record = parse_record(node, get_from_radix_tree(tree, node, storage_id))
    if record is None:
        return False

    return fetch_and_store_record(node, storage_id, record)


_ANNOUNCE_DONE = "done"
_ANNOUNCE_MORE = "more"
_ANNOUNCE_WAIT = "wait"


def _should_announce(node: "Node", expr_id: bytes, self_provider_id: int) -> bool:
    """Return True if *expr_id* needs an announcement from this node.

    A record is skipped when the index already names this node, or when the
    record is not committed in the latest block.

    Args:
        node: A Node instance with ``storage_index``.
        expr_id: The 32-byte record id.
        self_provider_id: This node's provider id.

    Returns:
        True if the record should be announced.
    """
    entry = node.storage_index.get(expr_id)
    if entry and self_provider_id in entry:
        return False
    return is_expr_in_latest_block(node, expr_id)


def _startup_announce_step(node: "Node") -> str:
    """Announce one batch of stored records as this node.

    Runs for any node with records in its table: validators and storage
    providers are the only writers of that table, so the table itself is
    the gate. Does nothing until ``node.latest_block`` is loaded. The
    first ready call starts an iterator over the records table. Each call
    sends the next batch, sized to fit one ``STORAGE_PUT`` datagram,
    through ``put_exprs_in_network``.

    A record is left out of the batch when the index already names this
    node, or when the record is not committed in the latest block.

    A finished pass reports ``"done"``. The caller books the next pass
    after ``storage_index_interval`` seconds and clears
    ``node.startup_announce`` so the pass starts again.

    Args:
        node: A Node instance with ``latest_block`` and a records table.

    Returns:
        ``"wait"`` if the node is not synced yet, ``"more"`` if records
        remain, ``"done"`` if the pass is finished.
    """
    state = node.startup_announce
    if state == _ANNOUNCE_DONE:
        return _ANNOUNCE_DONE
    if node.latest_block is None:
        return _ANNOUNCE_WAIT

    try:
        from astreum.communication.storage_request.model import max_batch_entries

        if state is None:
            state = iter_records_in_cold_storage(node)
            node.startup_announce = state
        budget = node.config.storage_put_batch_max_bytes
        per_batch = max(1, max_batch_entries(budget))
        batch = list(islice(state, per_batch))
        exhausted = len(batch) < per_batch
        self_provider_id = provider_id_for_payload(node, build_provider_payload(node))
        keep = [
            expr_id
            for expr_id in batch
            if _should_announce(node, expr_id, self_provider_id)
        ]
        if keep:
            put_exprs_in_network(node, [(expr_id, RESOLUTION_SINGLE) for expr_id in keep])
        if exhausted:
            node.startup_announce = _ANNOUNCE_DONE
            return _ANNOUNCE_DONE
    except Exception as exc:
        node.logger.exception("Startup announce failed: %s", exc)
        node.startup_announce = _ANNOUNCE_DONE
        return _ANNOUNCE_DONE
    return _ANNOUNCE_MORE


def _start_index_sweep(node: "Node", peers: list[bytes]) -> bool:
    """Start an index sweep over *peers*, nearest to this node first.

    Resets the sweep cursor, the wait state and the attempt count. The next
    ``_index_sweep_step`` sends the first request.

    Args:
        node: A Node instance.
        peers: The 32-byte keys of the peers to sweep.

    Returns:
        True when at least one peer was given, False otherwise.
    """
    keys = sorted(peers, key=lambda key: xor_distance(node.storage_public_key_bytes, key))
    node.index_sweep_peers = list(keys)
    node.index_sweep_peer = None
    node.index_sweep_after = b"\x00" * 32
    node.index_sweep_waiting_since = None
    node.index_sweep_attempts = 0
    node.index_sweep_next_at = 0.0
    return bool(keys)


def _drop_sweep_peer(node: "Node") -> None:
    """Give up the active sweep peer and reset the cursor.

    Args:
        node: A Node instance.

    Returns: None
    """
    node.index_sweep_peer = None
    node.index_sweep_after = b"\x00" * 32
    node.index_sweep_waiting_since = None


def _step_idle_wait(node: "Node") -> float:
    """Return the delay before the next idle step.

    A reply and the next request both pass through the handoff and put steps,
    so both loop slots must poll fast while a sweep is active. The wait is one
    second when no peer is active and no peer is pending.

    Args:
        node: A Node instance with the sweep state.

    Returns:
        ``SWEEP_POLL_INTERVAL`` while a sweep is active, ``1.0`` otherwise.
    """
    active = (
        node.index_sweep_peer is not None
        or bool(node.index_sweep_peers)
    )
    return SWEEP_POLL_INTERVAL if active else 1.0


def _index_sweep_step(node: "Node", now: float) -> bool:
    """Advance the index sweep by one action.

    Starts the periodic sweep when its time has come. Otherwise activates the
    next usable peer, waits for a reply, resends after a timeout, or gives up
    on a peer after ``storage_index_reply_attempts`` sends. When no peer
    remains, it books the next periodic sweep.

    Args:
        node: A Node instance.
        now: The current ``time.monotonic`` value.

    Returns:
        True if the step sent a request, skipped a peer, gave up on a peer or
        finished the sweep. False while it waits for a reply or is idle.
    """
    interval = float(node.config.storage_index_interval or 0)
    reply_timeout = float(node.config.storage_index_reply_timeout)
    reply_attempts = int(node.config.storage_index_reply_attempts)

    if node.index_sweep_peer is None:
        next_at = node.index_sweep_next_at or 0.0
        if next_at and now >= next_at and node.index_requested:
            route = node.peer_route
            peers = route.closest_peers(
                node.storage_public_key_bytes, route.bucket_size
            )
            keys = [peer.public_key_bytes for peer in peers if peer.address is not None]
            node.index_sweep_next_at = 0.0
            _start_index_sweep(node, keys)

    peer_key = node.index_sweep_peer
    if peer_key is None:
        pending = node.index_sweep_peers
        if not pending:
            if (
                node.index_requested
                and interval > 0
                and (node.index_sweep_next_at or 0.0) == 0.0
            ):
                node.index_sweep_next_at = now + interval
                return True
            return False
        found = False
        while pending:
            candidate_key = pending.pop(0)
            candidate = get_peer(node, candidate_key)
            if candidate is None or candidate.address is None:
                continue
            node.index_sweep_peer = candidate_key
            node.index_sweep_after = b"\x00" * 32
            node.index_sweep_waiting_since = None
            node.index_sweep_attempts = 0
            peer_key = candidate_key
            found = True
            break
        if not found:
            return True

    waiting_since = node.index_sweep_waiting_since
    if waiting_since is not None:
        if now - waiting_since < reply_timeout:
            return False
        if node.index_sweep_attempts < reply_attempts:
            node.index_sweep_waiting_since = None
            return False
        _drop_sweep_peer(node)
        return True

    if node.index_sweep_attempts >= reply_attempts:
        _drop_sweep_peer(node)
        return True

    peer = get_peer(node, peer_key)
    if peer is None or peer.address is None:
        _drop_sweep_peer(node)
        return True

    request = StorageRequest(
        code=StorageRequestCode.STORAGE_INDEX_REQUEST,
        after=node.index_sweep_after,
    )
    _send_storage_put(node, peer, request)
    node.index_sweep_waiting_since = now
    node.index_sweep_attempts += 1
    return True


def _index_sweep_advance(
    node: "Node", peer_key: bytes, expr_id: bytes | None, exhausted: bool
) -> None:
    """Move the sweep cursor after a reply from *peer_key*.

    An entry reply sets the cursor to the entry id and starts a new send
    sequence for the peer. An exhausted reply gives up the peer and resets the
    cursor, so the next step takes the next peer. A key that is not the active
    sweep peer is ignored.

    Args:
        node: A Node instance.
        peer_key: The 32-byte key of the peer that replied.
        expr_id: The received entry id, or None when exhausted.
        exhausted: True when the peer has no more entries.

    Returns: None
    """
    if node.index_sweep_peer != peer_key:
        return
    current = node.index_sweep_after
    if (
        not exhausted
        and expr_id is not None
        and current != b"\x00" * 32
        and xor_distance(node.storage_public_key_bytes, expr_id)
        <= xor_distance(node.storage_public_key_bytes, current)
    ):
        # A backwards or duplicate reply must not pin the sweep. Ignore it and
        # keep the wait state, so the peer still times out.
        return
    node.index_sweep_waiting_since = None
    if exhausted:
        _drop_sweep_peer(node)
        return
    if expr_id is not None:
        node.index_sweep_after = expr_id
        node.index_sweep_attempts = 0


def _index_sweep_retry(node: "Node", peer_key: bytes) -> None:
    """Clear the wait so the sweep resends the same cursor to *peer_key*.

    A key that is not the active sweep peer is ignored. The attempt count is
    kept.

    Args:
        node: A Node instance.
        peer_key: The 32-byte key of the peer whose reply failed the check.

    Returns: None
    """
    if node.index_sweep_peer != peer_key:
        return
    node.index_sweep_waiting_since = None


def _send_index_requests(node: "Node") -> bool:
    """Start one index sweep over every known peer.

    Waits until ``node.latest_block`` is loaded, so the replies can pass the
    storage trie check, and until at least one peer is known.

    Args:
        node: A Node instance.

    Returns:
        True if the sweep was started in this call, False otherwise.
    """
    if node.index_requested or node.latest_block is None:
        return False
    with node.peers_lock:
        peers = list(node.peers.values())
    peers = [peer for peer in peers if peer.address is not None]
    if not peers:
        return False
    node.index_requested = True
    _start_index_sweep(node, [peer.public_key_bytes for peer in peers])
    _index_sweep_step(node, time.monotonic())
    return True


def _send_branch_index_requests(node: "Node") -> bool:
    """Start an index sweep over the peers nearest to this node.

    The nodes that hold the entries of this branch are among the peers nearest
    to this node's own key. A timer walk calls this after it completes, so an
    entry that the network made after the join reaches this node. Does nothing
    while a sweep is active. Waits for ``node.latest_block``, like
    ``_send_index_requests``.

    Args:
        node: A Node instance.

    Returns:
        True if the sweep was started in this call, False otherwise.
    """
    if node.latest_block is None:
        return False
    if node.index_sweep_peer is not None:
        return False
    if node.index_sweep_peers:
        return False
    route = node.peer_route
    peers = route.closest_peers(node.storage_public_key_bytes, route.bucket_size)
    keys = [peer.public_key_bytes for peer in peers if peer.address is not None]
    if not keys:
        return False
    _start_index_sweep(node, keys)
    _index_sweep_step(node, time.monotonic())
    return True


def _qualifying_index_entries(
    node: "Node", requester_key: bytes
) -> list[tuple[int, bytes]]:
    """Return the index entries this node serves to *requester_key*.

    An entry qualifies when fewer than ``PROVIDERS_PER_RECORD`` known nodes
    are nearer to it than the requester, and when it has at least one valid
    provider payload. The known nodes are the route of this node, this node
    and the listed providers. The requester itself never counts.

    Args:
        node: A Node instance with ``storage_index`` and ``storage_providers``.
        requester_key: The 32-byte storage key of the requester.

    Returns:
        A list of ``(xor_distance(requester_key, expr_id), expr_id)`` pairs,
        sorted nearest first.
    """
    own_key = node.config.storage_public_key_bytes
    entries: list[tuple[int, bytes]] = []
    for expr_id, provider_ids in list(node.storage_index.items()):
        payloads = [provider_payload_for_id(node, i) for i in provider_ids]
        provider_keys = []
        for payload in payloads:
            if payload is None:
                continue
            try:
                provider_keys.append(decode_peer_info(payload, False).storage_key)
            except ValueError:
                continue
        place = node.peer_route.count_nearer(
            expr_id,
            requester_key,
            PROVIDERS_PER_RECORD,
            extra=[own_key, *provider_keys],
        )
        if place < PROVIDERS_PER_RECORD:
            payload = b"".join(p for p in payloads if p)
            if payload:
                entries.append((xor_distance(requester_key, expr_id), expr_id))
    entries.sort()
    return entries


def _seek_entries(node: "Node", requester_key: bytes) -> list[tuple[int, bytes]]:
    """Return the cached qualifying entries for *requester_key*.

    The cache rebuilds when ``node.index_generation`` changes or the entry is
    older than ``INDEX_CACHE_TTL``. The oldest cache entry is dropped when the
    cache holds more than ``INDEX_CACHE_LIMIT`` entries.

    Args:
        node: A Node instance with ``index_seek_cache`` and
            ``index_generation``.
        requester_key: The 32-byte storage key of the requester.

    Returns:
        A list of ``(xor_distance(requester_key, expr_id), expr_id)`` pairs,
        sorted nearest first.
    """
    now = time.monotonic()
    generation = node.index_generation
    cached = node.index_seek_cache.get(requester_key)
    if cached is not None:
        cached_generation, built_at, entries = cached
        if cached_generation == generation and now - built_at <= INDEX_CACHE_TTL:
            return entries
    entries = _qualifying_index_entries(node, requester_key)
    node.index_seek_cache[requester_key] = (generation, now, entries)
    while len(node.index_seek_cache) > INDEX_CACHE_LIMIT:
        oldest = min(node.index_seek_cache, key=lambda key: node.index_seek_cache[key][1])
        node.index_seek_cache.pop(oldest, None)
    return entries


def _send_exhausted_index_reply(node: "Node", peer, requester_key: bytes) -> None:
    """Drop the seek cache for *requester_key* and send the exhausted reply.

    Args:
        node: A Node instance.
        peer: The peer that receives the reply.
        requester_key: The 32-byte storage key of the requester.

    Returns: None
    """
    node.index_seek_cache.pop(requester_key, None)
    request = StorageRequest(
        StorageRequestCode.STORAGE_INDEX_REPLY,
        entries=[],
    )
    _send_storage_put(node, peer, request)


def _serve_one_index_request(node: "Node") -> bool:
    """Answer one queued ``STORAGE_INDEX_REQUEST`` with one entry.

    Pops ``(requester_key, after)`` from the queue and sends the nearest
    qualifying entry with a distance greater than the cursor distance. When
    no entry remains, or the nearest entry has no provider payload, it sends
    an exhausted reply instead. The cursor distance is zero when *after* is
    the all-zero start value.

    Args:
        node: A Node instance.

    Returns:
        True if a queued request was taken, False if the queue was empty.
    """
    with node.index_requests_lock:
        if not node.index_requests:
            return False
        requester_key, after = node.index_requests.pop(0)

    peer = get_peer(node, requester_key)
    if peer is None or peer.address is None:
        return True

    entries = _seek_entries(node, requester_key)
    d_after = 0 if after == b"\x00" * 32 else xor_distance(requester_key, after)
    index = bisect_right(entries, (d_after, b"\xff" * 32))
    if index >= len(entries):
        _send_exhausted_index_reply(node, peer, requester_key)
        return True
    expr_id = entries[index][1]
    provider_ids = node.storage_index.get(expr_id, ())
    payload = b"".join(
        p for p in (provider_payload_for_id(node, i) for i in provider_ids) if p
    )
    if not payload:
        _send_exhausted_index_reply(node, peer, requester_key)
        return True
    request = StorageRequest(
        StorageRequestCode.STORAGE_INDEX_REPLY,
        data=payload,
        entries=[(expr_id, RESOLUTION_SINGLE)],
    )
    _send_storage_put(node, peer, request)
    return True


def _serve_one_put(node: "Node") -> bool:
    """Handle one queued ``STORAGE_PUT``.

    The message thread queues each put. This function runs the admission
    check, the indexing, the record fetch and the forward on the loop thread.
    The loop thread does not receive replies, so it can wait on the network.

    Entries are verified in rounds. A round starts by marking the queue and
    reading the STORAGE account of the current latest block once. Every entry
    up to the mark is checked against that account, so a head move does not
    restart the walk. When the mark is reached, the next round reads the
    newest account. Entries that arrive during a round sit after the mark and
    are checked against the next account.

    An entry whose admission check raised is queued again with the next
    attempt, up to ``storage_put_retry_limit``. An index reply advances or
    retries the sweep instead of being requeued.

    Args:
        node: A Node instance.

    Returns:
        True if more puts remain in the queue, False otherwise.
    """
    from astreum.communication.storage_request.handle import handle_put
    from astreum.storage.admission import get_latest_storage_account

    with node.put_requests_lock:
        if not node.put_requests:
            node.put_round_mark = None
            return False
        started = node.put_round_mark is None
        if started:
            # Mark before the account walk, so entries that arrive during
            # the walk belong to the next round.
            node.put_round_mark = len(node.put_requests)
    if started:
        node.put_round_account = get_latest_storage_account(node)
    with node.put_requests_lock:
        peer, request, attempt = node.put_requests.pop(0)
        node.put_round_mark -= 1
        if node.put_round_mark <= 0:
            node.put_round_mark = None

    ok = True
    reason = None
    retry: list[tuple[bytes, int]] = []
    if request.code == StorageRequestCode.STORAGE_INDEX_REPLY:
        if not request.entries:
            _index_sweep_advance(node, peer.public_key_bytes, None, True)
        else:
            ok, reason, retry = handle_put(
                node, peer, request, storage_account=node.put_round_account
            )
            if retry:
                _index_sweep_retry(node, peer.public_key_bytes)
            else:
                _index_sweep_advance(
                    node, peer.public_key_bytes, request.entries[0][0], False
                )
    else:
        ok, reason, retry = handle_put(
            node, peer, request, storage_account=node.put_round_account
        )
        if retry:
            if attempt < node.config.storage_put_retry_limit:
                requeued = StorageRequest(
                    StorageRequestCode.STORAGE_PUT,
                    data=request.data,
                    entries=retry,
                    after=request.after,
                )
                with node.put_requests_lock:
                    node.put_requests.append((peer, requeued, attempt + 1))
            else:
                node.logger.warning(
                    "STORAGE_PUT from %s: dropping %d entries after %d attempts",
                    peer.address,
                    len(retry),
                    attempt + 1,
                )
    if not ok:
        node.logger.debug("STORAGE_PUT from %s not handled: %s", peer.address, reason)
    with node.put_requests_lock:
        return bool(node.put_requests)


def _index_handoff_step(node: "Node", timer: SelfLookupTimer) -> bool:
    """Run one index handoff step: the walk, our request, then one reply.

    Our first sweep goes to every known peer when the first walk to our
    branch is complete. Each later walk that completes starts a sweep over the
    peers nearest to this node when no sweep is active. A reply to another
    node does not wait for the walk.

    Args:
        node: A Node instance.
        timer: The state of the repeating self-lookup walk.

    Returns:
        True if a queued request was served or the sweep did something, False
        while the sweep waits for a reply or the step is idle.
    """
    completed_before = timer.completed
    if self_lookup_timer_step(node, timer, time.monotonic()):
        if not node.index_requested:
            _send_index_requests(node)
        elif timer.completed > completed_before:
            _send_branch_index_requests(node)
    served = _serve_one_index_request(node)
    swept = _index_sweep_step(node, time.monotonic())
    return served or swept


def advertise_storage(astreum_node: "Node") -> None:
    """Periodically update the storage request price and long-term-store.

    Runs a single timed loop in a daemon thread that adjusts
    ``storage_request_current_price`` based on incoming queue pressure to
    signal demand. The same loop announces the records table in passes,
    one datagram-sized batch per turn. Validators and storage providers are
    the only writers of that table, so the table is the gate: a node with
    no records does nothing. A finished pass starts again after
    ``storage_index_interval`` seconds, so a peer that joins late still
    receives the backlog. A record is left out when the index already names
    this node, or when the record is not committed in the latest block.

    When ``is_storage_provider`` is enabled, the loop also processes one
    storage-index entry per ``long_term_storage_interval`` seconds: entries
    missing from the records table are fetched and written to cold storage
    plus the records table. Fresh-expr advertisement happens at block
    creation via ``advertise_exprs(entries=...)``. The loop also handles one
    queued ``STORAGE_PUT`` per turn, because the message thread must not
    wait on the network.

    The thread exits when you set ``communication_stop_event``.

    Args:
        astreum_node: A Node instance with storage and communication infrastructure
            already initialized (``setup_storage`` must have been called).

    Returns:
        None. Runs indefinitely until ``communication_stop_event`` fires.
    """
    price_interval = float(astreum_node.config.storage_request_price_interval or 0)
    prune_interval = float(astreum_node.config.expr_request_ttl or 0)
    announce_interval = float(astreum_node.config.storage_index_interval or 0)

    long_term_interval = float(astreum_node.long_term_storage_interval)
    long_term_enabled = bool(astreum_node.is_storage_provider)

    if long_term_enabled:
        astreum_node.logger.info(
            "Storage advertiser started (price_interval=%ss, long_term_interval=%ss)",
            price_interval,
            long_term_interval,
        )
    else:
        astreum_node.logger.info(
            "Storage advertiser started (price_interval=%ss)",
            price_interval,
        )
    stop = astreum_node.communication_stop_event
    now = time.monotonic()
    next_price_at = now if price_interval > 0 else None
    next_long_term_at = now if long_term_enabled and long_term_interval > 0 else None
    next_prune_at = now + prune_interval if prune_interval > 0 else None
    next_announce_at = now
    next_index_at = now
    next_put_at = now
    timer = SelfLookupTimer()

    while not stop.is_set():
        now = time.monotonic()

        if next_price_at is not None and now >= next_price_at:
            try:
                _update_storage_request_price(astreum_node)
            except Exception as exc:
                astreum_node.logger.exception("Storage request price update failed: %s", exc)
            while next_price_at <= now:
                next_price_at += price_interval

        if next_long_term_at is not None and now >= next_long_term_at:
            try:
                _long_term_store_one(astreum_node)
            except Exception as exc:
                astreum_node.logger.exception("Long-term storage step failed: %s", exc)
            while next_long_term_at <= now:
                next_long_term_at += long_term_interval

        if next_announce_at is not None and now >= next_announce_at:
            progress = _startup_announce_step(astreum_node)
            if progress == _ANNOUNCE_DONE:
                # Start a fresh pass after the interval. A pass that finishes
                # early does not block a later join from receiving the backlog.
                astreum_node.startup_announce = None
                next_announce_at = (
                    now + announce_interval if announce_interval > 0 else None
                )
            elif progress == _ANNOUNCE_MORE:
                next_announce_at = now
            else:
                next_announce_at = now + 1.0

        if now >= next_index_at:
            try:
                more = _index_handoff_step(astreum_node, timer)
            except Exception as exc:
                astreum_node.logger.exception("Index handoff step failed: %s", exc)
                more = False
            next_index_at = now if more else now + _step_idle_wait(astreum_node)

        if now >= next_put_at:
            try:
                more = _serve_one_put(astreum_node)
            except Exception as exc:
                astreum_node.logger.exception("Storage put step failed: %s", exc)
                more = False
            next_put_at = now if more else now + _step_idle_wait(astreum_node)

        if next_prune_at is not None and now >= next_prune_at:
            try:
                removed = prune_expired_expr_reqs(astreum_node)
                if removed:
                    astreum_node.logger.debug("Pruned %d expired expr requests", removed)
            except Exception as exc:
                astreum_node.logger.exception("Expr request prune failed: %s", exc)
            while next_prune_at <= now:
                next_prune_at += prune_interval

        deadlines = [
            d
            for d in (
                next_price_at,
                next_long_term_at,
                next_prune_at,
                next_announce_at,
                next_index_at,
                next_put_at,
            )
            if d is not None
        ]
        if not deadlines:
            stop.wait(1.0)
            continue
        wait_timeout = max(0.0, min(deadlines) - now)
        if stop.wait(wait_timeout):
            break

    astreum_node.logger.info("Storage advertiser stopped")
