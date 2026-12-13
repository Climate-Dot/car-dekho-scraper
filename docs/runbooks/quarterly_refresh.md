# CarDekho Quarterly Refresh Runbook

## Purpose

Once a quarter, re-scrape CarDekho variant specs, compare the new snapshot with the previous
one, and load it into Azure SQL `cardekho.fact_variant_specs` only when it looks like a normal
quarter's change. A snapshot that differs a lot is held and reported instead of loaded.

Only the `cardekho` schema is written. Table columns are unchanged
(`sql/migrations/2026-10-06_create_cardekho_variant_specs.sql`); each snapshot is a new
`snapshot_date`, older snapshots stay as history.

## Entry Point

- Shell script: `ops/quarterly_refresh.sh`
- Cron line: `ops/cardekho.crontab` (appended to the VM crontab; 06:00-12:00 UTC hourly on day 1
  of Jan/Apr/Jul/Oct, first firing runs, the rest exit)

## Flow

| Step | What | On failure |
| --- | --- | --- |
| `brand_map` | `get_brand_models.py` -> `runs/<date>/brand_model_map.json` (4h timeout); `check_brand_map.py` requires >= 85% of the current map's brands, models and variants. The current map is `runs/current_brand_model_map.json` (copied from the run dir after each SUCCESS), or the committed `brand_model_map.json` until the first SUCCESS; the committed file is never rewritten | FAILED alert, nothing loaded |
| `variant_features` | `get_variant_features.py --snapshot-date <date>` (~12h, 19h timeout). Per-brand files `runs/<date>/brand_files/{Brand}_{date}.json`, uploaded to Blob `car-dekho-brand-model-variants` under `<date>/` (one folder per snapshot, with that run's `body_types_<date>.json`) | FAILED alert, nothing loaded |
| `body_types` | `get_body_types.py` refreshes the body type fallback file (2h timeout) | warning only |
| `drift_check` | `snapshot_drift.py --baseline-from-db` compares Blob files of `<date>` with the files of the latest snapshot already loaded in `cardekho.fact_variant_specs` (one read-only query), using the ingest's own transform | exit 3 -> HELD alert, nothing loaded |
| `ingest` | `ingest_variant_specs.py --snapshot-date <date> --db-config ~/DataScraper_VahanParivahan/config.yaml` | FAILED alert; the load is one transaction, so the table is unchanged |

A SIGTERM/SIGINT/SIGHUP (VM power-off, manual stop) also posts FAILED, naming the step it
interrupted. Database connects retry 3 times, 30s apart, while a paused serverless database resumes.

Every outcome posts to the same Google Chat space as the Vahan ETLs (pipeline
`CARDEKHO_QUARTERLY`), through `~/DataScraper_VahanParivahan/ops/send_chat_alert.py` and the
webhook in that repo's `config.yaml` (`alerts.google_chat_webhook_url`).

## Drift Gate

`snapshot_drift.py` holds the snapshot when any of these fail (defaults, each overridable as a
CLI flag such as `--max-total-variant-change 0.3`):

| Check | Default |
| --- | --- |
| Total variant count change | within ±25% |
| Brand with >= 10 variants last time | loses at most 50% of them (a vanished brand counts as -100%) |
| Fill rate of each business column (`COVERAGE_FIELDS` in `ingest_variant_specs.py`; EV columns on EV rows, fuel columns on ICE rows) | falls by at most 15 points, judged when >= 20 rows apply |
| Median absolute price change over variants in both snapshots | at most 15%, judged when >= 20 match |
| Brand with >= 10 variants: share of variant pages that yielded no specs | rises by at most 30 points |
| A loaded snapshot exists to compare with | required (an empty table holds, it does not fail) |

Small brands appearing or disappearing, new models, and ordinary price moves are listed in the
report but do not hold. The report is `runs/<date>/drift_report.json` (all metrics) and
`drift_report.txt` (the text in the alert).

## When You Get an Alert

**SUCCESS**: nothing to do. The alert repeats the drift summary.

**HELD**: read `runs/<date>/drift_report.txt` / `.json` on the VM. Then either

```bash
# the change is real (e.g. CarDekho added a brand line-up): load it anyway
cd ~/car-dekho-scraper
FORCE_INGEST=1 SKIP_SCRAPE=1 SNAPSHOT_DATE=<date> ops/quarterly_refresh.sh
```

or leave it out. A held snapshot's files stay in Blob but are never used as a baseline: the
next quarter is compared with the latest snapshot actually loaded in the database.

**FAILED**: the alert names the step; the log is `runs/<date>/pipeline.log` (scraper detail in
`variant_features_scraper.log` / `cardekho_scraper.log` in the repo root). Cron gives one
automatic retry within the morning window. After fixing:

```bash
cd ~/car-dekho-scraper
# scrape again (remove the attempt markers first)
rm runs/<date>/.attempts && SNAPSHOT_DATE=<date> ops/quarterly_refresh.sh
# or, if the scrape finished and only drift_check/ingest failed
SKIP_SCRAPE=1 SNAPSHOT_DATE=<date> ops/quarterly_refresh.sh
```

Run long commands inside `tmux` and remember the VM is powered off on day 2 at 11:30 UTC; start
it in the Azure portal for a manual re-run.

**No alert at all on day 1 of a quarter**: the VM probably did not start (this happened to the
Vahan ETLs on 2026-11-01) or the cron line is gone (`crontab -l | grep quarterly_refresh`).

## Manual Commands

```bash
cd ~/car-dekho-scraper
venv/bin/python snapshot_drift.py --snapshot-date <date> --report-json /tmp/drift.json   # gate only
venv/bin/python ingest_variant_specs.py --snapshot-date <date> --dry-run                 # coverage only
NO_ALERTS=1 ops/quarterly_refresh.sh                                                    # full run, alerts logged not sent
```

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

`tests/test_quarterly_refresh.py` runs the wrapper against stub scripts and needs `flock` and
`timeout` (Linux; skipped on macOS).
