
import math
from pathlib import Path
from typing import Dict, List, Optional
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH
from astreum.expression import Expr, ZERO32, get_expr_builtin_tag
from astreum.expression.refs import ref_expr
from astreum.machine.parser import parse
from astreum.machine.tokenizer import tokenize

DEFAULT_HOT_STORAGE_LIMIT = 1 << 30  # 1 GiB
DEFAULT_COLD_STORAGE_LIMIT = 10 << 30  # 10 GiB
DEFAULT_COLD_STORAGE_SCALE = "MB"
DEFAULT_COLD_STORAGE_MAX_LEVEL_0_FILES = 2500
DEFAULT_PORT = 52780
DEFAULT_LOGGING_ENABLED = True
DEFAULT_LOGGING_RETENTION_DAYS = 7
DEFAULT_LOG_LEVEL = "INFO"
# Accepted level names, with their canonical spelling. NOTSET is left out on
# purpose: on the base logger it inherits the root logger level, which hides
# the INFO records the node normally writes.
LOG_LEVEL_NAMES = {
    "CRITICAL": "CRITICAL",
    "FATAL": "CRITICAL",
    "ERROR": "ERROR",
    "WARNING": "WARNING",
    "WARN": "WARNING",
    "INFO": "INFO",
    "DEBUG": "DEBUG",
}
LOG_LEVEL_VALUES = {
    "CRITICAL": 50,
    "ERROR": 40,
    "WARNING": 30,
    "INFO": 20,
    "DEBUG": 10,
}
DEFAULT_PEER_TIMEOUT_SECONDS = 15 * 60  # 15 minutes
DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS = 10  # 10 seconds
DEFAULT_BOOTSTRAP_RETRY_INTERVAL_SECONDS = 30  # 30 seconds
DEFAULT_STORAGE_INDEX_INTERVAL_SECONDS = 600  # 10 minutes
DEFAULT_STORAGE_INDEX_REPLY_TIMEOUT_SECONDS = 5.0
DEFAULT_STORAGE_INDEX_REPLY_ATTEMPTS = 3
DEFAULT_STORAGE_PUT_RETRY_LIMIT = 3
DEFAULT_SELF_LOOKUP_ROUNDS = 8  # most route requests in the join walk; 0 turns the walk off
DEFAULT_SELF_LOOKUP_INTERVAL_SECONDS = 900  # 15 minutes between walks; 0 turns the timer off
DEFAULT_STORAGE_REQUEST_MINIMUM_PRICE = 1
DEFAULT_STORAGE_REQUEST_PRICE_INTERVAL_SECONDS = 5.0
DEFAULT_STORAGE_FETCH_INTERVAL_SECONDS = 0.25
DEFAULT_STORAGE_FETCH_RETRIES = 8
DEFAULT_EXPR_REQUEST_TTL_SECONDS = 4.0
DEFAULT_LONG_TERM_STORAGE_INTERVAL_SECONDS = 5.0
DEFAULT_INCOMING_QUEUE_SIZE_LIMIT_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_INCOMING_QUEUE_TIMEOUT_SECONDS = 1.0
DEFAULT_FAIR_USE_LIMIT_BYTES = 1 << 20  # 1 MiB
DEFAULT_FAIR_USE_RATIO = 0.5
DEFAULT_SEED = "bootstrap.astreum.org:52780"
DEFAULT_VERIFICATION_MAX_STALE_SECONDS = 10
DEFAULT_VERIFICATION_MAX_FUTURE_SKEW_SECONDS = 2
DEFAULT_MESSAGE_TIMESTAMP_WINDOW_SECONDS = 60
# 1280 (IPv6 minimum MTU) - 40 (IPv6 header) - 8 (UDP header): a datagram of
# this size is never IP-fragmented on any IPv4/IPv6 path.
SAFE_UDP_DATAGRAM_BYTES = 1232
DEFAULT_STORAGE_PUT_BATCH_MAX_BYTES = SAFE_UDP_DATAGRAM_BYTES
DEFAULT_STORAGE_GET_BATCH_MAX_BYTES = SAFE_UDP_DATAGRAM_BYTES
# Longest shape a STORAGE_GET entry may carry. The wire format has a varint
# length, so a later version can raise this.
DEFAULT_STORAGE_SHAPE_MAX_BYTES = 128
# Longest key a RADIX STORAGE_GET entry may carry. An account address has 32
# bytes.
DEFAULT_STORAGE_RADIX_KEY_MAX_BYTES = 32
# How often buffered STORAGE_GETs are batched and sent.
DEFAULT_STORAGE_REQUEST_FLUSH_INTERVAL_SECONDS = 0.25
# Most pages one STORAGE_FOUND reply may span.
DEFAULT_STORAGE_FOUND_MAX_PAGES = 64
# Largest STORAGE_FOUND datagram. Keeping each page inside one unfragmented
# datagram means a path that drops IP fragments still receives the reply.
DEFAULT_STORAGE_FOUND_MAX_BYTES = SAFE_UDP_DATAGRAM_BYTES
DEFAULT_STORAGE_CLAIM_FEE_WINDOW = 65_536  # blocks
DEFAULT_STORAGE_CLAIM_FEE_SAMPLES = 64
# Wanted account growth, percent per day. The default is the per-day
# equivalent of 10% per year, the long-run return on capital.
DEFAULT_STORAGE_TARGET_RETURN = (1.10 ** (1 / 365) - 1) * 100
# Entries the claim worker's record scan reads per lock hold.
DEFAULT_STORAGE_CLAIM_BAND = 1000
DEFAULT_STORAGE_CLAIM_POLL_SECONDS = 2
# The most eval budget one transaction may spend on authorizing itself.
# Peers must agree: a different value is a consensus difference.
DEFAULT_MAX_AUTH_COST = 60_000_000
# The most bytes an auth_key may hold. Ed25519 uses 32; the room allows
# another algorithm without a new field.
DEFAULT_MAX_AUTH_KEY_BYTES = 64
# The eval budget bound for the shipped Ed25519 verifier. One verification of
# RFC 8032 vector 1 costs 46_928_301.
DEFAULT_ED25519_VERIFY_COST = 50_000_000
# The most transactions one block may carry. A slower validator sets a lower
# value; the cap only shapes the blocks this node builds.
DEFAULT_MAX_TX_PER_BLOCK = 1
# The most storage claims one block may carry, across its transactions. The
# claim worker caps a single transaction at 60_000 bytes, about 48 claims.
DEFAULT_MAX_STORAGE_PROOFS_PER_BLOCK = 48
# The most peer transactions the queue holds before this node refuses new
# ones. 0 holds no limit.
DEFAULT_MAX_MEMPOOL_TXS = 4096
# When True, machine evaluation tries the compiled accelerator route for
# each expression and falls back to the reference evaluator. A validator
# sets it on its own; it changes no consensus observable.
DEFAULT_MACHINE_AUTO_COMPILATION = False
# The stored ref of the shipped verifier: the pre-genesis record at ZERO32
# holds it. ``(block_id expr_id ref)``, block first.
DEFAULT_STORAGE_KEY_ALGO = ref_expr(ZERO32, ED25519_AUTH_HASH)
DEFAULT_VALIDATION_KEY_ALGO = ref_expr(ZERO32, ED25519_AUTH_HASH)
DEFAULT_RELAY_KEY_ALGO = ref_expr(ZERO32, ED25519_AUTH_HASH)


