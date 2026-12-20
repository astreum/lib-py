from __future__ import annotations

import threading
from collections import deque
from pathlib import Path
from typing import Any

from astreum.utils.config import DEFAULT_STORAGE_CLAIM_BAND, NodeConfig


def _level_0_size(table_dir: str | Path | None) -> int:
    """Sum the sizes of the ``*.bin`` files in a table's ``level_0``.
    
    Args:
        table_dir: The table directory path, or None.
    
    Returns:
        Total size in bytes, or 0 if the directory does not exist.
    """
    if not table_dir:
        return 0
    level_0_path = Path(table_dir) / "level_0"
    if not level_0_path.exists() or not level_0_path.is_dir():
        return 0
    total = 0
    for expr_path in level_0_path.glob("*.bin"):
        try:
            total += expr_path.stat().st_size
        except OSError:
            return 0
    return total


def _level_0_file_count(table_dir: str | Path | None) -> int:
    """Count the ``*.bin`` files in a table's ``level_0``.

    Args:
        table_dir: The table directory path, or None.

    Returns:
        The number of level-0 cell files, or 0 if the directory does not
        exist or cannot be read.
    """
    if not table_dir:
        return 0
    level_0_path = Path(table_dir) / "level_0"
    if not level_0_path.exists() or not level_0_path.is_dir():
        return 0
    count = 0
    for expr_path in level_0_path.glob("*.bin"):
        try:
            if expr_path.is_file():
                count += 1
        except OSError:
            return 0
    return count


def _cleanup_cold_startup(node: Any, cold_root: Path) -> None:
    """Remove orphan temp files and report quarantined cells at startup.

    Startup is the only time no compaction can be running, so any
    ``*.tmp`` file left under a level directory is safe to delete.  Also
    counts files left in ``level_0/quarantine`` and logs one summary line.

    Args:
        node: Node instance providing a logger.
        cold_root: The cold storage root directory.

    Returns: None
    """
    quarantined = 0
    for table in ("exprs", "records"):
        table_path = cold_root / table
        try:
            if not table_path.is_dir():
                continue
            level_paths = list(table_path.glob("level_*"))
        except OSError:
            continue
        for level_path in level_paths:
            try:
                if not level_path.is_dir():
                    continue
                tmp_files = list(level_path.glob("*.tmp"))
            except OSError:
                continue
            for tmp_path in tmp_files:
                try:
                    if tmp_path.is_file():
                        tmp_path.unlink()
                except OSError as exc:
                    node.logger.warning(
                        "Unable to remove orphan cold-storage temp file %s: %s",
                        tmp_path,
                        exc,
                    )
            quarantine_path = level_path / "quarantine"
            try:
                if not quarantine_path.is_dir():
                    continue
                for entry in quarantine_path.iterdir():
                    if entry.is_file():
                        quarantined += 1
            except OSError:
                continue
    if quarantined:
        node.logger.warning(
            "Cold storage holds %d quarantined empty cell(s) in level_0/quarantine",
            quarantined,
        )


def _cold_storage_size(cold_path: str | Path | None) -> int:
    """Sum the sizes of all files in every level of the cold store tables.

    Args:
        cold_path: The cold store root, or None.

    Returns:
        Total size in bytes of the ``exprs`` and ``records`` tables, or 0
        if cold storage is disabled.
    """
    if not cold_path:
        return 0
    total = 0
    for table in ("exprs", "records"):
        for level_path in (Path(cold_path) / table).glob("level_*"):
            if not level_path.is_dir():
                continue
            for entry in level_path.iterdir():
                try:
                    if entry.is_file():
                        total += entry.stat().st_size
                except OSError:
                    continue
    return total


