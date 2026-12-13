# Research: automating the quarterly CarDekho scrape + ingest (2026-12-12)

This was read-only research. Nothing was changed on the VM, in Blob or in the database.
Sources are cited as `file:line`, or as the command that was run. Vahan paths are relative to
`~/DataScraper_VahanParivahan` on the VM (HEAD `8784ed61`, matching `origin/main`). car-dekho
paths are relative to `~/car-dekho-scraper` (HEAD `4fa8373` both locally and on the VM).
Line numbers for `ingest_variant_specs.py` refer to the committed `4fa8373` version. The local
working tree was being edited at the same time by another session: an uncommitted `before=`
parameter in `select_latest_files`/`build_rows`, plus untracked `snapshot_drift.py` and `tests/`.

Secrets are referred to only by their config key or env var name.

---

## 1. The Vahan automation pattern

### 1.1 Wrapper script structure

Example: `state_ev_data_etl.sh` (Selenium, headed via xvfb). The newer, more defensive
template is `new_portal_rto_monthly.sh`.

1. `set -eE` (`state_ev_data_etl.sh:3`). The `-E` lets the ERR trap fire inside functions too.
2. Hard-coded `PROJECT_ROOT=/home/climate_dot_data/DataScraper_VahanParivahan` (`:5`) and a local `log_step()` printing `YYYY-mm-dd HH:MM:SS - INFO - msg` (`:7-9`).
3. `export VAHAN_HEADLESS="${VAHAN_HEADLESS:-false}"` (`:11`). This is the opt-in to xvfb.
4. Source `venv/bin/activate`, then `ops/etl_runtime.sh` (`:14-16`), then `cd "${PROJECT_ROOT}"`.
5. Set the alert context variables `RUN_LABEL` (via `describe_run_args "$@"`), `ETL_PIPELINE_NAME`, `ETL_LOG_FILE`, `ETL_ALERT_DETAILS`, `ETL_ALERT_DETAILS_FILE`, `ETL_SUCCESS_DETAILS` and `CURRENT_STEP="bootstrap"`. Then call `install_failure_alert_trap` (`:20-27`).
6. Run each stage as `CURRENT_STEP="<name>"; log_step ...; <command>`. Selenium stages are wrapped in `run_selenium_step` (`:32-39`); the rest run plain (`:42-54`). For the dbt step, `ETL_ALERT_DETAILS(_FILE)` is set just before it, so a failure there attaches the dbt log (`:57-62`).
7. `CURRENT_STEP="completed"`, then `set +e; send_success_alert; set -e`. A failed success alert only logs a WARNING (`:63-74`).

What `new_portal_rto_monthly.sh` adds on top of that:
- **Lockfile**: `exec 9>"$LOCK_FILE"; flock -n 9 || exit 0`, with `LOCK_FILE=${PROJECT_ROOT}/new_portal_rto_monthly.lock` (`:55-60`). "Already running" is treated as information and exits 0.
- **Target period computed in shell**, with a manual override from `$1 $2` (`:65-78`).
- **SIGTERM/SIGINT traps** that route into the same failure alert, because the ERR trap alone stays silent when the VM powers off mid-run: `trap 'CURRENT_STEP="${CURRENT_STEP}(killed by SIGTERM)"; etl_failure_trap_handler 143' TERM` (`:99-104`).
- **A bounded run**: `timeout "${SWEEP_TIMEOUT:-3h}"` (`:124-129`).
- **Gate before snapshot/ingest**: `completeness_gate` runs before `blob_snapshot` and `ingestion` (`:131-147`). The reason (`:23-27`): a partial snapshot would satisfy the off-VM watchdog and hide the failure.
- **Post-ingest check with `--no-alert`**, so the ERR trap sends the single alert (`:149-164`). Housekeeping that must not fail the run uses `|| log_step "WARNING..."` (`:172-175`).

### 1.2 `ops/etl_runtime.sh` (POSIX `sh`, 179 lines)

