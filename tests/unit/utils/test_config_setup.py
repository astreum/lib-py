import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.consensus.verification.ed25519 import ED25519_AUTH_HASH
from astreum.expression import ZERO32
from astreum.expression.refs import stored_ref_target
from astreum.node import Node
from astreum.utils import config as config_module
from astreum.utils.config import config_setup

# (key, minimum, default). minimum: None, 0 (non-negative) or 1 (positive).
INT_KEYS = [
    ("hot_storage_limit", None, config_module.DEFAULT_HOT_STORAGE_LIMIT),
    ("cold_storage_limit", None, config_module.DEFAULT_COLD_STORAGE_LIMIT),
    (
        "cold_storage_max_level_0_files",
        1,
        config_module.DEFAULT_COLD_STORAGE_MAX_LEVEL_0_FILES,
    ),
    ("logging_retention_days", None, config_module.DEFAULT_LOGGING_RETENTION_DAYS),
    ("incoming_queue_size_limit", 0, config_module.DEFAULT_INCOMING_QUEUE_SIZE_LIMIT_BYTES),
    ("peer_timeout", 1, config_module.DEFAULT_PEER_TIMEOUT_SECONDS),
    ("peer_timeout_interval", 1, config_module.DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS),
    ("bootstrap_retry_interval", 1, config_module.DEFAULT_BOOTSTRAP_RETRY_INTERVAL_SECONDS),
    ("self_lookup_rounds", 0, config_module.DEFAULT_SELF_LOOKUP_ROUNDS),
    ("self_lookup_interval", 0, config_module.DEFAULT_SELF_LOOKUP_INTERVAL_SECONDS),
    ("storage_index_interval", 1, config_module.DEFAULT_STORAGE_INDEX_INTERVAL_SECONDS),
    ("storage_index_reply_attempts", 1, config_module.DEFAULT_STORAGE_INDEX_REPLY_ATTEMPTS),
    ("storage_put_retry_limit", 0, config_module.DEFAULT_STORAGE_PUT_RETRY_LIMIT),
    ("storage_request_minimum_price", 0, config_module.DEFAULT_STORAGE_REQUEST_MINIMUM_PRICE),
    ("storage_fetch_retries", 0, config_module.DEFAULT_STORAGE_FETCH_RETRIES),
    ("fair_use_limit", 0, config_module.DEFAULT_FAIR_USE_LIMIT_BYTES),
    ("verification_max_stale_seconds", 0, config_module.DEFAULT_VERIFICATION_MAX_STALE_SECONDS),
    ("verification_max_future_skew", 0, config_module.DEFAULT_VERIFICATION_MAX_FUTURE_SKEW_SECONDS),
    ("message_timestamp_window", 0, config_module.DEFAULT_MESSAGE_TIMESTAMP_WINDOW_SECONDS),
    ("max_auth_cost", 1, config_module.DEFAULT_MAX_AUTH_COST),
    ("max_auth_key_bytes", 1, config_module.DEFAULT_MAX_AUTH_KEY_BYTES),
    ("ed25519_verify_cost", 1, config_module.DEFAULT_ED25519_VERIFY_COST),
    ("max_tx_per_block", 0, config_module.DEFAULT_MAX_TX_PER_BLOCK),
    (
        "max_storage_proofs_per_block",
        0,
        config_module.DEFAULT_MAX_STORAGE_PROOFS_PER_BLOCK,
    ),
    ("max_mempool_txs", 0, config_module.DEFAULT_MAX_MEMPOOL_TXS),
]

# (key, allow_zero, default)
FLOAT_KEYS = [
    ("incoming_queue_timeout", True, config_module.DEFAULT_INCOMING_QUEUE_TIMEOUT_SECONDS),
    ("verify_blockchain_interval", False, float(config_module.DEFAULT_PEER_TIMEOUT_INTERVAL_SECONDS)),
    ("storage_request_price_interval", False, config_module.DEFAULT_STORAGE_REQUEST_PRICE_INTERVAL_SECONDS),
    ("storage_index_reply_timeout", False, config_module.DEFAULT_STORAGE_INDEX_REPLY_TIMEOUT_SECONDS),
    ("storage_fetch_interval", True, config_module.DEFAULT_STORAGE_FETCH_INTERVAL_SECONDS),
    ("long_term_storage_interval", False, config_module.DEFAULT_LONG_TERM_STORAGE_INTERVAL_SECONDS),
    ("fair_use_ratio", True, config_module.DEFAULT_FAIR_USE_RATIO),
    ("storage_request_flush_interval", False, config_module.DEFAULT_STORAGE_REQUEST_FLUSH_INTERVAL_SECONDS),
]

