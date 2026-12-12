"""Profitability: income, bond service and balance growth per pass."""

import sys
import unittest
from fractions import Fraction
from types import SimpleNamespace

sys.path.insert(0, "src")

from astreum.consensus.transaction.treasury.record import BondType
from astreum.storage.workers.profitability import (
    SECONDS_PER_DAY,
    build_bond_book,
    profitability_snapshot,
    update_blocks_per_day,
)

TARGET = 0.0261
BLOCKS_PER_DAY = 1570.0


def _bond(
    payment=1,
    principal=1460,
    paid_until=100,
    bond_type=BondType.CLAIM_COST,
    insurance=0,
):
    return (
        b"l" * 32,
        SimpleNamespace(
            bond_type=bond_type,
            coupon=payment,
            face_value=principal,
            coupon_paid_until=paid_until,
            default_premium=insurance,
        ),
    )


def _records(count=1, size=13_000):
    return {bytes([i + 1]) * 32: (size, 100, 500, True) for i in range(count)}


def _snapshot(**overrides):
    values = dict(
        records=_records(),
        ranks={},
        losses=(0, 0),
        bonds=[_bond()],
        balance=1_000_000_000,
        head=SimpleNamespace(height=100),
        rate=Fraction(1, 1000),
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
        self.assertEqual(result["face_value"], 1460)
        self.assertEqual(result["bond_price"], 1000)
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
            "target_gap",
            "face_value",
            "arrears",
            "bond_price",
            "proofs_budget",
        ):
            with self.subTest(key=key):
                self.assertIsInstance(result[key], int)

    def test_snapshot_carries_the_discount_rate(self):
        result = _snapshot(rate=Fraction(1, 1000))
        self.assertEqual(result["discount_rate"], 0.001)

    def test_zero_discount_rate_stays_a_number(self):
        result = _snapshot(rate=Fraction(0))
        self.assertEqual(result["discount_rate"], 0.0)

    def test_zero_balance_has_no_growth_or_verdict(self):
        result = _snapshot(balance=0)
        self.assertEqual(result["growth"], 0.0)
        self.assertEqual(result["verdict"], "no balance yet")
        self.assertEqual(result["target_gap"], 0)

    def test_short_verdict_carries_the_shortfall(self):
        result = _snapshot(balance=10**15)
        self.assertTrue(result["verdict"].startswith("short by "))
        shortfall = TARGET - result["growth"]
        self.assertIn(f"{shortfall:.4f}", result["verdict"])

    def test_target_gap_rounds_up(self):
        result = _snapshot(balance=1000)
        self.assertEqual(result["target_gap"], 1)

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

    def test_the_measured_lifetime_converts_to_seconds(self):
        result = _snapshot(losses=(1, 1000))
        self.assertEqual(
            result["avg_lane_lifetime_seconds"],
            round(1000 * SECONDS_PER_DAY / BLOCKS_PER_DAY),
        )

    def test_no_bonds_means_no_service_principal_or_buyback(self):
        result = _snapshot(bonds=[])
        self.assertEqual(result["service_block"], 0)
        self.assertEqual(result["face_value"], 0)
        self.assertEqual(result["bond_price"], 0)
        self.assertEqual(result["arrears"], 0)

    def test_arrears_are_the_unpaid_service(self):
        result = _snapshot(bonds=[_bond(payment=2, paid_until=100)])
        self.assertEqual(result["arrears"], 0)
        result = _snapshot(
            bonds=[_bond(payment=2, paid_until=100)],
            head=SimpleNamespace(height=150),
        )
        self.assertEqual(result["arrears"], 100)

    def test_only_claim_cost_bonds_count_as_service(self):
        result = _snapshot(bonds=[_bond(bond_type=BondType.SECURED, principal=9)])
        self.assertEqual(result["service_block"], 0)
        self.assertEqual(result["face_value"], 0)

    def test_snapshot_carries_the_bond_book(self):
        result = _snapshot(losses=(4, 1000))
        self.assertIsNone(result["target_runway"])
        self.assertEqual(result["worst_runway"], 0)
        self.assertEqual(len(result["bond_rows"]), 1)
        self.assertEqual(result["bond_rows"][0]["expected_life"], 250)

    def test_empty_snapshot(self):
        result = _snapshot(records={}, bonds=[])
        self.assertEqual(result["held_records"], 0)
        self.assertEqual(result["held_bytes"], 0)
        self.assertEqual(result["income_block"], 0)
        self.assertEqual(result["growth"], 0.0)
        self.assertTrue(result["verdict"].startswith("short by "))


