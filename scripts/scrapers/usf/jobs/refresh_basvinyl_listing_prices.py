"""Read all current LP offers from Bas Vinyl's public WooCommerce Store API."""
from __future__ import annotations

import argparse
import json
import os
import time

from scripts.scrapers.basvinyl import (
    MAX_API_PAGES,
    fetch_category_ids,
    fetch_page,
    listing_record,
    make_session,
)
from scripts.workers.price_evidence import capture


def collect(max_pages: int = 0, *, delay: float = 0.35) -> dict:
    if max_pages < 0 or delay < 0:
        raise ValueError("max_pages and delay must be non-negative")
    rows_by_id = {}
    seen_urls = {}
    with make_session() as session:
        category_ids = fetch_category_ids(session)
        first, total, pages, api_url = fetch_page(session, 1)
        if total < 1:
            raise RuntimeError("Bas Vinyl reported an empty new-vinyl catalog")
        if pages > MAX_API_PAGES:
            raise RuntimeError(f"Bas Vinyl reported unsafe page count: {pages}")
        last_page = min(pages, max_pages) if max_pages else pages
        for page in range(1, last_page + 1):
            products, page_total, page_count, api_url = (first, total, pages, api_url) if page == 1 else fetch_page(session, page)
            if page_total != total or page_count != pages:
                raise RuntimeError("Bas Vinyl catalog pagination changed during this run")
            for product in products:
                record = listing_record(product, page=page, api_url=api_url, category_ids=category_ids)
                product_id = record["source_product_id"]
                previous = rows_by_id.get(product_id)
                if previous and previous["source_url"] != record["source_url"]:
                    raise RuntimeError(f"Bas Vinyl product {product_id} changed URL during catalog scan")
                previous_id = seen_urls.get(record["source_url"])
                if previous_id and previous_id != product_id:
                    raise RuntimeError(f"Bas Vinyl URL maps to multiple product IDs: {record['source_url']}")
                rows_by_id[product_id] = record
                seen_urls[record["source_url"]] = product_id
            print(json.dumps({"page": page, "pages": pages, "listed": len(rows_by_id), "reported_total": total}), flush=True)
            if page < last_page and delay:
                time.sleep(delay)
        if not max_pages and len(rows_by_id) != total:
            raise RuntimeError(f"Bas Vinyl catalog returned {len(rows_by_id)} unique products; API reported {total}")

    rows = list(rows_by_id.values())
    for row in rows:
        capture({"source_url": row["source_url"], "price": row["price"], "currency": row["currency"],
                 "shop_domain": "basvinyl.nl", "availability": row["availability"], "ean": None,
                 "raw": row, "kind": "native_woo_store_api"})
    counts = {"products": len(rows), "priced": sum(row["price"] is not None for row in rows),
              "in_stock": sum(row["availability"] == "in_stock" for row in rows),
              "out_of_stock": sum(row["availability"] == "out_of_stock" for row in rows),
              "reported_total": total, "reported_pages": pages, "pages_scanned": last_page,
              "complete": not max_pages or last_page >= pages}
    print("[BASVINYL-PRICE-SOURCE]", json.dumps(counts), flush=True)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-pages", type=int, default=0, help="0 scans the complete current category")
    parser.add_argument("--delay", type=float, default=0.35)
    args = parser.parse_args()
    if args.max_pages < 0:
        parser.error("--max-pages must be >= 0")
    collect(args.max_pages, delay=args.delay)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
