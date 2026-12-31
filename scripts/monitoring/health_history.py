"""Read only compact evidence from scheduled main runs, never PR/manual artifacts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

from scripts.monitoring.auto_recovery import api, TARGET, FAILED

ART = re.compile(r"scraper-health-(watchdog|[a-z0-9_-]+-(?:price|ean))-(\d+)(?:-attempt-(\d+))?")


def pages(query, key):
    for page in range(1, 101):
        data = api(f"{query}&per_page=100&page={page}")
        if key == "workflow_runs" and data.get("total_count", 0) > 1000:
            raise RuntimeError("Scheduled run history exceeds GitHub's 1000-result search cap")
        values = data[key]
        yield from values
        if len(values) < 100 or (key == "workflow_runs" and page * 100 >= data.get("total_count", 0)):
            return
    raise RuntimeError("Too many results")


def scheduled(now):
    for offset in range(15):
        day = now.date() - timedelta(days=offset)
        query = f"runs?branch=main&event=schedule&created={day}"
        for r in pages(query, "workflow_runs"):
            if r["status"] == "completed" and TARGET.fullmatch(Path(r["path"]).name):
                yield r["id"], {k: r[k] for k in ("path", "conclusion", "created_at", "run_attempt", "id")}


def read_artifact(artifact):
    repo = os.environ["GITHUB_REPOSITORY"]
    blob = subprocess.check_output(["gh", "api", f"repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip"])
    with ZipFile(BytesIO(blob)) as archive:
        for info in archive.infolist():
            if info.file_size > 4_000_000 or not info.filename.endswith(".json"):
                continue
            if artifact["name"].startswith("scraper-health-watchdog-") and Path(info.filename).name != "recovery-report.json":
                continue
            data = json.loads(archive.read(info))
            if "incidents" in data and artifact["name"].startswith("scraper-health-watchdog-"):
                return data
            if str(data.get("run_id")) == str(artifact["workflow_run"]["id"]) and data.get("function") in {"price", "ean"}:
                return data
    raise ValueError(f"No valid evidence in {artifact['id']}")


def collect(directory):
    directory.mkdir(exist_ok=True, parents=True)
    scheduled_runs = dict(scheduled(datetime.now(timezone.utc)))
    latest = {}
    for run in sorted(scheduled_runs.values(), key=lambda r: (r["created_at"], r["id"])):
        if run["conclusion"] in FAILED | {"success"}:
            latest[run["path"]] = run
    (directory / "workflow-status.json").write_text(json.dumps(latest))
    selected = {}
    for a in pages("artifacts?exclude_expired=true", "artifacts"):
        match = ART.fullmatch(a["name"])
        run = a.get("workflow_run") or {}
        if not match or a["expired"] or run.get("head_branch") != "main" or run["head_repository_id"] != run["repository_id"]:
            continue
        rid = run["id"]
        if int(match[2]) != rid:
            continue
        if rid in scheduled_runs and Path(scheduled_runs[rid]["path"]).name.startswith("onboarded-"):
            expected_attempt = scheduled_runs[rid].get("run_attempt", 1)
            if int(match[3] or 1) != expected_attempt:
                continue
        key = rid
        if match[1] == "watchdog":
            if key == int(os.environ["GITHUB_RUN_ID"]):
                continue
            key = "watchdog"
        elif rid not in scheduled_runs:
            continue
        if key not in selected or a["id"] > selected[key]["id"]:
            selected[key] = a

    def save(item):
        key, artifact = item
        name = "recovery-report.json" if key == "watchdog" else f"{key}.json"
        data = read_artifact(artifact)
        if key != "watchdog" and scheduled_runs[key]["conclusion"] != "success":
            data.update(technical_status="failed", exit_code=1)
        (directory / name).write_text(json.dumps(data))

    with ThreadPoolExecutor(5) as pool:
        list(pool.map(save, selected.items()))
    print(f"Downloaded {len(selected)} compact reports")


def baseline(worker):
    query = f"workflows/price-{worker}.yml/runs?event=schedule&branch=main&status=success&per_page=1"
    for run in api(query)["workflow_runs"]:
        rid = run["id"]
        artifacts = api(f"runs/{rid}/artifacts")["artifacts"]
        matches = [a for a in artifacts if not a["expired"] and a["name"] == f"scraper-health-{worker}-price-{rid}"]
        if matches:
            data = read_artifact(max(matches, key=lambda a: a["id"]))
            if data["shop_id"] == worker and data["scope_kind"] == "full" and data["technical_status"] == "success":
                return data["metrics"]["unique_products"]
    return None


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 2:
        value = baseline(sys.argv[1])
        if isinstance(value, int):
            print(f"PRIOR_FULL_PRODUCTS={value}")
        else:
            print("::warning::No previous comparable full run", file=sys.stderr)
    else:
        collect(Path("output/scraper-health/incoming"))
