#!/usr/bin/env python3
from __future__ import annotations
import sys

import argparse
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from bs4 import BeautifulSoup
from psycopg.rows import dict_row

from scripts.importers.common import strict_normalize_gtin
from scripts.scrapers.usf.core.db import db_connection
from scripts.scrapers.usf.core.link_registry import (
    insert_raw_shop_scrape,
    mark_detail_scraped,
    mark_detail_ean_found,
)


SHOP_ID = "shop3345"
BASE_URL = "https://3345.nl"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; Vinylofy-USF/1.0; +https://vinylofy.nl)"
)


def clean(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def normalize_price(value: object) -> str | None:
    text = clean(value)
    if not text:
        return None
    text = text.replace("€", "").replace("EUR", "").strip()
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", ".")
    match = re.search(r"([0-9]+(?:\.[0-9]{1,2})?)", text)
    if not match:
        return None
    amount = match.group(1)
    if "." not in amount:
        return f"{amount}.00"
    whole, cents = amount.split(".", 1)
    return f"{whole}.{cents[:2].ljust(2, '0')}"


def normalize_availability(value: object) -> str:
    text = clean(value).lower()
    if not text:
        return "unknown"
    text = text.replace("-", "_").replace(" ", "_")
    aliases = {
        "ja": "in_stock",
        "nee": "out_of_stock",
        "op_voorraad": "in_stock",
        "in_stock": "in_stock",
        "instock": "in_stock",
        "niet_leverbaar": "out_of_stock",
        "tijdelijk_niet_leverbaar": "out_of_stock",
        "(tijdelijk)_niet_leverbaar": "out_of_stock",
        "uitverkocht": "out_of_stock",
        "out_of_stock": "out_of_stock",
        "outofstock": "out_of_stock",
        "pre_order": "preorder",
        "preorder": "preorder",
        "verwacht": "preorder",
    }
    return aliases.get(text, "unknown")


def normalize_ean(value: object) -> str | None:
    if value is None:
        return None
    text = clean(value)
    if re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11:
        digits = "0" + digits
    if len(digits) in (8, 12, 13, 14):
        return digits
    return None


def normalize_product_url(value: object) -> str:
    text = clean(value).split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return text + "/" if text else text


def fetch_detail_queue(
    *,
    limit: int,
    retry_days: int,
) -> list[dict[str, Any]]:
    """Queue only missing EAN/enrichment records, not the full catalog.

    The large-catalog policy is enforced by:
    - using shop_product_links as source of truth for active URLs;
    - prioritising URLs without a raw detail snapshot;
    - retrying successful no-EAN detail attempts at most three times;
    - throttling rechecks through last_detail_scraped_at/retry_days.
    """
    with db_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                with link_rows as (
                    select
                        l.id,
                        l.shop_id,
                        l.source_url,
                        trim(trailing '/' from split_part(l.source_url, '?', 1)) as source_url_norm,
                        l.source_product_id,
                        l.payload,
                        l.first_seen_at,
                        l.last_seen_at,
                        l.last_detail_scraped_at
                    from public.shop_product_links l
                    where l.shop_id = %s
              and l.status = 'active'
              and l.source_url is not null
              and coalesce(l.payload->>'availability', 'unknown') = 'in_stock'
              and coalesce(l.payload->>'is_secondhand', 'false') = 'false'
              and coalesce(
                    l.payload->>'listing_cta_add_to_cart',
                    'false'
                  ) = 'true'
                ),
                latest_raw as (
                    select distinct on (
                        r.shop_id,
                        trim(trailing '/' from split_part(r.source_url, '?', 1))
                    )
                        r.shop_id,
                        trim(trailing '/' from split_part(r.source_url, '?', 1)) as source_url_norm,
                        r.id as raw_scrape_id,
                        r.ean_raw,
                        r.image_url_raw,
                        r.payload as raw_payload,
                        r.scraped_at
                    from public.raw_shop_scrapes r
                    where r.shop_id = %s
                    order by
                        r.shop_id,
                        trim(trailing '/' from split_part(r.source_url, '?', 1)),
                        r.scraped_at desc nulls last,
                        r.id desc
                ),
                raw_attempts as (
                    select
                        r.shop_id,
                        trim(trailing '/' from split_part(r.source_url, '?', 1)) as source_url_norm,
                        count(*) as attempts,
                        count(*) filter (where r.ean_raw is null) as missing_ean_attempts
                    from public.raw_shop_scrapes r
                    where r.shop_id = %s
                    group by
                        r.shop_id,
                        trim(trailing '/' from split_part(r.source_url, '?', 1))
                )
                select
                    l.id,
                    l.shop_id,
                    l.source_url,
                    l.source_product_id,
                    l.payload,
                    l.last_detail_scraped_at,
                    lr.raw_scrape_id,
                    lr.ean_raw as latest_ean_raw,
                    lr.image_url_raw as latest_image_url_raw,
                    lr.raw_payload,
                    coalesce(ra.attempts, 0) as detail_attempts,
                    coalesce(ra.missing_ean_attempts, 0) as missing_ean_attempts
                from link_rows l
                left join latest_raw lr
                  on lr.shop_id = l.shop_id
                 and lr.source_url_norm = l.source_url_norm
                left join raw_attempts ra
                  on ra.shop_id = l.shop_id
                 and ra.source_url_norm = l.source_url_norm
                where
                    (
                        lr.raw_scrape_id is null
                        or (
                            lr.ean_raw is null
                            and coalesce(ra.missing_ean_attempts, 0) < 3
                        )
                        or (
                            lr.ean_raw is not null
                            and (
                                coalesce(lr.image_url_raw, '') = ''
                                or coalesce(lr.raw_payload->>'genre', '') = ''
                                or coalesce(lr.raw_payload->>'label', '') = ''
                            )
                        )
                    )
                    and (
                        l.last_detail_scraped_at is null
                        or l.last_detail_scraped_at < now() - (%s * interval '1 day')
                        or lr.raw_scrape_id is null
                    )
                order by
                    case when lr.raw_scrape_id is null then 0 else 1 end,
                    l.first_seen_at asc nulls last,
                    l.id asc
                limit %s
                """,
                (SHOP_ID, SHOP_ID, SHOP_ID, retry_days, limit),
            )
            return [dict(row) for row in cur.fetchall()]


def get_listing_payload(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload")
    return payload if isinstance(payload, dict) else {}


def get_listing_price(row: dict[str, Any]) -> str | None:
    payload = get_listing_payload(row)
    return normalize_price(payload.get("price"))


def get_listing_availability(row: dict[str, Any]) -> str:
    payload = get_listing_payload(row)
    return normalize_availability(payload.get("availability"))


def product_json_url(source_url: str) -> str:
    url = urlparse(source_url)
    match = re.fullmatch(r"(?:/collections/[a-zA-Z0-9-]+)?/products/([^/]+)/?", url.path)
    if url.scheme != "https" or url.netloc not in {"3345.nl", "www.3345.nl"} or not match:
        raise ValueError("Invalid 3345 product URL")
    handle = unquote(match.group(1))
    if (
        not handle or handle in {".", ".."} or "/" in handle or "\\" in handle
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in handle)
    ):
        raise ValueError("Invalid 3345 product URL")
    return f"{BASE_URL}/products/{quote(handle, safe='-._~')}.js"


def extract_ean(
    response: requests.Response,
    source_url: str,
    listing_payload: dict[str, Any],
) -> str | None:
    expected = urlparse(product_json_url(source_url))
    actual = urlparse(response.url)
    if (
        actual.scheme != expected.scheme
        or actual.netloc.removeprefix("www.") != expected.netloc
        or actual.path != expected.path
    ):
        return None

    return variant_ean(response.json(), source_url, listing_payload)


def variant_ean(product: Any, source_url: str, listing_payload: dict[str, Any]) -> str | None:
    expected = urlparse(product_json_url(source_url))
    handle = expected.path.rsplit("/", 1)[-1].removesuffix(".js")
    if not isinstance(product, dict) or product.get("handle") != handle:
        return None

    selected_ids = set(parse_qs(urlparse(source_url).query, keep_blank_values=True).get("variant", []))
    selected_ids.update(
        str(listing_payload[field])
        for field in ("variant_id", "shopify_variant_id")
        if listing_payload.get(field) not in (None, "")
    )
    if len(selected_ids) > 1 or any(not re.fullmatch(r"[0-9]+", value) for value in selected_ids):
        return None

    variants = product.get("variants")
    if not isinstance(variants, list) or not all(isinstance(variant, dict) for variant in variants):
        return None
    if selected_ids:
        variants = [variant for variant in variants if str(variant.get("id")) in selected_ids]
    if len(variants) != 1 or not re.fullmatch(r"[0-9]+", str(variants[0].get("id", ""))):
        return None

    barcode = str(variants[0].get("barcode") or "").strip()
    return strict_normalize_gtin(barcode) if re.fullmatch(r"[0-9]+", barcode) else None


def extract_image_url(html: str) -> str | None:
    patterns = [
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'"image"\s*:\s*"([^"]+)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, flags=re.IGNORECASE | re.DOTALL)
        if match:
            image_url = match.group(1).replace("\\/", "/")
            if image_url.startswith("//"):
                image_url = "https:" + image_url
            elif image_url.startswith("/"):
                image_url = BASE_URL + image_url
            return image_url
    return None


def extract_detail_text_lines(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [
        clean(line)
        for line in soup.get_text("\n", strip=True).splitlines()
        if clean(line)
    ]


def extract_detail_metadata(html: str) -> dict[str, str | None]:
    lines = extract_detail_text_lines(html)
    metadata: dict[str, str | None] = {
        "genre": None,
        "label": None,
        "format": None,
        "release_date": None,
        "detail_product_id": None,
    }

    for index, line in enumerate(lines):
        if line.lower() == "release" and index + 1 < len(lines):
            metadata["release_date"] = clean(lines[index + 1])
            continue
        if re.fullmatch(r"\d{2}-\d{2}-\d{4}", line):
            metadata["release_date"] = line
            continue

    # Best-effort extraction from the canonical detail block around the barcode.
    # The detail page sequence is typically: artist, title, genre, label, format,
    # barcode, "Release", release_date, internal_product_id, price, availability.
    ean_positions = [
        index
        for index, line in enumerate(lines)
        if normalize_ean(line) and len(re.sub(r"\D", "", line)) >= 12
    ]
    if ean_positions:
        pos = ean_positions[0]
        if pos >= 1:
            metadata["format"] = lines[pos - 1]
        if pos >= 2:
            metadata["label"] = lines[pos - 2]
        if pos >= 3:
            metadata["genre"] = lines[pos - 3]
        for candidate in lines[pos + 1 : pos + 5]:
            if re.fullmatch(r"\d{6,9}", candidate):
                metadata["detail_product_id"] = candidate
                break

    return metadata


def build_title_raw(listing_payload: dict[str, Any], html: str) -> str | None:
    artist = clean(listing_payload.get("artist"))
    title = clean(listing_payload.get("title"))
    if artist and title:
        return f"{artist} | {title}"

    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    detail_title = clean(h1.get_text(" ", strip=True)) if h1 else ""
    if detail_title:
        return detail_title
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch 3345 detail pages into raw_shop_scrapes."
    )
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--sleep", type=float, default=0.50)
    parser.add_argument("--retry-days", type=int, default=30)
    parser.add_argument("--write", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()

    if args.limit < 1:
        raise SystemExit("[ERROR] --limit moet minimaal 1 zijn.")
    if args.sleep < 0:
        raise SystemExit("[ERROR] --sleep mag niet negatief zijn.")
    if args.retry_days < 1:
        raise SystemExit("[ERROR] --retry-days moet minimaal 1 zijn.")

    links = fetch_detail_queue(limit=args.limit, retry_days=args.retry_days)
    print(
        "[DETAIL]",
        {
            "shop": SHOP_ID,
            "queued": len(links),
            "write": args.write,
            "retry_days": args.retry_days,
        },
        flush=True,
    )

    if not links:
        return 0

    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_USER_AGENT})

    stored = 0
    skipped = 0
    fetched = 0
    ean_hits = 0
    errors = 0

    for index, link in enumerate(links, start=1):
        source_url = normalize_product_url(link["source_url"])
        listing_payload = get_listing_payload(link)

        print(
            "[DETAIL]",
            {
                "index": index,
                "total": len(links),
                "url": source_url,
                "attempts": link.get("detail_attempts"),
            },
            flush=True,
        )

        try:
            response = session.get(source_url, timeout=30)
        except requests.RequestException as exc:
            skipped += 1
            errors += 1
            print("[DETAIL][WARN] request failed", {"url": source_url, "error": str(exc)}, flush=True)
            continue

        if response.status_code in {403, 429}:
            errors += 1
            print("[DETAIL][WARN] blocked, stopping safely.", flush=True)
            break

        if response.status_code in (404, 410):
            print(
                "[DETAIL][SKIP] dead link",
                {"status": response.status_code, "url": source_url},
                flush=True,
            )
            if args.write:
                mark_detail_scraped(link["id"])
            skipped += 1
            continue

        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            skipped += 1
            errors += 1
            print("[DETAIL][WARN] HTTP error", {"url": source_url, "error": str(exc)}, flush=True)
            continue

        html = response.text
        try:
            catalogue = session.get(product_json_url(source_url), timeout=30)
            catalogue.raise_for_status()
            ean_raw = extract_ean(catalogue, link["source_url"], listing_payload)
        except requests.HTTPError as exc:
            errors += 1
            if exc.response is not None and exc.response.status_code in {403, 429}:
                print("[DETAIL][WARN] catalogue blocked, stopping safely.", flush=True)
                break
            skipped += 1
            continue
        except (requests.RequestException, ValueError):
            errors += 1
            skipped += 1
            continue
        fetched += 1
        ean_hits += bool(ean_raw)
        metadata = extract_detail_metadata(html)
        image_url_raw = extract_image_url(html)
        title_raw = build_title_raw(listing_payload, html)
        price_raw = get_listing_price(link)
        availability_raw = get_listing_availability(link)

        if availability_raw != "in_stock":
            print(
                "[DETAIL][SKIP] listing is no longer publishable",
                {
                    "url": source_url,
                    "availability": availability_raw,
                },
                flush=True,
            )
            if args.write:
                mark_detail_scraped(link["id"])
            skipped += 1
            continue
        source_product_id = (
            clean(metadata.get("detail_product_id"))
            or clean(link.get("source_product_id"))
            or urlparse(source_url).path.strip("/").split("/")[-1]
        )

        if not args.write:
            print("[DETAIL-PARSED]", {"url": source_url, "ean": ean_raw}, flush=True)
            time.sleep(args.sleep)
            continue

        # Only enrichment is permitted here. stock_shop3345 remains the sole
        # price/availability authority; null price prevents staging as an offer.
        raw_id = insert_raw_shop_scrape(
            run_id=None,
            shop_id=SHOP_ID,
            source_url=source_url,
            source_product_id=source_product_id,
            title_raw=title_raw,
            ean_raw=ean_raw,
            price_raw=None,
            availability_raw=None,
            image_url_raw=image_url_raw,
            payload={
                "source": "detail_shop3345",
                "scraped_at": datetime.now(timezone.utc).isoformat(),
                "html_length": len(html),
                "status_code": response.status_code,
                "detail_price_policy": "metadata_only_stock_shop3345_is_inventory_authority",
                "listing_payload": listing_payload,
                "genre": metadata.get("genre"),
                "label": metadata.get("label"),
                "format": metadata.get("format") or listing_payload.get("format"),
                "release_date": metadata.get("release_date"),
                "detail_product_id": metadata.get("detail_product_id"),
            },
        )
        if ean_raw:
            mark_detail_ean_found(link["id"], ean_raw)
        else:
            mark_detail_scraped(link["id"])
        stored += 1

        print(
            "[DETAIL] stored",
            {
                "raw_id": raw_id,
                "ean": ean_raw,
                "price_from_listing": price_raw,
                "availability_from_listing": availability_raw,
            },
            flush=True,
        )

        time.sleep(args.sleep)

    print(
        "[DETAIL] done",
        {"stored": stored, "skipped": skipped, "fetched": fetched, "ean_hits": ean_hits, "errors": errors, "write": args.write},
        flush=True,
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