class NodeConfig:
    """Runtime settings of a node.

    Every setting is an attribute. ``NodeConfig()`` holds the defaults and does
    no checks and no I/O. ``config_setup`` checks a user dictionary and returns
    a filled ``NodeConfig``. The relay, validation and ``cold_storage_path``
    fields can change after startup.
    """

    def __init__(
        self,
        chain: str = "test",
        chain_id: int = 0,
        hot_storage_limit: int = DEFAULT_HOT_STORAGE_LIMIT,
        cold_storage_limit: int = DEFAULT_COLD_STORAGE_LIMIT,
        cold_storage_scale: str = DEFAULT_COLD_STORAGE_SCALE,
        cold_storage_base_size: int = 1_000_000,
        cold_storage_max_level_0_files: int = DEFAULT_COLD_STORAGE_MAX_LEVEL_0_FILES,
        cold_storage_path: Optional[str] = None,
        sent_transactions_path: Optional[str] = None,
        logging_retention_days: int = DEFAULT_LOGGING_RETENTION_DAYS,
        logging_enabled: bool = DEFAULT_LOGGING_ENABLED,
        log_level: str = DEFAULT_LOG_LEVEL,
        logger_name: Optional[str] = None,
        verbose: bool = False,
        port: int = DEFAULT_PORT,
        use_ipv6: bool = False,
        incoming_queue_size_limit: int = DEFAULT_INCOMING_QUEUE_SIZE_LIMIT_BYTES,
        incoming_queue_timeout: float = DEFAULT_INCOMING_QUEUE_TIMEOUT_SECONDS,
        peer_timeout: int = DEFAULT_PEER_TIMEOUT_SECONDS,
        peer_timeout_interval: int = DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS,
        verify_blockchain_interval: float = float(DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS),
        bootstrap_retry_interval: int = DEFAULT_BOOTSTRAP_RETRY_INTERVAL_SECONDS,
        self_lookup_rounds: int = DEFAULT_SELF_LOOKUP_ROUNDS,
        self_lookup_interval: int = DEFAULT_SELF_LOOKUP_INTERVAL_SECONDS,
        storage_index_interval: int = DEFAULT_STORAGE_INDEX_INTERVAL_SECONDS,
        storage_index_reply_timeout: float = DEFAULT_STORAGE_INDEX_REPLY_TIMEOUT_SECONDS,
        storage_index_reply_attempts: int = DEFAULT_STORAGE_INDEX_REPLY_ATTEMPTS,
        storage_put_retry_limit: int = DEFAULT_STORAGE_PUT_RETRY_LIMIT,
        storage_request_minimum_price: int = DEFAULT_STORAGE_REQUEST_MINIMUM_PRICE,
        storage_request_price_interval: float = DEFAULT_STORAGE_REQUEST_PRICE_INTERVAL_SECONDS,
        storage_fetch_interval: float = DEFAULT_STORAGE_FETCH_INTERVAL_SECONDS,
        storage_fetch_retries: int = DEFAULT_STORAGE_FETCH_RETRIES,
        expr_request_ttl: float = DEFAULT_EXPR_REQUEST_TTL_SECONDS,
        is_storage_provider: bool = False,
        long_term_storage_interval: float = DEFAULT_LONG_TERM_STORAGE_INTERVAL_SECONDS,
        storage_put_batch_max_bytes: int = DEFAULT_STORAGE_PUT_BATCH_MAX_BYTES,
        storage_get_batch_max_bytes: int = DEFAULT_STORAGE_GET_BATCH_MAX_BYTES,
        storage_shape_max_bytes: int = DEFAULT_STORAGE_SHAPE_MAX_BYTES,
        storage_radix_key_max_bytes: int = DEFAULT_STORAGE_RADIX_KEY_MAX_BYTES,
        storage_request_flush_interval: float = DEFAULT_STORAGE_REQUEST_FLUSH_INTERVAL_SECONDS,
        storage_found_max_pages: int = DEFAULT_STORAGE_FOUND_MAX_PAGES,
        storage_found_max_bytes: int = DEFAULT_STORAGE_FOUND_MAX_BYTES,
        storage_claim_band: Optional[int] = DEFAULT_STORAGE_CLAIM_BAND,
        storage_claim_hash_rate: Optional[float] = None,
        storage_claim_inclusion_delay: Optional[int] = None,
        storage_claim_fee_window: int = DEFAULT_STORAGE_CLAIM_FEE_WINDOW,
        storage_claim_fee_samples: int = DEFAULT_STORAGE_CLAIM_FEE_SAMPLES,
        storage_target_return: float = DEFAULT_STORAGE_TARGET_RETURN,
        storage_claim_poll_seconds: int = DEFAULT_STORAGE_CLAIM_POLL_SECONDS,
        storage_bond_autopay: bool = False,
        fair_use_limit: int = DEFAULT_FAIR_USE_LIMIT_BYTES,
        fair_use_ratio: float = DEFAULT_FAIR_USE_RATIO,
        verification_max_stale_seconds: int = DEFAULT_VERIFICATION_MAX_STALE_SECONDS,
        verification_max_future_skew: int = DEFAULT_VERIFICATION_MAX_FUTURE_SKEW_SECONDS,
        message_timestamp_window: int = DEFAULT_MESSAGE_TIMESTAMP_WINDOW_SECONDS,
        max_auth_cost: int = DEFAULT_MAX_AUTH_COST,
        max_auth_key_bytes: int = DEFAULT_MAX_AUTH_KEY_BYTES,
        ed25519_verify_cost: int = DEFAULT_ED25519_VERIFY_COST,
        machine_auto_compilation: bool = DEFAULT_MACHINE_AUTO_COMPILATION,
        max_tx_per_block: int = DEFAULT_MAX_TX_PER_BLOCK,
        max_storage_proofs_per_block: int = DEFAULT_MAX_STORAGE_PROOFS_PER_BLOCK,
        max_mempool_txs: int = DEFAULT_MAX_MEMPOOL_TXS,
        storage_key_algo: Expr = DEFAULT_STORAGE_KEY_ALGO,
        validation_key_algo: Expr = DEFAULT_VALIDATION_KEY_ALGO,
        relay_key_algo: Expr = DEFAULT_RELAY_KEY_ALGO,
        default_seed: Optional[str] = DEFAULT_SEED,
        additional_seeds: Optional[List[str]] = None,
        verified_up_to: Optional[str] = None,
        latest_block_hash: Optional[str] = None,
        storage_secret_key: Optional[ed25519.Ed25519PrivateKey] = None,
        storage_public_key: Optional[ed25519.Ed25519PublicKey] = None,
        storage_public_key_bytes: Optional[bytes] = None,
        validation_secret_key: Optional[ed25519.Ed25519PrivateKey] = None,
        validation_public_key: Optional[ed25519.Ed25519PublicKey] = None,
        validation_public_key_bytes: Optional[bytes] = None,
        validation_address: Optional[bytes] = None,
        relay_secret_key: Optional[str] = None,
        relay_public_key: Optional[x25519.X25519PublicKey] = None,
        relay_public_key_bytes: Optional[bytes] = None,
    ):
        """Store each setting as an attribute.

        Args:
            chain: Chain name.
            chain_id: Chain identifier derived from ``chain``.
            additional_seeds: Extra seed addresses. Copied into a new list.
            The remaining arguments have the attribute of the same name. See
            ``config_setup`` for the checks on each value.

        Returns: None
        """
        self.chain = chain
        self.chain_id = chain_id
        self.hot_storage_limit = hot_storage_limit
        self.cold_storage_limit = cold_storage_limit
        self.cold_storage_scale = cold_storage_scale
        self.cold_storage_base_size = cold_storage_base_size
        self.cold_storage_max_level_0_files = cold_storage_max_level_0_files
        self.cold_storage_path = cold_storage_path
        self.sent_transactions_path = sent_transactions_path
        self.logging_retention_days = logging_retention_days
        self.logging_enabled = logging_enabled
        self.log_level = log_level
        self.logger_name = logger_name
        self.verbose = verbose
        self.port = port
        self.use_ipv6 = use_ipv6
        self.incoming_queue_size_limit = incoming_queue_size_limit
        self.incoming_queue_timeout = incoming_queue_timeout
        self.peer_timeout = peer_timeout
        self.peer_timeout_interval = peer_timeout_interval
        self.verify_blockchain_interval = verify_blockchain_interval
        self.bootstrap_retry_interval = bootstrap_retry_interval
        self.self_lookup_rounds = self_lookup_rounds
        self.self_lookup_interval = self_lookup_interval
        self.storage_index_interval = storage_index_interval
        self.storage_index_reply_timeout = storage_index_reply_timeout
        self.storage_index_reply_attempts = storage_index_reply_attempts
        self.storage_put_retry_limit = storage_put_retry_limit
        self.storage_request_minimum_price = storage_request_minimum_price
        self.storage_request_price_interval = storage_request_price_interval
        self.storage_fetch_interval = storage_fetch_interval
        self.storage_fetch_retries = storage_fetch_retries
        self.expr_request_ttl = expr_request_ttl
        self.is_storage_provider = is_storage_provider
        self.long_term_storage_interval = long_term_storage_interval
        self.storage_put_batch_max_bytes = storage_put_batch_max_bytes
        self.storage_get_batch_max_bytes = storage_get_batch_max_bytes
        self.storage_shape_max_bytes = storage_shape_max_bytes
        self.storage_radix_key_max_bytes = storage_radix_key_max_bytes
        self.storage_request_flush_interval = storage_request_flush_interval
        self.storage_found_max_pages = storage_found_max_pages
        self.storage_found_max_bytes = storage_found_max_bytes
        self.storage_claim_band = storage_claim_band
        self.storage_claim_hash_rate = storage_claim_hash_rate
        self.storage_claim_inclusion_delay = storage_claim_inclusion_delay
        self.storage_claim_fee_window = storage_claim_fee_window
        self.storage_claim_fee_samples = storage_claim_fee_samples
        self.storage_target_return = storage_target_return
        self.storage_claim_poll_seconds = storage_claim_poll_seconds
        self.storage_bond_autopay = storage_bond_autopay
        self.fair_use_limit = fair_use_limit
        self.fair_use_ratio = fair_use_ratio
        self.verification_max_stale_seconds = verification_max_stale_seconds
        self.verification_max_future_skew = verification_max_future_skew
        self.message_timestamp_window = message_timestamp_window
        self.max_auth_cost = max_auth_cost
        self.max_auth_key_bytes = max_auth_key_bytes
        self.ed25519_verify_cost = ed25519_verify_cost
        self.machine_auto_compilation = machine_auto_compilation
        self.max_tx_per_block = max_tx_per_block
        self.max_storage_proofs_per_block = max_storage_proofs_per_block
        self.max_mempool_txs = max_mempool_txs
        self.storage_key_algo = storage_key_algo
        self.validation_key_algo = validation_key_algo
        self.relay_key_algo = relay_key_algo
        self.default_seed = default_seed
        self.additional_seeds = list(additional_seeds) if additional_seeds is not None else []
        self.verified_up_to = verified_up_to
        self.latest_block_hash = latest_block_hash
        self.storage_secret_key = storage_secret_key
        self.storage_public_key = storage_public_key
        self.storage_public_key_bytes = storage_public_key_bytes
        self.validation_secret_key = validation_secret_key
        self.validation_public_key = validation_public_key
        self.validation_public_key_bytes = validation_public_key_bytes
        self.validation_address = validation_address
        self.relay_secret_key = relay_secret_key
        self.relay_public_key = relay_public_key
        self.relay_public_key_bytes = relay_public_key_bytes


