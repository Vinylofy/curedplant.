"""Classify compact scraper run summaries without scraping or database access.

The monitor deliberately operates on summaries already produced by scraper
workers.  It has no Supabase client, no product catalogue reader and no write
path.  A summary can contain a ``metrics`` object or the metric fields at the
top level.  The canonical output uses Dutch health statuses so it can be used
directly in a small human-readable report.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from statistics import median
from typing import Any, Iterable


HEALTHY = "gezond"
WARNING = "waarschuwing"
OUTAGE = "storing"
INSUFFICIENT_HISTORY = "onvoldoende_historie"

FUNCTION_ALIASES = {
    "price": "price",
    "prices": "price",
    "prijs": "price",
    "prijzen": "price",
    "ean": "ean",
    "gtin": "ean",
    "ean_detail": "ean",
}

PRICE_METRICS = ("unique_pages", "unique_products", "valid_price_observations")
EAN_METRICS = (
    "intended_products",
    "investigated_products",
    "unique_pages",
    "valid_gtins",
    "unique_valid_gtins",
    "products_with_valid_gtin",
)


@dataclass(frozen=True)
class Thresholds:
    """Small, global defaults that are easy to override in JSON."""

    minimum_history: int = 5
    severe_ratio: float = 0.25
    warning_ratio: float = 0.70
    severe_coverage: float = 0.25
    warning_coverage: float = 0.70
    duplicate_unique_ratio: float = 0.25
    duplicate_warning_ratio: float = 0.70
    max_runtime_ratio: float = 3.0
    stale_after_intervals: float = 1.5

    @classmethod
    def from_mapping(cls, value: dict[str, Any] | None) -> "Thresholds":
        if not value:
            return cls()
        allowed = {field for field in cls.__dataclass_fields__}
        return cls(**{key: value[key] for key in allowed if key in value})


def _first(source: dict[str, Any], metrics: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in metrics and metrics[name] is not None:
            return metrics[name]
        if name in source and source[name] is not None:
            return source[name]
    return None


def _number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(number) if number.is_integer() else number


def _iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _dt(value: Any) -> datetime | None:
    normalized = _iso(value)
    if not normalized:
        return None
    return datetime.fromisoformat(normalized.replace("Z", "+00:00"))


def _function(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return FUNCTION_ALIASES.get(key, key)


def _scope_kind(source: dict[str, Any]) -> str:
    value = str(source.get("scope_kind") or source.get("scope_type") or "").lower()
    run_type = str(source.get("run_type") or "").lower()
    if value in {"partial", "deel", "batch", "subset", "limited"}:
        return "partial"
    if any(token in f"{value} {run_type}" for token in ("partial", "deel", "batch", "subset", "limited")):
        return "partial"
    return "full"


def normalize_run(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a compact canonical run without copying product payloads."""
    source = dict(raw)
    metrics = source.get("metrics") if isinstance(source.get("metrics"), dict) else {}
    function = _function(_first(source, metrics, "function", "scraper_function", "functie"))
    if function not in {"price", "ean"}:
        function = "unknown"
    run_type = str(_first(source, metrics, "run_type", "runtype", "type") or "unknown")
    scope_id = str(_first(source, metrics, "scope_id", "scope") or (_scope_kind(source) == "full" and "full" or "partial"))
    technical_status = str(_first(source, metrics, "technical_status", "status", "outcome") or "").lower()
    exit_code = _number(_first(source, metrics, "exit_code", "returncode", "source_returncode"))
    if exit_code is not None:
        exit_code = int(exit_code)
    metric_names = set(PRICE_METRICS + EAN_METRICS + (
        "page_visits", "accepted_products", "rejected_products", "price_changes_detected",
        "price_changes_processed", "invalid_prices", "missing_prices", "new_gtins",
        "invalid_gtins", "products_without_gtin", "runtime_seconds", "heartbeat_age_seconds",
    ))
    canonical_metrics = {name: _number(_first(source, metrics, name)) for name in metric_names}
    # A few existing workers use ``observations`` or ``priced_products``.
    if canonical_metrics["unique_products"] is None:
        canonical_metrics["unique_products"] = _number(_first(source, metrics, "observations", "priced_products"))
    if canonical_metrics["valid_price_observations"] is None:
        canonical_metrics["valid_price_observations"] = _number(_first(source, metrics, "priced_products", "accepted_products"))
    if canonical_metrics["valid_gtins"] is None:
        canonical_metrics["valid_gtins"] = _number(_first(source, metrics, "valid_eans", "valid_gtin_count"))
    if canonical_metrics["unique_valid_gtins"] is None:
        canonical_metrics["unique_valid_gtins"] = canonical_metrics["valid_gtins"]
    if canonical_metrics["products_with_valid_gtin"] is None:
        canonical_metrics["products_with_valid_gtin"] = _number(_first(source, metrics, "products_with_ean", "products_with_gtin"))
    return {
        "run_id": str(_first(source, metrics, "run_id", "id") or ""),
        "shop_id": str(_first(source, metrics, "shop_id", "shop", "winkel") or ""),
        "scraper_id": str(_first(source, metrics, "scraper_id", "scraper", "worker") or ""),
        "function": function,
        "run_type": run_type,
        "scope_id": scope_id,
        "scope_kind": _scope_kind(source),
        "scheduled_at": _iso(_first(source, metrics, "scheduled_at", "expected_at", "verwacht_start")),
        "started_at": _iso(_first(source, metrics, "started_at", "start_time", "started")),
        "ended_at": _iso(_first(source, metrics, "ended_at", "end_time", "finished")),
        "technical_status": technical_status,
        "exit_code": exit_code,
        "health_status": str(_first(source, metrics, "health_status", "functional_status") or "").lower(),
        "baseline_change_confirmed": bool(_first(source, metrics, "baseline_change_confirmed", "assortment_change_confirmed", "scope_revision")),
        "source_conflict": bool(_first(source, metrics, "source_conflict", "conflicting_sources")),
        "metrics": canonical_metrics,
    }


