"""Refresh a bounded batch of existing 3345 offers with verified variant evidence."""

import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json

from bs4 import BeautifulSoup
from psycopg.rows import dict_row
import requests

from scripts.importers.common import strict_normalize_gtin
from scripts.scrapers.usf.core.db import db_connection
from scripts.scrapers.usf.core.listing_price_sync import (
    insert_history_if_needed,
    parse_price,
    upsert_listing_price,
)
from scripts.scrapers.usf.jobs import detail_shop3345 as detail
from scripts.scrapers.usf.jobs import refresh_shop3345_listing_prices as listing
from scripts.workers.album_offer_sources import Transport


def has_active_buy_button(html, variant_id):
    page = BeautifulSoup(html, "html.parser")
    buttons = [
        button
        for form in page.select('form[action*="/cart/add"]')
        if (variant := form.select_one('input[name="id"]'))
        and variant.get("value") == str(variant_id)
        for button in form.select('button[name="add"], button.product-form__submit')
        if not button.has_attr("hidden") and button.get("aria-hidden") != "true"
    ]
    return bool(buttons) and all(
        not button.has_attr("disabled")
        and button.get("aria-disabled") != "true"
        and button.get_text(" ", strip=True).casefold() == "add to cart"
        for button in buttons
    )


def verified_offer(product, position, page, observed_at, transport):
    link, offer = listing.product_to_records(
        product, page=page, position=position, seen_at=observed_at
    )
    variants = listing.available_variants(product)
    if link.payload["is_secondhand"] or len(variants) != 1:
        return None, "used_or_ambiguous_listing"
    variant = variants[0]
    url = offer.source_url
    try:
        catalogue_url = detail.product_json_url(url)
    except ValueError:
        return None, "invalid_product_url"
    catalogue = json.loads(transport.get(catalogue_url))
    variant_id = variant.get("id")
    if not variant_id:
        return None, "unconfirmed_variant_ean"
    code = detail.variant_ean(catalogue, url, {"variant_id": variant_id})
    if not code or code != strict_normalize_gtin(variant.get("barcode")):
        return None, "unconfirmed_variant_ean"
    selected = next(row for row in catalogue["variants"] if str(row["id"]) == str(variant_id))
    if (
        selected.get("available") is not True
        or type(selected.get("price")) is not int
        or Decimal(selected["price"]) / 100 != parse_price(offer.price)
        or not has_active_buy_button(transport.get(url), selected["id"])
    ):
        return None, "price_or_stock_conflict"
    return replace(offer, ean=code, availability="in_stock"), None


def collect(page, limit):
    observed_at = datetime.now(timezone.utc)
    with requests.Session() as session:
        session.headers.update(listing.HEADERS)
        products = listing.fetch_boost_page(session, page=page, max_attempts=1)["products"]
    offers = {}
    duplicate_urls = set()
    skipped = Counter()
    transport = Transport(listing.SHOP_DOMAIN)
    try:
        transport.start(listing.BASE_URL)
        for position, product in enumerate(products[:limit], 1):
            try:
                offer, reason = verified_offer(product, position, page, observed_at, transport)
            except RuntimeError as error:
                if str(error) not in {"HTTP_404", "HTTP_410"}:
                    raise
                offer, reason = None, "removed_listing"
            if offer is None:
                skipped[reason] += 1
            elif offer.source_url in offers or offer.source_url in duplicate_urls:
                offers.pop(offer.source_url, None)
                duplicate_urls.add(offer.source_url)
            else:
                offers[offer.source_url] = offer
    finally:
        transport.close()
    skipped["duplicate_listing_url"] = len(duplicate_urls)
    return list(offers.values()), skipped


def refresh_existing(offers):
    stats = Counter()
    by_url = {offer.source_url: offer for offer in offers}
    if not by_url:
        return stats
    with db_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("set local lock_timeout='2s'")
        cur.execute("set local statement_timeout='15s'")
        cur.execute(
            """select pr.shop_id, pr.product_id, pr.product_url, pr.last_seen_at,
                      pr.currency, p.gtin_normalized,
                      trim(trailing '/' from split_part(pr.product_url, '?', 1)) as listing_url
               from public.prices pr
               join public.products p on p.id=pr.product_id
               join public.shops s on s.id=pr.shop_id
               where s.domain='3345.nl' and s.is_active
                 and trim(trailing '/' from split_part(pr.product_url, '?', 1))=any(%s)
               order by pr.product_id
               for update of pr""",
            (list(by_url),),
        )
        targets = cur.fetchall()
        counts = Counter(row["listing_url"] for row in targets)
        for row in targets:
            offer = by_url[row["listing_url"]]
            if counts[row["listing_url"]] != 1 or row["gtin_normalized"] != offer.ean or row["currency"] != "EUR":
                stats["identity_conflict"] += 1
                continue
            if row["last_seen_at"] and row["last_seen_at"] >= offer.seen_at:
                stats["newer_existing_offer"] += 1
                continue
            price = parse_price(offer.price)
            _, changed = upsert_listing_price(
                cur, product_id=row["product_id"], shop_id=row["shop_id"],
                source_url=row["product_url"], price=price, currency="EUR",
                availability=offer.availability, seen_at=offer.seen_at,
                preserve_source_url=True,
            )
            if changed:
                stats["history"] += insert_history_if_needed(
                    cur, product_id=row["product_id"], shop_id=row["shop_id"],
                    price=price, currency="EUR", availability=offer.availability,
                    captured_at=offer.seen_at,
                )
            cur.execute(
                """select price, currency, availability, last_seen_at, is_active
                   from public.prices where shop_id=%s and product_id=%s""",
                (row["shop_id"], row["product_id"]),
            )
            stored = cur.fetchone()
            if not stored or (stored["price"], stored["currency"], stored["availability"],
                              stored["last_seen_at"], stored["is_active"]) != (
                                  price, "EUR", "in_stock", offer.seen_at, True
                              ):
                raise RuntimeError("3345 price verification failed")
            stats["updated"] += 1
        stats["unmatched"] = len(by_url.keys() - counts.keys())
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=int, choices=range(1, 4), default=1)
    parser.add_argument("--limit", type=int, choices=range(1, 31), default=20)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    offers, skips = collect(args.page, args.limit)
    stats = refresh_existing(offers) if args.write else {}
    print(json.dumps({"page": args.page, "write": args.write, "verified": len(offers),
                      "skipped": skips, "database": stats}), flush=True)
    return int(not offers or (args.write and not stats["updated"] and not stats["newer_existing_offer"]))


if __name__ == "__main__":
    raise SystemExit(main())