| Function | Lines | Behaviour |
|---|---|---|
| `describe_run_args "$@"` | 3-9 | Returns the args joined, or `"default previous month"` |
| `is_vahan_headless_disabled` | 11-20 | True when `VAHAN_HEADLESS` is any of 0/false/no/off (default `true`) |
| `resolve_xvfb_run_bin` | 22-29 | `$XVFB_RUN_BIN`, else `command -v xvfb-run` |
| `run_selenium_step cmd...` | 31-44 | If headless is disabled: `xvfb-run -a cmd...`, or returns 1 when xvfb-run is missing. Otherwise runs `cmd` directly |
| `send_failure_alert <exit_code>` | 46-111 | Runs `python3 ${PROJECT_ROOT}/ops/send_chat_alert.py --pipeline $ETL_PIPELINE_NAME --status FAILED --run-label $RUN_LABEL --step $CURRENT_STEP --exit-code N --hostname $(hostname) --headless $VAHAN_HEADLESS --log-file $ETL_LOG_FILE [--details $ETL_ALERT_DETAILS] [--details-file $ETL_ALERT_DETAILS_FILE]`. Returns 1 if `PROJECT_ROOT` is unset or the script is missing |
| `send_success_alert` | 113-149 | Same call with `--status SUCCESS --exit-code 0 --step ${CURRENT_STEP:-completed}` and optional `--details $ETL_SUCCESS_DETAILS` |
| `etl_failure_trap_handler <rc>` | 151-175 | Clears the ERR trap, logs `ETL failed pipeline=… step=… exit_code=…` to stderr, sends the alert with `set +e`, then `exit <rc>` |
| `install_failure_alert_trap` | 177-179 | `trap 'etl_failure_trap_handler "$?"' ERR` |

There is no lockfile helper in this file; the lock lives in the wrapper (see 1.1). The env vars
it reads are `PROJECT_ROOT`, `ETL_PIPELINE_NAME`, `RUN_LABEL`, `CURRENT_STEP`, `ETL_LOG_FILE`,
`ETL_ALERT_DETAILS`, `ETL_ALERT_DETAILS_FILE`, `ETL_SUCCESS_DETAILS`, `VAHAN_HEADLESS` and
`XVFB_RUN_BIN`.

### 1.3 `ops/send_chat_alert.py`

- **Stdlib only**: `argparse, json, os, socket, sys, datetime, pathlib, urllib` (`:3-12`). It runs under any `python3`, with no venv needed.
- **Webhook resolution** (`:96-106`): env var `GOOGLE_CHAT_WEBHOOK_URL` (`:16`) first, else `alerts.google_chat_webhook_url` (or a top-level `google_chat_webhook_url`) in `--config-path`. That path defaults to `REPO_ROOT/config.yaml`, where `REPO_ROOT = Path(__file__).resolve().parents[1]` (`:14-15, 64-93`). The Vahan VM `config.yaml` has the `alerts: google_chat_webhook_url:` key (checked by listing key names only). Without a webhook it exits 1 with a message (`:281-287`).
- **CLI** (`:248-268`): `--pipeline` (required), `--status` (default FAILED; FAILED/SUCCESS/TEST have headers, `:33-37`), `--run-label`, `--step`, `--exit-code` (int), `--hostname` (default `socket.gethostname()`), `--headless`, `--log-file`, `--details`, `--details-file`, `--config-path`.
- **Message format** (`:161-224`): the header `[FAILED] {PIPELINE} ETL pipeline` (pipeline name upper-cased), then Summary (run, step, exit code, host, browser mode, UTC time), Artifacts (log paths), Context (details), and for FAILED only the last ≤8 "interesting" log lines (ERROR/Traceback/Timeout/… markers, `:19-32, 124-158`), capped at 1,500 chars. The POST is `{"text": ...}` with a 30 s timeout (`:227-245`). Exit codes: 0 on success, 1 on any failure (`:309-319`).
- **Proven working on the VM**: every Vahan log ends with `Google Chat alert sent for pipeline=<x> status=SUCCESS` for the 2026-12-01/02 runs (`grep "alert sent" *_logs.txt`).

### 1.4 Freshness checks and the off-VM watchdog

