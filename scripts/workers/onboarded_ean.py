"""Durable EAN discovery for the generic onboarded Shopify shops.

Listing discovery is checkpointed per shop and detail work is delegated to the
existing ``shop_product_links`` queue. Previously observed product pages are
reused without repeat detail requests; runs continue from durable progress.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.importers.common import infer_artist_title, normalize_text, strict_normalize_gtin
from scripts.workers.ean_progress import GitHubProgress, day_key, validate_state
from scripts.workers.ean_queue import EanQueue
from scripts.monitoring.recovery_evidence import retry_evidence, transient_source_reason
from scripts.workers.onboarded_shop import (
    CATALOG_PAGE_SIZE,
    Source,
    SourceBlocked,
    catalog_page_url,
    is_new_vinyl,
    load_shop,
    variant_source_url,
    variant_barcode,
)

# Limit one job's memory and runtime, not the number of EAN checks per day.
# Subsequent runs resume from the persistent queue and may run the same day.
MAX_BATCH_VARIANTS = 2000
MAX_JOB_SECONDS = 25 * 60
MAX_DISCOVERY_PAGES = 25
REVISIT_AFTER_DAYS = 7


def error_text(exc: Exception) -> str:
    text = str(exc)
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        text = text.replace(database_url, "<database connection>")
    return re.sub(r"postgres(?:ql)?://\S+|password=\S+", "<redacted>", text)


def result_from_page_evidence(shop: dict, row: dict, variant_gtins: dict, *, kind: str = "complete") -> dict:
    payload = row.get("payload") or {}
    variant_id = str(payload.get("variant_id") or "")
    if not variant_id or variant_id not in variant_gtins:
        raise SourceBlocked("listing variant absent from saved detail evidence")
    raw_ean = variant_gtins[variant_id]
    ean = strict_normalize_gtin(raw_ean) if raw_ean else None
    if raw_ean and not ean:
        raise SourceBlocked("invalid GTIN in saved detail evidence")
    artist, title = infer_artist_title(payload.get("artist_raw"), payload.get("title_raw"))
    if not artist:
        artist, title = infer_artist_title(payload.get("vendor"), title)
    return {"source_url": row["source_url"], "ean": ean, "artist": artist, "title": title,
            "format": payload.get("format") or "LP", "image_url": payload.get("image_url"),
            "domain": shop["domain"], "country": shop["country"], "currency": shop["currency"],
            "variant_gtins": variant_gtins, "page_evidence_kind": kind}


class OnboardedEanSource:
    """Adapter exposing the generic Shopify source to the durable EAN queue."""

    def __init__(self, shop: dict):
        self.shop = shop
        self.source = Source(shop)

    def catalog(self, cursor: dict) -> tuple[list[dict], dict]:
        page = int(cursor.get("page", 1))
        page_size = int(self.shop.get("catalog_page_size", CATALOG_PAGE_SIZE))
        if not 1 <= page_size <= CATALOG_PAGE_SIZE:
            raise ValueError("Invalid shop catalog page size")
        payload = self.source.json(catalog_page_url(self.shop["catalog_route"], page, page_size))
        products = payload.get("products")
        if not isinstance(products, list):
            raise SourceBlocked("catalog response has no products list")
        rows: list[dict] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            handle = normalize_text(product.get("handle"))
            variants = product.get("variants")
            if not handle or not isinstance(variants, list):
                continue
            image = product.get("images")
            image_url = (image[0].get("src") if isinstance(image, list) and image
                         and isinstance(image[0], dict) else
                         (image[0] if isinstance(image, list) and image else None))
            for variant in variants:
                if not isinstance(variant, dict) or not is_new_vinyl(product, variant):
                    continue
                # A barcode already present in the listing is already known;
                # it must not consume an EAN detail check. The price lane will
                # persist it when it writes the current offer.
                if variant_barcode(variant):
                    continue
                source_url = variant_source_url(self.source.origin, handle, variant.get("id"))
                rows.append({
                    "source_url": source_url,
                    "source_product_id": f"{product.get('id') or handle}:{variant.get('id') or ''}",
                    "payload": {
                        "handle": handle,
                        "variant_id": variant.get("id"),
                        "product_id": product.get("id"),
                        "artist_raw": product.get("artist"),
                        "vendor": product.get("vendor"),
                        "title_raw": product.get("title"),
                        "product_type": product.get("product_type"),
                        "tags": product.get("tags"),
                        "variant_title": variant.get("title"),
                        "format": product.get("product_type") or variant.get("title") or "LP",
                        "currency": self.shop["currency"],
                        "image_url": image_url,
                        "domain": self.shop["domain"],
                    },
                })
        following = {"page": page + 1, "seed": 0}
        if not products or len(products) < page_size:
            following.update(exhausted=True)
        return rows, following

    def detail(self, row: dict) -> dict:
        payload = row.get("payload") or {}
        handle = payload.get("handle")
        variant_id = str(payload.get("variant_id") or "")
        detail = self.source.json(f"{self.source.origin}/products/{handle}.js")
        variants = detail.get("variants")
        if not isinstance(variants, list):
            raise SourceBlocked("detail response has no variants list")
        if not any(isinstance(candidate, dict) and str(candidate.get("id")) == variant_id for candidate in variants):
            raise SourceBlocked("listing variant missing from detail response")
        product_id = str(payload.get("product_id") or "")
        if not product_id or str(detail.get("id") or "") != product_id:
            raise SourceBlocked("detail product identity does not match listing")
        variant_gtins = {str(candidate["id"]): variant_barcode(candidate) for candidate in variants
                         if isinstance(candidate, dict) and candidate.get("id") is not None}
        return result_from_page_evidence(self.shop, row, variant_gtins)

    def close(self) -> None:
        self.source.rules = None


def execute(shop_key: str, limit: int = 0, *, write: bool = True,
            progress=None, queue=None, source_factory=OnboardedEanSource, today=None) -> dict:
    if limit < 0:
        raise ValueError("EAN run limit cannot be negative")
    allocated = min(limit, MAX_BATCH_VARIANTS) if limit else MAX_BATCH_VARIANTS
    if not write:
        # A preview must not visit product pages or mutate durable progress.
        progress, queue = progress or GitHubProgress(shop_key), queue or EanQueue()
        state = copy.deepcopy(progress.load())
        state = validate_state(state, shop_key)
        selected = queue.candidates(shop_key, min(allocated, 250))
        summary = {"shop": shop_key, "requested": limit, "selected": len(selected),
                   "attempted": 0, "valid_eans": 0, "technical_errors": 0,
                   "errors": [], "outcome": "preview_no_source_requests", "status": "waiting"}
        path = Path("output/onboarded") / f"{shop_key}-ean-queue-summary.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return summary
    progress = progress or GitHubProgress(shop_key)
    queue = queue or EanQueue()
    today = today or day_key()
    state = progress.load()
    state = validate_state(state, shop_key)
    deadline = time.monotonic() + MAX_JOB_SECONDS
    summary = {"shop": shop_key, "requested": limit, "batch_capacity": allocated,
               "selected": 0, "attempted": 0, "valid_eans": 0,
               "missing_ean": 0, "technical_errors": 0, "discovery_pages": 0,
               "cached_variants": 0, "legacy_page_review": 0, "vinyl_review": 0, "investigated_products": 0,
               "source_valid_gtins": 0, "unavailable": 0,
               "errors": []}
    source = None
    try:
        selected_by_url = {row["source_url"]: row for row in queue.candidates(shop_key, allocated)}
        cursor = state["cursor"]
        shop = load_shop(shop_key)
        new_page_size = int(shop.get("catalog_page_size", CATALOG_PAGE_SIZE))
        old_page_size = int(cursor.get("page_size", CATALOG_PAGE_SIZE))
        if old_page_size != new_page_size:
            # Resume at or before the previous offset; registered URLs are
            # deduplicated by the queue, so no known detail is reprocessed.
            cursor["page"] = ((cursor["page"] - 1) * old_page_size) // new_page_size + 1
            cursor.pop("exhausted", None)
            cursor.pop("exhausted_on", None)
        cursor["page_size"] = new_page_size
        exhausted_on = cursor.get("exhausted_on")
        if cursor.get("exhausted") and exhausted_on:
            exhausted_at = datetime.fromisoformat(exhausted_on).date()
            if datetime.now(timezone.utc).date() >= exhausted_at + timedelta(days=REVISIT_AFTER_DAYS):
                cursor = state["cursor"] = {"page": 1, "seed": 0, "page_size": new_page_size}

        source = source_factory(shop)
        for _ in range(MAX_DISCOVERY_PAGES):
            if len(selected_by_url) >= allocated or cursor.get("exhausted") or time.monotonic() >= deadline:
                break
            rows, following = source.catalog(cursor)
            following["page_size"] = new_page_size
            if following.get("exhausted"):
                following["exhausted_on"] = today
            queue.register(shop_key, rows)
            selected_by_url = {row["source_url"]: row for row in queue.candidates(shop_key, allocated)}
            cursor = state["cursor"] = following
            summary["discovery_pages"] += 1
            progress.save(state)

        selected = list(selected_by_url.values())[:allocated]
        summary["selected"] = len(selected)
        if time.monotonic() >= deadline or len(selected) >= allocated:
            summary["continuation_required"] = True
        page_evidence = queue.onboarded_page_evidence(shop_key, selected)
        unique_gtins = set()
        investigated_pages = set()
        for row in selected:
            if time.monotonic() >= deadline:
                summary["continuation_required"] = True
                break
            if not queue.claim(shop_key, row):
                continue
            data = row.get("payload") or {}
            product_id = str(data.get("product_id") or "")
            source_checked = False
            try:
                # Older queue entries were created by a looser vinyl filter.
                # Its fallback format "LP" alone is not evidence of vinyl.
                product_type = data.get("product_type") if "product_type" in data else data.get("format")
                if "product_type" not in data and str(product_type or "").strip().upper() == "LP":
                    product_type = None
                if not is_new_vinyl({"title": data.get("title_raw"), "product_type": product_type,
                                     "tags": data.get("tags")}, {"title": data.get("variant_title")}):
                    queue.defer_onboarded_vinyl_review(shop_key, row)
                    summary["vinyl_review"] += 1
                    continue
                if not product_id:
                    raise SourceBlocked("product identity missing; page requires review")
                known = page_evidence.get(product_id)
                if isinstance(known, dict):
                    variant_id = str(data.get("variant_id") or "")
                    variants = known.get("variants") or {}
                    incomplete = (variant_id not in variants or variants.get(variant_id) is False or
                                  (known.get("kind") != "complete" and not variants.get(variant_id)))
                    if incomplete:
                        queue.defer_onboarded_page_review(shop_key, row)
                        summary["legacy_page_review"] += 1
                        continue
                    result = result_from_page_evidence(shop, row, variants, kind=known.get("kind", "legacy"))
                    summary["cached_variants"] += 1
                else:
                    summary["attempted"] += 1
                    source_checked = True
                    result = source.detail(row)
            except Exception as exc:
                message = error_text(exc)
                if re.match(r"^HTTP (?:404|410):", message):
                    result = {"ean": None, "unavailable": True,
                              "domain": source.shop["domain"]}
                    summary["unavailable"] += 1
                else:
                    result = {"ean": None, "error": message,
                              "domain": source.shop["domain"]}
                    summary["technical_errors"] += 1
                    summary["errors"].append({"url": row["source_url"], "error": result["error"],
                        "retry_reason": transient_source_reason(message) if isinstance(exc, SourceBlocked) else None})
            queue.finish(shop_key, row, result)
            summary["investigated_products"] += 1
            investigated_pages.add(product_id)
            if isinstance(result.get("variant_gtins"), dict):
                # Legacy evidence may cover just one variant. Never silently
                # upgrade that partial mapping into a complete page snapshot.
                if product_id not in page_evidence:
                    page_evidence[product_id] = {"kind": "complete", "variants": result["variant_gtins"]}
            if result.get("ean"):
                summary["valid_eans"] += 1
                summary["source_valid_gtins"] += int(source_checked)
                unique_gtins.add(result["ean"])
            elif not result.get("error") and not result.get("unavailable"):
                summary["missing_ean"] += 1
            # Stop on explicit source restrictions; never work around a block.
            if result.get("error") and re.search(r"\bHTTP (?:401|403|429)\b|robots\.txt disallows", result["error"]):
                break
        summary["unique_valid_gtins"] = len(unique_gtins)
        summary["unique_pages"] = len(investigated_pages)
        if summary["legacy_page_review"]:
            summary["errors"].append({"error": f"{summary['legacy_page_review']} variants need review of old page evidence"})
        if summary["vinyl_review"]:
            summary["errors"].append({"error": f"{summary['vinyl_review']} candidates need review of vinyl evidence"})
        if summary["investigated_products"] and not summary["valid_eans"] and not summary["errors"]:
            summary["errors"].append({"error": "No valid EAN in detail batch; source requires review"})
        summary["outcome"] = ("partial" if summary["errors"] else
                              "continuation_required" if summary.get("continuation_required") else "completed")
    except Exception as exc:
        summary["errors"].append({"error": error_text(exc),
            "retry_reason": transient_source_reason(error_text(exc)) if isinstance(exc, SourceBlocked) else None})
        summary["outcome"] = "failed"
    finally:
        if source is not None:
            source.close()
        summary["next_cursor"] = state["cursor"]
        summary["status"] = ("red" if summary["errors"] else
                             "green" if summary["investigated_products"] else "waiting")
        reasons = [item.get("retry_reason") for item in summary["errors"]]
        if summary["missing_ean"] or summary["vinyl_review"] or summary["legacy_page_review"]:
            reasons.append(None)
        summary["recovery"] = retry_evidence("ean_durable_queue", reasons)
        # Keep older budget state untouched for compatibility. Queue writes
        # and page checkpoints remain durable across repeated same-day runs.
        progress.save(state)
        path = Path("output/onboarded") / f"{shop_key}-ean-queue-summary.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--limit", type=int, default=0, help="0 uses the time-bounded per-job batch; no daily limit")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = execute(args.shop, args.limit, write=args.write)
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