def _parse_int(name: str, raw, minimum: Optional[int] = None) -> int:
    """Convert a raw config value to an integer.

    Args:
        name: Config key name, used in error messages.
        raw: Raw value from the caller.
        minimum: ``None`` for no range check, ``0`` to require a non-negative
            value, or ``1`` to require a positive value.

    Returns:
        The integer value.

    Raises:
        ValueError: If ``raw`` is not an integer or is below ``minimum``.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer: {raw!r}") from exc
    if minimum == 0 and value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    if minimum == 1 and value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _parse_float(name: str, raw, allow_zero: bool) -> float:
    """Convert a raw config value to a float.

    Args:
        name: Config key name, used in error messages.
        raw: Raw value from the caller.
        allow_zero: ``True`` to accept 0, ``False`` to require a positive value.

    Returns:
        The float value.

    Raises:
        ValueError: If ``raw`` is not a number or is out of range.
    """
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number: {raw!r}") from exc
    if allow_zero and value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    if not allow_zero and value <= 0:
        raise ValueError(f"{name} must be a positive number")
    return value


def _parse_bool(name: str, raw) -> bool:
    """Check that a raw config value is a boolean.

    Args:
        name: Config key name, used in error messages.
        raw: Raw value from the caller.

    Returns:
        The boolean value.

    Raises:
        ValueError: If ``raw`` is not a ``bool``.
    """
    if not isinstance(raw, bool):
        raise ValueError(f"{name} must be a boolean")
    return raw


def _parse_log_level(name: str, raw) -> str:
    """Check that a raw config value is a log level and return its name.

    Args:
        name: Config key name, used in error messages.
        raw: Raw value from the caller. A level name such as ``"debug"`` or
            the matching number such as ``10``. ``None`` gives the default.

    Returns:
        The canonical level name, for example ``"DEBUG"``.

    Raises:
        ValueError: If ``raw`` is not a known level.
    """
    if raw is None:
        return DEFAULT_LOG_LEVEL
    if isinstance(raw, bool):
        raise ValueError(
            f"{name} must be one of {_log_level_choices()}: {raw!r}"
        )
    if isinstance(raw, int):
        for level_name, level_value in LOG_LEVEL_VALUES.items():
            if level_value == raw:
                return level_name
        raise ValueError(
            f"{name} must be one of {_log_level_choices()}: {raw!r}"
        )
    if isinstance(raw, str):
        text = raw.strip().upper()
        if text in LOG_LEVEL_NAMES:
            return LOG_LEVEL_NAMES[text]
        if text.isdigit():
            return _parse_log_level(name, int(text))
    raise ValueError(f"{name} must be one of {_log_level_choices()}: {raw!r}")


def _log_level_choices() -> str:
    """Return the accepted level names, in order, for error messages."""
    return ", ".join(LOG_LEVEL_VALUES)


def _setup_chain(config: Dict) -> None:
    """Normalize ``chain`` and ``chain_id``."""
    chain_str = config.get("chain")
    if chain_str not in {"main", "test"}:
        chain_str = None
    chain_id_raw = config.get("chain_id")
    if chain_id_raw is None:
        chain_id = 1 if chain_str == "main" else 0
    else:
        try:
            chain_id = int(chain_id_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"chain_id must be an integer: {chain_id_raw!r}"
            ) from exc
    if chain_str is None:
        chain_str = "main" if chain_id == 1 else "test"
    config["chain"] = chain_str
    config["chain_id"] = chain_id


def _setup_storage_limits(config: Dict) -> None:
    """Normalize hot and cold storage keys and create the cold directory."""
    config["hot_storage_limit"] = _parse_int(
        "hot_storage_limit",
        config.get(
            "hot_storage_limit",
            config.get("hot_storage_default_limit", DEFAULT_HOT_STORAGE_LIMIT),
        ),
    )
    config["cold_storage_limit"] = _parse_int(
        "cold_storage_limit",
        config.get("cold_storage_limit", DEFAULT_COLD_STORAGE_LIMIT),
    )

    cold_scale_raw = config.get("cold_storage_scale", DEFAULT_COLD_STORAGE_SCALE)
    if isinstance(cold_scale_raw, str):
        cold_scale = cold_scale_raw.strip().upper()
    else:
        raise ValueError("cold_storage_scale must be a string")
    scale_bytes = {"KB": 1_000, "MB": 1_000_000, "GB": 1_000_000_000}
    if cold_scale not in scale_bytes:
        raise ValueError("cold_storage_scale must be one of: KB, MB, GB")
    config["cold_storage_scale"] = cold_scale
    config["cold_storage_base_size"] = scale_bytes[cold_scale]
    config["cold_storage_max_level_0_files"] = _parse_int(
        "cold_storage_max_level_0_files",
        config.get(
            "cold_storage_max_level_0_files",
            DEFAULT_COLD_STORAGE_MAX_LEVEL_0_FILES,
        ),
        1,
    )

    cold_path_raw = config.get("cold_storage_path")
    if cold_path_raw:
        try:
            path_obj = Path(cold_path_raw)
            path_obj.mkdir(parents=True, exist_ok=True)
            config["cold_storage_path"] = str(path_obj)
        except OSError:
            config["cold_storage_path"] = None
    else:
        config["cold_storage_path"] = None

    sent_path_raw = config.get("sent_transactions_path")
    config["sent_transactions_path"] = (
        str(Path(sent_path_raw)) if sent_path_raw else None
    )


def _setup_logging(config: Dict) -> None:
    """Normalize logging keys."""
    config["logging_retention_days"] = _parse_int(
        "logging_retention_days",
        config.get(
            "logging_retention_days",
            config.get(
                "logging_retention",
                config.get("retention_days", DEFAULT_LOGGING_RETENTION_DAYS),
            ),
        ),
    )
    config["logging_enabled"] = _parse_bool(
        "logging_enabled", config.get("logging_enabled", DEFAULT_LOGGING_ENABLED)
    )
    config["log_level"] = _parse_log_level(
        "log_level", config.get("log_level", DEFAULT_LOG_LEVEL)
    )


def _setup_network(config: Dict) -> None:
    """Normalize port, queue, peer, bootstrap and self lookup keys."""
    config["port"] = _parse_int("port", config.get("port", DEFAULT_PORT))
    if config["port"] < 0:
        raise ValueError("port must be 0 or a positive integer")

    config["incoming_queue_size_limit"] = _parse_int(
        "incoming_queue_size_limit",
        config.get("incoming_queue_size_limit", DEFAULT_INCOMING_QUEUE_SIZE_LIMIT_BYTES),
        0,
    )
    config["incoming_queue_timeout"] = _parse_float(
        "incoming_queue_timeout",
        config.get("incoming_queue_timeout", DEFAULT_INCOMING_QUEUE_TIMEOUT_SECONDS),
        True,
    )
    config["peer_timeout"] = _parse_int(
        "peer_timeout", config.get("peer_timeout", DEFAULT_PEER_TIMEOUT_SECONDS), 1
    )
    interval = _parse_int(
        "peer_timeout_interval",
        config.get("peer_timeout_interval", DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS),
        1,
    )
    config["peer_timeout_interval"] = interval
    config["verify_blockchain_interval"] = _parse_float(
        "verify_blockchain_interval",
        config.get("verify_blockchain_interval", interval),
        False,
    )
    config["bootstrap_retry_interval"] = _parse_int(
        "bootstrap_retry_interval",
        config.get("bootstrap_retry_interval", DEFAULT_BOOTSTRAP_RETRY_INTERVAL_SECONDS),
        1,
    )
    config["self_lookup_rounds"] = _parse_int(
        "self_lookup_rounds",
        config.get("self_lookup_rounds", DEFAULT_SELF_LOOKUP_ROUNDS),
        0,
    )
    config["self_lookup_interval"] = _parse_int(
        "self_lookup_interval",
        config.get("self_lookup_interval", DEFAULT_SELF_LOOKUP_INTERVAL_SECONDS),
        0,
    )


def _setup_storage_requests(config: Dict) -> None:
    """Normalize storage index, price, fetch, provider and batch keys."""
    config["storage_index_interval"] = _parse_int(
        "storage_index_interval",
        config.get("storage_index_interval", DEFAULT_STORAGE_INDEX_INTERVAL_SECONDS),
        1,
    )
    config["storage_index_reply_timeout"] = _parse_float(
        "storage_index_reply_timeout",
        config.get(
            "storage_index_reply_timeout", DEFAULT_STORAGE_INDEX_REPLY_TIMEOUT_SECONDS
        ),
        False,
    )
    config["storage_index_reply_attempts"] = _parse_int(
        "storage_index_reply_attempts",
        config.get(
            "storage_index_reply_attempts", DEFAULT_STORAGE_INDEX_REPLY_ATTEMPTS
        ),
        1,
    )
    config["storage_put_retry_limit"] = _parse_int(
        "storage_put_retry_limit",
        config.get("storage_put_retry_limit", DEFAULT_STORAGE_PUT_RETRY_LIMIT),
        0,
    )
    config["storage_request_minimum_price"] = _parse_int(
        "storage_request_minimum_price",
        config.get("storage_request_minimum_price", DEFAULT_STORAGE_REQUEST_MINIMUM_PRICE),
        0,
    )
    config["storage_request_price_interval"] = _parse_float(
        "storage_request_price_interval",
        config.get(
            "storage_request_price_interval", DEFAULT_STORAGE_REQUEST_PRICE_INTERVAL_SECONDS
        ),
        False,
    )
    storage_fetch_interval = _parse_float(
        "storage_fetch_interval",
        config.get("storage_fetch_interval", DEFAULT_STORAGE_FETCH_INTERVAL_SECONDS),
        True,
    )
    config["storage_fetch_interval"] = storage_fetch_interval
    storage_fetch_retries = _parse_int(
        "storage_fetch_retries",
        config.get("storage_fetch_retries", DEFAULT_STORAGE_FETCH_RETRIES),
        0,
    )
    config["storage_fetch_retries"] = storage_fetch_retries

    expr_request_ttl_raw = config.get("expr_request_ttl")
    if expr_request_ttl_raw is None:
        expr_request_ttl = 2.0 * storage_fetch_retries * storage_fetch_interval
        if expr_request_ttl <= 0:
            expr_request_ttl = DEFAULT_EXPR_REQUEST_TTL_SECONDS
    else:
        if isinstance(expr_request_ttl_raw, bool) or not isinstance(
            expr_request_ttl_raw, (int, float)
        ):
            raise ValueError(
                f"expr_request_ttl must be a number: {expr_request_ttl_raw!r}"
            )
        expr_request_ttl = float(expr_request_ttl_raw)
        if expr_request_ttl <= 0:
            raise ValueError("expr_request_ttl must be a positive number")
    config["expr_request_ttl"] = expr_request_ttl

    config["is_storage_provider"] = _parse_bool(
        "is_storage_provider", config.get("is_storage_provider", False)
    )
    config["long_term_storage_interval"] = _parse_float(
        "long_term_storage_interval",
        config.get(
            "long_term_storage_interval", DEFAULT_LONG_TERM_STORAGE_INTERVAL_SECONDS
        ),
        False,
    )

    from astreum.communication.message_pow import MAX_UDP_DATAGRAM_BYTES
    from astreum.communication.storage_request.model import (
        SCOPED_GET_ENTRY_BYTES,
        get_body_budget,
        max_batch_entries,
        max_get_entry_bytes,
    )

    batch_budget_raw = config.get(
        "storage_put_batch_max_bytes", DEFAULT_STORAGE_PUT_BATCH_MAX_BYTES
    )
    if isinstance(batch_budget_raw, bool):
        raise ValueError(
            f"storage_put_batch_max_bytes must be an integer: {batch_budget_raw!r}"
        )
    batch_budget = _parse_int("storage_put_batch_max_bytes", batch_budget_raw)
    if batch_budget > MAX_UDP_DATAGRAM_BYTES:
        raise ValueError(
            f"storage_put_batch_max_bytes must be at most {MAX_UDP_DATAGRAM_BYTES}"
        )
    if max_batch_entries(batch_budget) < 2:
        raise ValueError(
            "storage_put_batch_max_bytes too small to hold at least 2 entries"
        )
    config["storage_put_batch_max_bytes"] = batch_budget

    get_budget_raw = config.get(
        "storage_get_batch_max_bytes", DEFAULT_STORAGE_GET_BATCH_MAX_BYTES
    )
    if isinstance(get_budget_raw, bool):
        raise ValueError(
            f"storage_get_batch_max_bytes must be an integer: {get_budget_raw!r}"
        )
    get_budget = _parse_int("storage_get_batch_max_bytes", get_budget_raw)
    if get_budget > MAX_UDP_DATAGRAM_BYTES:
        raise ValueError(
            f"storage_get_batch_max_bytes must be at most {MAX_UDP_DATAGRAM_BYTES}"
        )
    shape_max_raw = config.get(
        "storage_shape_max_bytes", DEFAULT_STORAGE_SHAPE_MAX_BYTES
    )
    if isinstance(shape_max_raw, bool):
        raise ValueError(
            f"storage_shape_max_bytes must be an integer: {shape_max_raw!r}"
        )
    shape_max = _parse_int("storage_shape_max_bytes", shape_max_raw, 1)
    radix_max_raw = config.get(
        "storage_radix_key_max_bytes", DEFAULT_STORAGE_RADIX_KEY_MAX_BYTES
    )
    if isinstance(radix_max_raw, bool):
        raise ValueError(
            f"storage_radix_key_max_bytes must be an integer: {radix_max_raw!r}"
        )
    radix_max = _parse_int("storage_radix_key_max_bytes", radix_max_raw, 1)
    # The budget must hold the longest entry and one more scoped entry.
    if (
        get_body_budget(get_budget)
        < max_get_entry_bytes(shape_max, radix_max) + SCOPED_GET_ENTRY_BYTES
    ):
        raise ValueError(
            "storage_get_batch_max_bytes too small to hold the longest shaped "
            "entry and one scoped entry"
        )
    config["storage_get_batch_max_bytes"] = get_budget
    config["storage_shape_max_bytes"] = shape_max
    config["storage_radix_key_max_bytes"] = radix_max

    flush_interval_raw = config.get(
        "storage_request_flush_interval",
        DEFAULT_STORAGE_REQUEST_FLUSH_INTERVAL_SECONDS,
    )
    if isinstance(flush_interval_raw, bool):
        raise ValueError(
            f"storage_request_flush_interval must be a number: {flush_interval_raw!r}"
        )
    config["storage_request_flush_interval"] = _parse_float(
        "storage_request_flush_interval", flush_interval_raw, False
    )

    found_pages_raw = config.get(
        "storage_found_max_pages", DEFAULT_STORAGE_FOUND_MAX_PAGES
    )
    if isinstance(found_pages_raw, bool) or not isinstance(found_pages_raw, int):
        raise ValueError(
            f"storage_found_max_pages must be an integer: {found_pages_raw!r}"
        )
    if found_pages_raw <= 0:
        raise ValueError("storage_found_max_pages must be a positive integer")
    if found_pages_raw > 0xFFFF:
        raise ValueError("storage_found_max_pages must be at most 65535")
    config["storage_found_max_pages"] = found_pages_raw

    found_bytes_raw = config.get(
        "storage_found_max_bytes", DEFAULT_STORAGE_FOUND_MAX_BYTES
    )
    if isinstance(found_bytes_raw, bool):
        raise ValueError(
            f"storage_found_max_bytes must be an integer: {found_bytes_raw!r}"
        )
    found_bytes = _parse_int("storage_found_max_bytes", found_bytes_raw)
    if found_bytes < 256:
        raise ValueError("storage_found_max_bytes must be at least 256")
    if found_bytes > MAX_UDP_DATAGRAM_BYTES:
        raise ValueError(
            f"storage_found_max_bytes must be at most {MAX_UDP_DATAGRAM_BYTES}"
        )
    config["storage_found_max_bytes"] = found_bytes


def _setup_storage_claim(config: Dict) -> None:
    """Normalize the claim worker start values and the claim fee keys.

    A missing band key gives ``DEFAULT_STORAGE_CLAIM_BAND``; an explicit
    ``None`` start value gives ``None``.
    """
    band_raw = config.get("storage_claim_band", DEFAULT_STORAGE_CLAIM_BAND)
    if band_raw is None:
        config["storage_claim_band"] = None
    else:
        config["storage_claim_band"] = _parse_int(
            "storage_claim_band", band_raw, 1
        )
    if config.get("storage_claim_hash_rate") is None:
        config["storage_claim_hash_rate"] = None
    else:
        config["storage_claim_hash_rate"] = _parse_float(
            "storage_claim_hash_rate", config["storage_claim_hash_rate"], False
        )
        if not math.isfinite(config["storage_claim_hash_rate"]):
            raise ValueError("storage_claim_hash_rate must be a finite number")
    if config.get("storage_claim_inclusion_delay") is None:
        config["storage_claim_inclusion_delay"] = None
    else:
        config["storage_claim_inclusion_delay"] = _parse_int(
            "storage_claim_inclusion_delay", config["storage_claim_inclusion_delay"], 1
        )
    config["storage_claim_fee_window"] = _parse_int(
        "storage_claim_fee_window",
        config.get("storage_claim_fee_window", DEFAULT_STORAGE_CLAIM_FEE_WINDOW),
        1,
    )
    config["storage_claim_fee_samples"] = _parse_int(
        "storage_claim_fee_samples",
        config.get("storage_claim_fee_samples", DEFAULT_STORAGE_CLAIM_FEE_SAMPLES),
        1,
    )
    config["storage_target_return"] = _parse_float(
        "storage_target_return",
        config.get("storage_target_return", DEFAULT_STORAGE_TARGET_RETURN),
        False,
    )
    config["storage_claim_poll_seconds"] = _parse_int(
        "storage_claim_poll_seconds",
        config.get("storage_claim_poll_seconds", DEFAULT_STORAGE_CLAIM_POLL_SECONDS),
        1,
    )
    config["storage_bond_autopay"] = _parse_bool(
        "storage_bond_autopay", config.get("storage_bond_autopay", False)
    )


def _setup_verification(config: Dict) -> None:
    """Normalize fair use, verification and message timestamp keys."""
    config["fair_use_limit"] = _parse_int(
        "fair_use_limit", config.get("fair_use_limit", DEFAULT_FAIR_USE_LIMIT_BYTES), 0
    )
    config["fair_use_ratio"] = _parse_float(
        "fair_use_ratio", config.get("fair_use_ratio", DEFAULT_FAIR_USE_RATIO), True
    )
    config["verification_max_stale_seconds"] = _parse_int(
        "verification_max_stale_seconds",
        config.get(
            "verification_max_stale_seconds", DEFAULT_VERIFICATION_MAX_STALE_SECONDS
        ),
        0,
    )
    config["verification_max_future_skew"] = _parse_int(
        "verification_max_future_skew",
        config.get(
            "verification_max_future_skew", DEFAULT_VERIFICATION_MAX_FUTURE_SKEW_SECONDS
        ),
        0,
    )
    config["message_timestamp_window"] = _parse_int(
        "message_timestamp_window",
        config.get("message_timestamp_window", DEFAULT_MESSAGE_TIMESTAMP_WINDOW_SECONDS),
        0,
    )


def _setup_auth(config: Dict) -> None:
    """Normalize the auth budget, key size, and verifier cost keys."""
    config["max_auth_cost"] = _parse_int(
        "max_auth_cost", config.get("max_auth_cost", DEFAULT_MAX_AUTH_COST), 1
    )
    config["max_auth_key_bytes"] = _parse_int(
        "max_auth_key_bytes",
        config.get("max_auth_key_bytes", DEFAULT_MAX_AUTH_KEY_BYTES),
        1,
    )
    config["ed25519_verify_cost"] = _parse_int(
        "ed25519_verify_cost",
        config.get("ed25519_verify_cost", DEFAULT_ED25519_VERIFY_COST),
        1,
    )


def _setup_machine(config: Dict) -> None:
    """Normalize the machine acceleration setting."""
    config["machine_auto_compilation"] = _parse_bool(
        "machine_auto_compilation",
        config.get(
            "machine_auto_compilation", DEFAULT_MACHINE_AUTO_COMPILATION
        ),
    )


def _setup_block_limits(config: Dict) -> None:
    """Normalize the block and mempool limits."""
    config["max_tx_per_block"] = _parse_int(
        "max_tx_per_block",
        config.get("max_tx_per_block", DEFAULT_MAX_TX_PER_BLOCK),
        0,
    )
    config["max_storage_proofs_per_block"] = _parse_int(
        "max_storage_proofs_per_block",
        config.get(
            "max_storage_proofs_per_block", DEFAULT_MAX_STORAGE_PROOFS_PER_BLOCK
        ),
        0,
    )
    config["max_mempool_txs"] = _parse_int(
        "max_mempool_txs",
        config.get("max_mempool_txs", DEFAULT_MAX_MEMPOOL_TXS),
        0,
    )


def _key_algo_items(cell: Expr) -> list:
    """Return the items of a fully loaded list cell, head first.

    Args:
        cell: The expression to read as a list.

    Returns:
        The items of the list, without the trailing nil.

    Raises:
        ValueError: If a cell of the list is missing or is not a list.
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