def setup_storage(node: Any, config: NodeConfig) -> None:
    """Initialize hot and cold storage infrastructure on a Node.

    Creates the in-memory hot storage cache, initializes the cold
    storage directory structure on disk (``level_0`` in each table
    directory), and measures the existing cold storage size and
    ``level_0`` file counts for capacity tracking and collation
    thresholds.

    Args:
        node: A Node instance to attach storage attributes to.
        config: The node configuration. Fields used are
            ``hot_storage_limit``, ``cold_storage_path``,
            ``cold_storage_limit``, ``storage_fetch_interval``,
            and ``storage_fetch_retries``.

    Returns: None
    """

    node.logger.info("Setting up node storage")

    node.hot_storage = {}
    node.hot_storage_timestamps = {}
    node.storage_index = {}
    node.startup_announce = None
    # Index handoff: (requester_key, after) pairs waiting for a reply, whether
    # this node already sent its own request after sync, and the per-requester
    # seek cache keyed by requester key.
    node.index_requests = []
    node.index_requests_lock = threading.Lock()
    node.index_requested = False
    node.index_seek_cache = {}
    node.index_generation = 0
    # Requester sweep: the sorted peer list, the active peer, the cursor, the
    # wait state, the send count for the active peer, and the next periodic
    # sweep time.
    node.index_sweep_peers = []
    node.index_sweep_peer = None
    node.index_sweep_after = b"\x00" * 32
    node.index_sweep_waiting_since = None
    node.index_sweep_attempts = 0
    node.index_sweep_next_at = 0.0
    # STORAGE_PUT requests waiting for the advertise loop, oldest first.
    node.put_requests = []
    node.put_requests_lock = threading.Lock()
    # Verification round: entries still to check against put_round_account,
    # or None when no round is open.
    node.put_round_mark = None
    node.put_round_account = None
    node.storage_providers = []
    # Which peer holds a recent block's uncommitted exprs (BLOCK message).
    from astreum.consensus.block.holders import init_block_holders

    init_block_holders(node)
    node.cold_storage_lock = threading.RLock()
    node.hot_storage_lock = threading.RLock()
    node.hot_storage_size = 0
    node.storage_fetch_interval = config.storage_fetch_interval
    node.storage_fetch_retries = config.storage_fetch_retries

    cold_path = config.cold_storage_path
    if cold_path:
        try:
            cold_root = Path(cold_path)
            cold_root.mkdir(parents=True, exist_ok=True)
            (cold_root / "exprs" / "level_0").mkdir(parents=True, exist_ok=True)
            (cold_root / "records" / "level_0").mkdir(parents=True, exist_ok=True)
        except OSError:
            node.logger.warning("Disabling cold storage; unable to create tables in %s", cold_path)
            config.cold_storage_path = None

    if config.cold_storage_path:
        _cleanup_cold_startup(node, Path(config.cold_storage_path))

    node.cold_storage_level_0_size = _level_0_size(
        Path(config.cold_storage_path) / "exprs" if config.cold_storage_path else None
    )
    node.records_level_0_size = _level_0_size(
        Path(config.cold_storage_path) / "records" if config.cold_storage_path else None
    )
    node.cold_storage_level_0_files = _level_0_file_count(
        Path(config.cold_storage_path) / "exprs" if config.cold_storage_path else None
    )
    node.records_level_0_files = _level_0_file_count(
        Path(config.cold_storage_path) / "records" if config.cold_storage_path else None
    )
    node.cold_storage_size = _cold_storage_size(config.cold_storage_path)

    if config.cold_storage_path:
        try:
            from astreum.storage.cold.catalog import attach_catalog

            cold_root = Path(config.cold_storage_path)
            for table in ("exprs", "records"):
                catalog = attach_catalog(node, cold_root / table)
                if catalog is not None:
                    catalog.initialize()
        except OSError:
            pass

    node.is_storage_provider = bool(config.is_storage_provider)
    if node.is_storage_provider and not config.cold_storage_path:
        node.logger.error(
            "is_storage_provider requires cold_storage_path; disabling storage provider"
        )
        node.is_storage_provider = False
    node.long_term_storage_interval = config.long_term_storage_interval
    node.long_term_cursor = 0
    node.storage_claim_band = config.storage_claim_band or DEFAULT_STORAGE_CLAIM_BAND
    node.storage_claim_bid = 1
    node.storage_claim_bid_factor = 1
    node.storage_claim_hash_rate = config.storage_claim_hash_rate
    node.storage_claim_inclusion_delay = config.storage_claim_inclusion_delay or 1
    node.storage_claim_poll_seconds = config.storage_claim_poll_seconds
    node.storage_claim_status = {}
    node.storage_claim_record_ema = None
    node.storage_claim_read_ema = None
    node.storage_claim_proof_ema = None
    node.storage_claim_pow_ema = None
    node.storage_claim_build_budget_seconds = None
    node.storage_claim_nonce_cursors = {}
    node.storage_profit_records = {}
    node.storage_profitability = None
    node.storage_bond_book = None
    node.storage_claim_gap = None
    node.storage_claim_gap_count = 0
    node.storage_outstanding_counters = []
    node.storage_counter_reserved_at = {}
    node.storage_last_claim_height = None
    node.storage_blocks_per_day = None
    node.storage_lane_losses = 0
    node.storage_lane_blocks_held = 0
    node.storage_claim_bytes_per_claim = 0
    node.new_record_ids = deque() if node.is_storage_provider else None

    node.logger.info(
        "Storage ready (hot_limit=%s bytes, cold_limit=%s bytes, cold_path=%s, storage_fetch_interval=%s, storage_fetch_retries=%s)",
        config.hot_storage_limit,
        config.cold_storage_limit,
        config.cold_storage_path or "disabled",
        config.storage_fetch_interval,
        config.storage_fetch_retries,
    )