- **`ops/check_pipeline_freshness.py`** (on the VM, reads SQL): two predicates, load recency on `MAX([inserted_at])` and "month settled" on `SUM([total])` month over month (`:1-36`). It alerts through `send_chat_alert.py` as a subprocess (`:73, 354`) and supports `--no-alert` (`:399-405`). It is tied to the Vahan table shape (`--status-scope`, a `[date]`/`[total]` monthly grain, `:165-200`), so it **cannot be reused as-is** for `cardekho.fact_variant_specs`. Only the idea of keying recency on `MAX(inserted_at)` carries over.
- **Cron** for the daily on-VM check: `15 06 * * *` (crontab). Under the power window it only runs on day 1 and day 2 (crontab comments).
- **`ops/check_snapshot_freshness.py`** (off the VM): lists blobs, takes the newest `last_modified`, and alerts if that is older than `--max-age-days` (`:97-108, 154-183`). It never reads config.yaml. The connection string comes from env `AZURE_STORAGE_CONNECTION_STRING` (`:70, 137-144`). Any exception in the check itself also alerts (`:221-235`). **The container is hard-wired** to `new_portal.rto_blob_snapshot.DEFAULT_CONTAINER_NAME` (`:65, 69`), but `--container` and `--pipeline` are CLI overrides (`:216-218`). It imports `new_portal` (which pulls in `requests`), so it **cannot run from the car-dekho repo without the Vahan checkout**.
- **`.github/workflows/freshness_watchdog.yml`**: cron `0 6 * * *` plus `workflow_dispatch`. Ubuntu, Python 3.12, `pip install azure-storage-blob==12.19.0 requests==2.32.3`, then `python ops/check_snapshot_freshness.py --max-age-days 35` (`:19-57`). **Required repository secrets**: `AZURE_STORAGE_CONNECTION_STRING` and `GOOGLE_CHAT_WEBHOOK_URL` (`:10-12, 49-51`). **Actions is disabled on the Vahan repo** (`:15-16`; confirmed by `gh api repos/Climate-Dot/DataScraper_VahanParivahan/actions/permissions` → `"enabled":false`). For contrast, `gh api repos/Climate-Dot/car-dekho-scraper/actions/permissions` → `"enabled":true`, and `gh api …/actions/secrets` returned no secret names.

### 1.5 Tests and CI

- `ops/run_repo_checks.sh` (`set -euo pipefail`) runs `bash -n` on every wrapper and `sh -n ops/etl_runtime.sh` (`:50-60`), then `python -m unittest` over an explicit module list (`:10-33, 62-65`), then optional `dbt parse` (`:67-86`).
- `.github/workflows/ci.yml` runs on `pull_request` and `push`. It installs `requirements-ci.txt` (PyYAML, openpyxl, pandas, requests, selenium; no azure, no pyodbc), then `PYTHON_BIN=python bash ops/run_repo_checks.sh`, plus a dbt-parse job (`:1-67`).
- CI import-safety rule: any module a test imports must import without `azure`/`pyodbc` installed, so those imports are guarded with `try/except ImportError` (CLAUDE.md "Validation and repo hygiene", around `:150-155`).
- Wrapper tests check the shell **text**, e.g. stage order, that the trap is installed, that the success alert is sent, and that the pipeline is named (`tests/test_new_portal_monthly_entrypoint.py:39-97`). Alert tests check webhook precedence, message content and payload (`tests/test_chat_alerts.py:11-125`).

### 1.6 Runbook format

The files are `docs/runbooks/{state,oem,rto,new_portal_rto,raw_schema_migration}.md`. The older
ones (`state.md`) use these sections: Purpose, Entry Point, Current Flow, Browser Runtime,
Default Execution Behavior, Important Files, Files and Tables Touched, Manual Commands,
Operational Notes, Common Failure Points, Selenium Failure Triage, Verification Checklist
(`grep -n '^#' docs/runbooks/state.md`). The newer `new_portal_rto.md` uses: Purpose, Entry Point,
Stages, Schedule, **What each alert means** (a table of alert, meaning and what to do,
`:96-106`), How to re-run by hand, Rollback, What bounds a run / what happens if it is killed,
and Known gaps. The `new_portal_rto.md` style is the better model. Some drift exists: `state.md`
says the script "does not yet run dbt automatically", but `state_ev_data_etl.sh:56-62` does
run dbt.

### 1.7 What car-dekho can reuse without copying

- **`send_chat_alert.py` can be called directly**: `python3 /home/climate_dot_data/DataScraper_VahanParivahan/ops/send_chat_alert.py --pipeline cardekho --status FAILED --run-label "2027-Q1" --step variant_scrape --exit-code 1 --hostname "$(hostname)" --headless true --log-file <path> --details "<text>"`. It needs no args or config beyond that. The webhook resolves from the Vahan `config.yaml` because the default config path is relative to the script's own location (`:14-15`). You can also set `GOOGLE_CHAT_WEBHOOK_URL` or pass `--config-path`. Pass `--headless true`, or the message shows "Browser mode: unknown".
- **`etl_runtime.sh` can be sourced**, but only with `PROJECT_ROOT` set to the **Vahan** root, because `send_failure_alert` builds the script path from `${PROJECT_ROOT}/ops/send_chat_alert.py` (`:53-60`). A car-dekho wrapper would have to keep its own root in a separate variable. `run_selenium_step` keys on the env var name `VAHAN_HEADLESS`.
- **Coupling risk**: development on the Vahan repo is "intentionally halted as of 2026-08-09" and the portal has been retired (CLAUDE.md `:5-12`). A move or cleanup of that checkout would silently break car-dekho alerts, because a missing script makes `send_failure_alert` return 1 with only a WARNING (`etl_runtime.sh:53-57`). Sourcing the shell library couples car-dekho to its variable names. Calling `send_chat_alert.py` by absolute path is the thinner dependency; vendoring the ~320-line stdlib file is the safer one.
- **Not reusable as-is**: `check_pipeline_freshness.py` (Vahan table shape) and `check_snapshot_freshness.py` (imports `new_portal`). The ~60 lines of watchdog logic are easy to re-implement against the car-dekho container in a car-dekho workflow; Actions is already enabled there.