class BondBookTests(unittest.TestCase):
    def _book(
        self,
        bonds=None,
        losses=(0, 0),
        target=50,
        rate=Fraction(1, 1000),
        height=100,
        redeem_cost=0,
    ):
        return build_bond_book(
            bonds=[_bond()] if bonds is None else bonds,
            head=SimpleNamespace(height=height),
            rate=rate,
            losses=losses,
            target_runway=target,
            redeem_cost=redeem_cost,
        )

    def test_target_and_worst_runway(self):
        book = self._book(
            bonds=[_bond(paid_until=100), _bond(paid_until=80)], height=90
        )
        self.assertEqual(book["target_runway"], 50)
        self.assertEqual(book["worst_runway"], -10)

    def test_no_losses_keeps_the_row_but_does_not_redeem(self):
        book = self._book(losses=(0, 0))
        self.assertEqual(len(book["rows"]), 1)
        self.assertIsNone(book["rows"][0]["expected_life"])
        self.assertFalse(book["rows"][0]["redeem"])

    def test_expected_life_is_held_blocks_over_losses(self):
        book = self._book(losses=(4, 1000))
        self.assertEqual(len(book["rows"]), 1)
        self.assertEqual(book["rows"][0]["expected_life"], 250)

    def test_redeem_price_and_break_even(self):
        book = self._book(
            bonds=[_bond(payment=2, insurance=3)], losses=(1, 1000)
        )
        row = book["rows"][0]
        self.assertEqual(row["redemption_price"], 2000)
        self.assertEqual(row["redemption_break_even"], Fraction(2000, 5))
        self.assertTrue(row["redeem"])

    def test_redeem_stays_silent_below_the_break_even(self):
        book = self._book(
            bonds=[_bond(payment=2, insurance=3)], losses=(2, 500)
        )
        row = book["rows"][0]
        self.assertEqual(row["expected_life"], 250)
        self.assertFalse(row["redeem"])

    def test_a_zero_rate_leaves_the_redeem_unpriced(self):
        book = self._book(
            bonds=[_bond(payment=2, insurance=3)],
            losses=(1, 1000),
            rate=Fraction(0),
        )
        row = book["rows"][0]
        self.assertIsNone(row["redemption_price"])
        self.assertIsNone(row["redemption_break_even"])
        self.assertFalse(row["redeem"])

    def test_redeemed_and_other_bonds_are_not_in_the_book(self):
        book = self._book(
            bonds=[
                _bond(paid_until=0),
                _bond(bond_type=BondType.UNSECURED),
            ],
            losses=(1, 1000),
        )
        self.assertIsNone(book["worst_runway"])
        self.assertEqual(book["rows"], [])

    def test_the_message_cost_must_clear_the_net_gain(self):
        # Life 1000, no runway, service 3, price 2000: the net gain is 1000.
        bonds = [_bond(payment=2, insurance=1)]
        row = self._book(
            bonds=bonds, losses=(1, 1000), redeem_cost=999
        )["rows"][0]
        self.assertEqual(row["net_gain"], 1000)
        self.assertTrue(row["redeem"])
        row = self._book(
            bonds=bonds, losses=(1, 1000), redeem_cost=1000
        )["rows"][0]
        self.assertEqual(row["redeem_cost"], 1000)
        self.assertFalse(row["redeem"])

    def test_the_runway_is_not_earning_time(self):
        # Runway 500 of a 1000-block life leaves 500 blocks of service.
        row = self._book(
            bonds=[_bond(payment=1, paid_until=600)],
            losses=(1, 1000),
            redeem_cost=0,
        )["rows"][0]
        self.assertEqual(row["runway"], 500)
        self.assertEqual(row["net_gain"], -500)
        self.assertFalse(row["redeem"])

    def test_an_unpriced_message_cost_keeps_the_bond(self):
        row = self._book(losses=(1, 1000), redeem_cost=None)["rows"][0]
        self.assertIsNone(row["redeem_cost"])
        self.assertFalse(row["redeem"])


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
