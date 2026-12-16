"""Capture current listing prices from one Velvet LPos webshop, read-only."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from scripts.scrapers import velvet_lpos
from scripts.workers.ean_sources import EanSource
from scripts.workers.price_evidence import capture, url_key


def collect(shop: str, max_pages: int = 0) -> dict:
    velvet_lpos.config(shop)
    if max_pages < 0:
        raise ValueError("max_pages must be >= 0")
    transport = EanSource(shop)
    try:
        cursor = {"page": 1, "seed": 0}
        seen_cursors, pages_scanned, products_seen, seen_urls = set(), 0, 0, {}
        priced, unpriced_excluded = 0, 0
        started = datetime.now(timezone.utc)
        while not cursor.get("exhausted") and (not max_pages or pages_scanned < max_pages):
            key = (cursor.get("seed", 0), cursor.get("page", 1))
            if key in seen_cursors:
                raise RuntimeError(f"{shop} catalogue cursor repeated: {key}")
            seen_cursors.add(key)
            rows, following = transport.catalog(cursor)
            pages_scanned += 1
            if not rows:
                cursor = following
                continue
            for row in rows:
                product_url = row["source_url"]
                payload = row.get("payload") or {}
                price = payload.get("price")
                key_url = url_key(product_url)
                if not key_url:
                    raise ValueError(f"Invalid product URL from {shop}: {product_url}")
                previous = seen_urls.get(key_url)
                observation = {"price": str(price) if price is not None else None,
                               "availability": payload.get("availability")}
                if previous and previous != observation:
                    raise RuntimeError(f"{shop} returned conflicting listing data for {product_url}")
                if previous:
                    continue
                seen_urls[key_url] = observation
                products_seen += 1
                if price is None:
                    # Do not let unavailable catalogue cards count as price
                    # evidence or accidentally write a price/stock change.
                    unpriced_excluded += 1
                    continue
                capture({"source_url": product_url, "price": price, "currency": "EUR",
                         "shop_domain": velvet_lpos.config(shop)["domain"],
                         "availability": payload.get("availability"), "ean": None,
                         "raw": payload, "kind": f"{shop}_lpos_listing"})
                priced += 1
            cursor = following
            print(json.dumps({"shop": shop, "pages_scanned": pages_scanned, "products": products_seen,
                              "seed": key[0], "page": key[1]}, ensure_ascii=False), flush=True)
        summary = {"shop": shop, "pages_scanned": pages_scanned, "products": products_seen,
                   "priced": priced, "unpriced_excluded": unpriced_excluded,
                   "complete": bool(cursor.get("exhausted")),
                   "remaining_cursor": cursor,
                   "started_at": started.isoformat(),
                   "catalog_sources": len(velvet_lpos.config(shop)["catalog_paths"])}
        evidence_path = Path("output/price-verification") / shop / "source-summary.json"
        if evidence_path.parent.exists():
            evidence_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[{shop.upper()}-PRICE-SOURCE] " + json.dumps(summary, ensure_ascii=False), flush=True)
        return summary
    finally:
        transport.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", choices=sorted(velvet_lpos.SHOPS), required=True)
    parser.add_argument("--max-pages", type=int, default=0, help="0 scans every configured public LP category")
    args = parser.parse_args()
    if args.max_pages < 0:
        parser.error("--max-pages must be >= 0")
    collect(args.shop, args.max_pages)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
