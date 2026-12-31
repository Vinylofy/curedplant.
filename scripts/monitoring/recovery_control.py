"""Lean trigger, investigation and recovery planning for scraper incidents.

This module consumes compact health artifacts only. It never scrapes a shop,
opens a database connection, sends a notification or deploys a code change.
Recovery output is a small, idempotent incident plan for local review.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Iterable

from scripts.monitoring.scraper_health import (
    HEALTHY,
    OUTAGE,
    _dt,
    _iso,
    assess_runs,
    comparison_key,
    normalize_run,
)


RECORD_LOSS = "record_loss_gt_500"
NO_HEALTHY_48H = "no_healthy_run_48h"
TRIGGER_LIMIT = 500
HEALTHY_LIMIT_HOURS = 48


def _record_metric(run: dict[str, Any]) -> str:
    return "unique_products" if run.get("function") == "price" else "unique_valid_gtins"


def _record_value(run: dict[str, Any]) -> int | float | None:
    value = run.get("metrics", {}).get(_record_metric(run))
    return value if isinstance(value, (int, float)) else None


def _compact_run_files(directory: Path) -> list[dict[str, Any]]:
    runs = []
    for path in sorted(directory.rglob("*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("function") in {"price", "ean"} and isinstance(value.get("metrics"), dict):
            runs.append(value)
    return runs


def _diagnostic_cause(current: dict[str, Any], baseline: dict[str, Any] | None, diagnostics: dict[str, Any] | None = None) -> tuple[str, str]:
    diagnostics = diagnostics or {}
    if diagnostics.get("network_error") or any(isinstance(code, int) and (code == 429 or code >= 500) for code in diagnostics.get("http_errors", [])):
        return "network_or_blockade", "Bestaande diagnostiek wijst op netwerkfouten, rate limiting of bronblokkade."
    if current.get("technical_status") in {"failed", "failure", "error", "red", "cancelled", "timeout", "timed_out"} or current.get("exit_code") not in {None, 0}:
        return "technical_execution", "De technische uitvoering eindigde niet succesvol."
    if baseline:
        old_pages = baseline.get("metrics", {}).get("unique_pages")
        new_pages = current.get("metrics", {}).get("unique_pages")
        if isinstance(old_pages, (int, float)) and isinstance(new_pages, (int, float)) and new_pages < old_pages * 0.5:
            return "pagination_or_selector", "De unieke paginadekking is sterk teruggevallen. Onderzoek paginering en selectors."
        old_records = _record_value(baseline)
        new_records = _record_value(current)
        if isinstance(old_records, (int, float)) and isinstance(new_records, (int, float)) and new_records < old_records * 0.5:
            return ("ean_processing" if current.get("function") == "ean" else "price_extraction"), "De bruikbare records zijn sterk teruggevallen terwijl de scope gelijk bleef."
    if current.get("function") == "ean":
        return "ean_processing", "Onderzoek GTIN-validatie, koppeling en detailresultaten."
    return "import_or_scope", "Onderzoek de bestaande importstatus en scope zonder opnieuw te scrapen."


def _recovery_action(cause: str) -> str:
    return {
        "network_or_blockade": "Gebruik uitsluitend een bestaande begrensde retry. Respecteer bronrestricties en omzeil geen blokkade.",
        "technical_execution": "Controleer bestaande foutregistratie en workflowstatus. Herhaal alleen een bestaande veilige retry.",
        "pagination_or_selector": "Bereid een gerichte codecorrectie voor en test lokaal met synthetische HTML. Niet uitrollen.",
        "price_extraction": "Controleer de bestaande prijsselector en teller. Maak alleen een lokale, gerichte correctie.",
        "ean_processing": "Controleer bestaande GTIN-normalisatie en koppeling. Bescherm bestaande productgegevens en test lokaal.",
        "import_or_scope": "Controleer importstatus, scope en idempotentie. Voer geen dubbele import uit.",
    }.get(cause, "Handmatige diagnose vereist. Geen automatische herstelactie uitvoeren.")


def investigate_incident(event: dict[str, Any], runs_by_id: dict[str, dict[str, Any]], diagnostics: dict[str, Any] | None = None) -> dict[str, Any]:
    current = runs_by_id.get(event.get("current_run_id"), {})
    baseline = runs_by_id.get(event.get("baseline_run_id")) if event.get("baseline_run_id") else None
    cause, evidence = _diagnostic_cause(current, baseline, diagnostics)
    return {
        "cause_category": cause,
        "evidence": evidence,
        "diagnostics_used": bool(diagnostics),
        "recovery_action": _recovery_action(cause),
        "safe_to_auto_recover": False,
        "catalogue_rescan": False,
        "database_writes": False,
        "production_deploy": False,
    }


def _assessment_map(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["run_id"]: item for item in assess_runs(runs)["assessments"] if item.get("run_id")}


def _healthy_full_runs(runs: list[dict[str, Any]], assessments: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        assessment = assessments.get(run.get("run_id"), {})
        if run.get("scope_kind") == "full" and assessment.get("health_status") == HEALTHY:
            result.setdefault(comparison_key(run), []).append(run)
    for values in result.values():
        values.sort(key=lambda item: _dt(item.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc))
    return result


def _latest_full_runs(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for run in runs:
        if run.get("scope_kind") != "full":
            continue
        key = comparison_key(run)
        current = result.get(key)
        if current is None or (_dt(run.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= (_dt(current.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)):
            result[key] = run
    return result


def detect_incidents(raw_runs: Iterable[dict[str, Any]], *, now: datetime | str | None = None, prior_incidents: Iterable[dict[str, Any]] = (), workflow_status=None, diagnostics: dict[str, Any] | None = None) -> dict[str, Any]:
    now_dt = _dt(now) if now else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError("now must be an ISO timestamp")
    runs = [normalize_run(run) for run in raw_runs]
    runs = [run for run in runs if run.get("run_id")]
    runs.sort(key=lambda item: _dt(item.get("ended_at")) or _dt(item.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))
    assessments = _assessment_map(runs)
    healthy = _healthy_full_runs(runs, assessments)
    latest = _latest_full_runs(runs)
    runs_by_id = {run["run_id"]: run for run in runs}
    events: list[dict[str, Any]] = []
    for key, current in latest.items():
        history = healthy.get(key, [])
        current_time = _dt(current.get("ended_at")) or _dt(current.get("started_at"))
        prior = [run for run in history if current_time and (_dt(run.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)) < current_time]
        baseline = prior[-1] if prior else None
        current_value = _record_value(current)
        baseline_value = _record_value(baseline) if baseline else None
        if baseline and isinstance(current_value, (int, float)) and isinstance(baseline_value, (int, float)) and baseline_value - current_value > TRIGGER_LIMIT:
            events.append({
                "comparison_key": key,
                "trigger": RECORD_LOSS,
                "current_run_id": current["run_id"],
                "baseline_run_id": baseline["run_id"],
                "normal_records": baseline_value,
                "current_records": current_value,
                "record_loss": baseline_value - current_value,
            })
        last_healthy = history[-1] if history else None
        last_time = _dt(last_healthy.get("ended_at")) if last_healthy else None
        if last_time and now_dt - last_time > timedelta(hours=HEALTHY_LIMIT_HOURS):
            events.append({
                "comparison_key": key,
                "trigger": NO_HEALTHY_48H,
                "current_run_id": current["run_id"],
                "baseline_run_id": last_healthy["run_id"],
                "normal_records": _record_value(last_healthy),
                "current_records": _record_value(current),
                "record_loss": None,
                "healthy_age_hours": round((now_dt - last_time).total_seconds() / 3600, 2),
            })
    # Daily EAN batches are deliberately partial and must never be compared
    # against a complete catalog for the 500-record rule. They can still prove
    # that the individual EAN scraper functioned within the past 48 hours.
    ean_batches: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        if run.get("function") == "ean" and run.get("run_type") == "onboarded-ean" and run.get("scope_kind") == "partial":
            key = comparison_key(run)
            ean_batches.setdefault(key, []).append(run)
            assessment = assessments.get(run["run_id"], {})
            if (assessment.get("health_status") == HEALTHY and
                    run.get("technical_status") in {"success", "completed", "ok", "green"}):
                healthy.setdefault(key, []).append(run)
    for key, batch in ean_batches.items():
        current = batch[-1]
        history = healthy.get(key, [])
        last_healthy = history[-1] if history else None
        reference = last_healthy or batch[0]
        reference_time = _dt(reference.get("ended_at")) or _dt(reference.get("started_at"))
        if reference_time and now_dt - reference_time > timedelta(hours=HEALTHY_LIMIT_HOURS):
            events.append({
                "comparison_key": key, "trigger": NO_HEALTHY_48H,
                "current_run_id": current["run_id"],
                "baseline_run_id": last_healthy["run_id"] if last_healthy else None,
                "normal_records": _record_value(last_healthy) if last_healthy else None,
                "current_records": _record_value(current), "record_loss": None,
                "healthy_age_hours": round((now_dt - reference_time).total_seconds() / 3600, 2),
                "last_healthy_unknown": last_healthy is None,
            })
    # A scraper may fail before it emits any metrics. Track its GitHub result
    # independently of the functional baseline, including partial EAN jobs.
    workflow_status = workflow_status or {}
    for path, run in workflow_status.items():
        if run["conclusion"] in {"failure", "timed_out"}:
            events.append({"comparison_key": path, "trigger": "workflow_failed",
                           "current_run_id": str(run["id"]), "attempt": run["run_attempt"]})
    prior_by_key = {item.get("incident_key"): dict(item) for item in prior_incidents if item.get("incident_key")}
    current_events: dict[str, dict[str, Any]] = {}
    for event in events:
        incident_key = f"{event['comparison_key']}|{event['trigger']}"
        current_events[incident_key] = {**event, "incident_key": incident_key}
    merged: dict[str, dict[str, Any]] = {}
    for incident_key, event in current_events.items():
        old = prior_by_key.get(incident_key)
        if old and old.get("status") == "open":
            incident = {**old, **event, "status": "open", "first_detected_at": old.get("first_detected_at") or _iso(now_dt), "last_detected_at": _iso(now_dt), "occurrences": int(old.get("occurrences", 1)) + 1}
        else:
            incident = {**event, "status": "open", "first_detected_at": _iso(now_dt), "last_detected_at": _iso(now_dt), "occurrences": 1}
        incident["investigation"] = investigate_incident(incident, runs_by_id, diagnostics)
        if event["trigger"] == "workflow_failed":
            incident["investigation"].update(cause_category="technical_execution",
                evidence="GitHub Actions reported a failed scheduled workflow.",
                recovery_action="Check the bounded retry in Scraper auto recovery.")
        merged[incident_key] = incident
    for incident_key, old in prior_by_key.items():
        if incident_key in merged:
            continue
        if old.get("status") == "open":
            key = old.get("comparison_key")
            if old.get("trigger") == "workflow_failed":
                result = workflow_status.get(key, {})
                functional = assessments.get(str(result.get("id")), {}).get("health_status") == HEALTHY
                is_onboarded = Path(str(key)).name.startswith("onboarded-")
                if (result.get("conclusion") == "success" and int(result["id"]) >= int(old["current_run_id"])
                        and (not is_onboarded or functional)):
                    merged[incident_key] = {**old, "status": "closed", "closed_at": _iso(now_dt),
                                            "closed_by_run_id": str(result["id"])}
                else:
                    merged[incident_key] = old
                continue
            recovered = [run for run in healthy.get(key, []) if (_dt(run.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)) > (_dt(old.get("last_detected_at")) or datetime.min.replace(tzinfo=timezone.utc))]
            if recovered:
                closed = {**old, "status": "closed", "closed_at": _iso(now_dt), "closed_by_run_id": recovered[-1].get("run_id"), "last_detected_at": old.get("last_detected_at")}
                merged[incident_key] = closed
            else:
                merged[incident_key] = old
        else:
            merged[incident_key] = old
    incidents = sorted(merged.values(), key=lambda item: (item.get("status") != "open", item.get("first_detected_at") or "", item.get("incident_key") or ""))
    return {
        "generated_at": _iso(now_dt),
        "incidents": incidents,
        "active_incidents": [item for item in incidents if item.get("status") == "open"],
        "summary": {"detected": len(events), "merged": sum(1 for event in events if event["comparison_key"] + "|" + event["trigger"] in prior_by_key), "open": sum(item.get("status") == "open" for item in incidents), "closed": sum(item.get("status") == "closed" for item in incidents)},
        "lean": {"catalogue_scans": 0, "database_queries": 0, "database_writes": 0, "external_messages": 0, "production_deploys": 0},
    }


def _prior_from_directory(directory: Path) -> list[dict[str, Any]]:
    latest: list[dict[str, Any]] = []
    latest_time: datetime | None = None
    for path in directory.rglob("recovery-report.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        generated = _dt(value.get("generated_at")) if isinstance(value, dict) else None
        if generated and (latest_time is None or generated > latest_time):
            latest = value.get("incidents", []) if isinstance(value.get("incidents"), list) else []
            latest_time = generated
    return latest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--now")
    parser.add_argument("--diagnostics", type=Path, help="Optional existing compact diagnostic JSON")
    args = parser.parse_args(argv)
    diagnostics = None
    if args.diagnostics and args.diagnostics.exists():
        try:
            loaded = json.loads(args.diagnostics.read_text(encoding="utf-8"))
            diagnostics = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            diagnostics = None
    ledger = args.input_dir / "workflow-status.json"
    report = detect_incidents(_compact_run_files(args.input_dir), now=args.now,
                              prior_incidents=_prior_from_directory(args.input_dir),
                              workflow_status=json.loads(ledger.read_text()) if ledger.exists() else {},
                              diagnostics=diagnostics)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, separators=(",", ":")))
    return 1 if report["summary"]["open"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