RANGE_WORDS = {0: "a non-negative integer", 1: "a positive integer"}


class _ConfigCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        accounts = Path(self._tmp.name) / "accounts"
        accounts.mkdir()
        patcher = mock.patch(
            "astreum.utils.data.ensure_data_dir", return_value=Path(self._tmp.name)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, **overrides):
        return config_setup({"default_seed": None, **overrides})


class TestIntegerKeys(_ConfigCase):
    def test_integer_keys_table(self):
        for key, minimum, default in INT_KEYS:
            with self.subTest(key=key):
                self.assertEqual(getattr(self.build(), key), default)
                with self.assertRaises(ValueError) as ctx:
                    self.build(**{key: "soon"})
                self.assertEqual(str(ctx.exception), f"{key} must be an integer: 'soon'")
                if minimum is not None:
                    with self.assertRaises(ValueError) as ctx:
                        self.build(**{key: -1 if minimum == 0 else 0})
                    self.assertEqual(
                        str(ctx.exception), f"{key} must be {RANGE_WORDS[minimum]}"
                    )
                result = self.build(**{key: "7"})
                self.assertEqual(getattr(result, key), 7)
                self.assertIsInstance(getattr(result, key), int)

    def test_port(self):
        self.assertEqual(self.build().port, config_module.DEFAULT_PORT)
        self.assertEqual(self.build(port=0).port, 0)
        with self.assertRaises(ValueError) as ctx:
            self.build(port=-1)
        self.assertEqual(str(ctx.exception), "port must be 0 or a positive integer")
        with self.assertRaises(ValueError) as ctx:
            self.build(port="x")
        self.assertEqual(str(ctx.exception), "port must be an integer: 'x'")


class TestFloatKeys(_ConfigCase):
    def test_float_keys_table(self):
        for key, allow_zero, default in FLOAT_KEYS:
            with self.subTest(key=key):
                self.assertEqual(getattr(self.build(), key), default)
                with self.assertRaises(ValueError) as ctx:
                    self.build(**{key: "soon"})
                self.assertEqual(str(ctx.exception), f"{key} must be a number: 'soon'")
                word = "a non-negative number" if allow_zero else "a positive number"
                bad = -1 if allow_zero else 0
                with self.assertRaises(ValueError) as ctx:
                    self.build(**{key: bad})
                self.assertEqual(str(ctx.exception), f"{key} must be {word}")
                result = self.build(**{key: "2.5"})
                self.assertEqual(getattr(result, key), 2.5)
                self.assertIsInstance(getattr(result, key), float)


class TestIndexSeekKeys(_ConfigCase):
    def test_defaults(self):
        result = self.build()
        self.assertEqual(result.storage_index_reply_timeout, 5.0)
        self.assertEqual(result.storage_index_reply_attempts, 3)
        self.assertEqual(result.storage_put_retry_limit, 3)

    def test_reply_timeout_rejects_zero_and_negative(self):
        for bad in (0, -1):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError) as ctx:
                    self.build(storage_index_reply_timeout=bad)
                self.assertEqual(
                    str(ctx.exception),
                    "storage_index_reply_timeout must be a positive number",
                )

    def test_reply_attempts_rejects_zero_and_negative(self):
        for bad in (0, -1):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError) as ctx:
                    self.build(storage_index_reply_attempts=bad)
                self.assertEqual(
                    str(ctx.exception),
                    "storage_index_reply_attempts must be a positive integer",
                )

    def test_put_retry_limit_accepts_zero_and_rejects_negative(self):
        self.assertEqual(
            self.build(storage_put_retry_limit=0).storage_put_retry_limit, 0
        )
        with self.assertRaises(ValueError) as ctx:
            self.build(storage_put_retry_limit=-1)
        self.assertEqual(
            str(ctx.exception),
            "storage_put_retry_limit must be a non-negative integer",
        )


