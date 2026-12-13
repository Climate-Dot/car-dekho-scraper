import json
import os
import shutil
import tempfile
import unittest

from ingest_variant_specs import LocalSource
from snapshot_drift import EXIT_HOLD, EXIT_OK, compare, load_snapshots, main


def row(brand="Maruti", model="Swift", variant="LXI", fuel="Petrol", price=600_000, **fields):
    """A transformed variant row with every coverage field filled unless overridden."""
    base = {
        "brand": brand, "model": model, "variant": variant, "fuel_type": fuel,
        "is_ev": fuel == "Electric", "ex_showroom_price_inr": price,
        "body_type": "Hatchback", "seating_capacity": 5, "boot_space_l": 268.0,
        "ground_clearance_unladen_mm": 163, "length_mm": 3860, "width_mm": 1735,
        "height_mm": 1520, "max_power_bhp": 80.0, "max_torque_nm": 112.0,
        "transmission_type": "Manual", "fuel_tank_capacity_l": 37.0, "fuel_efficiency": 24.8,
        "range_km": None, "battery_capacity_kwh": None, "charging_port_type": None,
        "charging_options": None, "ac_charging_time": None, "dc_charging_time": None,
    }
    if fuel == "Electric":
        base.update(fuel_tank_capacity_l=None, fuel_efficiency=None, range_km=400,
                    battery_capacity_kwh=40.0, charging_port_type="CCS-II",
                    charging_options="AC/DC", ac_charging_time="6h", dc_charging_time="56min")
    base.update(fields)
    return base


def fleet(brands=None, per_model=5):
    """Rows for several brands, 4 models each, `per_model` variants per model."""
    brands = brands or {"Maruti": 600_000, "Tata": 800_000, "Hyundai": 900_000}
    return [
        row(brand=b, model=f"{b} M{m}", variant=f"V{v}", price=base + 10_000 * v)
        for b, base in brands.items() for m in range(4) for v in range(per_model)
    ]


