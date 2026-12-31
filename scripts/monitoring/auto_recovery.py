"""Reconcile scheduled main-branch scrapers against GitHub's attempt ledger."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import BadZipFile, ZipFile

ROOT = ".github/workflows/"
WATCH = ROOT + "scraper-health-watchdog.yml"
TARGET = re.compile(r"(?:price-[a-z0-9-]+|ean-detail-[a-z0-9-]+|onboarded-(?:ean|price)-[a-z0-9_]+|groovespin-catalog|album-offer-sources|rarevinyl-source-write|bol-feed-shadow)\.yml")
FAILED = {"failure", "timed_out"}
SAFE_REASONS = {"http_500", "http_502", "http_503", "http_504", "network_transient"}


def api(path, method="GET"):
    result = subprocess.run(["gh", "api", "--method", method,
                             f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"],
                            check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(result.stdout or "null")


def history(now):
    # GitHub caps filtered run searches at 1,000 results. Query each UTC day
    # separately and fail closed if even a single day exceeds that cap.
    for offset in range(5):
        day = (now - timedelta(days=offset)).date()
        for page in range(1, 11):
            data = api(f"runs?branch=main&event=schedule&created={day}&per_page=100&page={page}")
            if data["total_count"] > 1000:
                raise RuntimeError(f"Scheduled run history exceeds GitHub's 1000-result cap for {day}")
            yield from data["workflow_runs"]
            if len(data["workflow_runs"]) < 100:
                break


def workflow_creation_times():
    """Fetch the workflow inventory once, rather than one query per shop."""
    result = {}
    for page in range(1, 101):
        data = api(f"workflows?per_page=100&page={page}")
        workflows = data["workflows"]
        for workflow in workflows:
            result[workflow["path"]] = workflow.get("created_at")
        if len(workflows) < 100:
            return result
    raise RuntimeError("Workflow inventory exceeded pagination bound")


def awaiting_first_run(path, created_at, now):
    """Give newly registered per-shop workflows time for their first cron."""
    if not Path(path).name.startswith("onboarded-") or not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return timedelta(0) <= now - created < timedelta(hours=48)
    except (TypeError, ValueError):
        return False


def source_retry_safe(record, workflow, run):
    """Trust only matching first-attempt evidence and a narrow source failure."""
    match = re.fullmatch(r"onboarded-(price|ean)-([a-z0-9_]+)\.yml", workflow)
    if not match or not isinstance(record, dict):
        return False
    mode, shop = match.groups()
    recovery = record.get("recovery")
    if not isinstance(recovery, dict):
        return False
    expected_phase = "source_before_import" if mode == "price" else "ean_durable_queue"
    reasons = recovery.get("reasons")
    return (str(record.get("run_id")) == str(run["id"]) and record.get("run_attempt") == 1
            and record.get("shop_id") == shop and record.get("scraper_id") == shop
            and record.get("function") == mode and record.get("run_type") == f"onboarded-{mode}"
            and record.get("technical_status") == "failed" and record.get("exit_code") == 1
            and recovery.get("version") == 1 and recovery.get("phase") == expected_phase
            and recovery.get("retry_safe") is True and isinstance(reasons, list)
            and bool(reasons) and all(isinstance(reason, str) and reason in SAFE_REASONS for reason in reasons))


def onboarded_retry_evidence(workflow, run):
    """Read the compact artifact for precisely this failed first attempt."""
    match = re.fullmatch(r"onboarded-(price|ean)-([a-z0-9_]+)\.yml", workflow)
    if not match:
        return False
    mode, shop = match.groups()
    name = f"scraper-health-{shop}-{mode}-{run['id']}-attempt-1"
    try:
        artifacts = api(f"runs/{int(run['id'])}/artifacts?per_page=100")["artifacts"]
        matches = [item for item in artifacts if item.get("name") == name and not item.get("expired")]
        if len(matches) != 1:
            return False
        blob = subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{int(matches[0]['id'])}/zip"])
        if len(blob) > 2_000_000:
            return False
        with ZipFile(BytesIO(blob)) as archive:
            files = [info for info in archive.infolist() if not info.is_dir()]
            if len(files) != 1 or files[0].file_size > 100_000 or not files[0].filename.endswith(".json"):
                return False
            record = json.loads(archive.read(files[0]))
        return source_retry_safe(record, workflow, run)
    except (subprocess.CalledProcessError, OSError, KeyError, TypeError, ValueError, BadZipFile):
        return False


def colouredvinyl_retry_safe(record, run):
    """Never retry a restriction, partial scan, or uncertain price write."""
    if not isinstance(record, dict):
        return False
    recovery = record.get("recovery")
    diagnostics = record.get("source_diagnostics")
    return (run.get("run_attempt") == 1 and str(record.get("run_id")) == str(run["id"]) and record.get("worker") == "colouredvinyl"
            and record.get("write") is True and record.get("limit") == 0
            and record.get("status") == "red" and record.get("source_returncode") not in (None, 0)
            and record.get("database_writes") == 0 and isinstance(diagnostics, dict)
            and diagnostics.get("stop_reason") == "request_failures" and isinstance(recovery, dict)
            and recovery == {"version": 1, "phase": "source_before_import", "retry_safe": True,
                             "reasons": ["network_timeout"]})


def colouredvinyl_retry_evidence(run):
    """Read the exact failed run's existing price verification artifact."""
    try:
        name = f"price-evidence-colouredvinyl-{run['id']}"
        artifacts = api(f"runs/{int(run['id'])}/artifacts?per_page=100")["artifacts"]
        matches = [item for item in artifacts if item.get("name") == name and not item.get("expired")]
        if len(matches) != 1:
            return False
        blob = subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{int(matches[0]['id'])}/zip"])
        if len(blob) > 2_000_000:
            return False
        with ZipFile(BytesIO(blob)) as archive:
            files = [info for info in archive.infolist() if Path(info.filename).name == "summary.json"]
            if len(files) != 1 or files[0].file_size > 100_000:
                return False
            record = json.loads(archive.read(files[0]))
        return colouredvinyl_retry_safe(record, run)
    except (subprocess.CalledProcessError, OSError, KeyError, TypeError, ValueError, BadZipFile):
        return False


