"""Tests for profit.py — previous-sale pairing and profit estimates (pure, no IO)."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import unittest
from datetime import datetime

from profit import (buyer_stamp_duty, seller_stamp_duty, profit_summary,
                    attach_previous_sales, gst_rate, LEGAL_FEE)


def _t(date, price, sale="Resale", area=86.0, floor="11-15"):
    return {"contract_date_parsed": date, "contract_date_display": date.strftime("%b %Y"),
            "price": price, "psf": round(price / (area * 10.7639)),
            "area_sqm": area, "floor_range": floor, "type_of_sale": sale}


class TestStampDuties(unittest.TestCase):
    def test_bsd_2023_schedule(self):
        # 1.5M: 1800 + 3600 + 19200 + 4% of 500k (20000) = 44,600
        self.assertEqual(buyer_stamp_duty(1_500_000, datetime(2024, 5, 1)), 44_600)

    def test_bsd_pre_2023_tops_out_at_4pct(self):
        # 1.5M in 2022: 1800 + 3600 + 19200 + 4% of 500k = 44,600 — same here,
        # but 2M differs: 2018 schedule is 4% above 1M, 2023 is 5% above 1.5M.
        self.assertEqual(buyer_stamp_duty(2_000_000, datetime(2022, 5, 1)), 64_600)
        self.assertEqual(buyer_stamp_duty(2_000_000, datetime(2024, 5, 1)), 69_600)

    def test_ssd_regime_follows_purchase_date(self):
        bought_2022 = datetime(2022, 1, 1)
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2022, 12), 120_000)  # ≤1y: 12%
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2022, 13), 80_000)
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2022, 36), 40_000)
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2022, 37), 0)
        bought_2025 = datetime(2025, 8, 1)  # after 4 Jul 2025: four years, 16% first
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2025, 6), 160_000)
        self.assertEqual(seller_stamp_duty(1_000_000, bought_2025, 40), 40_000)

    def test_gst(self):
        self.assertEqual(gst_rate(datetime(2022, 6, 1)), .07)
        self.assertEqual(gst_rate(datetime(2023, 6, 1)), .08)
        self.assertEqual(gst_rate(datetime(2025, 6, 1)), .09)


class TestProfitSummary(unittest.TestCase):
    def test_gross_net_and_annualised(self):
        s = profit_summary(1_000_000, datetime(2021, 6, 1), 1_210_000, datetime(2025, 6, 1))
        self.assertEqual(s["holding_months"], 48)
        self.assertEqual(s["gross"], 210_000)
        self.assertEqual(s["gross_pct"], 21.0)
        self.assertEqual(s["gross_annual_pct"], 4.9)          # 1.21 ** 0.25
        c = s["costs"]
        self.assertEqual(c["ssd"], 0)
        self.assertEqual(c["bsd"], buyer_stamp_duty(1_000_000, datetime(2021, 6, 1)))
        self.assertEqual(c["commission"], round(1_210_000 * 0.02 * 1.09))
        self.assertEqual(s["net"], 210_000 - c["bsd"] - c["commission"] - 2 * LEGAL_FEE)
        self.assertLess(s["net_annual_pct"], s["gross_annual_pct"])

    def test_short_hold_not_annualised(self):
        s = profit_summary(1_000_000, datetime(2024, 1, 1), 1_100_000, datetime(2024, 8, 1))
        self.assertIsNone(s["gross_annual_pct"])
        self.assertIsNone(s["net_annual_pct"])
        self.assertGreater(s["costs"]["ssd"], 0)

    def test_loss(self):
        s = profit_summary(2_000_000, datetime(2021, 1, 1), 1_900_000, datetime(2024, 1, 1))
        self.assertEqual(s["gross"], -100_000)
        self.assertLess(s["gross_annual_pct"], 0)
        self.assertLess(s["net"], s["gross"])


class TestPairing(unittest.TestCase):
    def test_chain_pairs_each_sale_to_the_one_before(self):
        a = _t(datetime(2022, 1, 1), 1_000_000, "New Sale")
        b = _t(datetime(2024, 1, 1), 1_200_000)
        c = _t(datetime(2026, 1, 1), 1_400_000)
        attach_previous_sales([c, a, b])        # any order in
        self.assertIsNone(a["prev"])
        self.assertEqual(b["prev"]["price"], 1_000_000)
        self.assertEqual(c["prev"]["price"], 1_200_000)
        self.assertEqual(c["profit"]["gross"], 200_000)

    def test_different_floor_or_size_never_pairs(self):
        a = _t(datetime(2022, 1, 1), 1_000_000, floor="01-05")
        b = _t(datetime(2022, 1, 1), 1_000_000, area=90.0)
        c = _t(datetime(2024, 1, 1), 1_200_000)
        attach_previous_sales([a, b, c])
        self.assertIsNone(c["prev"])
        self.assertIsNone(c["profit"])

    def test_same_month_does_not_pair(self):
        a = _t(datetime(2024, 1, 1), 1_000_000)
        b = _t(datetime(2024, 1, 1), 1_050_000)
        attach_previous_sales([a, b])
        self.assertIsNone(a["prev"])
        self.assertIsNone(b["prev"])

    def test_ambiguous_match_reports_candidates_and_is_claimed_once(self):
        launch = [_t(datetime(2021, 3, 1), 900_000 + i, "New Sale") for i in range(3)]
        r1 = _t(datetime(2024, 1, 1), 1_100_000)
        r2 = _t(datetime(2025, 1, 1), 1_150_000)
        attach_previous_sales(launch + [r1, r2])
        self.assertEqual(r1["prev"]["candidates"], 3)
        # r2 may pair with r1 (the same unit resold) — the latest unclaimed.
        self.assertEqual(r2["prev"]["price"], 1_100_000)
        self.assertEqual(r2["prev"]["candidates"], 3)  # two launch units + r1

    def test_new_sale_never_gets_a_previous_sale(self):
        a = _t(datetime(2021, 1, 1), 1_000_000, "New Sale")
        b = _t(datetime(2022, 1, 1), 1_000_000, "New Sale")
        attach_previous_sales([a, b])
        self.assertIsNone(b["prev"])


if __name__ == "__main__":
    unittest.main()
