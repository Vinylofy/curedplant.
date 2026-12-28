from datetime import datetime, timezone
from unittest.mock import patch
from scripts.monitoring.repair_queue import check, scan, REPO

now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
run = dict(id=1, path=".github/workflows/price-shop3345-recovery.yml", event="schedule", head_branch="main",
           head_repository={"full_name": REPO}, status="completed", conclusion="failure", run_attempt=2,
           updated_at="2026-12-28T11:00:00Z", head_sha="abc", html_url="url")

def test_selection():
    assert check(run, now)
    assert check(dict(run, run_attempt=1, updated_at="2026-12-27T23:00:00Z"), now)
    for change in (dict(event="workflow_dispatch"), dict(status="in_progress"), dict(run_attempt=1),
                   dict(conclusion="success"), dict(head_branch="dev"), dict(conclusion="cancelled")):
        assert not check(dict(run, **change), now)

def test_superseded():
    with patch("scripts.monitoring.repair_queue.read", side_effect=[dict(total_count=1, workflow_runs=[run]),
               dict(workflow_runs=[dict(run,id=2)]), dict(workflow_runs=[run]), dict(workflow_runs=[run])]):
        assert all("monitor" in item for item in scan(now))