---

## 2. VM power window

### 2.1 Schedule evidence (`last -x -F reboot shutdown`, wtmp begins 2024-08-03)

Automated window, which matches to the second:
- Boots at **day 1 05:30:2x UTC**: Jan 1, Feb 1, Mar 1, Apr 1, May 1, Jun 1, Jul 1 and Aug 1 2026.
- Shutdowns at **day 2 11:30:0x–11:30:3x UTC**: Jan 2, Feb 2, Mar 2, Apr 2, May 2, Jun 2, Jul 2, Aug 2, Sep 2, Oct 2 and Dec 2 2026 (and Dec 2 2025).
- Exceptions: Sep 1 booted at **04:26:24** (not 05:30). Oct 1 and Dec 1 had no boot because the VM was already up (since Sep 29 04:18 and Nov 16 22:39). **Nov 1 had no boot at all**; the crontab comment documents this incident ("on 2026-11-01 it did not: the VM never started").
- The crontab comment says the start/stop is an Azure Automation task, "confirmed by the maintainer 2026-11-17; it lives in the Azure portal, not in this repository" (`crontab -l`).

Other starts and stops at irregular times are frequent and are clearly manual or ad hoc. Examples:
Feb 14 01:28 → 16:09 (the last CarDekho full run), Jun 5/10/11/18/20/23, Jul 11/14/15/16/17/18/21/29/30,
Aug 4/6/7/11/12/13/14/19, Sep 23/29, Oct 6 19:08 → 20:50, Oct 7, Oct 21, Oct 23 → 24, Nov 3/5/6/16.
Two shutdowns fell at 20:50 (Oct 6 20:50:05, Nov 6 20:50:26), which could be a second scheduled
stop. There are only two data points, so treat this as **unconfirmed**. There is no evidence
of any scheduled start other than day 1.

### 2.2 Current boot

`reboot system boot 7.0.0-1020-azure Sat Dec 12 07:57:22 2026 still running` (`uptime` at 08:04
UTC said "up 7 min"). Day 12 is outside the window, so this boot was **manual**, presumably for
the concurrent CarDekho refresh session. Its tmux session `cardekho_refresh` started 08:05:33
(`ps`, `last -F`). The automation will **not** stop it. The VM stays up until someone stops it.

### 2.3 Vahan jobs inside the window (crontab + first/last timestamps in each log)

| Job (crontab) | Start | Measured end (Sep / Oct / Dec 2026) | Duration | Selenium? |
|---|---|---|---|---|
| state `30 18 1 * *` | d1 18:30 | 18:34:55 / 18:34:15 / 18:35:07 | ~5 min | yes (xvfb, headed) |
| oem `00 19 1 * *` | d1 19:00 | 20:50:02 / 20:51:36 / 20:53:31 | ~1h51–1h54 | yes (xvfb) |
| rto `30 23 1 * *` | d1 23:30 | d2 00:35:43 / 00:39:36 / 00:36:53 | ~1h06–1h10 | yes (xvfb) |
| new_portal_rto `00 02 2 * *` | d2 02:00 | d2 04:01:00 (Dec only) | ~2h01 (bounded by `SWEEP_TIMEOUT=3h`) | no (JSON API) |
| freshness `15 06 * * *` | 06:15 daily | seconds | — | no |

Source: `grep -aE '^2026-..-0[12] ' <log> | head -1 / tail -1` on `state_ev_etl_logs.txt`,
`oem_etl_logs.txt`, `rto_ev_etl_logs.txt` and `new_portal_rto_monthly_logs.txt`. All runs ended
with SUCCESS alerts. Free Selenium-free gaps inside the window: **d1 05:30–18:30 (13h)**,
d1 20:54–23:30 (2.6h) and d2 00:40–11:30 (10.8h, though V2 uses the network 02:00–04:00).

### 2.4 CarDekho run durations (measured)

