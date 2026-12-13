#!/bin/bash
#
# Quarterly CarDekho refresh: scrape -> drift gate -> ingest into Azure SQL (cardekho schema only).
#
#   brand_map         get_brand_models.py, then check_brand_map.py against the current map
#   variant_features  get_variant_features.py (~11h), per-brand files uploaded to Blob
#   body_types        get_body_types.py (fallback body types; a failure here only warns)
#   drift_check       snapshot_drift.py: new snapshot vs the previous one, read from Blob
#   ingest            ingest_variant_specs.py --snapshot-date (only when the gate passes)
#
# Outcomes, each reported to Google Chat through the Vahan repo's ops/send_chat_alert.py:
#   SUCCESS  gate passed, snapshot loaded
#   HELD     gate found large drift; nothing loaded; a human decides (see docs/runbooks)
#   FAILED   a step errored; nothing loaded
#
# Cron fires it hourly through the morning of day 1 of each quarter (the VM is only powered on
# day 1 ~05:30 -> day 2 11:30 UTC). A firing exits at once when a run holds the lock, when this
# snapshot already finished (SUCCESS or HELD), or after MAX_ATTEMPTS failed attempts; so a quick
# failure (network blip at 06:00) gets one retry an hour later, and nothing loops.
#
# Environment:
#   SNAPSHOT_DATE=YYYY-MM-DD  default: today (UTC)
#   SKIP_SCRAPE=1             reuse the per-brand files already in Blob for SNAPSHOT_DATE
#                             (re-run gate + ingest, e.g. after fixing a FAILED ingest)
#   FORCE_INGEST=1            ingest even when the drift gate holds (after a human reviewed it)
#   NO_ALERTS=1               log alerts instead of sending them (manual testing)
#   SCRAPE_TIMEOUT=19h        hard limit for the variant scrape
#   MAX_ATTEMPTS=2            scrape attempts per snapshot date

set -eEuo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
VAHAN_ROOT="${VAHAN_ROOT:-/home/climate_dot_data/DataScraper_VahanParivahan}"
DB_CONFIG="${DB_CONFIG:-${VAHAN_ROOT}/config.yaml}"
ALERT_SCRIPT="${ALERT_SCRIPT:-${VAHAN_ROOT}/ops/send_chat_alert.py}"
PY="${PROJECT_ROOT}/venv/bin/python"
SNAPSHOT_DATE="${SNAPSHOT_DATE:-$(date -u +%F)}"
SKIP_SCRAPE="${SKIP_SCRAPE:-0}"
FORCE_INGEST="${FORCE_INGEST:-0}"
SCRAPE_TIMEOUT="${SCRAPE_TIMEOUT:-19h}"
MAX_ATTEMPTS="${MAX_ATTEMPTS:-2}"
PIPELINE="cardekho_quarterly"

RUN_DIR="${PROJECT_ROOT}/runs/${SNAPSHOT_DATE}"
RUN_MAP="${RUN_DIR}/brand_model_map.json"
# Map of the last SUCCESS run; until there is one, the map committed in the repo. The committed
# file is never rewritten here, so the VM checkout stays clean and a retry compares against the
# real previous map rather than a failed attempt's.
CURRENT_MAP="${PROJECT_ROOT}/runs/current_brand_model_map.json"
EXIT_HOLD=3  # snapshot_drift.EXIT_HOLD
LOG_FILE="${RUN_DIR}/pipeline.log"
CURRENT_STEP="bootstrap"

log() {
    printf '%s - %s - %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "$1" "$2"
}

send_alert() {
    # send_alert STATUS EXIT_CODE DETAILS
    if [ "${NO_ALERTS:-0}" = "1" ]; then
        log INFO "NO_ALERTS=1, not sending ${1} alert. Details: ${3}"
        return 0
    fi
    python3 "${ALERT_SCRIPT}" \
        --config-path "${DB_CONFIG}" \
        --pipeline "${PIPELINE}" \
        --status "$1" \
        --run-label "snapshot ${SNAPSHOT_DATE}" \
        --step "${CURRENT_STEP}" \
        --exit-code "$2" \
        --headless true \
        --log-file "${LOG_FILE}" \
        --details "$3" \
        || log WARNING "Google Chat ${1} alert could not be delivered"
}

on_error() {
    local exit_code="$1"
    trap - ERR
    log ERROR "step=${CURRENT_STEP} failed with exit code ${exit_code}; nothing was ingested"
    send_alert FAILED "${exit_code}" "Step ${CURRENT_STEP} failed; the database was not changed. Log: ${LOG_FILE}"
    exit "${exit_code}"
}

on_signal() {
    # VM power-off (systemd SIGTERM to the cron session) or a manual stop
    trap - ERR TERM INT HUP
    log ERROR "step=${CURRENT_STEP} interrupted by SIG${1}; nothing was ingested"
    send_alert FAILED 143 "Interrupted by SIG${1} during ${CURRENT_STEP} (VM shutdown or manual stop); the database was not changed. Log: ${LOG_FILE}"
    exit 143
}

