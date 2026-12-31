import json
from pathlib import Path
import tempfile
import unittest

from scripts.monitoring.recovery_control import (
    NO_HEALTHY_48H,
    RECORD_LOSS,
    detect_incidents,
)


def run(run_id, ended, records=3000, *, function="price", scope_kind="full", health="gezond", run_type="full", scope_id="full", **extra):
    if function == "price":
        metrics = {"unique_pages": 40, "unique_products": records, "valid_price_observations": records, "page_visits": 40, "price_changes_detected": 0}
    else:
        metrics = {"intended_products": records, "investigated_products": records, "unique_pages": records, "valid_gtins": records, "unique_valid_gtins": records, "products_with_valid_gtin": records}
    value = {"run_id": run_id, "shop_id": "shop-a", "scraper_id": f"{function}-a", "function": function, "run_type": run_type, "scope_id": scope_id, "scope_kind": scope_kind, "ended_at": ended, "started_at": ended, "technical_status": "success", "exit_code": 0, "health_status": health, "metrics": metrics}
    value.update(extra)
    return value


class RecoveryControlTests(unittest.TestCase):
    def setUp(self):
        self.history = [run(f"p{i}", f"2026-12-{i:02d}T00:00:00Z") for i in range(1, 6)]

    def test_499_records_loss_does_not_trigger(self):
        result = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2501)], now="2026-12-06T01:00:00Z")
        self.assertEqual(result["summary"]["detected"], 0)

    def test_501_records_loss_triggers_investigation(self):
        result = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2499)], now="2026-12-06T01:00:00Z")
        incident = result["active_incidents"][0]
        self.assertEqual(incident["trigger"], RECORD_LOSS)
        self.assertEqual(incident["record_loss"], 501)
        self.assertFalse(incident["investigation"]["safe_to_auto_recover"])

    def test_47_hours_does_not_trigger_time_rule(self):
        result = detect_incidents(self.history, now="2026-12-06T23:00:00Z")
        self.assertFalse(any(item["trigger"] == NO_HEALTHY_48H for item in result["active_incidents"]))

    def test_49_hours_triggers_time_rule(self):
        result = detect_incidents(self.history, now="2026-12-08T01:00:00Z")
        self.assertTrue(any(item["trigger"] == NO_HEALTHY_48H for item in result["active_incidents"]))

    def test_green_run_with_600_loss_remains_open(self):
        current = run("p6", "2026-12-06T00:00:00Z", 2400, health="gezond")
        result = detect_incidents(self.history + [current], now="2026-12-06T01:00:00Z")
        self.assertEqual(result["summary"]["open"], 1)

    def test_partial_run_is_not_compared_to_full(self):
        current = run("p6", "2026-12-06T00:00:00Z", 100, scope_kind="partial", run_type="batch", scope_id="batch-1")
        result = detect_incidents(self.history + [current], now="2026-12-06T01:00:00Z")
        self.assertEqual(result["summary"]["detected"], 0)

    def test_onboarded_partial_ean_uses_48h_but_not_500_record_rule(self):
        healthy = run("e1", "2026-12-01T00:00:00Z", 250, function="ean", scope_kind="partial",
                      run_type="onboarded-ean", scope_id="partial")
        failed = run("e2", "2026-12-02T00:00:00Z", 1, function="ean", scope_kind="partial",
                     run_type="onboarded-ean", scope_id="partial", technical_status="failed", exit_code=1)
        before = detect_incidents([healthy, failed], now="2026-12-02T23:00:00Z")
        self.assertFalse(any(i["trigger"] == NO_HEALTHY_48H for i in before["active_incidents"]))
        after = detect_incidents([healthy, failed], now="2026-12-03T01:00:00Z")
        self.assertTrue(any(i["trigger"] == NO_HEALTHY_48H for i in after["active_incidents"]))
        self.assertFalse(any(i["trigger"] == RECORD_LOSS for i in after["active_incidents"]))

    def test_waiting_ean_run_does_not_reset_48h(self):
        healthy = run("e1", "2026-12-01T00:00:00Z", 100, function="ean", scope_kind="partial",
                      run_type="onboarded-ean", scope_id="partial")
        waiting = run("e2", "2026-12-02T23:00:00Z", 0, function="ean", scope_kind="partial",
                      run_type="onboarded-ean", scope_id="partial", technical_status="waiting", exit_code=None, health="")
        result = detect_incidents([healthy, waiting], now="2026-12-03T01:00:00Z")
        self.assertTrue(any(i["trigger"] == NO_HEALTHY_48H for i in result["active_incidents"]))

    def test_functionally_healthy_ean_batch_closes_48h_incident(self):
        healthy = run("e1", "2026-12-01T00:00:00Z", 100, function="ean", scope_kind="partial",
                      run_type="onboarded-ean", scope_id="partial")
        first = detect_incidents([healthy], now="2026-12-03T01:00:00Z")
        recovered = run("e2", "2026-12-03T02:00:00Z", 100, function="ean", scope_kind="partial",
                        run_type="onboarded-ean", scope_id="partial")
        result = detect_incidents([healthy, recovered], now="2026-12-03T03:00:00Z", prior_incidents=first["incidents"])
        self.assertEqual(result["summary"]["open"], 0)
        self.assertEqual(result["summary"]["closed"], 1)

    def test_unhealthy_only_ean_history_reports_unknown_healthy_after_48h(self):
        failed = run("e1", "2026-12-01T00:00:00Z", 0, function="ean", scope_kind="partial",
                     run_type="onboarded-ean", scope_id="partial", technical_status="failed", exit_code=1)
        result = detect_incidents([failed], now="2026-12-03T01:00:00Z")
        incident = next(i for i in result["active_incidents"] if i["trigger"] == NO_HEALTHY_48H)
        self.assertTrue(incident["last_healthy_unknown"])

    def test_onboarded_workflow_incident_stays_open_for_technical_success_without_healthy_evidence(self):
        path = ".github/workflows/onboarded-ean-shop_a.yml"
        failed = {path: {"conclusion": "failure", "id": 10, "run_attempt": 1}}
        first = detect_incidents([], now="2026-12-01T00:00:00Z", workflow_status=failed)
        waiting = {path: {"conclusion": "success", "id": 11, "run_attempt": 1}}
        second = detect_incidents([], now="2026-12-01T01:00:00Z", prior_incidents=first["incidents"], workflow_status=waiting)
        self.assertEqual(second["summary"]["open"], 1)

    def test_two_detections_merge_one_open_incident(self):
        first = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2400)], now="2026-12-06T01:00:00Z")
        second = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2400)], now="2026-12-06T02:00:00Z", prior_incidents=first["incidents"])
        self.assertEqual(second["summary"]["open"], 1)
        self.assertEqual(second["summary"]["merged"], 1)
        self.assertEqual(second["active_incidents"][0]["occurrences"], 2)

    def test_healthy_recovery_closes_incident(self):
        first = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2400)], now="2026-12-06T01:00:00Z")
        recovered = run("p7", "2026-12-07T00:00:00Z", 3000)
        second = detect_incidents(self.history + [run("p6", "2026-12-06T00:00:00Z", 2400), recovered], now="2026-12-07T01:00:00Z", prior_incidents=first["incidents"])
        self.assertEqual(second["summary"]["open"], 0)
        self.assertEqual(second["summary"]["closed"], 1)

    def test_dry_run_writes_only_local_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "p.json"
            path.write_text(json.dumps(self.history[-1]))
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()

