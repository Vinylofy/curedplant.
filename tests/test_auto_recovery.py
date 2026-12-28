import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, Mock

from scripts.monitoring import auto_recovery as ar, health_history as hh
from scripts.monitoring.scraper_health import assess_runs
from scripts.workers import run_catalog_price

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def run(age=30, **changes):
    timestamp = (NOW - timedelta(minutes=age)).isoformat()
    return dict({"created_at": timestamp, "updated_at": timestamp, "status": "completed",
                 "id": 10, "run_attempt": 1, "conclusion": "failure", "event": "schedule",
                 "head_repository": {"full_name": "a/b"}, "head_branch": "main",
                 "path": ".github/workflows/price-viprecords.yml"}, **changes)


def test_retry_window():
    assert ar.decision([run(14)], NOW)[0] == "cooldown"
    assert ar.decision([run(15)], NOW)[0] == "retry"
    assert ar.decision([run(721)], NOW)[0] == "investigate"
    assert ar.decision([run(3000)], NOW)[0] == "stale"
    assert ar.decision([], NOW)[0] == "missing"
    assert ar.decision([run(run_attempt=2)], NOW)[0] == "investigate"
    assert ar.decision([run(run_attempt=2, conclusion="success")], NOW)[0] == "recovered"
    assert ar.decision([run(), run(10, status="queued")], NOW)[0] == "running"
    assert ar.decision([run(), run(10, conclusion="cancelled")], NOW)[0] == "incomplete"
    assert ar.decision([run(80, conclusion="success"), run(60), run()], NOW) == ("retry", 2)


def test_only_latest_scheduled_main_failure_can_retry(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    monkeypatch.setattr(Path, "glob", lambda *args: [Path(run()["path"])])
    monkeypatch.setattr(ar, "history", lambda now: [run(), run(1, event="workflow_dispatch"),
                       run(1, head_branch="test"), run(1, head_repository={"full_name": "x/y"})])
    with patch.object(ar, "api", return_value={"workflow_runs": [run()]}) as call:
        ar.reconcile(NOW)
        call.assert_not_called()
        ar.reconcile(NOW, True)
        call.assert_called_with("runs/10/rerun-failed-jobs", "POST")
        call.reset_mock()
        call.return_value = {"workflow_runs": [run(id=11)]}
        ar.reconcile(NOW, True)
        assert call.call_count == 1


def test_catalogue_baseline_needs_no_page_counter():
    runs = [dict(run_id=str(i), run_type="catalog-price", function="price",
                 ended_at=f"2026-12-0{i}T12:00:00Z", technical_status="success",
                 metrics={"unique_products": 2200, "valid_price_observations": 2200})
            for i in range(1, 7)]
    assert assess_runs(runs)["assessments"][-1]["health_status"] == "gezond"


def test_baseline_requires_matching_full_success():
    artifact = {"name": "scraper-health-viprecords-price-10", "expired": False, "id": 44}
    result = {"shop_id": "viprecords", "scope_kind": "full", "technical_status": "success",
              "metrics": {"unique_products": 1000}}
    with patch.object(hh, "api", return_value={"workflow_runs": [run()], "artifacts": [artifact]}),          patch.object(hh, "read_artifact", return_value=result):
        assert hh.baseline("viprecords") == 1000
        result["scope_kind"] = "partial"
        assert hh.baseline("viprecords") is None


def test_record_loss_blocks_before_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PRIOR_FULL_PRODUCTS", "502")
    monkeypatch.setattr("sys.argv", ["worker", "--worker", "viprecords", "--limit", "0", "--write"])
    with patch.object(run_catalog_price.subprocess, "run", return_value=Mock(returncode=0)),          patch("scripts.workers.price_evidence.assess", return_value=([{}], {"status": "green", "errors": []})),          patch("scripts.workers.price_database.update_existing") as writer:
        assert run_catalog_price.main() == 1
        writer.assert_not_called()
        assert "catalogue_loss_over_500" in Path("output/price-verification/viprecords/summary.json").read_text()


def test_failure_without_evidence_then_same_run_recovers():
    from scripts.monitoring.recovery_control import detect_incidents
    ledger = {run()["path"]: run()}
    first = detect_incidents([], workflow_status=ledger)
    assert first["summary"]["open"] == 1
    assert first["active_incidents"][0]["trigger"] == "workflow_failed"
    repeated = detect_incidents([], workflow_status=ledger, prior_incidents=first["incidents"])
    assert repeated["summary"]["merged"] == 1
    recovered = {run()["path"]: run(run_attempt=2, conclusion="success")}
    final = detect_incidents([], workflow_status=recovered, prior_incidents=repeated["incidents"])
    assert final["summary"]["closed"] == 1
    assert final["summary"]["open"] == 0
