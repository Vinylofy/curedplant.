"""Reconcile the full 3345 listing with variant-specific storefront stock."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import re
import time

from bs4 import BeautifulSoup
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import requests

from scripts.importers.common import strict_normalize_gtin
from scripts.scrapers.usf.core.db import db_connection
from scripts.scrapers.usf.jobs import detail_shop3345 as detail
from scripts.scrapers.usf.jobs import refresh_shop3345_listing_prices as listing
from scripts.workers.album_offer_sources import Transport
from scripts.workers.restore_shop3345_prices import verified_offer


CARD_PRICE = re.compile(r"(?:€|EUR)\s*((?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+),[0-9]{2})\b")


def stock_cards(html):
    soup = BeautifulSoup(html, "html.parser")
    cards = {}
    for card in soup.select(".card-information"):
        link = card.select_one('h3 a[href*="/products/"]')
        url = listing.normalize_product_url(link.get("href")) if link else ""
        if not url:
            continue
        bottom = card.select_one("[data-product-bottom]")
        buttons = bottom.select("cart-add-button[data-id]") if bottom else []
        stock = None
        if len(buttons) == 1:
            button = buttons[0]
            price_strings = CARD_PRICE.findall(bottom.get_text(" ", strip=True))
            if (
                len(price_strings) == 1
                and re.fullmatch(r"[0-9]+", button["data-id"])
                and button.get("data-purchase-type") == "instant"
                and not (button.has_attr("disabled") or button.has_attr("hidden"))
                and button.get("aria-disabled") != "true"
                and button.get("aria-hidden") != "true"
                and button.get_text(" ", strip=True).casefold() == "add to cart"
            ):
                stock = button["data-id"], listing.normalize_price(price_strings[0])
        cards[url] = stock if url not in cards else None
    next_link = soup.select_one('link[rel="next"]')
    return cards, next_link.get("href") if next_link else None


def listing_candidate(product, page, position, observed_at):
    link, offer = listing.product_to_records(
        product, page=page, position=position, seen_at=observed_at
    )
    variants = listing.available_variants(product)
    if link.payload["is_secondhand"] or len(variants) != 1:
        return None
    variant = variants[0]
    quantity = variant.get("inventory_quantity")
    barcode = str(variant.get("barcode") or "").strip()
    ean = strict_normalize_gtin(barcode) if re.fullmatch(r"[0-9]+", barcode) else None
    variant_id = str(variant.get("id") or "")
    if (
        not ean or not re.fullmatch(r"[0-9]+", variant_id)
        or variant.get("inventory_management") != "shopify"
        or type(quantity) is not int or quantity <= 0
    ):
        return None
    return {"url": offer.source_url, "ean": ean, "price": offer.price, "variant": variant_id}


def collect_listings(observed_at, page_limit):
    listings = {}
    ambiguous = set()
    seen_handles = set()
    stats = Counter()
    with requests.Session() as session:
        session.headers.update(listing.HEADERS)
        page = 1
        last_page = 1
        while page <= last_page:
            payload = listing.fetch_boost_page(session, page=page, max_attempts=1)
            total = int(payload.get("total_product") or 0)
            if not listing.MIN_EXPECTED_PRODUCTS <= total <= listing.MAX_EXPECTED_PRODUCTS:
                raise RuntimeError(f"Unexpected 3345 listing total: {total}")
            last_page = math.ceil(total / listing.BOOST_LIMIT)
            if page_limit:
                last_page = min(last_page, page_limit)
            products = payload["products"]
            if not products or (page < last_page and len(products) != listing.BOOST_LIMIT):
                raise RuntimeError(f"Incomplete 3345 listing page {page}")
            stats["catalogue_reported_total"] = total
            for position, product in enumerate(products, 1):
                seen_handles.add(product["handle"])
                candidate = listing_candidate(product, page, position, observed_at)
                if candidate is None:
                    stats["excluded_listing"] += 1
                    continue
                url = candidate["url"]
                try:
                    detail.product_json_url(url)
                except ValueError:
                    stats["excluded_invalid_product_url"] += 1
                    continue
                if url in listings and listings[url][0] != candidate:
                    ambiguous.add(url)
                else:
                    listings[url] = candidate, product, page, position
            stats["listing_pages"] += 1
            if page % 20 == 0:
                print(json.dumps({"listing_pages": page, "seen": len(seen_handles)}), flush=True)
            page += 1
            if page <= last_page:
                time.sleep(1)
    stats["seen_listing_handles"] = len(seen_handles)
    stats["ambiguous_listing_urls"] = len(ambiguous)
    return {url: row for url, row in listings.items() if url not in ambiguous}, stats


def match_stock(listings, transport, page_limit):
    remaining = set(listings)
    matches = {}
    page = 1
    while remaining:
        base = f"{listing.BASE_URL}/collections/all?page="
        cards, next_page = stock_cards(transport.get(f"{base}{page}"))
        if not cards:
            raise RuntimeError(f"No product cards on 3345 collection page {page}")
        for url in remaining.intersection(cards):
            candidate = listings[url][0]
            if cards[url] == (candidate["variant"], candidate["price"]):
                matches[url] = candidate
            remaining.remove(url)
        if page % 25 == 0:
            print(json.dumps({"stock_pages": page, "matched_stock": len(matches),
                              "remaining_stock": len(remaining)}), flush=True)
        if not next_page or (page_limit and page >= page_limit):
            break
        page += 1
        if page > 1200 or next_page not in {f"/collections/all?page={page}", f"{base}{page}"}:
            raise RuntimeError(f"Unexpected 3345 collection pagination at page {page}")
    return matches, {"stock_pages": page, "missing_stock_cards": len(remaining),
                     "stock_or_price_conflicts": len(listings) - len(remaining) - len(matches)}


def audit_product_pages(matches, listings, observed_at, transport, limit=24):
    urls = sorted(matches, key=lambda url: listings[url][2:])
    if not urls:
        raise RuntimeError("No matching 3345 stock cards")
    count = min(limit, len(urls))
    for index in range(count):
        url = urls[index * len(urls) // count]
        candidate, product, page, position = listings[url]
        try:
            confirmed, reason = verified_offer(product, position, page, observed_at, transport)
        except RuntimeError as error:
            if str(error) not in {"HTTP_404", "HTTP_410"}:
                raise
            confirmed, reason = None, str(error)
        if not confirmed or confirmed.ean != candidate["ean"] or confirmed.price != candidate["price"]:
            raise RuntimeError(f"Independent 3345 stock/price audit differs for {url}: {reason}")
    return count


UPDATE_BATCH = """
with input as materialized (
    select * from jsonb_to_recordset(%s::jsonb) as i(url text, ean text, price numeric)
), targets as materialized (
    select p.shop_id, p.product_id, p.price as old_price, p.availability as old_stock,
           p.currency, x.gtin_normalized, i.ean, i.price,
           count(*) over (partition by i.url) as url_count
      from public.prices p
      join public.products x on x.id=p.product_id
      join input i on i.url=trim(trailing '/' from split_part(p.product_url, '?', 1))
     where p.shop_id=%s
), written as (
    update public.prices p
       set price=t.price, availability='in_stock', last_seen_at=%s,
           updated_at=now(), is_active=true
      from targets t
     where p.shop_id=t.shop_id and p.product_id=t.product_id
       and t.url_count=1 and t.gtin_normalized=t.ean and t.currency='EUR'
       and (p.last_seen_at is null or p.last_seen_at<%s)
    returning p.shop_id,p.product_id,p.price,p.currency,p.availability,p.last_seen_at,
              (t.old_price,t.old_stock) is distinct from (p.price,p.availability) as changed
), history as (
    insert into public.price_history
        (shop_id,product_id,price,currency,availability,captured_at,created_at)
    select shop_id,product_id,price,currency,availability,last_seen_at,now()
      from written where changed
    returning 1
)
select (select count(*) from targets where url_count=1 and gtin_normalized=ean and currency='EUR') as exact,
       (select count(*) from written) as updated,
       (select count(*) from history) as history
