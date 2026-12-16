"""Capture the full current Velvet Eindhoven LP listing at a respectful pace."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

from scripts.scrapers import velveteindhoven as source
from scripts.workers.price_evidence import capture


class Transport:
    def __init__(self):
        self.session = source.make_session()
        robots = self.session.get(source.BASE_URL + "/robots.txt", timeout=(10, 30), allow_redirects=False)
        robots.raise_for_status()
        self.robots = robots.text
        self.last = time.monotonic()

    def request(self, url, *, data=None, headers=None):
        source.safe_url(url)
        if not source.url_allowed(self.robots, url):
            raise RuntimeError("robots.txt disallows " + url)
        time.sleep(max(0, source.MIN_REQUEST_INTERVAL - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        response = (self.session.post(url, data=data, headers=headers, timeout=(10, 30), allow_redirects=False)
                    if data is not None else self.session.get(url, timeout=(10, 30), allow_redirects=False))
        response.raise_for_status()
        if len(response.content) > 8_000_000:
            raise RuntimeError("Unexpectedly large Velvet Eindhoven response")
        return response

    def close(self):
        self.session.close()


def collect(max_pages: int = 0) -> dict:
    if max_pages < 0:
        raise ValueError("max_pages must be >= 0")
    transport = Transport()
    try:
        home = transport.request(source.HOME_URL)
        config = source.block_config(home.text)
        first_payload = source.page_payload(config, 1)
        first = transport.request(source.BLOCK_URL, data=first_payload,
                                  headers=source.post_headers(config, home.url))
        first_parsed = source.parse_listing(first.text, requested_page=1, listing_url=first.url)
        total_pages = first_parsed["pages"]
        if not 1 <= total_pages <= 1000:
            raise RuntimeError("Velvet Eindhoven reported an unsafe page count")
        last_page = min(total_pages, max_pages) if max_pages else total_pages
        seen_ids, seen_urls, prices, catalog_cards, duplicate_cards = {}, {}, 0, 0, 0
        for page in range(1, last_page + 1):
            parsed = first_parsed if page == 1 else source.parse_listing(
                transport.request(source.BLOCK_URL, data=source.page_payload(config, page),
                                  headers=source.post_headers(config, home.url)).text,
                requested_page=page, listing_url=source.BLOCK_URL)
            for record in parsed["records"]:
                catalog_cards += 1
                previous = seen_ids.get(record["source_product_id"])
                if previous:
                    if previous["source_url"] != record["source_url"] or (previous["price"], previous["availability"]) != (record["price"], record["availability"]):
                        raise RuntimeError("Velvet Eindhoven repeated a product with conflicting URL/price/availability")
                    duplicate_cards += 1
                    continue
                if record["source_url"] in seen_urls:
                    raise RuntimeError("Different Velvet Eindhoven products share a product URL")
                seen_ids[record["source_product_id"]] = record
                seen_urls[record["source_url"]] = record["source_product_id"]
                capture({"source_url": record["source_url"], "price": record["price"],
                         "currency": record["currency"], "shop_domain": source.SHOP_DOMAIN,
                         "availability": record["availability"], "ean": None, "raw": record,
                         "kind": "velveteindhoven_lpos_listing"})
                prices += record["price"] is not None
            print(json.dumps({"shop": "velveteindhoven", "page": page, "pages": total_pages,
                              "products": len(seen_ids), "duplicate_cards": duplicate_cards}), flush=True)
        if not max_pages and catalog_cards != first_parsed["total"]:
            raise RuntimeError(f"Velvet Eindhoven returned {catalog_cards} catalog cards; reported {first_parsed['total']}")
        summary = {"shop": "velveteindhoven", "reported_total": first_parsed["total"],
                   "reported_pages": total_pages, "pages_scanned": last_page,
                   "catalog_cards": catalog_cards, "duplicate_cards": duplicate_cards,
                   "products": len(seen_ids), "priced": prices, "complete": last_page == total_pages}
        evidence_path = Path("output/price-verification/velveteindhoven/source-summary.json")
        if evidence_path.parent.exists():
            evidence_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("[VELVET-EINDHOVEN-PRICE-SOURCE] " + json.dumps(summary), flush=True)
        return summary
    finally:
        transport.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-pages", type=int, default=0, help="0 scans the entire LP catalog")
    args = parser.parse_args()
    if args.max_pages < 0:
        parser.error("--max-pages must be >= 0")
    collect(args.max_pages)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