- **`get_variant_features.py`, full run**: the "~11h" figure is **not** borne out. The only full run on record, on the VM, went from `2026-02-14 01:58:14` "Total variants to process: 2103" to `2026-02-14 14:04:33` "Completed processing 2103 variants", which is **12h06m**, about 20.7 s per variant (`variant_features_scraper.log:1270-1273, 8568`). An aborted attempt preceded it (`01:42:48`, line 34). Per-brand file mtimes show the pace: Maruti done 03:11, Tata 05:29, Hyundai 09:01, Mahindra 10:25, Volvo (last) 14:04 (`ls -la --time-style`). The local `variant_features_scraper.log` has no complete full run; the runs started 2026-01-19 17:29 and 18:01 and 2026-02-09 17:47 never logged "Completed processing 2103".
- **`get_brand_models.py`**: the successful runs are only local, at 2025-09-20 19:31:31 → 21:42:29 (**2h11m**) and 2026-01-12 17:47:19 → 19:25:43 (**1h38m**) (`cardekho_scraper.log:1397-3161, 3162-4943`). **On the VM it has never succeeded.** It failed on 2026-02-14 01:38 (`DevToolsActivePort`) and 01:39 (`element not interactable`), and again today at 2026-12-12 08:05:42 (`element not interactable`) (VM `cardekho_scraper.log`). The VM's `brand_model_map.json` (104,407 bytes, mtime 2026-02-14 01:35, before the first VM attempt) is byte-for-byte the same size as the local file from 2026-01-12, so it was copied in. The concurrent session is debugging this now; it has run directories named `attempt1_failed_headless_viewport` and `attempt2_failed_brand_keyerror` under `runs/refresh_2026-12-12/`.
- **`get_body_types.py`**: no log exists on either machine (no `body_types_scraper.log`). The only output is blob `body_types_2026-10-06.json`, `last_modified 2026-10-06 19:47:30` (blob listing), which was produced between the 19:08 boot and 19:47 that day. It uses plain `urllib`, not Selenium (`get_body_types.py:59-63`), with 1 s between models. **Estimate**: ~294 models × (1 s + fetch) is about 10–20 min. This is not measured.
- **`ingest_variant_specs.py`**: dry run, 2026-10-06 20:12:46 → 20:12:57 (11 s). Real load, 20:13:22 → 20:14:21 (~1 min) and 20:14:38 → 20:15:47 (~1 min), for 2,103 rows (VM `ingest_variant_specs.log:1-141`).

### 2.5 Recommended quarterly slot

The total is about 14h: brand map ~1.6–2.2h, variants ~12.1h, body types ~0.3h, ingest ~0.1h.
No 14h gap inside the window is free of Vahan Selenium jobs.

- **Recommended: `0 6 1 1,4,7,10 *`** (day 1 of Jan/Apr/Jul/Oct, 06:00 UTC). That is 30 minutes after the 05:30 boot and 1.5h after the earliest observed early boot (Sep 1 04:26). Brand map until ~08:15, variants until ~20:20, body types + gate + ingest by ~20:45. It finishes about 15h before the 11:30 day-2 shutdown, and the whole run stays on day 1 UTC, so every per-brand file gets the same date (see 3.4). The cost is an overlap with the **state** run (18:30–18:35) and the start of **OEM** (19:00–20:53) for ~2h. The overlap is acceptable because the sites differ, CarDekho is `--headless=new` while Vahan runs headed under `xvfb-run -a` (its own display), the VM has 8 vCPU / 31 GiB (`nproc`, `free -g`), and neither repo kills Chrome processes (`grep pkill|killall …` found nothing). Both share `~/.wdm` (webdriver-manager cache, Chrome 127.0.6533.88 with driver 127.0.6533.119) and the system Chrome, so a concurrent `ChromeDriverManager().install()` could race on the cache. The driver is already cached, which keeps that risk low.
- **Alternative with no overlap**: skip `get_brand_models.py` in the quarterly run (or run it at d2 04:15 for the next quarter) and start variants at d1 06:00, which ends around 18:06. That is only about 24 minutes before state's 18:30, so there is almost no margin.
- **Not viable**: starting after 04:01 on day 2. A 12h run would be killed by the 11:30 shutdown. The variant scraper has no resume, so whatever brand is in progress is lost (see 3.4).

---

## 3. car-dekho on the VM

### 3.1 Git state

`HEAD = origin/main = 4fa8373`, which equals the remote's `refs/heads/main` (`git rev-parse`,
`git ls-remote origin refs/heads/main`; no fetch was run). There are no tracked modifications.
Untracked files: 41 `*_2026-02-14.json`, `brand_model_map_2026-02-14_backup.json`,
`variant_features_2026-02-14_backup.json`, and `runs/` (`git status -sb`). The VM timezone
is **UTC** (`timedatectl`).

