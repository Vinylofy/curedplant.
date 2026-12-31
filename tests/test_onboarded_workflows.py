import json
import unittest
from pathlib import Path
import tempfile
from datetime import datetime, timezone
from unittest.mock import patch

from scripts.workers.generate_onboarded_workflows import ROOT, workflow_text
from scripts.monitoring.auto_recovery import TARGET
from scripts.monitoring.health_history import ART
from scripts.monitoring.onboarded_health import build_record
from scripts.monitoring import auto_recovery, health_history


class OnboardedWorkflowsTests(unittest.TestCase):
    def test_run_history_is_split_per_day_to_avoid_github_search_cap(self):
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        with patch.object(auto_recovery, "api", return_value={"total_count": 1, "workflow_runs": [{"id": 1}]}) as api:
            self.assertEqual(len(list(auto_recovery.history(now))), 5)
            queries = [call.args[0] for call in api.call_args_list]
        self.assertEqual(len(queries), 5)
        self.assertTrue(all("created=" in query and "%3E%3D" not in query for query in queries))
        with patch.object(auto_recovery, "api", return_value={"total_count": 1001, "workflow_runs": []}):
            with self.assertRaisesRegex(RuntimeError, "1000-result cap"):
                list(auto_recovery.history(now))

    def test_health_history_reads_fifteen_distinct_days(self):
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        with patch.object(health_history, "api", return_value={"total_count": 0, "workflow_runs": []}) as api:
            self.assertEqual(list(health_history.scheduled(now)), [])
            queries = [call.args[0] for call in api.call_args_list]
        self.assertEqual(len(queries), 15)
        self.assertEqual(len(set(queries)), 15)
    def test_one_separate_scheduled_workflow_per_shop_and_lane(self):
        shops = json.loads((ROOT / "config/onboarded-shops.json").read_text(encoding="utf-8"))["shops"]
        starts = {"ean": set(), "price": set()}
        for position, shop in enumerate(shops):
            for mode in starts:
                path = ROOT / ".github/workflows" / f"onboarded-{mode}-{shop['key']}.yml"
                self.assertEqual(path.read_text(encoding="utf-8"), workflow_text(shop, mode, position))
                if shop.get("disabled_reason"):
                    self.assertNotIn("  schedule:", path.read_text(encoding="utf-8"))
                    continue
                cron = next(line for line in path.read_text(encoding="utf-8").splitlines() if "cron:" in line)
                self.assertNotIn(cron, starts[mode])
                starts[mode].add(cron)
        active = sum(not shop.get("disabled_reason") for shop in shops)
        self.assertEqual(len(starts["ean"]), active)
        self.assertEqual(len(starts["price"]), active)
        for matrix in ("onboarded-ean.yml", "onboarded-shops.yml"):
            self.assertNotIn("  schedule:", (ROOT / ".github/workflows" / matrix).read_text(encoding="utf-8"))

    def test_onboarded_workflows_and_artifacts_are_visible_to_monitoring(self):
        self.assertIsNotNone(TARGET.fullmatch("onboarded-ean-redcat_ca.yml"))
        self.assertIsNotNone(TARGET.fullmatch("onboarded-price-redcat_ca.yml"))
        self.assertIsNotNone(ART.fullmatch("scraper-health-redcat_ca-ean-123"))

    def test_failed_import_is_not_reported_as_healthy_full_run(self):
        with tempfile.TemporaryDirectory() as temp, patch("scripts.monitoring.onboarded_health.Path") as path:
            path.return_value = Path(temp)
            (Path(temp) / "redcat_ca-price.json").write_text(json.dumps({"rows": 230, "scan": {"pages_scanned": 5}}))
            record = build_record("redcat_ca", "price", "0", True, "failure", "2026-12-31T00:00:00Z", "123")
        self.assertEqual(record["technical_status"], "failed")
        self.assertEqual(record["scope_kind"], "full")
        self.assertEqual(record["metrics"]["unique_products"], 230)

    def test_only_source_verified_ean_batch_resets_health_clock(self):
        summary = {"status": "green", "selected": 1, "investigated_products": 1,
                   "unique_pages": 1, "valid_eans": 1, "unique_valid_gtins": 1,
                   "source_valid_gtins": 0}
        with tempfile.TemporaryDirectory() as temp, patch("scripts.monitoring.onboarded_health.Path") as path:
            path.return_value = Path(temp)
            source = Path(temp) / "redcat_ca-ean-queue-summary.json"
            source.write_text(json.dumps(summary))
            cached = build_record("redcat_ca", "ean", "250", True, "success", "2026-12-31T00:00:00Z", "123")
            summary["source_valid_gtins"] = 1
            source.write_text(json.dumps(summary))
            fresh = build_record("redcat_ca", "ean", "250", True, "success", "2026-12-31T00:00:00Z", "124")
        self.assertEqual(cached["technical_status"], "waiting")
        self.assertEqual(fresh["health_status"], "gezond")


if __name__ == "__main__":
    unittest.main()