def decision(runs, now):
    ordered = sorted(runs, key=lambda r: (r["created_at"], r["id"]), reverse=True)
    if not ordered:
        return "missing", 0
    newest = ordered[0]
    if newest["status"] != "completed":
        return "running", 0
    if now - datetime.fromisoformat(newest["created_at"]) > timedelta(hours=48):
        return "stale", 0
    if newest["conclusion"] == "success":
        return "recovered" if newest["run_attempt"] > 1 else "healthy", 0
    if newest["conclusion"] not in FAILED:
        return "incomplete", 0
    streak = 0
    for run in ordered:
        if run["conclusion"] == "success":
            break
        streak += int(run["conclusion"] in FAILED)
    age = now - datetime.fromisoformat(newest["updated_at"])
    if newest["run_attempt"] != 1 or age > timedelta(hours=12):
        return "investigate", streak
    if age < timedelta(minutes=15):
        return "cooldown", streak
    return "retry", streak


def reconcile(now, apply=False):
    repo = os.environ["GITHUB_REPOSITORY"]
    grouped = defaultdict(list)
    for run in history(now):
        if (run["event"] == "schedule" and run["head_branch"] == "main"
                and (run.get("head_repository") or {}).get("full_name") == repo):
            grouped[run["path"]].append(run)
    problems = []
    lines = ["## Scraper recovery", "", "|Workflow|State|Consecutive failures (window)|Run|",
             "|---|---|---:|---|"]
    files = sorted(Path(ROOT).glob("*.yml"))
    needs_inventory = any(file.name.startswith("onboarded-") and TARGET.fullmatch(file.name)
                          and re.search(r"^  schedule:", file.read_text(), re.M)
                          and not grouped.get(file.as_posix()) for file in files)
    creation_times = workflow_creation_times() if needs_inventory else {}
    for file in files:
        path = file.as_posix()
        if path != WATCH and not TARGET.fullmatch(file.name):
            continue
        if not re.search(r"^  schedule:", file.read_text(), re.M):
            continue
        runs = grouped[path]
        state, streak = decision(runs, now)
        if state == "missing" and awaiting_first_run(path, creation_times.get(path), now):
            state = "awaiting first scheduled run"
        latest = max(runs, key=lambda r: (r["created_at"], r["id"]), default={})
        rid = latest.get("id")
        # One retry per uninterrupted incident, and only with evidence that
        # the source failed before a price import or within the durable EAN queue.
        if file.name.startswith("onboarded-") and state == "retry":
            if streak != 1 or not onboarded_retry_evidence(file.name, latest):
                state = "investigate"
        elif file.name.startswith("onboarded-") and state == "recovered":
            # A green retry is not proof of comparable functional output.
            # The health watchdog assesses the actual records separately.
            state = "retry succeeded; health verification pending"
        elif file.name == "price-colouredvinyl.yml" and state == "retry":
            if streak != 1 or not colouredvinyl_retry_evidence(latest):
                state = "investigate"
        if path == WATCH:
            # A repair can be verified manually before the next scheduled check.
            checks = api("workflows/scraper-health-watchdog.yml/runs?branch=main&status=completed&per_page=1")["workflow_runs"]
            if checks and checks[0]["created_at"] > latest.get("created_at", ""):
                latest = checks[0]
                rid = latest["id"]
                state, streak = decision(checks, now)
            # Alert independently, including when artifact ingestion itself fails.
            if not runs or now - datetime.fromisoformat(latest["created_at"]) > timedelta(hours=26):
                state = "stale"
            elif state in ("cooldown", "retry"):
                state = "investigate"
        if state == "retry" and apply:
            try:
                fresh = api(f"workflows/{file.name}/runs?branch=main&event=schedule&per_page=1")["workflow_runs"][0]
                if fresh["id"] == rid and decision([fresh], now)[0] == "retry":
                    api(f"runs/{int(rid)}/rerun-failed-jobs", "POST")
                    state = "retry requested"
                else:
                    state = "superseded"
            except (subprocess.CalledProcessError, IndexError):
                state = "retry rejected"
        # A failed scheduled scraper already raises its own failed-run alert.
        # Once the one automatic retry has been consumed, `investigate` stays
        # true until a later scheduled run succeeds. The recovery workflow runs
        # every 15 minutes; treating this persistent state as an error created
        # a new red run and notification on every poll for the same incident.
        # Keep it visible in the summary and logs as a warning, but reserve a
        # failing recovery run for actionable missing/stale/rejected states.
        if state in ("missing", "stale", "retry rejected"):
            problems.append(file.name)
            print(f"::error::{file.name} {state}, run {rid}, streak {streak}")
        elif state == "investigate":
            print(f"::warning::{file.name} requires investigation; no further automatic retry, run {rid}, streak {streak}")
        if state == "incomplete":
            print(f"::warning::{file.name} incomplete, run {rid}")
        link = f"[{rid}](https://github.com/{repo}/actions/runs/{rid})" if rid else "-"
        lines.append(f"|{file.name}|{state}|{streak}|{link}|")
    report = "\n".join(lines) + "\n"
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            out.write(report)
    print(report)
    return bool(problems)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    raise SystemExit(int(reconcile(datetime.now(timezone.utc), args.apply)))