class CompareTest(unittest.TestCase):
    def test_identical_snapshots_pass(self):
        report = compare(fleet(), fleet())
        self.assertTrue(report.ok, report.to_text())
        self.assertEqual(report.violations, [])

    def test_large_drop_in_total_variants_is_held(self):
        # 60 variants -> 36 variants: a 40% drop, well past the 25% default
        report = compare(fleet(per_model=5), fleet(per_model=3))
        self.assertFalse(report.ok)
        self.assertIn("total variants", report.to_text())
        self.assertEqual(report.metrics["total_variants"], {"previous": 60, "new": 36})

    def test_missing_brand_is_held_even_when_total_is_within_limit(self):
        brands = {"Maruti": 600_000, "Tata": 800_000, "Hyundai": 900_000, "Kia": 1_000_000,
                  "Skoda": 1_100_000}
        previous = fleet(brands)                     # 100 variants, 20 per brand
        new = [r for r in previous if r["brand"] != "Kia"]  # -20%, under the total limit
        report = compare(previous, new)
        self.assertFalse(report.ok)
        self.assertIn("Kia", report.to_text())

    def test_collapsed_brand_is_held(self):
        brands = {"Maruti": 600_000, "Tata": 800_000, "Hyundai": 900_000, "Kia": 1_000_000,
                  "Skoda": 1_100_000}
        previous = fleet(brands)
        new = [r for r in previous if not (r["brand"] == "Tata" and r["model"] != "Tata M0")]
        report = compare(previous, new)               # Tata 20 -> 5 variants
        self.assertFalse(report.ok)
        self.assertIn("Tata", report.to_text())

    def test_small_brand_disappearing_is_not_a_violation(self):
        # niche brands (1-2 variants) come and go; they are reported, not held
        previous = fleet() + [row(brand="Pravaig", model="Defy", variant="Std", fuel="Electric")]
        report = compare(previous, fleet())
        self.assertTrue(report.ok, report.to_text())
        self.assertEqual(report.metrics["brands_removed"], ["Pravaig"])

    def test_brand_whose_pages_came_back_empty_is_held(self):
        brands = {f"B{i}": 500_000 + i * 100_000 for i in range(10)}
        previous = fleet(brands)                     # 200 variants, 20 per brand
        empty = dict(seating_capacity=None, boot_space_l=None, ground_clearance_unladen_mm=None,
                     length_mm=None, width_mm=None, height_mm=None, max_power_bhp=None,
                     max_torque_nm=None, transmission_type=None, fuel_tank_capacity_l=None,
                     fuel_efficiency=None, body_type=None)
        # B3's pages failed: same labels and prices, no specs. 10% of rows: under every global limit
        new = [dict(r, **empty) if r["brand"] == "B3" else r for r in previous]
        report = compare(previous, new)
        self.assertFalse(report.ok)
        self.assertIn("B3", report.to_text())
        self.assertEqual(report.metrics["empty_spec_rows"], {"previous": 0, "new": 20})

    def test_column_that_stops_filling_is_held(self):
        previous = fleet()
        # the spec table moved: boot space now missing on half the rows
        new = [dict(r, boot_space_l=None) if i % 2 else r for i, r in enumerate(fleet())]
        report = compare(previous, new)
        self.assertFalse(report.ok)
        self.assertIn("boot_space_l", report.to_text())
        self.assertEqual(report.metrics["coverage"]["boot_space_l"], {"previous": 1.0, "new": 0.5})

    def test_ev_columns_are_measured_on_ev_rows_only(self):
        evs = [row(brand="Tata", model="Nexon EV", variant=f"E{i}", fuel="Electric", price=1_500_000)
               for i in range(25)]
        previous = fleet() + evs
        new = fleet() + [dict(r, range_km=None) for r in evs]
        report = compare(previous, new)
        self.assertFalse(report.ok)
        self.assertIn("range_km", report.to_text())
        self.assertEqual(report.metrics["coverage"]["range_km"], {"previous": 1.0, "new": 0.0})

    def test_price_shift_on_matching_variants_is_held(self):
        previous = fleet()
        new = [dict(r, ex_showroom_price_inr=r["ex_showroom_price_inr"] * 10) for r in previous]
        report = compare(previous, new)
        self.assertFalse(report.ok)
        self.assertIn("price", report.to_text())
        self.assertEqual(report.metrics["matched_variants"], 60)
        self.assertEqual(report.metrics["median_abs_price_change"], 9.0)

    def test_text_summary_leads_with_verdict_and_headline_numbers(self):
        report = compare(fleet(per_model=5), fleet(per_model=3))
        lines = report.to_text().splitlines()
        self.assertEqual(lines[0], "HOLD: 1 check(s) failed")
        self.assertIn("variants 60 -> 36", report.to_text())
        self.assertIn("brands 3 -> 3", report.to_text())
        self.assertTrue(compare(fleet(), fleet()).to_text().startswith("OK: all checks passed"))

    def test_normal_quarterly_churn_passes(self):
        # one model dropped out of twelve, prices up 3%: ordinary turnover
        previous = fleet()
        new = [dict(r, ex_showroom_price_inr=round(r["ex_showroom_price_inr"] * 1.03))
               for r in previous if r["model"] != "Tata M3"]
        report = compare(previous, new)
        self.assertTrue(report.ok, report.to_text())


def brand_file(variants):
    """A per-brand scraper file: {model: {label: record}}."""
    return {
        model: {f"{v} (Petrol) {price} Lakh*": {"url": f"https://x/{model}/{v}", "table_sections": {}}
                for v, price in labels}
        for model, labels in variants.items()
    }