class TestStorageClaimKeys(_ConfigCase):
    NAMES = (
        "storage_claim_band",
        "storage_claim_hash_rate",
        "storage_claim_inclusion_delay",
    )

    def test_storage_claim_keys_defaults(self):
        result = self.build()
        self.assertEqual(
            result.storage_claim_band, config_module.DEFAULT_STORAGE_CLAIM_BAND
        )
        self.assertIsNone(result.storage_claim_hash_rate)
        self.assertIsNone(result.storage_claim_inclusion_delay)
        result = self.build(**{name: None for name in self.NAMES})
        for name in self.NAMES:
            self.assertIsNone(getattr(result, name))

    def test_storage_claim_keys_parsed(self):
        result = self.build(
            storage_claim_band="4",
            storage_claim_hash_rate=1.5e6,
            storage_claim_inclusion_delay=2,
        )
        self.assertEqual(result.storage_claim_band, 4)
        self.assertIsInstance(result.storage_claim_band, int)
        self.assertEqual(result.storage_claim_hash_rate, 1.5e6)
        self.assertIsInstance(result.storage_claim_hash_rate, float)
        self.assertEqual(result.storage_claim_inclusion_delay, 2)
        self.assertIsInstance(result.storage_claim_inclusion_delay, int)

    def test_storage_claim_keys_rejected(self):
        for key in self.NAMES:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    self.build(**{key: 0})
                with self.assertRaises(ValueError):
                    self.build(**{key: "soon"})

    def test_storage_claim_hash_rate_rejects_non_finite(self):
        for value in (float("nan"), float("inf"), "nan", "inf"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.build(storage_claim_hash_rate=value)

    def test_storage_claim_fee_keys_default(self):
        result = self.build()
        self.assertEqual(result.storage_claim_fee_window, 65_536)
        self.assertEqual(result.storage_claim_fee_samples, 64)

    def test_storage_claim_fee_keys_parsed(self):
        result = self.build(
            storage_claim_fee_window="1000",
            storage_claim_fee_samples="32",
        )
        self.assertEqual(result.storage_claim_fee_window, 1000)
        self.assertEqual(result.storage_claim_fee_samples, 32)

    def test_storage_claim_fee_keys_rejected(self):
        with self.assertRaises(ValueError):
            self.build(storage_claim_fee_window=0)
        with self.assertRaises(ValueError):
            self.build(storage_claim_fee_samples=0)


class TestStorageProfitKeys(_ConfigCase):
    def test_defaults(self):
        result = self.build()
        self.assertAlmostEqual(
            result.storage_target_return, (1.10 ** (1 / 365) - 1) * 100, places=9
        )
        self.assertIsInstance(result.storage_target_return, float)
        self.assertEqual(result.storage_claim_poll_seconds, 2)
        self.assertIs(result.storage_bond_autopay, False)
        self.assertFalse(hasattr(result, "storage_bond_runway_blocks"))
        self.assertFalse(hasattr(result, "storage_bond_close_horizon_blocks"))

    def test_explicit_values_round_trip(self):
        result = self.build(
            storage_target_return="0.05",
            storage_claim_poll_seconds="5",
            storage_bond_autopay=True,
        )
        self.assertEqual(result.storage_target_return, 0.05)
        self.assertIsInstance(result.storage_target_return, float)
        self.assertEqual(result.storage_claim_poll_seconds, 5)
        self.assertIsInstance(result.storage_claim_poll_seconds, int)
        self.assertIs(result.storage_bond_autopay, True)

    def test_rejects_values_out_of_range(self):
        with self.assertRaises(ValueError):
            self.build(storage_claim_poll_seconds=0)

    def test_old_settings_with_the_removed_bond_keys_still_load(self):
        result = self.build(
            storage_bond_runway_blocks="100",
            storage_bond_close_horizon_blocks="50",
        )
        self.assertFalse(hasattr(result, "storage_bond_runway_blocks"))
        self.assertFalse(hasattr(result, "storage_bond_close_horizon_blocks"))

    def test_old_settings_with_min_profit_still_load(self):
        result = self.build(storage_claim_min_profit=10**9)
        self.assertFalse(hasattr(result, "storage_claim_min_profit"))

    def test_autopay_rejects_non_boolean(self):
        with self.assertRaises(ValueError):
            self.build(storage_bond_autopay="yes")


class TestBoolKeys(_ConfigCase):
    def test_bool_keys(self):
        for key, default in (
            ("is_storage_provider", False),
            ("logging_enabled", True),
            ("machine_auto_compilation", False),
        ):
            with self.subTest(key=key):
                self.assertEqual(getattr(self.build(), key), default)
                for bad in ("yes", 1):
                    with self.assertRaises(ValueError) as ctx:
                        self.build(**{key: bad})
                    self.assertEqual(str(ctx.exception), f"{key} must be a boolean")
                self.assertTrue(getattr(self.build(**{key: True}), key))
                self.assertFalse(getattr(self.build(**{key: False}), key))

    def test_bool_accepted_as_int_where_it_is_today(self):
        self.assertEqual(self.build(port=True).port, 1)
        self.assertEqual(self.build(hot_storage_limit=True).hot_storage_limit, 1)

    def test_bool_rejected_where_it_is_today(self):
        for key in ("storage_put_batch_max_bytes", "storage_get_batch_max_bytes"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as ctx:
                    self.build(**{key: True})
                self.assertEqual(str(ctx.exception), f"{key} must be an integer: True")
        with self.assertRaises(ValueError) as ctx:
            self.build(storage_request_flush_interval=True)
        self.assertEqual(
            str(ctx.exception), "storage_request_flush_interval must be a number: True"
        )
        for key in ("expr_request_ttl",):
            with self.assertRaises(ValueError):
                self.build(**{key: True})
        with self.assertRaises(ValueError):
            self.build(storage_found_max_pages=True)


class TestAliasesAndDefaults(_ConfigCase):
    def test_aliases(self):
        self.assertEqual(self.build(hot_storage_default_limit="7").hot_storage_limit, 7)
        self.assertEqual(self.build(logging_retention="4").logging_retention_days, 4)
        self.assertEqual(self.build(retention_days="2").logging_retention_days, 2)

    def test_primary_key_wins_over_alias(self):
        result = self.build(hot_storage_limit=5, hot_storage_default_limit=7)
        self.assertEqual(result.hot_storage_limit, 5)
        result = self.build(
            logging_retention_days=1, logging_retention=2, retention_days=3
        )
        self.assertEqual(result.logging_retention_days, 1)

    def test_verify_interval_default_follows_peer_interval(self):
        result = self.build(peer_timeout_interval=30)
        self.assertEqual(result.verify_blockchain_interval, 30.0)

    def test_expr_request_ttl_default_follows_fetch_settings(self):
        result = self.build(storage_fetch_retries=5, storage_fetch_interval=1)
        self.assertEqual(result.expr_request_ttl, 10.0)
        result = self.build(storage_fetch_retries=0)
        self.assertEqual(
            result.expr_request_ttl, config_module.DEFAULT_EXPR_REQUEST_TTL_SECONDS
        )

    def test_unknown_keys_are_ignored(self):
        self.assertFalse(self.build(long_term_storage=True).is_storage_provider)


class TestOrderAndMutation(_ConfigCase):
    def test_error_order(self):
        with self.assertRaises(ValueError) as ctx:
            self.build(peer_timeout="x", port="x")
        self.assertEqual(str(ctx.exception), "port must be an integer: 'x'")
        with self.assertRaises(ValueError) as ctx:
            self.build(storage_fetch_retries="x", peer_timeout="x")
        self.assertEqual(str(ctx.exception), "peer_timeout must be an integer: 'x'")
        with self.assertRaises(ValueError) as ctx:
            self.build(fair_use_ratio="x", storage_put_batch_max_bytes="x")
        self.assertEqual(
            str(ctx.exception), "storage_put_batch_max_bytes must be an integer: 'x'"
        )

    def test_no_shared_default(self):
        for func in (config_setup, Node.__init__):
            default = inspect.signature(func).parameters["config"].default
            self.assertIsNone(default, func)
        first = config_setup()
        second = config_setup()
        self.assertIsNot(first, second)

    def test_none_gives_fresh_dict_with_defaults(self):
        result = config_setup(None)
        self.assertEqual(result.port, config_module.DEFAULT_PORT)
        self.assertIsNotNone(result.storage_secret_key)

    def test_input_dict_unchanged(self):
        given = {"default_seed": None, "port": "9"}
        returned = config_setup(given)
        self.assertEqual(given, {"default_seed": None, "port": "9"})
        self.assertEqual(returned.port, 9)


class TestLogLevel(_ConfigCase):
    def test_default_is_info(self):
        result = self.build()
        self.assertEqual(result.log_level, "INFO")
        self.assertEqual(result.log_level, config_module.DEFAULT_LOG_LEVEL)

    def test_absent_and_none_use_default(self):
        self.assertEqual(self.build(log_level=None).log_level, "INFO")

    def test_names_are_normalized(self):
        for value, expected in (
            ("debug", "DEBUG"),
            ("  Warn ", "WARNING"),
            ("info", "INFO"),
            ("Error", "ERROR"),
            ("fatal", "CRITICAL"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.build(log_level=value).log_level, expected)

    def test_numeric_level_accepted(self):
        self.assertEqual(self.build(log_level=10).log_level, "DEBUG")
        self.assertEqual(self.build(log_level="20").log_level, "INFO")
        self.assertEqual(self.build(log_level=40).log_level, "ERROR")

    def test_bad_value_rejected(self):
        for value in ("loud", "NOTSET", "", 5, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    self.build(log_level=value)
                self.assertIn("log_level", str(ctx.exception))


class TestStorageFoundMaxBytes(_ConfigCase):
    def test_default_is_the_safe_datagram_size(self):
        self.assertEqual(self.build().storage_found_max_bytes, 1232)
        self.assertEqual(
            self.build().storage_found_max_bytes,
            config_module.DEFAULT_STORAGE_FOUND_MAX_BYTES,
        )

    def test_parsed(self):
        self.assertEqual(self.build(storage_found_max_bytes="1200").storage_found_max_bytes, 1200)
        self.assertEqual(self.build(storage_found_max_bytes=1400).storage_found_max_bytes, 1400)
        self.assertEqual(
            self.build(storage_found_max_bytes=65507).storage_found_max_bytes, 65507
        )

    def test_rejected(self):
        for value in (255, 0, -5, 65508, "x", True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    self.build(storage_found_max_bytes=value)
                self.assertIn("storage_found_max_bytes", str(ctx.exception))


class TestKeyAlgoRefs(_ConfigCase):
    KEY_FIELDS = ("storage_key_algo", "validation_key_algo", "relay_key_algo")

    def test_a_valid_ref_round_trips(self):
        block_id = b"\x11" * 32
        expr_id = b"\x22" * 32
        raw = f"(0x{block_id.hex()} 0x{expr_id.hex()} ref)"
        config = self.build(
            storage_key_algo=raw,
            validation_key_algo=raw,
            relay_key_algo=raw,
        )
        for name in self.KEY_FIELDS:
            with self.subTest(name=name):
                self.assertEqual(
                    stored_ref_target(getattr(config, name)),
                    (block_id, expr_id),
                )

    def test_a_two_item_ref_is_rejected(self):
        block_id, expr_id = b"\x11" * 32, b"\x22" * 32
        raw = f"(0x{block_id.hex()} 0x{expr_id.hex()})"
        with self.assertRaises(ValueError):
            self.build(storage_key_algo=raw)

    def test_a_ref_with_a_non_ref_marker_is_rejected(self):
        block_id, expr_id = b"\x11" * 32, b"\x22" * 32
        raw = f"(0x{block_id.hex()} 0x{expr_id.hex()} notref)"
        with self.assertRaises(ValueError):
            self.build(storage_key_algo=raw)

    def test_the_default_resolves_to_the_shipped_verifier(self):
        config = self.build()
        for name in self.KEY_FIELDS:
            with self.subTest(name=name):
                self.assertEqual(
                    stored_ref_target(getattr(config, name)),
                    (ZERO32, ED25519_AUTH_HASH),
                )


class TestParsers(unittest.TestCase):
    def test_parse_int(self):
        parse = config_module._parse_int
        self.assertEqual(parse("k", "5"), 5)
        self.assertEqual(parse("k", -3), -3)
        self.assertEqual(parse("k", 0, 0), 0)
        with self.assertRaises(ValueError):
            parse("k", None)
        with self.assertRaises(ValueError):
            parse("k", -1, 0)
        with self.assertRaises(ValueError):
            parse("k", 0, 1)

    def test_parse_float(self):
        parse = config_module._parse_float
        self.assertEqual(parse("k", "1.5", False), 1.5)
        self.assertEqual(parse("k", 0, True), 0.0)
        with self.assertRaises(ValueError):
            parse("k", 0, False)
        with self.assertRaises(ValueError):
            parse("k", -0.1, True)
        with self.assertRaises(ValueError):
            parse("k", None, True)

    def test_parse_bool(self):
        parse = config_module._parse_bool
        self.assertIs(parse("k", True), True)
        with self.assertRaises(ValueError):
            parse("k", 1)


if __name__ == "__main__":
    unittest.main()
