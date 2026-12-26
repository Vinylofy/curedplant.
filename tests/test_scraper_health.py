import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import time
import unittest

from scripts.monitoring.scraper_health import (
    HEALTHY,
    INSUFFICIENT_HISTORY,
    OUTAGE,
    WARNING,
    Thresholds,
    assess_run,
    assess_runs,
    build_report,
    check_missed_runs,
    check_staleness,
    watchdog_status,
)
from scripts.monitoring.emit_run_summary import compact_summary
from scripts.monitoring.aggregate_health_artifacts import aggregate


def price(run_id, ended, pages=40, products=3000, valid=3000, mutations=0, **extra):
    value = {"run_id": run_id, "shop_id": "shop-a", "scraper_id": "price-a", "function": "price", "run_type": "full", "scope_id": "full", "ended_at": ended, "started_at": ended, "technical_status": "success", "exit_code": 0, "metrics": {"unique_pages": pages, "unique_products": products, "valid_price_observations": valid, "price_changes_detected": mutations, "page_visits": pages, "runtime_seconds": 10}}
    value.update(extra)
    return value


def ean(run_id, ended, valid=1200, investigated=1200, intended=1200, **extra):
    value = {"run_id": run_id, "shop_id": "shop-a", "scraper_id": "ean-a", "function": "ean", "run_type": "full", "scope_id": "full", "ended_at": ended, "started_at": ended, "technical_status": "success", "exit_code": 0, "metrics": {"intended_products": intended, "investigated_products": investigated, "unique_pages": investigated, "valid_gtins": valid, "unique_valid_gtins": valid, "products_with_valid_gtin": valid, "runtime_seconds": 10}}
    value.update(extra)
    return value


