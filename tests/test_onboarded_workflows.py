import json
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from scripts.workers.generate_onboarded_workflows import ROOT, workflow_text
from scripts.monitoring.auto_recovery import TARGET
from scripts.monitoring.health_history import ART
from scripts.monitoring.onboarded_health import build_record


class OnboardedWorkflowsTests(unittest.TestCase):
    def test_one_separate_scheduled_workflow_per_shop_and_lane(self):
        shops = json.loads((ROOT / "config/onboarded-shops.json").read_text(encoding="utf-8"))["shops"]
        starts = {"ean": set(), "price": set()}
        for position, shop in enumerate(shops):
            for mode in starts:
                path = ROOT / ".github/workflows" / f"onboarded-{mode}-{shop['key']}.yml"
                self.assertEqual(path.read_text(encoding="utf-8"), workflow_text(shop, mode, position))
                cron = next(line for line in path.read_text(encoding="utf-8").splitlines() if "cron:" in line)
                self.assertNotIn(cron, starts[mode])
                starts[mode].add(cron)
        self.assertEqual(len(starts["ean"]), len(shops))
        self.assertEqual(len(starts["price"]), len(shops))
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
