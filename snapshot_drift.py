"""
Drift gate for the quarterly CarDekho refresh.

Compares a new snapshot against the previous one and decides whether the new one is safe to
ingest automatically. A scrape that silently broke (site redesign, throttling, a parser change)
shows up as a big drop in variants, missing brands, or columns that suddenly stop filling;
those hold the load and get reported instead.
"""

import argparse
import json
import logging
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from statistics import median
from typing import Dict, List, Optional

from ingest_variant_specs import (
    COVERAGE_FIELDS, FACT_TABLE, BlobSource, LocalSource, applies_to_scope, build_rows, connect, load_yaml,
)

EXIT_OK = 0      # safe to ingest
EXIT_HOLD = 3    # drift (or nothing to compare against): do not ingest, report to a human


@dataclass
class DriftReport:
    violations: List[str] = field(default_factory=list)
    metrics: Dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_text(self) -> str:
        """Human summary for the run log and the chat alert: verdict, failed checks, headline numbers."""
        lines = [f"HOLD: {len(self.violations)} check(s) failed" if self.violations else "OK: all checks passed"]
        lines += [f"- {v}" for v in self.violations]
        metrics = self.metrics
        if "total_variants" in metrics:
            line = f"variants {metrics['total_variants']['previous']} -> {metrics['total_variants']['new']}"
            if "brands" in metrics:
                line += f", brands {metrics['brands']['previous']} -> {metrics['brands']['new']}"
            lines.append(line)
        if metrics.get("brands_removed") or metrics.get("brands_added"):
            lines.append(f"brands removed: {', '.join(metrics['brands_removed']) or '-'}; "
                         f"added: {', '.join(metrics['brands_added']) or '-'}")
        if "matched_variants" in metrics:
            change = metrics["median_abs_price_change"]
            lines.append(f"variants in both snapshots: {metrics['matched_variants']}, median |price change| "
                         f"{'n/a' if change is None else format(change, '.1%')}")
        return "\n".join(lines)


DEFAULT_THRESHOLDS = {
    # |new - previous| / previous on the total variant count
    "max_total_variant_change": 0.25,
    # a brand with at least this many variants last time must not lose more than this share
    "min_brand_variants": 10,
    "max_brand_variant_drop": 0.50,
    # fill rate of a business column may not fall by more than this (absolute, 0.15 = 15 points)
    "max_coverage_drop": 0.15,
    # coverage is only judged when this many rows apply (EV columns have few rows)
    "min_coverage_rows": 20,
    # median |price change| over variants present in both snapshots (same brand/model/variant/fuel)
    "max_median_price_change": 0.15,
    "min_matched_variants": 20,
    # share of a brand's variants whose page yielded no specs may not rise by more than this
    # (applies to brands with >= min_brand_variants; a failed page still gets a row from its label)
    "max_brand_empty_increase": 0.30,
}

# A row is an "empty page" when none of these, present on every working variant page, were found
SPEC_FIELDS = ("seating_capacity", "boot_space_l", "ground_clearance_unladen_mm", "length_mm",
               "width_mm", "height_mm", "max_power_bhp", "max_torque_nm", "transmission_type")


def _relative_change(previous: float, new: float) -> float:
    return (new - previous) / previous if previous else (0.0 if not new else float("inf"))