class ScraperHealthTests(unittest.TestCase):
    def setUp(self):
        self.history = [price(f"p{i}", f"2026-12-{i:02d}T00:00:00Z") for i in range(1, 6)]
        for run in self.history:
            run["health_status"] = HEALTHY
        self.ean_history = [ean(f"e{i}", f"2026-12-{i:02d}T00:00:00Z") for i in range(1, 6)]
        for run in self.ean_history:
            run["health_status"] = HEALTHY

    def test_healthy_price_without_mutations(self):
        result = assess_run(price("p6", "2026-12-06T00:00:00Z", mutations=0), self.history)
        self.assertEqual(result["health_status"], HEALTHY)

    def test_page_drop_is_outage_even_with_exit_zero(self):
        result = assess_run(price("p6", "2026-12-06T00:00:00Z", pages=1, products=3000, valid=3000), self.history)
        self.assertEqual(result["health_status"], OUTAGE)

    def test_product_drop_is_outage(self):
        result = assess_run(price("p6", "2026-12-06T00:00:00Z", products=75, valid=75), self.history)
        self.assertEqual(result["health_status"], OUTAGE)

    def test_ean_drop_is_independent(self):
        result = assess_run(ean("e6", "2026-12-06T00:00:00Z", valid=40, investigated=1200), self.ean_history)
        self.assertEqual(result["health_status"], OUTAGE)
        self.assertEqual(result["function"], "ean")

    def test_ean_without_new_identifiers_can_be_healthy(self):
        result = assess_run(ean("e6", "2026-12-06T00:00:00Z", valid=1200, new_gtins=0), self.ean_history)
        self.assertEqual(result["health_status"], HEALTHY)

    def test_partial_run_uses_separate_scope_key(self):
        partial_history = [ean(f"part{i}", f"2026-12-{i:02d}T01:00:00Z", valid=100, investigated=100, intended=100, run_type="partial", scope_id="batch-1", scope_kind="partial") for i in range(1, 6)]
        current = ean("part6", "2026-12-06T01:00:00Z", valid=100, investigated=100, intended=100, run_type="partial", scope_id="batch-1", scope_kind="partial")
        result = assess_run(current, partial_history)
        self.assertEqual(result["health_status"], HEALTHY)
        self.assertIsNone(result["reliable_observation"])

    def test_missed_run_is_detected(self):
        schedules = [{"shop_id": "shop-a", "scraper_id": "price-a", "function": "price", "run_type": "full", "scope_id": "full", "interval_minutes": 1440, "grace_minutes": 30}]
        result = check_missed_runs(schedules, self.history, "2026-12-07T01:00:00Z")
        self.assertEqual(result[0]["health_status"], OUTAGE)

    def test_schedule_without_execution_evidence_is_not_claimed_healthy(self):
        schedules = [{"shop_id": "new-shop", "scraper_id": "price-new", "function": "price", "run_type": "full", "scope_id": "full", "interval_minutes": 1440, "grace_minutes": 30}]
        result = check_missed_runs(schedules, [], "2026-12-07T01:00:00Z")
        self.assertEqual(result[0]["health_status"], OUTAGE)

    def test_current_run_is_not_missed(self):
        schedules = [{"shop_id": "shop-a", "scraper_id": "price-a", "function": "price", "run_type": "full", "scope_id": "full", "interval_minutes": 1440, "grace_minutes": 30}]
        self.assertEqual(check_missed_runs(schedules, self.history, "2026-12-06T00:10:00Z"), [])

    def test_watchdog_stale(self):
        self.assertEqual(watchdog_status("2026-12-06T00:00:00Z", "2026-12-06T00:20:00Z", 900)["health_status"], OUTAGE)

    def test_duplicate_pages_are_visible(self):
        current = price("p6", "2026-12-06T00:00:00Z", pages=5)
        current["metrics"]["page_visits"] = 100
        result = assess_run(current, self.history)
        self.assertIn("te_veel_dubbele_paginabezoeken", result["reasons"])
        self.assertEqual(result["health_status"], OUTAGE)

    def test_no_history_is_explicit(self):
        result = assess_run(price("new", "2026-12-06T00:00:00Z"), [])
        self.assertEqual(result["health_status"], INSUFFICIENT_HISTORY)

    def test_missing_metrics_cannot_be_healthy(self):
        run = price("p6", "2026-12-06T00:00:00Z")
        del run["metrics"]["valid_price_observations"]
        self.assertEqual(assess_run(run, self.history)["health_status"], INSUFFICIENT_HISTORY)

    def test_missing_technical_status_cannot_be_healthy(self):
        run = price("p6", "2026-12-06T00:00:00Z")
        del run["technical_status"]
        del run["exit_code"]
        self.assertEqual(assess_run(run, self.history)["health_status"], INSUFFICIENT_HISTORY)

    def test_duplicate_run_ids_count_once(self):
        result = assess_runs(self.history + [self.history[-1]])
        self.assertEqual(result["duplicates_removed"], ["p5"])
        self.assertEqual(len(result["assessments"]), 5)

    def test_bad_runs_do_not_become_baseline(self):
        bad = price("p6", "2026-12-06T00:00:00Z", pages=1, products=75, valid=75)
        later = price("p7", "2026-12-07T00:00:00Z", pages=1, products=75, valid=75)
        all_results = assess_runs(self.history + [bad, later])
        self.assertEqual(all_results["assessments"][-1]["health_status"], OUTAGE)
        self.assertEqual(all_results["assessments"][-1]["history_sample_size"], 5)

    def test_confirmed_assortment_change_starts_a_new_baseline(self):
        run = price("p6", "2026-12-06T00:00:00Z", products=1500, valid=1500, baseline_change_confirmed=True)
        self.assertEqual(assess_run(run, self.history)["health_status"], INSUFFICIENT_HISTORY)

    def test_source_conflict_is_not_healthy(self):
        run = price("p6", "2026-12-06T00:00:00Z", source_conflict=True)
        self.assertEqual(assess_run(run, self.history)["health_status"], OUTAGE)

    def test_last_reliable_does_not_move_on_bad_run(self):
        result = assess_runs(self.history + [price("p6", "2026-12-06T00:00:00Z", pages=1, products=75, valid=75)])
        self.assertEqual(result["last_reliable"]["shop-a|price"], "2026-12-05T00:00:00Z")

    def test_staleness_is_function_specific(self):
        schedules = [{"shop_id": "shop-a", "scraper_id": "price-a", "function": "price", "interval_minutes": 1440}, {"shop_id": "shop-a", "scraper_id": "ean-a", "function": "ean", "interval_minutes": 10080}]
        observations = {"shop-a|price": "2026-12-01T00:00:00Z", "shop-a|ean": "2026-12-01T00:00:00Z"}
        result = check_staleness(observations, schedules, "2026-12-03T00:00:00Z")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["function"], "price")

    def test_report_is_read_only_and_compact(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runs.json"
            path.write_text(json.dumps({"runs": self.history, "last_heartbeat": "2026-12-06T00:00:00Z"}))
            report = build_report(json.loads(path.read_text()), "2026-12-06T00:01:00Z")
        self.assertEqual(report["lean"]["additional_product_queries"], 0)
        self.assertEqual(report["lean"]["additional_product_writes"], 0)

    def test_price_and_ean_statuses_remain_independent(self):
        runs = self.history + self.ean_history
        runs.append(ean("e6", "2026-12-06T00:00:00Z", valid=40, investigated=1200))
        result = assess_runs(runs)
        by_function = {item["function"]: item for item in result["assessments"] if item["run_id"] == "e6"}
        self.assertEqual(by_function["ean"]["health_status"], OUTAGE)
        self.assertEqual(result["last_reliable"]["shop-a|price"], "2026-12-05T00:00:00Z")

    def test_sensitive_payloads_are_not_copied(self):
        run = price("p6", "2026-12-06T00:00:00Z", secret="do-not-log", html="<product>")
        result = json.dumps(assess_run(run, self.history))
        self.assertNotIn("do-not-log", result)
        self.assertNotIn("<product>", result)

    def test_thousand_compact_runs_do_not_require_catalog_data(self):
        runs = []
        for index in range(1000):
            run = price(f"shop-{index}", "2026-12-06T00:00:00Z")
            run["shop_id"] = f"shop-{index}"
            runs.append(run)
        started = time.perf_counter()
        result = assess_runs(runs)
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result["assessments"]), 1000)
        self.assertLess(elapsed, 10)

    def test_existing_worker_summaries_are_adapted_without_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summary.json"
            path.write_text(json.dumps({"status": "green", "observations": 3000, "priced_products": 2990, "missing_or_invalid_price": 10, "samples": [{"price": "secret"}]}))
            result = compact_summary(path, function="price", shop_id="shop-a", scraper_id="price-a", run_type="full", scope_id="full", scope_kind="full", run_id="123")
        self.assertEqual(result["metrics"]["unique_products"], 2990)
        self.assertNotIn("samples", json.dumps(result))

    def test_artifact_watchdog_uses_latest_compact_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            path.write_text(json.dumps(price("p6", "2026-12-26T00:00:00Z")))
            report = aggregate(Path(directory), now="2026-12-26T00:10:00Z", max_age_seconds=900)
        self.assertEqual(report["watchdog"]["health_status"], HEALTHY)
        self.assertEqual(report["watchdog_source"]["artifact_count"], 1)

    def test_artifact_watchdog_fails_closed_when_no_artifacts_exist(self):
        with tempfile.TemporaryDirectory() as directory:
            report = aggregate(Path(directory), now="2026-12-26T00:10:00Z", max_age_seconds=900)
        self.assertEqual(report["watchdog"]["health_status"], OUTAGE)

    def test_ean_worker_summary_remains_a_partial_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ean.json"
            path.write_text(json.dumps({"status": "green", "requested": 100, "selected": 100, "attempted": 100, "valid_eans": 90, "missing_ean": 10}))
            result = compact_summary(path, function="ean", shop_id="shop-a", scraper_id="ean-a", run_type="daily-ean-detail", scope_id="daily-shop-a", scope_kind="partial")
        self.assertEqual(result["metrics"]["intended_products"], 100)
        self.assertEqual(result["metrics"]["valid_gtins"], 90)

    def test_summary_history_bootstraps_without_prior_health_field(self):
        runs = [price(f"p{i}", f"2026-12-{i:02d}T00:00:00Z") for i in range(1, 7)]
        result = assess_runs(runs)
        self.assertEqual(result["assessments"][-1]["health_status"], HEALTHY)
        bad = price("p7", "2026-12-07T00:00:00Z", pages=1, products=75, valid=75)
        result = assess_runs(runs + [bad])
        self.assertEqual(result["assessments"][-1]["health_status"], OUTAGE)


if __name__ == "__main__":
    unittest.main()

