"""Profitability: income, loan service and balance growth per pass."""

import sys
import unittest
from fractions import Fraction
from types import SimpleNamespace

sys.path.insert(0, "src")

from astreum.consensus.transaction.treasury.record import LoanType
from astreum.storage.workers.profitability import (
    SECONDS_PER_DAY,
    profitability_snapshot,
    update_blocks_per_day,
)

TARGET = 0.0261
BLOCKS_PER_DAY = 1570.0


def _loan(
    payment=1,
    principal=1460,
    paid_until=100,
    loan_type=LoanType.CLAIM_COST,
):
    return (
        b"l" * 32,
        SimpleNamespace(
            loan_type=loan_type,
            payment_amount=payment,
            discounted_amount=principal,
            paid_until_block=paid_until,
        ),
    )


def _records(count=1, size=13_000):
    return {bytes([i + 1]) * 32: (size, 100, 500, True) for i in range(count)}


def _snapshot(**overrides):
    values = dict(
        records=_records(),
        ranks={},
        losses=(0, 0),
        loans=[_loan()],
        balance=1_000_000_000,
        head=SimpleNamespace(height=100),
        quote=Fraction(1, 1000),
        target_return=TARGET,
        blocks_per_day=BLOCKS_PER_DAY,
        proofs_budget=1000,
    )
    values.update(overrides)
    return profitability_snapshot(**values)


class SnapshotTests(unittest.TestCase):
    def test_measured_volume(self):
        result = _snapshot(records=_records(84))
        self.assertEqual(result["held_records"], 84)
        self.assertEqual(result["held_bytes"], 84 * 13_000)
        self.assertEqual(result["income_block"], 84 * 13_000)
        self.assertEqual(result["service_block"], 1)
        self.assertEqual(result["income_day"], 84 * 13_000 * BLOCKS_PER_DAY)
        self.assertEqual(result["service_day"], BLOCKS_PER_DAY)
        self.assertEqual(result["stable_income_day"], result["income_day"])
        self.assertEqual(result["at_risk_income_day"], 0)
        self.assertEqual(result["lanes_at_risk"], 0)
        self.assertEqual(result["principal"], 1460)
        self.assertEqual(result["buyout"], 1_460_000)
        self.assertEqual(result["proofs_budget"], 1000)
        self.assertEqual(result["target_return"], TARGET)
        self.assertAlmostEqual(
            result["growth"],
            (84 * 13_000 - 1) * BLOCKS_PER_DAY / 1_000_000_000 * 100,
        )
        self.assertEqual(result["verdict"], "hitting")

    def test_money_values_are_integers(self):
        result = _snapshot()
        for key in (
            "income_block",
            "service_block",
            "income_day",
            "service_day",
            "stable_income_day",
            "at_risk_income_day",
            "balance",
            "bytes_needed",
            "principal",
            "arrears",
            "buyout",
            "proofs_budget",
        ):
            with self.subTest(key=key):
                self.assertIsInstance(result[key], int)

    def test_zero_balance_has_no_growth_or_verdict(self):
        result = _snapshot(balance=0)
        self.assertEqual(result["growth"], 0.0)
        self.assertEqual(result["verdict"], "no balance yet")
        self.assertEqual(result["bytes_needed"], 0)

    def test_short_verdict_carries_the_shortfall(self):
        result = _snapshot(balance=10**15)
        self.assertTrue(result["verdict"].startswith("short by "))
        shortfall = TARGET - result["growth"]
        self.assertIn(f"{shortfall:.4f}", result["verdict"])

    def test_bytes_needed_rounds_up(self):
        result = _snapshot(balance=1000)
        self.assertEqual(result["bytes_needed"], 1)

    def test_ranks_split_income(self):
        records = _records()
        records[b"\xff" * 32] = (1000, 100, 500, True)
        ranks = {next(iter(records)): 0, b"\xff" * 32: 3}
        result = _snapshot(records=records, ranks=ranks)
        self.assertEqual(result["lanes_at_risk"], 1)
        self.assertEqual(result["stable_income_day"], 13_000 * BLOCKS_PER_DAY)
        self.assertEqual(result["at_risk_income_day"], 1000 * BLOCKS_PER_DAY)
        self.assertEqual(
            result["stable_income_day"] + result["at_risk_income_day"],
            result["income_day"],
        )

    def test_losses_count_and_shorten_the_measured_lifetime(self):
        first = _snapshot(losses=(1, 1000))
        second = _snapshot(losses=(2, 1000))
        self.assertEqual(first["lane_losses"], 1)
        self.assertEqual(first["avg_lane_lifetime"], 1000)
        self.assertEqual(second["avg_lane_lifetime"], 500)
        self.assertLess(
            second["avg_lane_lifetime"], first["avg_lane_lifetime"]
        )

    def test_no_loans_means_no_service_principal_or_buyout(self):
        result = _snapshot(loans=[])
        self.assertEqual(result["service_block"], 0)
        self.assertEqual(result["principal"], 0)
        self.assertEqual(result["buyout"], 0)
        self.assertEqual(result["arrears"], 0)

    def test_arrears_are_the_unpaid_service(self):
        result = _snapshot(loans=[_loan(payment=2, paid_until=100)])
        self.assertEqual(result["arrears"], 0)
        result = _snapshot(
            loans=[_loan(payment=2, paid_until=100)],
            head=SimpleNamespace(height=150),
        )
        self.assertEqual(result["arrears"], 100)

    def test_only_claim_cost_loans_count_as_service(self):
        result = _snapshot(loans=[_loan(loan_type=LoanType.SECURED, principal=9)])
        self.assertEqual(result["service_block"], 0)
        self.assertEqual(result["principal"], 0)

    def test_empty_snapshot(self):
        result = _snapshot(records={}, loans=[])
        self.assertEqual(result["held_records"], 0)
        self.assertEqual(result["held_bytes"], 0)
        self.assertEqual(result["income_block"], 0)
        self.assertEqual(result["growth"], 0.0)
        self.assertTrue(result["verdict"].startswith("short by "))


class BlocksPerDayTests(unittest.TestCase):
    def test_a_stalled_head_changes_nothing(self):
        self.assertEqual(update_blocks_per_day(1570.0, None), 1570.0)
        self.assertEqual(update_blocks_per_day(1570.0, 0), 1570.0)

    def test_ema_of_the_measured_interval(self):
        result = update_blocks_per_day(1570.0, 110.0)
        expected_seconds = 0.8 * (SECONDS_PER_DAY / 1570.0) + 0.2 * 110
        self.assertAlmostEqual(result, SECONDS_PER_DAY / expected_seconds)


if __name__ == "__main__":
    unittest.main()