### 3.2 Per-brand files

On disk: 41 brand files, all `2026-02-14`, mtimes 03:11–14:04 (`ls -la`). `brand_model_map.json`
has 43 brands, 294 models and 2,103 variants. The two brands without a file, **Genesis and
Leapmotor, have 0 models** in the map, so `results.get(brand)` is empty and no file is written
(`get_variant_features.py:1054`). Across the files: 2,103 variants, 0 with empty specs. All
2,103 lack `body_type`, because the Feb files predate body-type capture (record keys are only
`url, cleaned_variant_name, key_specifications, table_sections`). Ingest fills body type from
`body_types_*.json` instead. **Blob container**: 42 blobs, the same 41 `*_2026-02-14.json`
plus `body_types_2026-10-06.json`, with no `blob_prefix` set (read-only `list_blobs` with the
car-dekho venv).

### 3.3 Headless

All three scripts are hard-coded headless, with no flag or env override:
`get_brand_models.py:32` and `get_variant_features.py:145` use `--headless=new`
(+ `--no-sandbox --disable-dev-shm-usage --disable-gpu`), and `get_body_types.py` does not use
a browser at all. `get_brand_models.py` fails headless on the VM (2.4). Running it under
`xvfb-run` the way Vahan does would mean removing or gating line 32. That is a hypothesis;
the concurrent session is investigating it.

### 3.4 Snapshot date, upload, partial failure and exit codes

- **Snapshot date**: `datetime.now().strftime("%Y-%m-%d")`, evaluated **separately for each brand when that brand finishes** (`get_variant_features.py:1055`). That is VM local time, which is UTC. A run that crosses midnight UTC writes brand files with **two different dates**.
- **Upload**: each brand file is uploaded as `{blob_prefix/}{Brand}_{date}.json` immediately after it is written (`:1057-1064`), with `overwrite=True` (`:133`). Upload errors are logged and return False (`:136-138`); the run continues.
- **Partial failure**:
  - A variant whose page fails is kept with empty `key_specifications`/`table_sections` (`:1031-1040`). A brand where every page failed (throttling, a redesign) **is still written and uploaded**, and becomes that brand's "latest" for ingest.
  - An exception in the main loop is caught (`:1079-1085`). Only the combined `variant_features.json` is saved. Brands already finished stay uploaded; **the brand in progress gets no per-brand file**.
  - There is no checkpoint or resume. The `variant_features.json` written every 10 variants (`:1044-1047`) is not read back.
- **Exit codes, all 0 on failure**:
  - `get_variant_features.main` catches everything and prints (`:1161-1166`).
  - `get_brand_models.main` prints "Scraping failed" and returns normally (`:242-253`). The concurrent run's log shows `step_a_rc=0` after that failure (`runs/refresh_2026-12-12/STEP_A_DONE`).
  - `get_brand_models.py` also overwrites `brand_model_map.json` in place, and any model whose variant fetch fails silently gets `[]` (`fetch_variants_for_single_model` returns `[]` on exception; `:163-180`, save at `:213-215`). That model then drops out of the scrape with no error. If step 1 fails, it returns `{}` and leaves the old map in place (`:202-206`).
  - `get_body_types.py` has no try/except in `main` (`:119-185`). A crash exits 1. Fetch failures for a model only give `body_type: None` with a WARNING (`:71-98`).
  - `ingest_variant_specs.py` has no try/except in `main`. Any exception, including `RuntimeError("No brand files found")`, exits 1. `--dry-run` returns 0.

**Consequence**: a wrapper cannot rely on exit codes from the scrapers. It has to check outputs:
the map is non-empty with ≥N models, brand files carry the run's date, and empty-spec rates are
low.

---

## 4. Ingest and drift

### 4.1 `ingest_variant_specs.py` (at `4fa8373`)

- **Source**: Blob from car-dekho `config.yaml` key `azure` (`connection_string`, `container_name`, `blob_prefix`) (`:346-358, 501-504`), or `--input-dir`.
- **"Latest per brand"** (`select_latest_files`, `:308-331`):
  - Every blob whose basename matches `^(.+)_(\d{4}-\d{2}-\d{2})\.json$` (`:46`) is a brand file. The brand segment is the part before the date.
  - The **lexicographically greatest date string** is kept for each segment. `--snapshot-date` restricts to exactly that date.
  - `body_types_{date}.json` is excluded from brand files, and its latest date is chosen separately (`:47, 318-322`).
  - Gotcha: any other `X_YYYY-MM-DD.json` uploaded to the container would be ingested as brand "X".
  - Gotcha: a brand that vanishes from a new scrape keeps its **old** file as latest, so that old snapshot is reloaded.
