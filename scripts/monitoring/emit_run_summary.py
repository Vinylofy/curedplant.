"""Convert an existing worker summary into one compact health-run record.

This adapter deliberately reads one already-created JSON summary. It never
opens Supabase, downloads an artifact or re-reads product data.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any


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


def _iso(value: Any) -> str:
    if value:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _technical(summary: dict[str, Any]) -> tuple[str, int | None]:
    status = str(summary.get("status") or summary.get("outcome") or "").lower()
    if status in {"green", "success", "completed", "ok"}:
        return "success", 0
    if status in {"red", "failed", "failure", "error"}:
        return "failed", 1
    if status in {"waiting", "skipped"}:
        return status, None
    return "unknown", None


def compact_summary(
    source: Path,
    *,
    function: str,
    shop_id: str,
    scraper_id: str,
    run_type: str,
    scope_id: str,
    scope_kind: str,
    run_id: str | None = None,
    started_at: str | None = None,
    ended_at: str | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    if source.exists():
        loaded = json.loads(source.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            summary = loaded
    technical_status, exit_code = _technical(summary) if summary else ("missing", 1)
    if function == "price":
        products = _number(summary.get("priced_products") or summary.get("observations"))
        valid_prices = _number(summary.get("valid_price_observations") or summary.get("priced_products"))
        pages = _number(summary.get("unique_pages") or summary.get("pages"))
        metrics = {
            "unique_pages": pages,
            "unique_products": products,
            "valid_price_observations": valid_prices,
            "accepted_products": products,
            "rejected_products": _number(summary.get("missing_or_invalid_price")),
            "price_changes_detected": _number(summary.get("price_changes_detected")),
            "page_visits": _number(summary.get("page_visits") or summary.get("pages")),
            "runtime_seconds": _number(summary.get("runtime_seconds")),
        }
    elif function == "ean":
        investigated = _number(summary.get("investigated_products") or summary.get("attempted") or summary.get("details_started"))
        intended = _number(summary.get("intended_products") or summary.get("requested") or summary.get("selected"))
        valid = _number(summary.get("valid_gtins") or summary.get("valid_eans"))
        metrics = {
            "intended_products": intended,
            "investigated_products": investigated,
            "unique_pages": _number(summary.get("unique_pages") or summary.get("discovery_pages")),
            "valid_gtins": valid,
            "unique_valid_gtins": _number(summary.get("unique_valid_gtins") or valid),
            "products_with_valid_gtin": _number(summary.get("products_with_valid_gtin") or valid),
            "invalid_gtins": _number(summary.get("invalid_gtins")),
            "products_without_gtin": _number(summary.get("products_without_gtin") or summary.get("missing_ean")),
            "runtime_seconds": _number(summary.get("runtime_seconds")),
        }
    else:
        raise ValueError("function must be price or ean")
    finished = _iso(ended_at or os.environ.get("SCRAPER_ENDED_AT"))
    return {
        "run_id": str(run_id or summary.get("run_id") or os.environ.get("GITHUB_RUN_ID") or ""),
        "shop_id": shop_id,
        "scraper_id": scraper_id,
        "function": function,
        "run_type": run_type,
        "scope_id": scope_id,
        "scope_kind": scope_kind,
        "started_at": _iso(started_at or os.environ.get("SCRAPER_STARTED_AT") or finished),
        "ended_at": finished,
        "technical_status": technical_status,
        "exit_code": exit_code,
        "metrics": metrics,
        "source_summary": source.name,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--function", choices=("price", "ean"), required=True)
    parser.add_argument("--shop-id", required=True)
    parser.add_argument("--scraper-id", required=True)
    parser.add_argument("--run-type", required=True)
    parser.add_argument("--scope-id", required=True)
    parser.add_argument("--scope-kind", choices=("full", "partial"), required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--started-at")
    parser.add_argument("--ended-at")
    args = parser.parse_args(argv)
    record = compact_summary(args.source, function=args.function, shop_id=args.shop_id,
                             scraper_id=args.scraper_id, run_type=args.run_type,
                             scope_id=args.scope_id, scope_kind=args.scope_kind,
                             run_id=args.run_id, started_at=args.started_at, ended_at=args.ended_at)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: record[key] for key in ("run_id", "shop_id", "function", "technical_status")}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

