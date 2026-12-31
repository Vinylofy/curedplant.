"""Reconcile scheduled main-branch scrapers against GitHub's attempt ledger."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = ".github/workflows/"
WATCH = ROOT + "scraper-health-watchdog.yml"
TARGET = re.compile(r"(?:price-[a-z0-9-]+|ean-detail-[a-z0-9-]+|onboarded-(?:ean|price)-[a-z0-9_]+|groovespin-catalog|album-offer-sources|rarevinyl-source-write|bol-feed-shadow)\.yml")
FAILED = {"failure", "timed_out"}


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
    for file in sorted(Path(ROOT).glob("*.yml")):
        path = str(file)
        if path != WATCH and not TARGET.fullmatch(file.name):
            continue
        if not re.search(r"^  schedule:", file.read_text(), re.M):
            continue
        runs = grouped[path]
        state, streak = decision(runs, now)
        latest = max(runs, key=lambda r: (r["created_at"], r["id"]), default={})
        rid = latest.get("id")
        # Source errors can include 403/429. The onboarded worker must not be
        # retried blindly until the existing logs identify a safe cause.
        if file.name.startswith("onboarded-") and state == "retry":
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
            print(f"::warning::{file.name} still needs investigation; automatic retry already exhausted, run {rid}, streak {streak}")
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