- **snapshot_date written**: the date **from each brand's filename** (`:379`). A mixed-date selection writes mixed snapshot_dates, and the log line reports the date histogram (`:365`). `inserted_at = datetime.now()` (VM UTC) is the same for all rows in the run (`:433`).
- **Replace scope**: `REPLACEMENT_SCOPE = ["snapshot_date","brand"]` (`:40`). The load runs `TRUNCATE staging`, then multi-row inserts chunked under the 2,100-parameter limit, then **commit** (`:427-443`). After that comes `DELETE f FROM fact f WHERE EXISTS (staging s with the same snapshot_date, brand)` plus `INSERT … SELECT` from staging, followed by a second commit (`:445-453`). Older snapshot_dates for a brand are **kept** as history. Re-running the same files is idempotent ("Replaced 2103 existing rows with 2103 rows", VM log line 141).
- **DB config**: `--db-config` defaults to the car-dekho `config.yaml` (`:477-481`). The VM car-dekho `config.yaml` has **only** an `azure` section (key-name listing), so a real load must pass `--db-config /home/climate_dot_data/DataScraper_VahanParivahan/config.yaml`. Its `database:` keys `server, database, username, password` match `connect()` (`:410-419`; `timeout=60` covers a serverless resume). The VM venv has pyodbc 5.3.0 and `ODBC Driver 18 for SQL Server` (`odbcinst -q -d`).
- **`--dry-run` reports** (`log_coverage`, `:390-400`):
  - the number of selected brand files and their date histogram
  - which body-types file is used, or a warning that there is none
  - total rows (EV/ICE) and the fuel_type distribution
  - for each of the 19 `COVERAGE_FIELDS`: filled/applicable and % (scoped all/ice/ev, `:122-129`)
  - up to 10 labels with no parsed fuel or price
  - `--csv` writes the transformed rows
  - It still **reads Blob**; it just doesn't touch the DB.

### 4.2 `cardekho.fact_variant_specs` columns (`sql/migrations/2026-10-06_create_cardekho_variant_specs.sql:10-45`)

`snapshot_date DATE NN, brand NVARCHAR(100) NN, model NVARCHAR(200) NN, variant NVARCHAR(300) NN,
variant_label NVARCHAR(400) NN, is_top_selling BIT NN, fuel_type NVARCHAR(20), is_ev BIT NN,
ex_showroom_price_inr BIGINT, body_type NVARCHAR(50), body_type_raw NVARCHAR(50), seating_capacity INT,
boot_space_l DECIMAL(7,1), ground_clearance_unladen_mm INT, length_mm INT, width_mm INT, height_mm INT,
max_power_bhp DECIMAL(8,2), max_power NVARCHAR(100), max_torque_nm DECIMAL(8,2), max_torque NVARCHAR(100),
transmission_type NVARCHAR(50), fuel_tank_capacity_l DECIMAL(6,1), fuel_efficiency DECIMAL(6,2),
fuel_efficiency_unit NVARCHAR(10), range_km INT, battery_capacity_kwh DECIMAL(7,2),
charging_port_type NVARCHAR(100), charging_options NVARCHAR(500), ac_charging_time NVARCHAR(500),
dc_charging_time NVARCHAR(500), source_url NVARCHAR(500), source_file NVARCHAR(200) NN,
specs_json NVARCHAR(MAX) NN, inserted_at DATETIME2 NN`. Staging has the identical shape (`:47-48`).
The fact table has a clustered index on `(snapshot_date, brand)` and a **unique** index on
`(snapshot_date, brand, model, variant_label)` (`:53-56`). A duplicate label within one brand
file would fail the insert, although dict keys make that impossible within a single JSON file.

### 4.3 JSON shape (VM `head -c 3000 Maruti_2026-02-14.json`)

```
{ "<model>": { "<variant_label e.g. 'STD (Petrol) 3.70 Lakh*'>": {
    "url", "cleaned_variant_name",
    "key_specifications": {"Engine","Power","Transmission","Mileage","Fuel","Boot Space",...},
    "table_sections": {"Engine & Transmission": {...}, "Fuel & Performance": {...},
       "Suspension, Steering & Brakes", "Dimensions & Capacity", "Comfort & Convenience",
       "Interior", "Exterior", "Safety", "Entertainment & Communication", "Advance Internet Feature"},
    "body_type", "body_type_raw"   # only in files written after commit 01f17c6
}}}
```