def _parse_key_algo(name: str, raw) -> Expr:
    """Check one key algorithm ref and return its expression.

    The only accepted shape is ``(block_id expr_id ref)``: a three-item
    list of two 32-byte values and the ``ref`` symbol. A string is parsed.

    Args:
        name: Config key name, used in error messages.
        raw: An ``Expr``, a string, or the default ``Expr``.

    Returns:
        The stored-ref expression.

    Raises:
        ValueError: If ``raw`` is not that shape.
    """
    if isinstance(raw, Expr):
        cell = raw
    elif isinstance(raw, str):
        try:
            cell, rest = parse(tokenize(raw))
        except Exception as exc:
            raise ValueError(f"{name} must be a stored ref: {raw!r}") from exc
        if rest:
            raise ValueError(f"{name} must be a stored ref: {raw!r}")
    else:
        raise ValueError(f"{name} must be a stored ref: {raw!r}")

    try:
        items = _key_algo_items(cell)
    except ValueError as exc:
        raise ValueError(f"{name} must be a stored ref: {raw!r}") from exc
    if len(items) != 3:
        raise ValueError(f"{name} must be a stored ref: {raw!r}")
    block_id, expr_id, marker = items
    if (
        get_expr_builtin_tag(block_id) != "bytes"
        or len(block_id.value) != 32
        or get_expr_builtin_tag(expr_id) != "bytes"
        or len(expr_id.value) != 32
        or get_expr_builtin_tag(marker) != "symbol"
        or marker.value != "ref"
    ):
        raise ValueError(f"{name} must be a stored ref: {raw!r}")
    return cell


