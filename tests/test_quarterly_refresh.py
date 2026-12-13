"""
Control-flow tests for ops/quarterly_refresh.sh against stub scripts.

The stub `venv/bin/python` records each call and exits with the code given in STUB_EXIT_<script>,
so these tests check which steps run, in which order, and which alert goes out; the scrapers,
Blob and the database are never touched. Needs bash, flock and timeout (Linux: the VM).
"""

import os
import shutil
import subprocess
import time
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "ops", "quarterly_refresh.sh")

STUB_PYTHON = """#!/bin/bash
echo "$(basename "$1") ${*:2}" >> "$STUB_CALLS"
name="$(basename "$1" .py)"
var="STUB_EXIT_${name}"
if [ "$name" = "snapshot_drift" ]; then echo "drift summary line"; fi
if [ "$name" = "get_brand_models" ]; then echo '{}' > "$3"; fi  # get_brand_models.py --output PATH
sleep_var="STUB_SLEEP_${name}"
if [ -n "${!sleep_var:-}" ]; then sleep "${!sleep_var}"; fi
exit "${!var:-0}"
"""

STUB_ALERT = """#!/bin/bash
# records: STATUS STEP
status=""; step=""
while [ "$#" -gt 0 ]; do
  case "$1" in --status) status="$2"; shift;; --step) step="$2"; shift;; esac; shift
done
echo "$status $step" >> "$STUB_ALERTS"
"""