The price and fuel type live **only in the label string** (parsed by `VARIANT_LABEL_RE`,
`ingest_variant_specs.py:49-54, 196-209`).

### 4.4 Cheap drift metrics, computable from the blob JSON alone

All of these reuse `build_rows()` and the `transform_variant()` output, so no DB reads are needed:
1. **Brand set**: brands present in the previous snapshot but missing from the new one, and new brands. Any missing brand should hold the load, because ingest would silently fall back to the stale file (4.1).
2. **Variants per brand**: the ratio new/old. Flag big drops, e.g. <0.7 for brands with ≥10 variants. The total was 2,103 last time.
3. **Model set per brand**: added/removed counts and Jaccard similarity. Removals are expected each quarter, but more than ~30% of a brand's models removed signals a broken map.
4. **Empty-spec rate**: the share of variants with both `key_specifications` and `table_sections` empty. It was 0/2,103 on 2026-02-14 (VM check). This is the most direct sign of throttling or a redesign (3.4).
5. **Label parse rate**: the share of rows with `fuel_type` or `ex_showroom_price_inr` null. This catches label-format changes.
6. **Null rate for each typed column**, using the same per-column filled share as `COVERAGE_FIELDS`, scoped all/ice/ev. Flag a drop of more than ~15 points against the previous snapshot. This catches section or key renames that `FIELD_SOURCES` would miss.
7. **Median `ex_showroom_price_inr`** overall and per brand (plus EV vs ICE). Prices drift a few % per quarter, so a large move or a unit flip (Lakh/Cr) is a parse bug.
8. **Fuel-type mix** (Petrol/Diesel/CNG/Electric shares) and the EV count (251 last time).
9. **Body-type coverage** after the fallback join, and unmapped raw values (already logged by `get_body_types.py:171-180`).
10. **Date homogeneity**: all selected brand files carry the run date. A mixed histogram means a brand failed or the run crossed midnight.

The concurrent session has already started an untracked `snapshot_drift.py` in the local
working tree with this shape (`EXIT_OK=0`, `EXIT_HOLD=3`, built on `build_rows`/`COVERAGE_FIELDS`).

---

## Recommendations

1. **Schedule** `0 6 1 1,4,7,10 *` on day 1 of each quarter. The run finishes around 20:45 the same day, well before the 11:30 day-2 shutdown, with every brand file carrying one date. Document the ~2h overlap with state/OEM (headless vs xvfb, different sites).
2. **Make the wrapper the Vahan-style template**: `set -eE`, a `flock -n` lockfile, an ERR trap plus **SIGTERM/SIGINT traps**, `CURRENT_STEP` stages and a `timeout` around the variant scrape (about 16h, still inside the window). Alert by calling `python3 /home/climate_dot_data/DataScraper_VahanParivahan/ops/send_chat_alert.py --pipeline cardekho ...` by absolute path, or vendor that stdlib-only file to avoid depending on a repo whose development has been halted. Avoid sourcing `etl_runtime.sh`, because of the `PROJECT_ROOT` coupling.
3. **Don't trust exit codes; gate on outputs**:
   - the map has ≥40 brands and ≥250 models, with no model at `[]`
   - every expected brand file exists with today's date
   - drift checks (4.4) pass
   - only then run ingest, with `--snapshot-date <run date>` (not "latest"), so stale or missing brands can't slip in, and `--db-config` pointing at the Vahan `config.yaml`
   - post-check `MAX(inserted_at)` and the row count for that snapshot_date
4. **Fix `get_brand_models.py` on the VM before automating.** It has never succeeded headless there. Consider adding an env-gated headed mode under `xvfb-run` like Vahan, and fail with a non-zero exit when the result is empty.
5. **Off-VM watchdog in car-dekho's own repo** (Actions is enabled there): a daily cron that checks the newest `*_YYYY-MM-DD.json` blob is no older than ~100 days. It needs repository secrets `AZURE_STORAGE_CONNECTION_STRING` (read access to the CarDekho container) and `GOOGLE_CHAT_WEBHOOK_URL`, neither of which is set yet. That matters because a missed day-1 start (as on 2026-11-01) would otherwise cost a whole quarter.
6. Add a `docs/runbooks/cardekho_quarterly.md` in the `new_portal_rto.md` style, with an alert → meaning → action table and a re-run-by-hand section, plus a `run_repo_checks.sh` + `ci.yml` equivalent with `bash -n` and unittest, keeping azure/pyodbc imports guarded.