def compare(previous_rows: List[Dict], new_rows: List[Dict], thresholds: Dict = None) -> DriftReport:
    limits = dict(DEFAULT_THRESHOLDS, **(thresholds or {}))
    report = DriftReport()

    prev_total, new_total = len(previous_rows), len(new_rows)
    report.metrics["total_variants"] = {"previous": prev_total, "new": new_total}
    change = _relative_change(prev_total, new_total)
    if abs(change) > limits["max_total_variant_change"]:
        report.violations.append(
            f"total variants changed {change:+.0%} ({prev_total} -> {new_total}); "
            f"limit ±{limits['max_total_variant_change']:.0%}"
        )

    prev_brands, new_brands = Counter(r["brand"] for r in previous_rows), Counter(r["brand"] for r in new_rows)
    report.metrics["brands"] = {"previous": len(prev_brands), "new": len(new_brands)}
    report.metrics["brands_removed"] = sorted(set(prev_brands) - set(new_brands))
    report.metrics["brands_added"] = sorted(set(new_brands) - set(prev_brands))
    for brand, prev_count in sorted(prev_brands.items()):
        if prev_count < limits["min_brand_variants"]:
            continue  # niche brands with a handful of variants come and go
        new_count = new_brands.get(brand, 0)
        if _relative_change(prev_count, new_count) < -limits["max_brand_variant_drop"]:
            report.violations.append(
                f"brand {brand} dropped from {prev_count} to {new_count} variants; "
                f"limit -{limits['max_brand_variant_drop']:.0%} for brands with >= {limits['min_brand_variants']} variants"
            )

    prev_empty = Counter(r["brand"] for r in previous_rows if _is_empty_page(r))
    new_empty = Counter(r["brand"] for r in new_rows if _is_empty_page(r))
    report.metrics["empty_spec_rows"] = {"previous": sum(prev_empty.values()), "new": sum(new_empty.values())}
    for brand, new_count in sorted(new_brands.items()):
        if new_count < limits["min_brand_variants"]:
            continue
        new_share = new_empty[brand] / new_count
        prev_share = prev_empty[brand] / prev_brands[brand] if prev_brands.get(brand) else 0.0
        if new_share - prev_share > limits["max_brand_empty_increase"]:
            report.violations.append(
                f"brand {brand}: {new_empty[brand]}/{new_count} variant pages yielded no specs "
                f"(was {prev_share:.0%}); limit +{limits['max_brand_empty_increase'] * 100:.0f} points"
            )

    report.metrics["coverage"] = {}
    for column, scope in COVERAGE_FIELDS.items():
        prev_rate, new_rate = _fill_rate(previous_rows, column, scope), _fill_rate(new_rows, column, scope)
        report.metrics["coverage"][column] = {"previous": prev_rate, "new": new_rate}
        if prev_rate is None or new_rate is None:
            continue
        applicable = min(_applicable_count(previous_rows, scope), _applicable_count(new_rows, scope))
        if applicable >= limits["min_coverage_rows"] and prev_rate - new_rate > limits["max_coverage_drop"]:
            report.violations.append(
                f"{column} fill rate fell from {prev_rate:.0%} to {new_rate:.0%} ({scope} rows); "
                f"limit -{limits['max_coverage_drop'] * 100:.0f} points"
            )

    previous_prices = {_variant_key(r): r.get("ex_showroom_price_inr") for r in previous_rows}
    price_changes = [
        abs(r["ex_showroom_price_inr"] / previous_prices[key] - 1)
        for r in new_rows
        for key in [_variant_key(r)]
        if previous_prices.get(key) and r.get("ex_showroom_price_inr")
    ]
    matched = len({_variant_key(r) for r in new_rows} & set(previous_prices))
    report.metrics["matched_variants"] = matched
    median_change = median(price_changes) if price_changes else None
    report.metrics["median_abs_price_change"] = round(median_change, 4) if price_changes else None
    if len(price_changes) >= limits["min_matched_variants"] and median_change > limits["max_median_price_change"]:
        report.violations.append(
            f"median price change on {len(price_changes)} matching variants is {median_change:.0%}; "
            f"limit {limits['max_median_price_change']:.0%}"
        )
    return report


def _variant_key(row: Dict):
    return row.get("brand"), row.get("model"), row.get("variant"), row.get("fuel_type")


def _is_empty_page(row: Dict) -> bool:
    return all(row.get(f) is None for f in SPEC_FIELDS)


def _applicable_count(rows: List[Dict], scope: str) -> int:
    return sum(1 for r in rows if applies_to_scope(r, scope))


def _fill_rate(rows: List[Dict], column: str, scope: str) -> Optional[float]:
    applicable = [r for r in rows if applies_to_scope(r, scope)]
    if not applicable:
        return None
    return round(sum(1 for r in applicable if r.get(column) is not None) / len(applicable), 4)


