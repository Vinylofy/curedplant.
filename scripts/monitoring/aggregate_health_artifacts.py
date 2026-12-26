"""Aggregate downloaded compact health artifacts for a read-only watchdog run."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from scripts.monitoring.scraper_health import build_report


def aggregate(directory: Path, *, now: str | None = None, max_age_seconds: int = 10800) -> dict:
    runs = []
    for path in sorted(directory.rglob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("function") in {"price", "ean"}:
            runs.append(value)
    latest = max((run.get("ended_at") for run in runs if run.get("ended_at")), default=None)
    report = build_report({
        "runs": runs,
        "last_heartbeat": latest,
        "watchdog_required": True,
        "heartbeat_max_age_seconds": max_age_seconds,
    }, now)
    report["watchdog_source"] = {"artifact_count": len(runs), "directory": str(directory)}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--now")
    parser.add_argument("--max-age-seconds", type=int, default=10800)
    args = parser.parse_args(argv)
    report = aggregate(args.input_dir, now=args.now, max_age_seconds=args.max_age_seconds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, separators=(",", ":")))
    return 1 if report["summary"]["bewaker_status"] == "storing" else 0


if __name__ == "__main__":
    raise SystemExit(main())

