import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from scripts.monitoring import auto_recovery as recovery
from scripts.monitoring.recovery_evidence import retry_evidence, transient_source_reason
from scripts.monitoring.health_history import ART
from scripts.monitoring import health_history
from scripts.monitoring.onboarded_health import build_record
from scripts.workers import onboarded_shop


NOW = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
WORKFLOW = "onboarded-price-demo_com.yml"


def scheduled_run(path, run_id=10, *, attempt=1, age=30, conclusion="failure"):
    timestamp = (NOW - timedelta(minutes=age)).isoformat()
    return {"path": path, "id": run_id, "run_attempt": attempt, "created_at": timestamp,
            "updated_at": timestamp, "status": "completed", "conclusion": conclusion,
            "event": "schedule", "head_branch": "main", "head_repository": {"full_name": "a/b"}}


class OnboardedRecoveryTests(unittest.TestCase):
    def test_only_explicit_temporary_source_errors_can_be_retried(self):
        self.assertEqual(transient_source_reason("HTTP 503: https://shop.test/"), "http_503")
        self.assertEqual(transient_source_reason("URLError: <urlopen error timed out>"), "network_transient")
        for error in ("HTTP 403: https://shop.test/", "HTTP 429: https://shop.test/",
                      "robots.txt disallows: https://shop.test/", "HTTP 404: x",
                      "No usable records", "HTTP 503: source challenge"):
            self.assertIsNone(transient_source_reason(error))
        self.assertFalse(retry_evidence("ean_durable_queue", ["http_503", None])["retry_safe"])

    def test_artifact_must_match_shop_mode_attempt_and_safe_phase(self):
        record = {"run_id": "10", "run_attempt": 1, "shop_id": "demo_com", "scraper_id": "demo_com",
                  "function": "price", "run_type": "onboarded-price", "technical_status": "failed",
                  "exit_code": 1, "recovery": retry_evidence("source_before_import", ["http_503"])}
        run = {"id": 10}
        self.assertTrue(recovery.source_retry_safe(record, WORKFLOW, run))
        for field, value in (("run_id", "11"), ("run_attempt", 2), ("shop_id", "other"),
                             ("function", "ean"), ("technical_status", "success")):
            self.assertFalse(recovery.source_retry_safe({**record, field: value}, WORKFLOW, run))
        self.assertFalse(recovery.source_retry_safe({**record, "recovery": retry_evidence("ean_durable_queue", ["http_503"])}, WORKFLOW, run))
        self.assertFalse(recovery.source_retry_safe({**record, "recovery": {"version": 1, "phase": "source_before_import", "retry_safe": True, "reasons": ["http_429"]}}, WORKFLOW, run))
        self.assertIsNotNone(ART.fullmatch("scraper-health-demo_com-price-10-attempt-2"))

    def test_artifact_reader_uses_only_exact_attempt_and_rejects_bad_evidence(self):
        record = {"run_id": "10", "run_attempt": 1, "shop_id": "demo_com", "scraper_id": "demo_com",
                  "function": "price", "run_type": "onboarded-price", "technical_status": "failed",
                  "exit_code": 1, "recovery": retry_evidence("source_before_import", ["http_503"])}
        archive = BytesIO()
        with ZipFile(archive, "w") as z:
            z.writestr("demo_com-price.json", json.dumps(record))
        artifact = {"id": 88, "name": "scraper-health-demo_com-price-10-attempt-1", "expired": False}
        with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
             patch.object(recovery, "api", return_value={"artifacts": [artifact]}), \
             patch.object(recovery.subprocess, "check_output", return_value=archive.getvalue()):
            self.assertTrue(recovery.onboarded_retry_evidence(WORKFLOW, {"id": 10}))
        artifact["name"] = "scraper-health-demo_com-price-10-attempt-2"
        with patch.object(recovery, "api", return_value={"artifacts": [artifact]}), \
             patch.object(recovery.subprocess, "check_output") as download:
            self.assertFalse(recovery.onboarded_retry_evidence(WORKFLOW, {"id": 10}))
            download.assert_not_called()

    def test_watchdog_reads_the_latest_attempt_not_the_original_failure(self):
        run = {"path": ".github/workflows/" + WORKFLOW, "id": 10, "run_attempt": 2,
               "created_at": NOW.isoformat(), "conclusion": "success"}
        meta = {"id": 10, "head_branch": "main", "head_repository_id": 1, "repository_id": 1}
        artifacts = [{"id": n, "name": f"scraper-health-demo_com-price-10-attempt-{n}",
                      "expired": False, "workflow_run": meta} for n in (1, 2)]
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict("os.environ", {"GITHUB_RUN_ID": "999"}), \
             patch.object(health_history, "scheduled", return_value=[(10, run)]), \
             patch.object(health_history, "pages", return_value=artifacts), \
             patch.object(health_history, "read_artifact", return_value={"run_id": "10", "run_attempt": 2}) as read:
            health_history.collect(Path(folder))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[0]["id"], 2)
            self.assertEqual(json.loads((Path(folder) / "10.json").read_text())["run_attempt"], 2)

    def test_price_source_failure_is_proven_before_any_import(self):
        shop = {"key": "demo_com", "name": "Demo", "domain": "demo.test", "country": "GB", "currency": "GBP"}
        for error, expected in (("HTTP 503: https://demo.test/", True), ("HTTP 403: https://demo.test/", False)):
            with tempfile.TemporaryDirectory() as folder, \
                 patch("sys.argv", ["worker", "--shop", "demo_com", "--mode", "price", "--write", "--output", folder]), \
                 patch.object(onboarded_shop, "load_shop", return_value=shop), \
                 patch.object(onboarded_shop, "Source", side_effect=onboarded_shop.SourceBlocked(error)), \
                 patch.object(onboarded_shop, "import_with_deadlock_retry") as importer:
                with self.assertRaises(SystemExit):
                    onboarded_shop.main()
                importer.assert_not_called()
                with patch("scripts.monitoring.onboarded_health.Path", return_value=Path(folder)), \
                     patch.dict("os.environ", {"GITHUB_RUN_ATTEMPT": "1"}):
                    record = build_record("demo_com", "price", "0", True, "failure", NOW.isoformat(), "10")
                self.assertEqual(recovery.source_retry_safe(record, WORKFLOW, {"id": 10}), expected)

    def test_first_scheduled_run_gets_grace_but_old_missing_is_reported(self):
        path = ".github/workflows/" + WORKFLOW
        self.assertTrue(recovery.awaiting_first_run(path, (NOW - timedelta(hours=47)).isoformat(), NOW))
        self.assertFalse(recovery.awaiting_first_run(path, (NOW - timedelta(hours=49)).isoformat(), NOW))
        self.assertFalse(recovery.awaiting_first_run(path, None, NOW))
        self.assertFalse(recovery.awaiting_first_run(".github/workflows/price-other.yml", NOW.isoformat(), NOW))

    def test_reconcile_first_run_grace_changes_only_missing_alert(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / WORKFLOW
            file.write_text('on:\n  schedule:\n    - cron: "0 1 * * *"\n', encoding="utf-8")
            for hours, expected in ((47, False), (49, True)):
                with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
                     patch.object(recovery, "ROOT", folder), patch.object(recovery, "history", return_value=[]), \
                     patch.object(recovery, "workflow_creation_times", return_value={file.as_posix(): (NOW-timedelta(hours=hours)).isoformat()}):
                    self.assertEqual(recovery.reconcile(NOW), expected)

    def test_one_safe_retry_and_no_repeat_during_persistent_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / WORKFLOW
            file.write_text('on:\n  schedule:\n    - cron: "0 1 * * *"\n', encoding="utf-8")
            first = scheduled_run(file.as_posix())
            def api(path, method="GET"):
                if path.startswith("workflows/"):
                    return {"workflow_runs": [first]}
                self.assertEqual((path, method), ("runs/10/rerun-failed-jobs", "POST"))
                calls.append((path, method))
                return None
            calls = []
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
                 patch.object(recovery, "ROOT", folder), patch.object(recovery, "history", return_value=[first]), \
                 patch.object(recovery, "onboarded_retry_evidence", return_value=True), patch.object(recovery, "api", side_effect=api):
                self.assertFalse(recovery.reconcile(NOW, apply=True))
                self.assertEqual(len(calls), 1)
            calls.clear()
            previous = scheduled_run(file.as_posix(), run_id=9, age=1440)
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
                 patch.object(recovery, "ROOT", folder), patch.object(recovery, "history", return_value=[first, previous]), \
                 patch.object(recovery, "onboarded_retry_evidence", return_value=True), patch.object(recovery, "api", side_effect=api):
                self.assertFalse(recovery.reconcile(NOW, apply=True))
                self.assertEqual(calls, [])

    def test_no_retry_without_proof_or_after_a_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / WORKFLOW
            file.write_text('on:\n  schedule:\n    - cron: "0 1 * * *"\n', encoding="utf-8")
            for attempt, safe in ((1, False), (2, True)):
                run = scheduled_run(file.as_posix(), attempt=attempt)
                with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
                     patch.object(recovery, "ROOT", folder), patch.object(recovery, "history", return_value=[run]), \
                     patch.object(recovery, "onboarded_retry_evidence", return_value=safe), patch.object(recovery, "api") as api:
                    self.assertFalse(recovery.reconcile(NOW, apply=True))
                    api.assert_not_called()

    def test_green_retry_does_not_claim_functional_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / WORKFLOW
            file.write_text('on:\n  schedule:\n    - cron: "0 1 * * *"\n', encoding="utf-8")
            run = scheduled_run(file.as_posix(), attempt=2, conclusion="success")
            with patch.dict("os.environ", {"GITHUB_REPOSITORY": "a/b"}), \
                 patch.object(recovery, "ROOT", folder), patch.object(recovery, "history", return_value=[run]), \
                 patch("sys.stdout", new_callable=StringIO) as output:
                self.assertFalse(recovery.reconcile(NOW, apply=True))
                self.assertIn("health verification pending", output.getvalue())
                self.assertNotIn("|recovered|", output.getvalue())


if __name__ == "__main__":
    unittest.main()