def _setup_key_algos(config: Dict) -> None:
    """Normalize the key algorithm refs of the node keys."""
    config["storage_key_algo"] = _parse_key_algo(
        "storage_key_algo",
        config.get("storage_key_algo", DEFAULT_STORAGE_KEY_ALGO),
    )
    config["validation_key_algo"] = _parse_key_algo(
        "validation_key_algo",
        config.get("validation_key_algo", DEFAULT_VALIDATION_KEY_ALGO),
    )
    config["relay_key_algo"] = _parse_key_algo(
        "relay_key_algo",
        config.get("relay_key_algo", DEFAULT_RELAY_KEY_ALGO),
    )


def _setup_seeds(config: Dict) -> None:
    """Normalize seed and verified head keys."""
    if "default_seeds" in config:
        raise ValueError("default_seeds is no longer supported; use default_seed")

    if "default_seed" in config:
        default_seed_raw = config["default_seed"]
    else:
        default_seed_raw = DEFAULT_SEED

    if default_seed_raw is None:
        config["default_seed"] = None
    elif isinstance(default_seed_raw, str):
        config["default_seed"] = default_seed_raw
    else:
        raise ValueError("default_seed must be a string or None")

    additional_seeds_raw = config.get("additional_seeds", [])
    if isinstance(additional_seeds_raw, (list, tuple)):
        config["additional_seeds"] = list(additional_seeds_raw)
    else:
        raise ValueError("additional_seeds must be a list of strings")

    verified_up_to_raw = config.get("verified_up_to")
    if verified_up_to_raw in (None, ""):
        config["verified_up_to"] = None
    elif isinstance(verified_up_to_raw, str):
        config["verified_up_to"] = verified_up_to_raw
    else:
        raise ValueError("verified_up_to must be a hex string or None")