"""


def publish_matches(matches, observed_at):
    stats = Counter()
    rows = list(matches.values())
    with db_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id from public.shops where domain='3345.nl' and is_active")
        shop = cur.fetchall()
        if len(shop) != 1:
            raise RuntimeError("Expected one active 3345 shop")
        for offset in range(0, len(rows), 300):
            batch = rows[offset:offset + 300]
            cur.execute("set local lock_timeout='2s'")
            cur.execute("set local statement_timeout='15s'")
            cur.execute(UPDATE_BATCH, (Jsonb(batch), shop[0]["id"], observed_at, observed_at))
            stats.update(cur.fetchone())
            conn.commit()
        cur.execute(
            """select count(*) as verified
               from public.prices
               where shop_id=%s and last_seen_at=%s and is_active and availability='in_stock'""",
            (shop[0]["id"], observed_at),
        )
        stats.update(cur.fetchone())
    if stats["updated"] != stats["verified"] or not stats["verified"]:
        raise RuntimeError(f"3345 post-write verification differs: {dict(stats)}")
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-pages", type=int, choices=range(1, 21))
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    if args.sample_pages and args.write:
        parser.error("A catalogue sample is read-only")
    observed_at = datetime.now(timezone.utc)
    listings, stats = collect_listings(observed_at, args.sample_pages)
    transport = Transport(listing.SHOP_DOMAIN)
    try:
        transport.start(listing.BASE_URL)
        matches, stock_stats = match_stock(listings, transport, args.sample_pages)
        audited = audit_product_pages(matches, listings, observed_at, transport)
    finally:
        transport.close()
    stats.update(stock_stats)
    stats.update({"stock_confirmed": len(matches), "independently_audited": audited})
    print(json.dumps({"source": stats, "write": args.write}), flush=True)
    if args.write:
        print(json.dumps({"database": publish_matches(matches, observed_at)}), flush=True)


if __name__ == "__main__":
    main()
