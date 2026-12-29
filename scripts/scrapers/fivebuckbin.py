"""Five Buck Bin's reviewed Shopify route. Only the explicit new-vinyl type qualifies."""
import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import time
from urllib.robotparser import RobotFileParser

from scripts.workers.onboarding import AGENT, read_url

BASE = "https://fivebuckbin.com"
OUTPUT = Path("data/raw/fivebuckbin/fivebuckbin_products.csv")
FIELDS = ("product_type", "product_url", "product_id", "variant_id", "ean", "artist", "title",
          "price", "currency", "availability", "scraped_at", "detail_status")


def listings(product, observed):
    if product.get("product_type") != "New Vinyl Record":
        return
    handle = product.get("handle", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", handle):
        return
    artist, sep, title = product["title"].partition(" - ")
    if not sep or not artist.strip() or not title.strip():
        return
    for v in product["variants"]:
        if type(v.get("available")) is not bool or not str(v["id"]).isdigit():
            continue
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", str(v["price"])) or Decimal(v["price"]) <= 0:
            continue
        if re.search(r"\b(used|second.hand|pre.owned|graded|cassette|cd)\b", str(v.get("title")), re.I):
            continue
        yield dict(product_type=product["product_type"], product_url=f"{BASE}/products/{handle}?variant={v['id']}",
                   product_id=str(product["id"]), variant_id=str(v["id"]), ean="", artist=artist.strip(),
                   title=title.strip(), price=v["price"], currency="USD", scraped_at=observed,
                   availability="in_stock" if v["available"] else "out_of_stock", detail_status="not_attempted")


def collect(max_pages, detail_limit):
    rules = RobotFileParser()
    rules.parse(read_url(BASE + "/robots.txt").decode("utf-8-sig").splitlines())
    rate = rules.request_rate(AGENT)
    interval = max(1, rules.crawl_delay(AGENT) or 0, rate.seconds if rate else 0)

    def fetch(url):
        if not rules.can_fetch(AGENT, url) or interval > 30:
            raise ValueError("Source policy prevents bounded pilot")
        time.sleep(interval)
        return read_url(url)

    currency = re.search(rb"Shopify\.currency\s*=\s*(\{[^}]+\})", fetch(BASE + "/"))
    if not currency or json.loads(currency[1]).get("active") != "USD":
        raise ValueError("Storefront currency is not verified USD")
    rows = {}
    seen = set()
    observed = datetime.now(timezone.utc).isoformat()
    for page in range(1, max_pages + 1):
        products = json.loads(fetch(f"{BASE}/collections/all/products.json?limit=20&page={page}"))["products"]
        ids = {p["id"] for p in products}
        if products and not ids - seen:
            raise ValueError("Repeated catalog page")
        seen.update(ids)
        for product in products:
            for row in listings(product, observed):
                rows[row["product_url"]] = row
        if len(products) < 20:
            break
    for row in list(rows.values())[:detail_limit]:
        product = json.loads(fetch(row["product_url"].partition("?")[0] + ".js"))
        if str(product["id"]) != row["product_id"] or product.get("type") != row["product_type"]:
            raise ValueError("Variant detail product or condition differs")
        variant, = (v for v in product["variants"] if str(v["id"]) == row["variant_id"])
        row.update(ean=variant.get("barcode") or "", detail_status="ok")
    if not rows:
        raise ValueError("No explicitly new vinyl with variant prices")
    return list(rows.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-pages", type=int, default=1)
    parser.add_argument("--detail-limit", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.max_pages <= 3 or not 0 <= args.detail_limit <= 10:
        parser.error("Pilot supports 1–3 listing pages and 0–10 details")
    rows = collect(args.max_pages, args.detail_limit)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Unique new vinyl variants: {len(rows)}")


if __name__ == "__main__":
    main()