validate_snapshot_date() {
    if ! [[ "${SNAPSHOT_DATE}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
        echo "SNAPSHOT_DATE must be YYYY-MM-DD, got '${SNAPSHOT_DATE}'" >&2
        exit 2
    fi
}

main() {
    validate_snapshot_date
    mkdir -p "${RUN_DIR}"

    # One run at a time; a second cron firing while a run is in progress just leaves.
    exec 9>"${PROJECT_ROOT}/runs/.quarterly_refresh.lock"
    if ! flock -n 9; then
        log INFO "another quarterly refresh holds the lock; exiting"
        exit 0
    fi
    if [ "${SKIP_SCRAPE}" != "1" ]; then
        if [ -e "${RUN_DIR}/.done" ]; then
            log INFO "snapshot ${SNAPSHOT_DATE} already finished: $(cat "${RUN_DIR}/.done"); exiting"
            exit 0
        fi
        local attempts=0
        [ -e "${RUN_DIR}/.attempts" ] && attempts="$(wc -l <"${RUN_DIR}/.attempts")"
        if [ "${attempts}" -ge "${MAX_ATTEMPTS}" ]; then
            log INFO "snapshot ${SNAPSHOT_DATE} already failed ${attempts} time(s); waiting for a human"
            exit 0
        fi
        date -u '+%Y-%m-%dT%H:%M:%SZ' >>"${RUN_DIR}/.attempts"
    fi

    exec >>"${LOG_FILE}" 2>&1
    trap 'on_error "$?"' ERR
    trap 'on_signal TERM' TERM
    trap 'on_signal INT' INT
    trap 'on_signal HUP' HUP
    cd "${PROJECT_ROOT}"
    log INFO "quarterly refresh snapshot=${SNAPSHOT_DATE} skip_scrape=${SKIP_SCRAPE} force_ingest=${FORCE_INGEST}"

    if [ "${SKIP_SCRAPE}" != "1" ]; then
        CURRENT_STEP="brand_map"
        log INFO "scraping brand/model/variant map"
        timeout --kill-after=5m 4h "${PY}" get_brand_models.py --output "${RUN_MAP}"
        local baseline_map="brand_model_map.json"
        [ -e "${CURRENT_MAP}" ] && baseline_map="${CURRENT_MAP}"
        "${PY}" check_brand_map.py "${baseline_map}" "${RUN_MAP}"

        CURRENT_STEP="variant_features"
        log INFO "scraping variant features (timeout ${SCRAPE_TIMEOUT})"
        timeout --kill-after=5m "${SCRAPE_TIMEOUT}" nice -n 10 "${PY}" get_variant_features.py \
            --input "${RUN_MAP}" \
            --output "${RUN_DIR}/variant_features.json" \
            --output-dir "${RUN_DIR}/brand_files" \
            --snapshot-date "${SNAPSHOT_DATE}"

        CURRENT_STEP="body_types"
        log INFO "refreshing body type fallback"
        timeout --kill-after=5m 2h "${PY}" get_body_types.py --input "${RUN_MAP}" --output-dir "${RUN_DIR}" \
            --snapshot-date "${SNAPSHOT_DATE}" \
            || log WARNING "get_body_types.py failed; the previous body_types file stays the fallback"
    fi

    CURRENT_STEP="drift_check"
    log INFO "comparing snapshot ${SNAPSHOT_DATE} with the previous one"
    local drift_exit=0
    "${PY}" snapshot_drift.py --snapshot-date "${SNAPSHOT_DATE}" --baseline-from-db "${DB_CONFIG}" \
        --report-json "${RUN_DIR}/drift_report.json" >"${RUN_DIR}/drift_report.txt" || drift_exit=$?
    cat "${RUN_DIR}/drift_report.txt"
    if [ "${drift_exit}" -eq "${EXIT_HOLD}" ] && [ "${FORCE_INGEST}" != "1" ]; then
        log WARNING "drift gate held snapshot ${SNAPSHOT_DATE}; not ingesting"
        echo "HELD $(date -u '+%Y-%m-%dT%H:%M:%SZ')" >"${RUN_DIR}/.done"
        send_alert HELD "${EXIT_HOLD}" "New CarDekho snapshot ${SNAPSHOT_DATE} differs a lot from the previous one, so it was NOT loaded. Review ${RUN_DIR}/drift_report.json, then load it with FORCE_INGEST=1 SKIP_SCRAPE=1 SNAPSHOT_DATE=${SNAPSHOT_DATE} ops/quarterly_refresh.sh or leave it out.
$(cat "${RUN_DIR}/drift_report.txt")"
        exit 0
    elif [ "${drift_exit}" -eq "${EXIT_HOLD}" ]; then
        log WARNING "drift gate held snapshot ${SNAPSHOT_DATE}; FORCE_INGEST=1, ingesting anyway"
    elif [ "${drift_exit}" -ne 0 ]; then
        on_error "${drift_exit}"
    fi

    CURRENT_STEP="ingest"
    log INFO "ingesting snapshot ${SNAPSHOT_DATE} into cardekho.fact_variant_specs"
    "${PY}" ingest_variant_specs.py --snapshot-date "${SNAPSHOT_DATE}" --db-config "${DB_CONFIG}"

    CURRENT_STEP="completed"
    if [ -e "${RUN_MAP}" ]; then
        cp "${RUN_MAP}" "${CURRENT_MAP}"
    fi
    echo "SUCCESS $(date -u '+%Y-%m-%dT%H:%M:%SZ')" >"${RUN_DIR}/.done"
    log INFO "quarterly refresh finished"
    send_alert SUCCESS 0 "CarDekho snapshot ${SNAPSHOT_DATE} loaded into cardekho.fact_variant_specs.$( [ "${FORCE_INGEST}" = "1" ] && printf ' (FORCE_INGEST: drift gate overridden)')
$(cat "${RUN_DIR}/drift_report.txt")"
}

main "$@"