def load_snapshots(source, new_date: str, logger: Optional[logging.Logger] = None,
                   baseline_date: Optional[str] = None):
    """
    Rows of the new snapshot (brand files dated exactly new_date) and of the previous one,
    built with the ingest transform so the comparison sees exactly the values that would be loaded.

    The previous snapshot is the brand files dated exactly baseline_date when given (the pipeline
    passes the last snapshot loaded into the database, so a held snapshot never becomes the
    baseline), otherwise per brand the latest file dated before new_date.

    Raises RuntimeError when there are no files for new_date. Previous rows are empty when
    there is nothing to compare against.
    """
    logger = logger or logging.getLogger(__name__)
    new_rows = build_rows(source, new_date, logger)
    try:
        if baseline_date:
            previous_rows = build_rows(source, baseline_date, logger)
        else:
            previous_rows = build_rows(source, None, logger, before=new_date)
    except RuntimeError:
        previous_rows = []
    return previous_rows, new_rows


def latest_loaded_snapshot(db_cfg: Dict, before: str) -> Optional[str]:
    """Latest snapshot_date in cardekho.fact_variant_specs earlier than `before` (read-only)."""
    conn = connect(db_cfg)
    try:
        cursor = conn.cursor()
        cursor.execute(f"SELECT MAX(snapshot_date) FROM {FACT_TABLE} WHERE snapshot_date < ?", before)
        value = cursor.fetchone()[0]
        return str(value) if value else None
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare a new CarDekho snapshot with the previous one. "
                    f"Exit {EXIT_OK}: safe to ingest. Exit {EXIT_HOLD}: hold and report. Other: error."
    )
    parser.add_argument("--snapshot-date", required=True, help="Date of the new snapshot's files (YYYY-MM-DD)")
    parser.add_argument("--input-dir", default=None, help="Read files from this directory instead of Azure Blob")
    parser.add_argument("--report-json", default=None, help="Write the report (metrics + violations) here")
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--baseline-date", default=None,
                          help="Compare against the brand files of exactly this date")
    baseline.add_argument("--baseline-from-db", metavar="DB_CONFIG", default=None,
                          help="Compare against the latest snapshot loaded in cardekho.fact_variant_specs "
                               "(config.yaml with a 'database' section; one read-only query)")
    for name, default in DEFAULT_THRESHOLDS.items():
        parser.add_argument(f"--{name.replace('_', '-')}", type=type(default), default=default)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    logger = logging.getLogger("snapshot_drift")

    if args.input_dir:
        source = LocalSource(args.input_dir)
    else:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
        source = BlobSource(load_yaml(config_path)["azure"])

    baseline_date = args.baseline_date
    if args.baseline_from_db:
        baseline_date = latest_loaded_snapshot(load_yaml(args.baseline_from_db)["database"], args.snapshot_date)
        logger.info(f"Latest loaded snapshot before {args.snapshot_date}: {baseline_date}")

    if args.baseline_from_db and not baseline_date:
        # nothing loaded yet: never fall back to unloaded files, a human decides
        previous_rows, new_rows = [], build_rows(source, args.snapshot_date, logger)
    else:
        previous_rows, new_rows = load_snapshots(source, args.snapshot_date, logger, baseline_date)
    if previous_rows:
        report = compare(previous_rows, new_rows, {k: getattr(args, k) for k in DEFAULT_THRESHOLDS})
    else:
        where = baseline_date or ("in the database" if args.baseline_from_db else "before " + args.snapshot_date)
        report = DriftReport(violations=[f"no previous snapshot {where} to compare against"])
        report.metrics["total_variants"] = {"previous": 0, "new": len(new_rows)}
    report.metrics["previous_snapshot_dates"] = dict(Counter(str(r["snapshot_date"]) for r in previous_rows))

    payload = {"snapshot_date": args.snapshot_date, "baseline_date": baseline_date, "ok": report.ok,
               "violations": report.violations, "metrics": report.metrics}
    if args.report_json:
        with open(args.report_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
    print(report.to_text())
    return EXIT_OK if report.ok else EXIT_HOLD


if __name__ == "__main__":
    sys.exit(main())
