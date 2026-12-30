"""Durable EAN discovery for the generic onboarded Shopify shops.

Listing discovery is checkpointed per shop and detail work is delegated to the
existing ``shop_product_links`` queue.  A URL with a found EAN is never opened
again; only pending URLs consume the daily budget.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.importers.common import infer_artist_title, normalize_text
from scripts.workers.ean_progress import GitHubProgress, day_key, initial_state, reserve, validate_state
from scripts.workers.ean_queue import EanQueue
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

DAILY_LIMIT = 250
MAX_DISCOVERY_PAGES = 25
REVISIT_AFTER_DAYS = 7


def error_text(exc: Exception) -> str:
    text = str(exc)
    database_url = os.environ.get("DATABASE_URL")
    if database_url:
        text = text.replace(database_url, "<database connection>")
    return re.sub(r"postgres(?:ql)?://\S+|password=\S+", "<redacted>", text)


class OnboardedEanSource:
    """Adapter exposing the generic Shopify source to the durable EAN queue."""

    def __init__(self, shop: dict):
        self.shop = shop
        self.source = Source(shop)

    def catalog(self, cursor: dict) -> tuple[list[dict], dict]:
        page = int(cursor.get("page", 1))
        payload = self.source.json(catalog_page_url(self.shop["catalog_route"], page))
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
                        "format": product.get("product_type") or variant.get("title") or "LP",
                        "currency": self.shop["currency"],
                        "image_url": image_url,
                        "domain": self.shop["domain"],
                    },
                })
        following = {"page": page + 1, "seed": 0}
        if not products or len(products) < CATALOG_PAGE_SIZE:
            following.update(exhausted=True)
        return rows, following

    def detail(self, row: dict) -> dict:
        payload = row.get("payload") or {}
        handle = payload.get("handle")
        variant_id = str(payload.get("variant_id") or "")
        detail = self.source.json(f"{self.source.origin}/products/{handle}.js")
        selected = next((candidate for candidate in detail.get("variants", [])
                         if str(candidate.get("id")) == variant_id), {})
        ean = variant_barcode(selected)
        artist, title = infer_artist_title(payload.get("artist_raw"), payload.get("title_raw"))
        if not artist:
            artist, title = infer_artist_title(payload.get("vendor"), title)
        return {
            "source_url": row["source_url"],
            "ean": ean,
            "artist": artist,
            "title": title,
            "format": payload.get("format") or "LP",
            "image_url": payload.get("image_url"),
            "domain": self.shop["domain"],
            "currency": self.shop["currency"],
            "available": selected.get("available"),
        }

    def close(self) -> None:
        self.source.rules = None


def execute(shop_key: str, limit: int = DAILY_LIMIT, *, write: bool = True,
            progress=None, queue=None, source_factory=OnboardedEanSource, today=None) -> dict:
    if not write:
        raise ValueError("Onboarded EAN queue requires --write for durable progress")
    if not 1 <= limit <= DAILY_LIMIT:
        raise ValueError(f"onboarded EAN limit must be 1..{DAILY_LIMIT}")
    progress = progress or GitHubProgress(shop_key)
    queue = queue or EanQueue()
    today = today or day_key()
    state = progress.load()
    # Older/missing generic checkpoints used the default 100-record budget.
    # Preserve their cursor but explicitly upgrade the onboarded lane to 250.
    if int(state.get("budget_limit", 0)) < DAILY_LIMIT:
        state["budget_limit"] = DAILY_LIMIT
    state = validate_state(state, shop_key)
    allocated = reserve(state, limit, today)
    summary = {"shop": shop_key, "requested": limit, "reserved": allocated,
               "selected": 0, "attempted": 0, "valid_eans": 0,
               "missing_ean": 0, "technical_errors": 0, "discovery_pages": 0,
               "errors": []}
    progress.save(state)
    source = None
    try:
        selected_by_url = {row["source_url"]: row for row in queue.candidates(shop_key, allocated)}
        cursor = state["cursor"]
        exhausted_on = cursor.get("exhausted_on")
        if cursor.get("exhausted") and exhausted_on:
            exhausted_at = datetime.fromisoformat(exhausted_on).date()
            if datetime.now(timezone.utc).date() >= exhausted_at + timedelta(days=REVISIT_AFTER_DAYS):
                cursor = state["cursor"] = {"page": 1, "seed": 0}

        source = source_factory(load_shop(shop_key))
        for _ in range(MAX_DISCOVERY_PAGES):
            if len(selected_by_url) >= allocated or cursor.get("exhausted"):
                break
            rows, following = source.catalog(cursor)
            if following.get("exhausted"):
                following["exhausted_on"] = today
            queue.register(shop_key, rows)
            selected_by_url = {row["source_url"]: row for row in queue.candidates(shop_key, allocated)}
            cursor = state["cursor"] = following
            summary["discovery_pages"] += 1
            progress.save(state)

        selected = list(selected_by_url.values())[:allocated]
        summary["selected"] = len(selected)
        for row in selected:
            if not queue.claim(shop_key, row):
                continue
            summary["attempted"] += 1
            try:
                result = source.detail(row)
            except Exception as exc:
                result = {"ean": None, "error": error_text(exc),
                          "domain": source.shop["domain"]}
                summary["technical_errors"] += 1
                summary["errors"].append({"url": row["source_url"], "error": result["error"]})
            queue.finish(shop_key, row, result)
            if result.get("ean"):
                summary["valid_eans"] += 1
            elif not result.get("error"):
                summary["missing_ean"] += 1
        summary["outcome"] = "completed" if not summary["errors"] else "partial"
    except Exception as exc:
        summary["errors"].append({"error": error_text(exc)})
        summary["outcome"] = "failed"
    finally:
        if source is not None:
            source.close()
        summary["next_cursor"] = state["cursor"]
        summary["status"] = "red" if summary["errors"] else "green"
        progress.save(state)
        path = Path("output/onboarded") / f"{shop_key}-ean-queue-summary.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", required=True)
    parser.add_argument("--limit", type=int, default=DAILY_LIMIT)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = execute(args.shop, args.limit, write=args.write)
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