def comparison_key(run: dict[str, Any]) -> str:
    return "|".join(str(run.get(field, "")) for field in ("shop_id", "scraper_id", "function", "run_type", "scope_id"))


def deduplicate_runs(runs: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep one logical execution per run ID and report removed duplicates."""
    by_id: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []
    for raw in runs:
        run = normalize_run(raw)
        run_id = run["run_id"] or f"anonymous-{len(by_id)}"
        old = by_id.get(run_id)
        if old is None:
            by_id[run_id] = run
            continue
        duplicates.append(run_id)
        old_end = _dt(old.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)
        new_end = _dt(run.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)
        if new_end >= old_end:
            by_id[run_id] = run
    return list(by_id.values()), sorted(set(duplicates))


def _healthy_history(history: Iterable[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    values = []
    for run in history:
        if comparison_key(run) != key:
            continue
        status = run.get("health_status")
        technical = run.get("technical_status")
        if status in {HEALTHY, "healthy", "green", "success"} or (not status and technical in {"success", "completed", "ok", "green"} and run.get("exit_code") in {None, 0}):
            required = _required_metrics(run)
            if all(run.get("metrics", {}).get(name) is not None for name in required):
                values.append(run)
    return values


def _median_reference(history: list[dict[str, Any]], metric_names: Iterable[str]) -> dict[str, float]:
    reference: dict[str, float] = {}
    for name in metric_names:
        values = [run["metrics"].get(name) for run in history]
        numbers = [float(value) for value in values if isinstance(value, (int, float))]
        if numbers:
            reference[name] = median(numbers)
    return reference


def _required_metrics(run: dict[str, Any]) -> tuple[str, ...]:
    function = run["function"]
    # Catalogue verification counts products, not source pages.
    if function == "price" and run["run_type"] == "catalog-price":
        return ("unique_products", "valid_price_observations")
    return PRICE_METRICS if function == "price" else EAN_METRICS if function == "ean" else ()


def _ratio(current: Any, reference: Any) -> float | None:
    if not isinstance(current, (int, float)) or not isinstance(reference, (int, float)):
        return None
    if reference == 0:
        return 1.0 if current == 0 else None
    return float(current) / float(reference)


def assess_run(raw: dict[str, Any], history: Iterable[dict[str, Any]] = (), thresholds: Thresholds | None = None) -> dict[str, Any]:
    """Assess one run against comparable healthy runs."""
    thresholds = thresholds or Thresholds()
    run = normalize_run(raw)
    comparable = _healthy_history((normalize_run(item) for item in history), comparison_key(run))
    if run["baseline_change_confirmed"]:
        # A reviewed scope revision starts a new compact baseline. Keeping the
        # result explicit prevents a legitimate assortment change from being
        # silently learned as a permanent failure.
        comparable = []
    # A future run cannot be a baseline for the current run.
    current_time = _dt(run.get("ended_at")) or _dt(run.get("started_at"))
    if current_time:
        comparable = [item for item in comparable if (_dt(item.get("ended_at")) or _dt(item.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= current_time]
    comparable = comparable[-10:]
    reasons: list[str] = []
    critical = False
    if run["technical_status"] in {"failed", "failure", "error", "red", "cancelled", "timed_out", "timeout"} or run["exit_code"] not in {None, 0}:
        critical = True
        reasons.append("technische_uitvoering_mislukt")
    missing_technical_status = not run["technical_status"] and run["exit_code"] is None
    if missing_technical_status:
        reasons.append("technische_status_ontbreekt")
    required = _required_metrics(run)
    missing = [name for name in required if run["metrics"].get(name) is None]
    if missing:
        reasons.append("verplichte_meetwaarde_ontbreekt:" + ",".join(missing))
    if run["function"] == "unknown":
        critical = True
        reasons.append("onbekende_scraperfunctie")
    if run["source_conflict"]:
        critical = True
        reasons.append("bronconflict")
    if run["baseline_change_confirmed"]:
        reasons.append("nieuwe_scope_referentie_nodig")
    if critical:
        status = OUTAGE
        reference = {}
        ratios = {}
    elif missing or missing_technical_status:
        status = INSUFFICIENT_HISTORY
        reference = _median_reference(comparable, required)
        ratios = {}
    elif len(comparable) < thresholds.minimum_history:
        status = INSUFFICIENT_HISTORY
        reference = _median_reference(comparable, required)
        ratios = {}
        reasons.append(f"te_weinig_vergelijkbare_gezonde_runs:{len(comparable)}")
    else:
        metric_names = PRICE_METRICS if run["function"] == "price" else EAN_METRICS
        reference_names = metric_names + ("runtime_seconds",)
        reference = _median_reference(comparable, reference_names)
        ratios = {name: _ratio(run["metrics"].get(name), reference.get(name)) for name in metric_names if name in reference}
        severe = False
        warning = False
        for name, ratio in ratios.items():
            if ratio is None:
                continue
            if ratio < thresholds.severe_ratio:
                severe = True
                reasons.append(f"ernstige_daling:{name}")
            elif ratio < thresholds.warning_ratio:
                warning = True
                reasons.append(f"daling:{name}")
        if run["function"] == "ean":
            intended = run["metrics"].get("intended_products")
            investigated = run["metrics"].get("investigated_products")
            coverage = _ratio(investigated, intended)
            if coverage is not None:
                ratios["scope_coverage"] = coverage
                if coverage < thresholds.severe_coverage:
                    severe = True
                    reasons.append("ernstige_scope_daling")
                elif coverage < thresholds.warning_coverage:
                    warning = True
                    reasons.append("scope_dekking_daalt")
        page_visits = run["metrics"].get("page_visits")
        unique_pages = run["metrics"].get("unique_pages")
        duplicate_ratio = _ratio(unique_pages, page_visits)
        if duplicate_ratio is not None:
            ratios["unique_page_ratio"] = duplicate_ratio
            if duplicate_ratio < thresholds.duplicate_unique_ratio:
                severe = True
                reasons.append("te_veel_dubbele_paginabezoeken")
            elif duplicate_ratio < thresholds.duplicate_warning_ratio:
                warning = True
                reasons.append("veel_dubbele_paginabezoeken")
        runtime = run["metrics"].get("runtime_seconds")
        history_runtime = reference.get("runtime_seconds")
        if runtime is not None and history_runtime and runtime > history_runtime * thresholds.max_runtime_ratio:
            warning = True
            reasons.append("ongebruikelijk_lange_uitvoering")
        status = OUTAGE if severe else WARNING if warning else HEALTHY
    if not reasons and status == HEALTHY:
        reasons.append("binnen_kwaliteitsgrenzen")
    return {
        "run_id": run["run_id"],
        "comparison_key": comparison_key(run),
        "shop_id": run["shop_id"],
        "scraper_id": run["scraper_id"],
        "function": run["function"],
        "run_type": run["run_type"],
        "scope_id": run["scope_id"],
        "scope_kind": run["scope_kind"],
        "technical_status": run["technical_status"] or None,
        "health_status": status,
        "reasons": reasons,
        "history_sample_size": len(comparable),
        "reference": reference,
        "ratios": ratios,
        "metrics": run["metrics"],
        "ended_at": run["ended_at"],
        "reliable_observation": run["ended_at"] if status == HEALTHY and run["scope_kind"] == "full" else None,
    }


def assess_runs(raw_runs: Iterable[dict[str, Any]], thresholds: Thresholds | None = None) -> dict[str, Any]:
    runs, duplicate_ids = deduplicate_runs(raw_runs)
    runs.sort(key=lambda item: _dt(item.get("ended_at")) or _dt(item.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))
    assessments = []
    # ``baseline_candidates`` lets a new key accumulate its first compact
    # window even when old worker summaries predate the health_status field.
    # They are only used as a baseline when their technical result and all
    # required metrics are present. A candidate is never exposed as healthy.
    baseline_candidates: dict[str, list[dict[str, Any]]] = {}
    for index, run in enumerate(runs):
        key = comparison_key(run)
        result = assess_run(run, baseline_candidates.get(key, ()), thresholds)
        # Imported summaries may already carry a trusted functional status.
        # Preserve that status for the compact baseline when the only reason
        # for ``onvoldoende_historie`` is the bootstrap period itself.
        if run.get("health_status") in {HEALTHY, "healthy", "green", "success"} and result["health_status"] == INSUFFICIENT_HISTORY:
            if not any(reason.startswith("verplichte_meetwaarde_ontbreekt") for reason in result["reasons"]):
                result["health_status"] = HEALTHY
                result["reasons"] = ["bronstatus_gezond"]
                if run.get("scope_kind") == "full":
                    result["reliable_observation"] = run.get("ended_at")
        assessments.append(result)
        # Feed the calculated status back into the compact history. This keeps
        # a sequence of poor runs out of the baseline even when the source
        # summary did not already contain a health_status field.
        required = _required_metrics(run)
        can_seed_baseline = (
            result["health_status"] == HEALTHY
            or (result["health_status"] == INSUFFICIENT_HISTORY
                and run.get("technical_status") in {"success", "completed", "ok", "green"}
                and run.get("exit_code") in {None, 0}
                and all(run.get("metrics", {}).get(name) is not None for name in required)
                and "bronconflict" not in result["reasons"])
        )
        if can_seed_baseline:
            evaluated = dict(run)
            evaluated["health_status"] = HEALTHY
            baseline_candidates.setdefault(key, []).append(evaluated)
    return {
        "assessments": assessments,
        "duplicates_removed": duplicate_ids,
        "last_reliable": latest_reliable_observations(assessments),
    }


def latest_reliable_observations(assessments: Iterable[dict[str, Any]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for assessment in assessments:
        timestamp = assessment.get("reliable_observation")
        if not timestamp:
            continue
        key = "|".join(str(assessment.get(field, "")) for field in ("shop_id", "function"))
        previous = result.get(key)
        if previous is None or (_dt(timestamp) or datetime.min.replace(tzinfo=timezone.utc)) > (_dt(previous) or datetime.min.replace(tzinfo=timezone.utc)):
            result[key] = timestamp
    return result


def check_missed_runs(schedules: Iterable[dict[str, Any]], runs: Iterable[dict[str, Any]], now: datetime | str | None = None) -> list[dict[str, Any]]:
    """Detect absent executions using compact schedules and run timestamps."""
    now_dt = _dt(now) if now else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError("now must be an ISO timestamp")
    normalized = [normalize_run(run) for run in runs]
    missing = []
    for schedule in schedules:
        interval = float(schedule.get("interval_minutes", 0) or 0)
        grace = float(schedule.get("grace_minutes", max(15, interval * 0.1)) or 0)
        if interval <= 0:
            continue
        key_parts = {field: schedule.get(field, "") for field in ("shop_id", "scraper_id", "function", "run_type", "scope_id")}
        key_parts["function"] = _function(key_parts["function"])
        key = comparison_key(key_parts)
        latest = max((_dt(run.get("started_at")) or _dt(run.get("ended_at")) for run in normalized if comparison_key(run) == key), default=None)
        age_minutes = (now_dt - latest).total_seconds() / 60 if latest else None
        allowed = interval + grace
        if age_minutes is None or age_minutes > allowed:
            missing.append({
                "comparison_key": key,
                "health_status": OUTAGE,
                "reason": "geplande_run_gemist",
                "last_started_at": _iso(latest),
                "age_minutes": round(age_minutes, 2) if age_minutes is not None else None,
                "allowed_minutes": allowed,
            })
    return missing


def check_staleness(observations: dict[str, str], schedules: Iterable[dict[str, Any]], now: datetime | str | None = None, thresholds: Thresholds | None = None) -> list[dict[str, Any]]:
    thresholds = thresholds or Thresholds()
    now_dt = _dt(now) if now else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError("now must be an ISO timestamp")
    result = []
    for schedule in schedules:
        function = _function(schedule.get("function"))
        key = "|".join((str(schedule.get("shop_id", "")), function))
        timestamp = observations.get(key)
        interval = float(schedule.get("interval_minutes", 0) or 0)
        max_age = interval * thresholds.stale_after_intervals if interval else 0
        age = (now_dt - (_dt(timestamp) or now_dt)).total_seconds() / 60 if timestamp else None
        if age is None or age > max_age:
            result.append({"comparison_key": key, "function": function, "health_status": WARNING, "reason": "laatste_betrouwbare_controle_verouderd", "age_minutes": round(age, 2) if age is not None else None, "max_age_minutes": max_age})
    return result


def watchdog_status(last_heartbeat: Any, now: datetime | str | None = None, max_age_seconds: int = 900) -> dict[str, Any]:
    now_dt = _dt(now) if now else datetime.now(timezone.utc)
    heartbeat = _dt(last_heartbeat)
    age = (now_dt - heartbeat).total_seconds() if now_dt and heartbeat else None
    healthy = age is not None and 0 <= age <= max_age_seconds
    return {"health_status": HEALTHY if healthy else OUTAGE, "last_heartbeat": _iso(heartbeat), "age_seconds": round(age, 2) if age is not None else None, "max_age_seconds": max_age_seconds, "reason": "heartbeat_actueel" if healthy else "monitoring_heartbeat_verouderd"}


def load_input(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, list):
        return {"runs": value}
    if not isinstance(value, dict):
        raise ValueError("input must be a JSON list or object")
    return value


def build_report(data: dict[str, Any], now: str | None = None) -> dict[str, Any]:
    thresholds = Thresholds.from_mapping(data.get("thresholds"))
    assessment = assess_runs(data.get("runs", []), thresholds)
    schedules = data.get("schedules", [])
    current = _iso(now) if now else _iso(datetime.now(timezone.utc))
    assessments = assessment["assessments"]
    missed_runs = check_missed_runs(schedules, data.get("runs", []), current) if schedules else []
    stale_observations = check_staleness(assessment["last_reliable"], schedules, current, thresholds) if schedules else []
    watchdog = watchdog_status(data.get("last_heartbeat"), current, int(data.get("heartbeat_max_age_seconds", 900))) if data.get("last_heartbeat") is not None or data.get("watchdog_required") else None
    counts = {status: sum(item["health_status"] == status for item in assessments) for status in (HEALTHY, WARNING, OUTAGE, INSUFFICIENT_HISTORY)}
    report = {
        "generated_at": current,
        "summary": {
            "watched_shops": len({item["shop_id"] for item in assessments if item.get("shop_id")}),
            "price_scrapers": len({(item["shop_id"], item["scraper_id"]) for item in assessments if item["function"] == "price"}),
            "ean_scrapers": len({(item["shop_id"], item["scraper_id"]) for item in assessments if item["function"] == "ean"}),
            "gezond": counts[HEALTHY],
            "waarschuwing": counts[WARNING] + len(stale_observations),
            "storing": counts[OUTAGE] + len(missed_runs) + (1 if watchdog and watchdog["health_status"] == OUTAGE else 0),
            "onvoldoende_historie": counts[INSUFFICIENT_HISTORY],
            "gemiste_runs": len(missed_runs),
            "bewaker_status": watchdog["health_status"] if watchdog else "onbekend",
            "laatste_succesvolle_monitoring": data.get("last_heartbeat") if watchdog and watchdog["health_status"] == HEALTHY else None,
        },
        # Keep healthy runs out of the expanded report. The complete compact
        # assessment list remains available for small fixtures and automation.
        "assessments": assessments if len(assessments) <= 100 else None,
        "details": [item for item in assessments if item["health_status"] != HEALTHY] + missed_runs + stale_observations,
        "duplicates_removed": assessment["duplicates_removed"],
        "last_reliable": assessment["last_reliable"],
        "missed_runs": missed_runs,
        "stale_observations": stale_observations,
        "watchdog": watchdog,
        "lean": {"additional_product_queries": 0, "additional_product_writes": 0, "catalog_scans": 0, "new_dependencies": 0, "mode": "read-only compact summaries"},
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="JSON fixture or compact run-summary export")
    parser.add_argument("--output", type=Path, help="Write the compact JSON report")
    parser.add_argument("--now", help="UTC ISO timestamp for deterministic local tests")
    parser.add_argument("--fail-on-storing", action="store_true", help="Return 1 when an outage is detected")
    args = parser.parse_args(argv)
    report = build_report(load_input(args.input), args.now)
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    print(payload, end="")
    statuses = [item["health_status"] for item in report["details"]]
    if report["watchdog"]:
        statuses.append(report["watchdog"]["health_status"])
    return 1 if args.fail_on_storing and OUTAGE in statuses else 0


if __name__ == "__main__":
    raise SystemExit(main())