class FixtureFiles(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        files = {
            "Kia_2025-11-01.json": {"Seltos": [("HTE", "10.00"), ("HTK", "11.00"), ("GTX", "18.00")]},
            "Kia_2026-02-14.json": {"Seltos": [("HTE", "11.00"), ("HTK", "12.00")]},
            "Maruti_2026-02-14.json": {"Swift": [("LXI", "6.00")]},
            "Maruti_2026-12-12.json": {"Swift": [("LXI", "6.20")], "Dzire": [("LXI", "6.80")]},
            "Tata_2026-12-12.json": {"Punch": [("Pure", "6.00")]},
        }
        for name, variants in files.items():
            with open(os.path.join(self.dir, name), "w") as f:
                json.dump(brand_file(variants), f)

    def tearDown(self):
        shutil.rmtree(self.dir)


class LoadSnapshotsTest(FixtureFiles):
    def test_previous_is_latest_file_per_brand_before_the_new_date(self):
        previous, new = load_snapshots(LocalSource(self.dir), "2026-12-12")
        self.assertEqual(sorted((r["brand"], r["model"], r["variant"], r["ex_showroom_price_inr"]) for r in previous), [
            ("Kia", "Seltos", "HTE", 1_100_000),
            ("Kia", "Seltos", "HTK", 1_200_000),
            ("Maruti", "Swift", "LXI", 600_000),
        ])
        self.assertEqual(sorted((r["brand"], r["model"]) for r in new), [
            ("Maruti", "Dzire"), ("Maruti", "Swift"), ("Tata", "Punch"),
        ])

    def test_explicit_baseline_date_uses_exactly_that_snapshot(self):
        # e.g. the last snapshot loaded into the database, skipping a later held one
        previous, _ = load_snapshots(LocalSource(self.dir), "2026-12-12", baseline_date="2025-11-01")
        self.assertEqual(sorted((r["brand"], r["variant"]) for r in previous), [
            ("Kia", "GTX"), ("Kia", "HTE"), ("Kia", "HTK"),
        ])

    def test_no_files_for_new_date_is_an_error(self):
        with self.assertRaises(RuntimeError):
            load_snapshots(LocalSource(self.dir), "2027-03-01")


class CliTest(FixtureFiles):
    def run_cli(self, *args):
        report_path = os.path.join(self.dir, "report.json")
        code = main(["--input-dir", self.dir, "--report-json", report_path, *args])
        with open(report_path) as f:
            return code, json.load(f)

    def test_small_change_exits_ok_and_writes_report(self):
        # Maruti 1 -> 2 variants and a new brand: within limits at these tiny sizes
        code, report = self.run_cli("--snapshot-date", "2026-12-12", "--max-total-variant-change", "1.0")
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(report["ok"])
        self.assertEqual(report["snapshot_date"], "2026-12-12")
        self.assertEqual(report["metrics"]["total_variants"], {"previous": 3, "new": 3})

    def test_drift_exits_hold(self):
        # Kia 2 -> 0 variants; the brand rule normally skips brands this small
        code, report = self.run_cli("--snapshot-date", "2026-12-12", "--min-brand-variants", "1")
        self.assertEqual(code, EXIT_HOLD)
        self.assertFalse(report["ok"])
        self.assertTrue(any("Kia" in v for v in report["violations"]))

    def test_baseline_with_no_files_holds(self):
        # e.g. the database names a baseline date whose files are not in the source
        code, report = self.run_cli("--snapshot-date", "2026-12-12", "--baseline-date", "2020-01-01")
        self.assertEqual(code, EXIT_HOLD)
        self.assertIn("no previous snapshot 2020-01-01", report["violations"][0])

    def test_empty_database_baseline_holds_rather_than_fails(self):
        from unittest import mock
        with mock.patch("snapshot_drift.latest_loaded_snapshot", return_value=None), \
                mock.patch("snapshot_drift.load_yaml", return_value={"database": {}}):
            code, report = self.run_cli("--snapshot-date", "2026-12-12", "--baseline-from-db", "db.yaml")
        self.assertEqual(code, EXIT_HOLD)
        self.assertIn("no previous snapshot", report["violations"][0])
        self.assertEqual(report["metrics"]["total_variants"], {"previous": 0, "new": 3})

    def test_no_previous_snapshot_holds(self):
        for name in os.listdir(self.dir):
            if not name.endswith("2026-12-12.json"):
                os.remove(os.path.join(self.dir, name))
        code, report = self.run_cli("--snapshot-date", "2026-12-12")
        self.assertEqual(code, EXIT_HOLD)
        self.assertIn("no previous snapshot", report["violations"][0])


if __name__ == "__main__":
    unittest.main()
