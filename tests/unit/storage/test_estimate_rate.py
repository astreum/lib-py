"""The settlement-rate trend used by the cash-versus-loan comparison."""

import sys
import unittest
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "src")

from astreum.storage.workers import claim as claim_mod


def _estimate(heights, rates, horizon, samples=64):
    blocks = [SimpleNamespace(height=height) for height in heights]
    by_height = dict(zip(heights, rates))

    def previous(node, block):
        index = heights.index(block.height)
        return blocks[index + 1] if index + 1 < len(blocks) else None

    with patch.object(claim_mod, "get_previous_block", previous), patch.object(
        claim_mod,
        "calculate_rate_fraction",
        lambda block: by_height[block.height],
    ):
        return claim_mod.estimate_rate(
            SimpleNamespace(), blocks[0], horizon, samples
        )


class EstimateRateTests(unittest.TestCase):
    def test_a_flat_rate_has_no_derivative(self):
        result = _estimate(
            [10, 9, 8, 7, 6],
            [Fraction(2, 100)] * 5,
            horizon=4,
        )
        self.assertEqual(result["samples"], 5)
        self.assertEqual(result["derivative"], Fraction(0))
        self.assertEqual(result["projected_rate"], Fraction(2, 100))

    def test_a_rising_rate_projects_above_the_mean(self):
        result = _estimate(
            [10, 9, 8, 7, 6],
            [
                Fraction(6, 100),
                Fraction(5, 100),
                Fraction(4, 100),
                Fraction(3, 100),
                Fraction(2, 100),
            ],
            horizon=4,
        )
        self.assertEqual(result["derivative"], Fraction(1, 100))
        self.assertEqual(result["mean_rate"], Fraction(4, 100))
        self.assertEqual(result["projected_rate"], Fraction(10, 100))

    def test_the_horizon_bounds_the_walk(self):
        result = _estimate(
            [10, 9, 8, 7, 6],
            [
                Fraction(6, 100),
                Fraction(5, 100),
                Fraction(4, 100),
                Fraction(3, 100),
                Fraction(2, 100),
            ],
            horizon=2,
        )
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["projected_rate"], Fraction(8, 100))

    def test_the_sample_count_bounds_the_points(self):
        result = _estimate(
            [10, 9, 8, 7, 6],
            [
                Fraction(6, 100),
                Fraction(5, 100),
                Fraction(4, 100),
                Fraction(3, 100),
                Fraction(2, 100),
            ],
            horizon=4,
            samples=2,
        )
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["derivative"], Fraction(1, 100))
        self.assertEqual(result["projected_rate"], Fraction(10, 100))

    def test_a_zero_rate_stops_the_walk(self):
        self.assertIsNone(
            _estimate([5, 4], [Fraction(0), Fraction(3, 100)], horizon=1)
        )

    def test_a_zero_horizon_returns_none(self):
        self.assertIsNone(
            _estimate([5], [Fraction(1, 100)], horizon=0)
        )

    def test_a_cached_estimate_is_reused_for_the_same_head(self):
        node = SimpleNamespace()
        block = SimpleNamespace(height=5)
        reads = []

        def rate(value):
            reads.append(value)
            return Fraction(1, 100)

        with patch.object(claim_mod, "get_previous_block", lambda n, b: None), patch.object(
            claim_mod, "calculate_rate_fraction", rate
        ):
            first = claim_mod.estimate_rate(node, block, horizon=1)
            second = claim_mod.estimate_rate(node, block, horizon=1)

        self.assertEqual(first, second)
        self.assertEqual(len(reads), 1)


if __name__ == "__main__":
    unittest.main()