@unittest.skipUnless(shutil.which("flock") and shutil.which("timeout"), "needs flock and timeout (Linux)")
class QuarterlyRefreshTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "venv", "bin"))
        os.makedirs(os.path.join(self.root, "ops"))
        shutil.copy(SCRIPT, os.path.join(self.root, "ops", "quarterly_refresh.sh"))
        self._write("venv/bin/python", STUB_PYTHON, executable=True)
        self._write("send_chat_alert.py", STUB_ALERT, executable=True)
        self._write("brand_model_map.json", "{}")
        self.calls = os.path.join(self.root, "calls.txt")
        self.alerts = os.path.join(self.root, "alerts.txt")

    def tearDown(self):
        shutil.rmtree(self.root)

    def _write(self, rel, text, executable=False):
        path = os.path.join(self.root, rel)
        with open(path, "w") as f:
            f.write(text)
        if executable:
            os.chmod(path, 0o755)

    def run_pipeline(self, **env):
        return self.start_pipeline(**env).wait()

    def start_pipeline(self, **env):
        env.setdefault("SNAPSHOT_DATE", "2027-01-01")
        full_env = dict(
            os.environ,
            PROJECT_ROOT=self.root,
            DB_CONFIG=os.path.join(self.root, "db.yaml"),
            # the stub alert script is bash; the wrapper runs it with python3, so point at a shim
            ALERT_SCRIPT=os.path.join(self.root, "alert_shim.py"),
            STUB_CALLS=self.calls, STUB_ALERTS=self.alerts,
            **env,
        )
        self._write("alert_shim.py",
                    "import os, subprocess, sys\n"
                    f"sys.exit(subprocess.call([{os.path.join(self.root, 'send_chat_alert.py')!r}] + sys.argv[1:]))\n")
        return subprocess.Popen(["bash", os.path.join(self.root, "ops", "quarterly_refresh.sh")],
                                env=full_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [line.split()[0] if path == self.calls else line.strip() for line in f]

    def test_clean_run_scrapes_gates_ingests_and_reports_success(self):
        self.assertEqual(self.run_pipeline(), 0)
        self.assertEqual(self.lines(self.calls), [
            "get_brand_models.py", "check_brand_map.py", "get_variant_features.py",
            "get_body_types.py", "snapshot_drift.py", "ingest_variant_specs.py",
        ])
        self.assertEqual(self.lines(self.alerts), ["SUCCESS completed"])

    def test_drift_holds_without_ingesting(self):
        self.assertEqual(self.run_pipeline(STUB_EXIT_snapshot_drift="3"), 0)
        self.assertNotIn("ingest_variant_specs.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["HELD drift_check"])

    def test_force_ingest_overrides_a_hold(self):
        self.assertEqual(self.run_pipeline(STUB_EXIT_snapshot_drift="3", FORCE_INGEST="1"), 0)
        self.assertIn("ingest_variant_specs.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["SUCCESS completed"])

    def test_bad_brand_map_fails_before_the_long_scrape(self):
        self.assertNotEqual(self.run_pipeline(STUB_EXIT_check_brand_map="1"), 0)
        self.assertNotIn("get_variant_features.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["FAILED brand_map"])

    def test_scrape_failure_fails_without_ingesting(self):
        self.assertNotEqual(self.run_pipeline(STUB_EXIT_get_variant_features="1"), 0)
        self.assertNotIn("ingest_variant_specs.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["FAILED variant_features"])

    def test_drift_check_error_fails_without_ingesting(self):
        self.assertNotEqual(self.run_pipeline(STUB_EXIT_snapshot_drift="1"), 0)
        self.assertNotIn("ingest_variant_specs.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["FAILED drift_check"])

    def test_body_types_failure_only_warns(self):
        self.assertEqual(self.run_pipeline(STUB_EXIT_get_body_types="1"), 0)
        self.assertIn("ingest_variant_specs.py", self.lines(self.calls))
        self.assertEqual(self.lines(self.alerts), ["SUCCESS completed"])

    def test_finished_snapshot_is_not_run_again(self):
        self.run_pipeline()
        os.remove(self.calls)
        self.assertEqual(self.run_pipeline(), 0)
        self.assertEqual(self.lines(self.calls), [])

    def test_failed_snapshot_is_retried_once_then_left_for_a_human(self):
        self.run_pipeline(STUB_EXIT_get_brand_models="1")
        self.run_pipeline(STUB_EXIT_get_brand_models="1")
        os.remove(self.calls)
        self.assertEqual(self.run_pipeline(), 0)
        self.assertEqual(self.lines(self.calls), [])
        self.assertEqual(self.lines(self.alerts), ["FAILED brand_map", "FAILED brand_map"])

    def test_skip_scrape_reruns_gate_and_ingest_only(self):
        self.assertEqual(self.run_pipeline(SKIP_SCRAPE="1"), 0)
        self.assertEqual(self.lines(self.calls), ["snapshot_drift.py", "ingest_variant_specs.py"])

    def full_calls(self):
        with open(self.calls) as f:
            return [line.split() for line in f]

    def test_retry_checks_the_new_map_against_the_real_previous_map(self):
        tracked = os.path.join(self.root, "brand_model_map.json")
        self.run_pipeline(STUB_EXIT_get_variant_features="1")
        self.run_pipeline(STUB_EXIT_get_variant_features="1")
        checks = [c for c in self.full_calls() if c[0] == "check_brand_map.py"]
        self.assertEqual([c[1] for c in checks], ["brand_model_map.json", "brand_model_map.json"])
        with open(tracked) as f:
            self.assertEqual(f.read(), "{}")      # the git-tracked map is never rewritten

    def test_scrape_reads_the_run_map_and_success_promotes_it(self):
        self.run_pipeline()
        scrape = next(c for c in self.full_calls() if c[0] == "get_variant_features.py")
        run_map = os.path.join(self.root, "runs", "2027-01-01", "brand_model_map.json")
        self.assertEqual(scrape[scrape.index("--input") + 1], run_map)
        self.assertTrue(os.path.exists(os.path.join(self.root, "runs", "current_brand_model_map.json")))
        os.remove(self.calls)
        self.run_pipeline(SNAPSHOT_DATE="2027-04-01")
        check = next(c for c in self.full_calls() if c[0] == "check_brand_map.py")
        self.assertEqual(check[1], os.path.join(self.root, "runs", "current_brand_model_map.json"))

    def test_held_snapshot_does_not_promote_its_map(self):
        self.run_pipeline(STUB_EXIT_snapshot_drift="3")
        self.assertFalse(os.path.exists(os.path.join(self.root, "runs", "current_brand_model_map.json")))

    def test_shutdown_mid_scrape_is_reported_once(self):
        # VM power-off: systemd sends SIGTERM to every process of the cron session's cgroup.
        # Signal the whole session, not the process group: `timeout` moves into its own group.
        proc = self.start_pipeline(STUB_SLEEP_get_variant_features="30")
        time.sleep(2)
        subprocess.run(["pkill", "-TERM", "-s", str(proc.pid)], check=True)
        self.assertNotEqual(proc.wait(timeout=20), 0)
        self.assertEqual(self.lines(self.alerts), ["FAILED variant_features"])
        self.assertNotIn("ingest_variant_specs.py", self.lines(self.calls))

    def test_ingest_failure_is_reported(self):
        self.assertNotEqual(self.run_pipeline(STUB_EXIT_ingest_variant_specs="1"), 0)
        self.assertEqual(self.lines(self.alerts), ["FAILED ingest"])


if __name__ == "__main__":
    unittest.main()
