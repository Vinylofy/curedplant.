"""Bounded, new-vinyl Shopify listing and variant-detail collector for Gold Soundz.

Ported from Patient Seed profile/wrapper at scraper-builds 183ae350 and
ShopifyNewVinylAdapter at main f9632103; QA run 44997810130 (2026-11-22).
The source is revalidated in Cured Plant before any production write.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from scripts.importers.common import strict_normalize_gtin


BASE_URL = "https://goldsoundz.it"
PAGE_SIZE = 20  # The versioned Patient Seed profile was tested at this size.
OUTPUT = "data/raw/goldsoundz/goldsoundz_products.csv"
OUTPUT_COLUMNS = (
    "product_url", "product_id", "handle", "variant_id", "ean", "artist", "title",
    "format", "price", "currency", "availability", "scraped_at", "detail_status",
)
USED = re.compile(r"\b(used|pre[- ]?owned|second[- ]hand|vintage|graded|vg\+?|nm)\b", re.I)
VINYL = re.compile(r"\b(vinyl|lp|12 inch|7 inch)\b", re.I)
NONVINYL = re.compile(r"\b(cd|cassette|dvd|blu[- ]?ray|merchandise|equipment)\b", re.I)


def clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def new_vinyl(product: dict[str, Any]) -> bool:
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    evidence = " ".join((clean(product.get("title")), clean(product.get("product_type")),
                         " ".join(clean(tag) for tag in tags))).lower()
    return bool(VINYL.search(evidence) and not USED.search(evidence) and not NONVINYL.search(evidence))


def listing_records(product: dict[str, Any], seen_at: datetime) -> list[dict[str, str]]:
    if not new_vinyl(product):
        return []
    handle = product.get("handle")
    if not isinstance(handle, str) or not handle or "/" in handle or any(ord(c) < 32 for c in handle):
        return []
    product_id = clean(product.get("id"))
    title = clean(product.get("title"))
    parts = re.split(r"\s[|–—-]\s", title, maxsplit=1)
    artist, album = parts if len(parts) == 2 else ("", title)
    result = []
    for variant in product.get("variants") or []:
        if not isinstance(variant, dict) or type(variant.get("available")) is not bool:
            continue
        variant_evidence = " ".join(clean(variant.get(key)) for key in
                                    ("title", "option1", "option2", "option3"))
        if USED.search(variant_evidence) or NONVINYL.search(variant_evidence):
            continue
        variant_id = clean(variant.get("id"))
        raw_price = variant.get("price")
        if not variant_id or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", str(raw_price or "")):
            raise ValueError("Invalid Gold Soundz variant identity or listing price")
        try:
            price = Decimal(str(raw_price))
        except InvalidOperation as exc:
            raise ValueError("Invalid Gold Soundz listing price") from exc
        if not price.is_finite() or price <= 0:
            raise ValueError("Invalid Gold Soundz listing price")
        result.append({
            "product_url": f"{BASE_URL}/products/{handle}?variant={variant_id}",
            "product_id": product_id, "handle": handle, "variant_id": variant_id,
            "ean": "", "artist": artist, "title": album, "format": "Vinyl",
            "price": f"{price:.2f}", "currency": "EUR",
            "availability": "in_stock" if variant["available"] else "out_of_stock",
            "scraped_at": seen_at.isoformat(), "detail_status": "not_attempted",
        })
    return result


def detail_record(payload: dict[str, Any], listing: dict[str, str]) -> dict[str, str]:
    if str(payload.get("id")) != listing["product_id"] or not new_vinyl(payload):
        raise ValueError("Gold Soundz detail product identity or condition mismatch")
    variants = [row for row in payload.get("variants") or []
                if isinstance(row, dict) and str(row.get("id")) == listing["variant_id"]]
    if len(variants) != 1:
        raise ValueError("Gold Soundz listing variant is absent from detail")
    variant_evidence = " ".join(clean(variants[0].get(key)) for key in
                                ("title", "option1", "option2", "option3"))
    if USED.search(variant_evidence) or NONVINYL.search(variant_evidence):
        raise ValueError("Gold Soundz detail variant is not new vinyl")
    ean = strict_normalize_gtin(variants[0].get("barcode"))
    # Listing price and stock remain authoritative even when detail data differs.
    return {**listing, "ean": ean or "", "detail_status": "ok" if ean else "missing_ean"}


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=2, connect=2, read=2, backoff_factor=1,
                  status_forcelist=(500, 502, 503, 504), allowed_methods=("GET",))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({"User-Agent": "Vinylofy/1.0 (+https://www.vinylofy.com)",
                            "Accept": "application/json"})
    return session


def fetch_page(session: requests.Session, page: int) -> list[dict[str, Any]]:
    url = collection_url(page)
    response = session.get(url, timeout=(8, 20))
    response.raise_for_status()  # In particular, never retry a 401/403/429.
    payload = response.json()
    if not isinstance(payload, dict) or set(payload) != {"products"} or not isinstance(payload["products"], list):
        raise ValueError("Gold Soundz Shopify listing contract changed")
    return payload["products"]


def collection_url(page: int) -> str:
    return f"{BASE_URL}/collections/all/products.json?limit={PAGE_SIZE}&page={page}"


def collect(session: requests.Session, *, max_pages: int, detail_limit: int, delay: float) -> list[dict[str, str]]:
    seen: set[str] = set()
    records: list[dict[str, str]] = []
    seen_at = datetime.now(timezone.utc)
    full_catalog = max_pages == 0
    completed = False
    for page in range(1, (500 if full_catalog else max_pages) + 1):
        products = fetch_page(session, page)
        if not products:
            completed = True
            break
        page_records = [row for product in products if isinstance(product, dict)
                        for row in listing_records(product, seen_at)]
        if page_records and all(row["product_url"] in seen for row in page_records):
            raise ValueError("Gold Soundz listing pagination repeated a page")
        for row in page_records:
            if row["product_url"] not in seen:
                records.append(row)
                seen.add(row["product_url"])
        if len(products) < PAGE_SIZE:
            completed = True
            break
        if full_catalog or page < max_pages:
            time.sleep(delay)
    if full_catalog and not completed:
        raise ValueError("Gold Soundz full catalog did not terminate within 500 pages")
    for row in records[:detail_limit]:
        response = session.get(f"{BASE_URL}/products/{row['handle']}.js", timeout=(8, 20))
        response.raise_for_status()
        row.update(detail_record(response.json(), row))
        time.sleep(delay)
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-pages", type=int, default=1)
    parser.add_argument("--detail-limit", type=int, default=0)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--output", default=OUTPUT)
    args = parser.parse_args()
    if not 0 <= args.max_pages <= 500 or not 0 <= args.detail_limit <= 100 or args.delay < 0.5:
        parser.error("Gold Soundz requires 0..500 pages, 0..100 details and >=0.5s delay")
    with make_session() as session:
        records = collect(session, max_pages=args.max_pages,
                          detail_limit=args.detail_limit, delay=args.delay)
    if not records:
        raise SystemExit("No usable Gold Soundz listing records; no output written")
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        writer.writerows(records)
    print(json.dumps({"shop": "goldsoundz", "records": len(records),
                      "detail_attempted": min(args.detail_limit, len(records)),
                      "valid_eans": sum(row["detail_status"] == "ok" for row in records)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
