"""Convert existing onboarded worker evidence into the scraper health format."""
import json
import os
from pathlib import Path

from scripts.monitoring.emit_run_summary import compact_summary


def build_record(shop, mode, limit, write, outcome, started_at, run_id):
    root = Path("output/onboarded")
    filename = f"{shop}-ean-queue-summary.json" if mode == "ean" else f"{shop}-{mode}.json"
    source = root / filename
    scope = "full" if mode == "price" and limit == "0" and write else "partial"
    record = compact_summary(source, function=mode, shop_id=shop, scraper_id=shop,
                             run_type=f"onboarded-{mode}", scope_id=scope, scope_kind=scope,
                             run_id=run_id, started_at=started_at)
    summary = json.loads(source.read_text(encoding="utf-8")) if source.exists() else {}
    record["technical_status"] = "success" if outcome == "success" else "failed"
    record["exit_code"] = 0 if outcome == "success" else 1
    record["run_attempt"] = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    if outcome == "failure" and write and isinstance(summary.get("recovery"), dict):
        record["recovery"] = summary["recovery"]
    if mode == "price":
        rows = summary.get("rows")
        scan = summary.get("scan") or {}
        record["metrics"].update(unique_products=rows, accepted_products=rows,
                                 valid_price_observations=rows, unique_pages=scan.get("pages_scanned"))
    if mode == "ean":
        record["metrics"].update(
            intended_products=(summary.get("investigated_products") if summary.get("continuation_required")
                               else summary.get("selected")),
            investigated_products=summary.get("investigated_products"),
            unique_pages=summary.get("unique_pages"),
            valid_gtins=summary.get("valid_eans"),
            unique_valid_gtins=summary.get("unique_valid_gtins"),
            products_with_valid_gtin=summary.get("valid_eans"),
        )
        if outcome == "success" and (summary.get("status") == "waiting" or
                                     not write or summary.get("source_valid_gtins", 0) == 0):
            record["technical_status"] = "waiting"
            record["exit_code"] = None
        elif outcome == "success" and write and summary.get("status") == "green":
            # A source-confirmed GTIN with no errors is sufficient evidence
            # for bootstrapping the normal functional-health comparison.
            if summary.get("investigated_products", 0) > 0 and summary.get("source_valid_gtins", 0) > 0:
                record["health_status"] = "gezond"
    return record


def main():
    shop, mode = os.environ["SHOP"], os.environ["MODE"]
    record = build_record(shop, mode, os.environ["LIMIT"], os.environ["WRITE_ENABLED"] == "true",
                          os.environ["SCRAPE_OUTCOME"], os.environ["STARTED_AT"],
                          os.environ["GITHUB_RUN_ID"])
    target = Path("output/scraper-health/runs") / f"{shop}-{mode}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