def _setup_keys(config: Dict) -> None:
    """Load or generate secret keys and derive public keys.

    Reads and may write ``storage.txt`` in the user data directory.
    """
    validation_secret_key_str_raw = config.get("validation_secret_key_str")
    if validation_secret_key_str_raw and isinstance(validation_secret_key_str_raw, str):
        secret_bytes = bytes.fromhex(validation_secret_key_str_raw.strip())
        config["validation_secret_key"] = ed25519.Ed25519PrivateKey.from_private_bytes(
            secret_bytes
        )

    validation_secret_key_raw = config.get("validation_secret_key")
    if validation_secret_key_raw in (None, ""):
        config["validation_secret_key"] = None
    elif isinstance(validation_secret_key_raw, ed25519.Ed25519PrivateKey):
        config["validation_secret_key"] = validation_secret_key_raw
    elif isinstance(validation_secret_key_raw, str):
        validation_secret_key = validation_secret_key_raw.strip()
        try:
            validation_secret_key_bytes = bytes.fromhex(validation_secret_key)
        except ValueError as exc:
            raise ValueError("validation_secret_key must be hex-encoded bytes") from exc
        try:
            config["validation_secret_key"] = ed25519.Ed25519PrivateKey.from_private_bytes(
                validation_secret_key_bytes
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "validation_secret_key must be a valid raw Ed25519 private key (32-byte hex)"
            ) from exc
    else:
        raise ValueError(
            "validation_secret_key must be a hex string, Ed25519 private key, or None"
        )

    storage_secret_key_raw = config.get("storage_secret_key")

    if storage_secret_key_raw is None or storage_secret_key_raw == "":
        from astreum.utils.data import ensure_data_dir
        key_path = ensure_data_dir() / "accounts" / "storage.txt"
        if key_path.exists():
            storage_secret_key_raw = key_path.read_text().strip()
            if storage_secret_key_raw.startswith("0x") or storage_secret_key_raw.startswith("0X"):
                storage_secret_key_raw = storage_secret_key_raw[2:]
        else:
            key = ed25519.Ed25519PrivateKey.generate()
            key_path.write_text("0x" + key.private_bytes_raw().hex())
            config["storage_secret_key"] = key

    if isinstance(storage_secret_key_raw, ed25519.Ed25519PrivateKey):
        config["storage_secret_key"] = storage_secret_key_raw
    elif isinstance(storage_secret_key_raw, str):
        secret_key_str = storage_secret_key_raw.strip()
        try:
            storage_secret_key_bytes = bytes.fromhex(secret_key_str)
        except ValueError as exc:
            raise ValueError("storage_secret_key must be hex-encoded bytes") from exc
        try:
            config["storage_secret_key"] = ed25519.Ed25519PrivateKey.from_private_bytes(
                storage_secret_key_bytes
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "storage_secret_key must be a valid raw Ed25519 private key (32-byte hex)"
            ) from exc
    elif config.get("storage_secret_key") is None:
        raise ValueError(
            "storage_secret_key must be a hex string or Ed25519PrivateKey"
        )

    storage_public_key = config["storage_secret_key"].public_key()
    config["storage_public_key"] = storage_public_key
    config["storage_public_key_bytes"] = storage_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    validation_public_key = (
        config["validation_secret_key"].public_key()
        if config.get("validation_secret_key") is not None
        else None
    )
    config["validation_public_key"] = validation_public_key
    config["validation_public_key_bytes"] = (
        validation_public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if validation_public_key is not None
        else None
    )


