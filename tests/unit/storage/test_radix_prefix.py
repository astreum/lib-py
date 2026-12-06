"""Prefix-key inserts in the radix trie.

These tests cover the order that used to raise ``IndexError`` in
``_split_and_insert``: a short key inserted after a longer key that it
prefixes.
"""

from __future__ import annotations

import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.models.accounts import _trie_nodes_exprs  # noqa: E402
from astreum.expression import int_  # noqa: E402
from astreum.node import Node  # noqa: E402
from astreum.storage.cold import put_expr_in_cold_storage  # noqa: E402
from astreum.storage.radix import (  # noqa: E402
    RadixTree,
    get_all_from_radix_tree,
    get_from_radix_tree,
    put_in_radix_tree,
)

RANDOM_SEED = 20261206
PROPERTY_TRIALS = 200
MAX_KEYS = 40
MAX_KEY_BYTES = 6


def _build(items):
    tree = RadixTree()
    for key, value in items:
        put_in_radix_tree(tree, None, key, int_(value))
    return tree


class TestRadixPrefix(unittest.TestCase):
    def _assert_value(self, tree, key, expected):
        got = get_from_radix_tree(tree, None, key)
        self.assertIsNotNone(got, f"no value at {repr(key)}")
        self.assertEqual(got.value, expected, f"wrong value at {repr(key)}")

    def test_short_after_long(self):
        tree = RadixTree()
        put_in_radix_tree(tree, None, b"abc_long", int_(1))
        put_in_radix_tree(tree, None, b"abc", int_(2))
        self._assert_value(tree, b"abc_long", 1)
        self._assert_value(tree, b"abc", 2)

    def test_long_after_short(self):
        tree = RadixTree()
        put_in_radix_tree(tree, None, b"abc", int_(2))
        put_in_radix_tree(tree, None, b"abc_long", int_(1))
        self._assert_value(tree, b"abc", 2)
        self._assert_value(tree, b"abc_long", 1)

    def test_env_prefix_pair(self):
        tree = RadixTree()
        put_in_radix_tree(tree, None, b"encode32", int_(1))
        put_in_radix_tree(tree, None, b"encode", int_(2))
        self._assert_value(tree, b"encode32", 1)
        self._assert_value(tree, b"encode", 2)


class TestRadixPrefixProperty(unittest.TestCase):
    def test_random_orders_round_trip(self):
        rng = random.Random(RANDOM_SEED)
        for _ in range(PROPERTY_TRIALS):
            count = rng.randint(0, MAX_KEYS)
            keys = set()
            while len(keys) < count:
                size = rng.randint(0, MAX_KEY_BYTES)
                keys.add(bytes(rng.randrange(256) for _ in range(size)))
            items = [(key, index + 1) for index, key in enumerate(keys)]
            rng.shuffle(items)

            tree = _build(items)
            got = get_all_from_radix_tree(tree, None)
            self.assertEqual(set(got), {key for key, _ in items})
            for key, value in items:
                self.assertEqual(got[key].hash(), int_(value).hash())


class TestRadixPrefixHash(unittest.TestCase):
    def test_same_key_set_has_the_same_root_hash(self):
        keys = [
            b"",
            b"a",
            b"ab",
            b"abc",
            b"abc_long",
            b"encode",
            b"encode32",
            b"\x00",
            b"\x80",
        ]
        values = {key: index + 1 for index, key in enumerate(keys)}
        forward = _build([(key, values[key]) for key in keys])
        backward = _build([(key, values[key]) for key in reversed(keys)])
        self.assertEqual(forward.root_hash, backward.root_hash)
        self.assertEqual(
            set(get_all_from_radix_tree(forward, None)),
            set(get_all_from_radix_tree(backward, None)),
        )

    def test_random_orders_share_the_root_hash(self):
        rng = random.Random(RANDOM_SEED)
        for _ in range(PROPERTY_TRIALS):
            count = rng.randint(0, MAX_KEYS)
            keys = set()
            while len(keys) < count:
                size = rng.randint(0, MAX_KEY_BYTES)
                keys.add(bytes(rng.randrange(256) for _ in range(size)))
            items = [(key, index + 1) for index, key in enumerate(keys)]
            first = list(items)
            second = list(items)
            rng.shuffle(first)
            rng.shuffle(second)
            self.assertEqual(_build(first).root_hash, _build(second).root_hash)


class TestRadixPrefixEdges(unittest.TestCase):
    def _assert_value(self, tree, key, expected):
        got = get_from_radix_tree(tree, None, key)
        self.assertIsNotNone(got, f"no value at {repr(key)}")
        self.assertEqual(got.value, expected, f"wrong value at {repr(key)}")

    def test_empty_key_after_a_key(self):
        tree = _build([(b"abc", 1)])
        put_in_radix_tree(tree, None, b"", int_(2))
        self._assert_value(tree, b"", 2)
        self._assert_value(tree, b"abc", 1)

    def test_key_after_an_empty_key(self):
        tree = _build([(b"", 2)])
        put_in_radix_tree(tree, None, b"abc", int_(1))
        self._assert_value(tree, b"", 2)
        self._assert_value(tree, b"abc", 1)

    def test_no_common_bit(self):
        tree = _build([(b"\x00", 1), (b"\x80", 2)])
        self._assert_value(tree, b"\x00", 1)
        self._assert_value(tree, b"\x80", 2)

    def test_prefix_of_an_internal_node_with_a_value(self):
        tree = _build([(b"abc", 1), (b"abcd", 2), (b"abce", 3)])
        put_in_radix_tree(tree, None, b"ab", int_(4))
        values = {
            key: value.value
            for key, value in get_all_from_radix_tree(tree, None).items()
        }
        self.assertEqual(
            values,
            {b"ab": 4, b"abc": 1, b"abcd": 2, b"abce": 3},
        )

    def test_duplicate_key_after_a_prefix_insert(self):
        tree = _build([(b"abc_long", 1), (b"abc", 2)])
        put_in_radix_tree(tree, None, b"abc", int_(3))
        self._assert_value(tree, b"abc", 3)
        self._assert_value(tree, b"abc_long", 1)


class TestRadixPrefixStoredTree(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.node = Node(
            {
                "cold_storage_path": self.temp_dir.name,
                "cold_storage_scale": "KB",
                "cold_storage_base_size": 10 * 1024 * 1024,
                "default_seed": None,
                "verbose": False,
            }
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def _store(self, tree):
        for expr in _trie_nodes_exprs(tree):
            self.assertTrue(put_expr_in_cold_storage(self.node, expr))

    def test_prefix_insert_on_a_stored_tree(self):
        first = RadixTree()
        put_in_radix_tree(first, self.node, b"abc_long", int_(1))
        self._store(first)

        second = RadixTree(root_hash=first.root_hash)
        put_in_radix_tree(second, self.node, b"abc", int_(2))
        self._store(second)

        long_value = get_from_radix_tree(second, self.node, b"abc_long")
        short_value = get_from_radix_tree(second, self.node, b"abc")
        self.assertEqual(long_value.hash(), int_(1).hash())
        self.assertEqual(short_value.hash(), int_(2).hash())
