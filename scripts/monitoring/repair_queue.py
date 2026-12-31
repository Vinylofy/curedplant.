"""Read-only incident selection. No checkout, retries, imports or production access."""
import json
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone, timedelta

REPO = "Vinylofy/curedplant."
MONITORS = ("scraper-auto-recovery.yml", "scraper-health-watchdog.yml")


def read(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/actions/{path}"]))


def check(run, now):
    if (run["event"] != "schedule" or run["head_branch"] != "main"
            or run["head_repository"]["full_name"] != REPO or run["status"] != "completed"
            or run["conclusion"] not in ("failure", "timed_out")):
        return False
    return run["run_attempt"] >= 2 or now - datetime.fromisoformat(run["updated_at"]) > timedelta(hours=12)


def incident(name, run):
    key = f'{name}:{run["id"]}:{run["run_attempt"]}'
    jobs = read(f'runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs?per_page=100')["jobs"]
    return {"key": key, "sha": run["head_sha"], "url": run["html_url"],
            "jobs": [{"job_id": j["id"], "steps": [s["name"] for s in j.get("steps", [])
                       if s["conclusion"] == "failure"]} for j in jobs
                     if j["conclusion"] in ("failure", "timed_out")]}


def scan(now):
    latest = {}
    for offset in range(5):
        day = (now - timedelta(days=offset)).date()
        for page in range(1, 11):
            data = read(f"runs?branch=main&event=schedule&created={day}&per_page=100&page={page}")
            if data["total_count"] > 1000:
                raise RuntimeError(f"Incomplete history for {day}, inspect Actions directly")
            for r in data["workflow_runs"]:
                name = Path(r["path"]).name
                if not re.fullmatch(r"(?:price-[a-z0-9-]+|ean-detail-[a-z0-9-]+|onboarded-(?:ean|price)-[a-z0-9_]+|groovespin-catalog|album-offer-sources|rarevinyl-source-write|bol-feed-shadow)\.yml", name):
                    continue
                if name not in latest or r["id"] > latest[name]["id"]:
                    latest[name] = r
            if len(data["workflow_runs"]) < 100:
                break
    if not latest:
        raise RuntimeError("No scraper history")
    result = []
    for name, run in latest.items():
        if check(run, now):
            fresh = read(f"workflows/{name}/runs?branch=main&event=schedule&per_page=1")["workflow_runs"][0]
            if fresh["id"] == run["id"] and check(fresh, now):
                result.append(incident(name, fresh))
    for name in MONITORS:
        runs = read(f"workflows/{name}/runs?branch=main&status=completed&per_page=1")["workflow_runs"]
        if not runs:
            raise RuntimeError(f"No completed monitoring run for {name}")
        result.append({"monitor": name, "id": runs[0]["id"], "status": runs[0]["conclusion"]})
    return result


if __name__ == "__main__":
    print(json.dumps(scan(datetime.now(timezone.utc)), indent=2))