_UNSET_BY_SETUP = (
    "use_ipv6",
    "verbose",
    "logger_name",
    "relay_secret_key",
    "latest_block_hash",
    "relay_public_key",
    "relay_public_key_bytes",
    "validation_address",
)


def _build_node_config(values: Dict) -> NodeConfig:
    """Build a ``NodeConfig`` from a normalized dictionary.

    Keys that ``NodeConfig`` does not know are ignored. Keys in
    ``_UNSET_BY_SETUP`` are optional because ``config_setup`` does not set them.

    Args:
        values: The dictionary after all setup sections ran.

    Returns:
        A new ``NodeConfig``.
    """
    fields = {}
    for name in vars(NodeConfig()):
        if name in _UNSET_BY_SETUP:
            if name in values:
                fields[name] = values[name]
        else:
            fields[name] = values[name]
    return NodeConfig(**fields)


def config_setup(config: Optional[Dict] = None) -> NodeConfig:
    """Normalize configuration values before the node starts.

    The caller's dictionary does not change. Cold storage and the account
    ``storage.txt`` file can be created or read as before.

    Args:
        config: Configuration dictionary to normalize. When ``None``, the
            defaults are used.

    Returns:
        A new ``NodeConfig`` with the normalized values.

    Raises:
        ValueError: If a value is not valid.
    """
    values = dict(config) if config is not None else {}
    _setup_chain(values)
    _setup_storage_limits(values)
    _setup_storage_claim(values)
    _setup_logging(values)
    _setup_network(values)
    _setup_storage_requests(values)
    _setup_verification(values)
    _setup_auth(values)
    _setup_machine(values)
    _setup_block_limits(values)
    _setup_key_algos(values)
    _setup_seeds(values)
    _setup_keys(values)
    return _build_node_config(values)
