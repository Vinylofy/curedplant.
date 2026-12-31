"""Run a Cured Plant-owned Shopify scraper for an approved onboarded shop.

The onboarding ledger is evidence only.  This worker deliberately contains no
Patient Seed imports: it uses the reviewed domain, route and currency from the
small Cured Plant config and the common Cured Plant import contract.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, request, robotparser
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import psycopg

from scripts.importers.common import (
    CanonicalRecord,
    ImportConfig,
    infer_artist_title,
    parse_price,
    strict_normalize_gtin,
    normalize_text,
    run_import,
)
from scripts.workers.shipping_verification import verify_shipping
from scripts.monitoring.recovery_evidence import retry_evidence, transient_source_reason

AGENT = "CuredPlant-Catalog/1.0 (+https://www.vinylofy.com)"
CAP = 2_000_000
CATALOG_PAGE_SIZE = 250
MAX_CATALOG_PAGES = 200
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "onboarded-shops.json"
FIELDS = (
    "product_id", "handle", "variant_id", "product_url", "ean", "artist", "title",
    "price", "currency", "availability", "format", "image_url", "scraped_at",
)
EXCLUDE = re.compile(r"\b(?:used|pre[- ]?owned|second[- ]?hand|cd|compact disc|cassette|digital|mp3|download)\b", re.I)
VINYL = re.compile(r"(?:\b(?:vinyl|lp|ep|record)\b|\b(?:7|10|12)\s*(?:[\"”']|in(?:ch(?:es)?)?\b))", re.I)
NON_VINYL_TYPES = re.compile(r"(?:print(?:ed)? music|sheet music|books?|instruments?|musical instruments?|hand percussion|wireless mic systems?)", re.I)


class SourceBlocked(RuntimeError):
    pass


def load_shop(key: str) -> dict:
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    for shop in data.get("shops", []):
        if shop.get("key") == key:
            if shop.get("disabled_reason"):
                raise SourceBlocked(f"Shop disabled: {shop['disabled_reason']}")
            return shop
    raise SystemExit(f"Unknown onboarded shop: {key}")


def extract_currency(body: bytes) -> str | None:
    for match in re.finditer(rb"Shopify\.currency\s*=\s*(\{[^}]{0,300}\})", body):
        try:
            value = json.loads(match.group(1))
        except (TypeError, ValueError):
            continue
        active = value.get("active") if isinstance(value, dict) else None
        if isinstance(active, str) and re.fullmatch(r"[A-Z]{3}", active):
            return active
    return None


class Source:
    def __init__(self, shop: dict):
        self.shop = shop
        self.origin = f"https://{shop['domain']}"
        self.last_request = 0.0
        self.delay = 1.0
        self.rules = robotparser.RobotFileParser()
        robots = self.get(self.origin + "/robots.txt", check_robots=False)
        self.rules.parse(robots.decode("utf-8-sig", "replace").splitlines())
        crawl_delay = self.rules.crawl_delay(AGENT) or 0
        self.delay = max(self.delay, float(crawl_delay))

    def get(self, url: str, *, check_robots: bool = True) -> bytes:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != self.shop["domain"]:
            raise SourceBlocked(f"out-of-scope URL: {url}")
        # Shopify handles may contain non-ASCII characters. Preserve already
        # encoded path bytes while encoding Unicode before urllib opens it.
        url = urlunsplit((parts.scheme, parts.netloc,
                          quote(parts.path, safe="/%:@!$&'()*+,;=-._~"),
                          parts.query, parts.fragment))
        if check_robots and not self.rules.can_fetch(AGENT, url):
            raise SourceBlocked(f"robots.txt disallows: {url}")
        for attempt in range(2):
            time.sleep(max(0.0, self.last_request + self.delay - time.monotonic()))
            self.last_request = time.monotonic()
            try:
                req = request.Request(url, headers={"User-Agent": AGENT, "Accept": "application/json,text/html"})
                with request.urlopen(req, timeout=20) as response:
                    body = response.read(CAP + 1)
                break
            except error.HTTPError as exc:
                if attempt == 0 and exc.code in (500, 502, 503, 504):
                    time.sleep(2)
                    continue
                raise SourceBlocked(f"HTTP {exc.code}: {url}") from exc
            except (OSError, ValueError) as exc:
                raise SourceBlocked(f"{type(exc).__name__}: {url}") from exc
        if len(body) > CAP:
            raise SourceBlocked(f"response exceeds bound: {url}")
        return body

    def json(self, url: str) -> dict:
        try:
            payload = json.loads(self.get(url))
        except (TypeError, ValueError) as exc:
            raise SourceBlocked(f"response is not JSON: {url}") from exc
        if not isinstance(payload, dict):
            raise SourceBlocked(f"response is not an object: {url}")
        return payload


def is_new_vinyl(product: dict, variant: dict) -> bool:
    # A book or instrument can also have a 7/10/12-inch dimension.
    if NON_VINYL_TYPES.fullmatch(str(product.get("product_type") or "").strip()):
        return False
    text = " ".join(str(product.get(k) or "") for k in ("title", "product_type", "tags"))
    text += " " + str(variant.get("title") or "")
    return not EXCLUDE.search(text) and bool(VINYL.search(text))


def first_price(variant: dict) -> float | None:
    for field in ("price", "presentment_prices"):
        value = variant.get(field)
        if isinstance(value, list) and value:
            value = value[0].get("price") if isinstance(value[0], dict) else None
        price = parse_price(value)
        if price is not None and price > 0:
            return price
    return None


def variant_barcode(variant: dict) -> str | None:
    for value in (variant.get("barcode"), variant.get("ean"), variant.get("gtin")):
        ean = strict_normalize_gtin(value)
        if ean:
            return ean
    return None


def catalog_page_url(route: str, page: int, page_size: int = CATALOG_PAGE_SIZE) -> str:
    """Return a bounded Shopify catalog page without trusting config pagination."""
    parts = urlsplit(route)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in {"limit", "page"}]
    query.extend((("limit", str(page_size)), ("page", str(page))))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def variant_source_url(origin: str, handle: str, variant_id: object | None) -> str:
    """Use a stable variant URL as the queue key without changing the route."""
    url = f"{origin}/products/{handle}"
    return f"{url}?variant={variant_id}" if variant_id not in (None, "") else url


def catalogue_rows(shop: dict, source: Source, mode: str, detail_limit: int,
                   row_limit: int | None, stored_ean_lookup=None) -> tuple[list[dict], dict, dict]:
    homepage = source.get(source.origin + "/")
    homepage_currency = extract_currency(homepage)
    if homepage_currency != shop["currency"]:
        raise SourceBlocked(f"live currency {homepage_currency or 'unknown'} != configured {shop['currency']}")
    shipping = verify_shipping(source.origin + "/", homepage, source.get,
                               can_fetch=lambda url: source.rules.can_fetch(AGENT, url))
    if shipping["status"] != "confirmed":
        raise SourceBlocked("no explicit public shipping destination found")
    detail_fetched = 0
    rows: list[dict] = []
    seen_variants: set[tuple[str, str]] = set()
    seen_eans: set[str] = set()
    pages_scanned = 0
    products_seen = 0
    variants_seen = 0
    vinyl_candidates = 0
    missing_ean_candidates = 0
    observed = datetime.now(timezone.utc).isoformat()
    page_size = int(shop.get("catalog_page_size", CATALOG_PAGE_SIZE))
    if not 1 <= page_size <= CATALOG_PAGE_SIZE:
        raise ValueError("Invalid shop catalog page size")
    for page in range(1, MAX_CATALOG_PAGES + 1):
        payload = source.json(catalog_page_url(shop["catalog_route"], page, page_size))
        products = payload.get("products")
        if not isinstance(products, list):
            raise SourceBlocked("catalog response has no products list")
        pages_scanned += 1
        products_seen += len(products)
        if not products:
            break
        page_candidates = []
        for product in products:
            if not isinstance(product, dict):
                continue
            handle = normalize_text(product.get("handle"))
            variants = product.get("variants")
            if not handle or not isinstance(variants, list):
                continue
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                variants_seen += 1
                variant_key = (str(product.get("id") or handle), str(variant.get("id") or ""))
                if variant_key in seen_variants:
                    continue
                seen_variants.add(variant_key)
                if not is_new_vinyl(product, variant):
                    continue
                vinyl_candidates += 1
                page_candidates.append((product, variant, handle))

        stored_eans = {}
        if stored_ean_lookup and page_candidates:
            stored_eans = stored_ean_lookup(
                [variant_source_url(source.origin, handle, variant.get("id"))
                 for _, variant, handle in page_candidates]
            )

        for product, variant, handle in page_candidates:
            barcode = variant_barcode(variant)
            product_url = variant_source_url(source.origin, handle, variant.get("id"))
            if not barcode and stored_eans:
                barcode = stored_eans.get(product_url)
            # Price runs must never reopen detail pages. Missing EANs belong
            # to the EAN queue, which records a durable per-URL result.
            if not barcode and mode == "price":
                missing_ean_candidates += 1
                continue
            if not barcode and detail_fetched < detail_limit:
                detail_fetched += 1
                try:
                    detail = source.json(f"{source.origin}/products/{handle}.js")
                    for candidate in detail.get("variants", []):
                        if str(candidate.get("id")) == str(variant.get("id")):
                            barcode = variant_barcode(candidate)
                            break
                except SourceBlocked:
                    # A blocked detail endpoint must not turn a good listing into
                    # an endless retry loop; the row is rejected by the importer.
                    pass
            # The import contract requires a usable EAN.  Do not count a
            # visually valid listing toward the requested limit when it cannot
            # be written, and keep scanning later catalog pages for usable rows.
            if not barcode or barcode in seen_eans:
                continue
            # Shopify's vendor is often the label, not the artist. Prefer an
            # explicit artist field or a title split; use vendor only when the
            # source gives us no artist/title split at all.
            artist, title = infer_artist_title(product.get("artist"), product.get("title"))
            if not artist:
                artist, title = infer_artist_title(product.get("vendor"), title)
            price = first_price(variant)
            if not title or (mode == "price" and price is None):
                continue
            image = product.get("images")
            image_url = image[0].get("src") if isinstance(image, list) and image and isinstance(image[0], dict) else (image[0] if isinstance(image, list) and image else None)
            available = variant.get("available", product.get("available"))
            availability = "in_stock" if available is True else "out_of_stock" if available is False else "unknown"
            seen_eans.add(barcode)
            rows.append({
                "product_id": product.get("id"),
                "handle": handle,
                "variant_id": variant.get("id"),
                "product_url": product_url,
                "ean": barcode,
                "artist": artist,
                "title": title,
                # EAN mode deliberately permits a missing price.  Its import
                # writes product identity only; the price worker supplies the
                # price later when a valid offer is available.
                "price": price if price is not None else "",
                "currency": shop["currency"],
                "availability": availability,
                "format": product.get("product_type") or variant.get("title") or "LP",
                "image_url": image_url,
                "scraped_at": observed,
            })
            if row_limit is not None and len(rows) >= row_limit:
                break
        if row_limit is not None and len(rows) >= row_limit:
            break
        if (row_limit is not None and len(rows) >= row_limit) or len(products) < page_size:
            break
    else:
        raise SourceBlocked(f"catalog page safety limit reached ({MAX_CATALOG_PAGES}); scan incomplete")
    scan = {"pages_scanned": pages_scanned, "products_seen": products_seen,
            "variants_seen": variants_seen, "rows_returned": len(rows),
            "vinyl_candidates": vinyl_candidates, "missing_ean_candidates": missing_ean_candidates,
            "detail_pages_fetched": detail_fetched}
    return rows, shipping, scan


def mapper(config: ImportConfig, *, allow_missing_price: bool = False):
    def map_row(row: dict, line: int):
        ean = strict_normalize_gtin(row.get("ean"))
        if not ean:
            return None, "missing_or_invalid_ean"
        price = parse_price(row.get("price"))
        url = normalize_text(row.get("product_url"))
        artist, title = infer_artist_title(row.get("artist"), row.get("title"))
        if not url:
            return None, "missing_url"
        if not allow_missing_price and (price is None or price <= 0):
            return None, "invalid_price"
        if not title:
            return None, "missing_title"
        availability = normalize_text(row.get("availability")).lower()
        if availability not in {"in_stock", "out_of_stock", "preorder", "unknown"}:
            availability = "unknown"
        return CanonicalRecord(
            source_row_number=line, shop_name=config.shop_name, shop_domain=config.shop_domain,
            shop_country=config.shop_country, ean=ean, artist=artist, title=title,
            format_label=normalize_text(row.get("format")) or "LP", cover_url=None,
            product_url=url, price=price if price is not None else 0.0,
            currency=config.currency, availability=availability,
            captured_at=datetime.fromisoformat(row["scraped_at"]).astimezone(timezone.utc),
            product_handle=normalize_text(row.get("handle")) or None, detail_status="ok",
            is_secondhand=False, raw=row, cover_candidate_url=normalize_text(row.get("image_url")) or None,
            cover_candidate_source_type="shop_detail_image" if normalize_text(row.get("image_url")) else None,
            cover_candidate_page_url=url if normalize_text(row.get("image_url")) else None,
        ), None
    return map_row


def write_shipping_destinations(shop: dict, shipping: dict) -> int:
    """Persist only explicitly confirmed destinations after a successful import."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is required to persist shipping evidence")
    with psycopg.connect(dsn, prepare_threshold=None) as connection:
        shop_row = connection.execute(
            "select id from public.shops where domain=%s", (shop["domain"],)
        ).fetchone()
        if shop_row is None:
            raise RuntimeError(f"Shop missing after import: {shop['domain']}")
        verified_at = datetime.now(timezone.utc)
        count = 0
        for country, details in shipping.get("destinations", {}).items():
            note = json.dumps({"evidence": details, "policy_sources": shipping.get("sources", [])},
                              ensure_ascii=False, separators=(",", ":"))
            connection.execute(
                """
                insert into public.shop_shipping_destinations
                    (shop_id,country_code,status,source_url,verified_at,note)
                values (%s,%s,'confirmed',%s,%s,%s)
                on conflict (shop_id,country_code) do update set
                    status=excluded.status, source_url=excluded.source_url,
                    verified_at=excluded.verified_at, note=excluded.note
                where public.shop_shipping_destinations.status in ('unknown','confirmed')
                """,
                (shop_row[0], country, details.get("source_url"), verified_at, note),
            )
            count += 1
    return count


def import_with_deadlock_retry(config, csv_path, mapper_fn, *, skip_prices, rejects_path, summary_path):
    """Retry only PostgreSQL deadlocks, which abort the entire transaction."""
    for attempt in range(3):
        try:
            return run_import(config, str(csv_path), mapper_fn, dry_run=False,
                              skip_prices=skip_prices, rejects_path=str(rejects_path),
                              summary_path=str(summary_path))
        except psycopg.errors.DeadlockDetected:
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", required=True, help="key from config/onboarded-shops.json")
    parser.add_argument("--mode", choices=("price", "ean"), default="price")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--detail-limit", type=int, default=25)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("output/onboarded"))
    args = parser.parse_args()
    if args.limit < 0 or args.detail_limit < 0:
        parser.error("limit cannot be negative and detail-limit cannot be negative")
    if args.mode == "ean" and args.limit < 1:
        parser.error("EAN limit must be positive")
    shop = load_shop(args.shop)
    if args.write and not shop.get("country"):
        raise SystemExit("origin country is unconfirmed; production write is blocked")
    config = ImportConfig(shop_name=shop["name"], shop_domain=shop["domain"],
                          shop_country=shop["country"], currency=shop["currency"])
    args.output.mkdir(parents=True, exist_ok=True)
    csv_path = args.output / f"{args.shop}-{args.mode}.csv"
    try:
        detail_limit = max(args.detail_limit, args.limit) if args.mode == "ean" else args.detail_limit
        row_limit = None if args.limit == 0 else args.limit
        stored_ean_lookup = None
        if args.mode == "price" and os.environ.get("DATABASE_URL"):
            from scripts.workers.ean_queue import EanQueue
            queue = EanQueue()
            stored_ean_lookup = lambda urls: queue.stored_eans(args.shop, urls)
        rows, shipping, scan = catalogue_rows(
            shop, Source(shop), args.mode, detail_limit, row_limit,
            stored_ean_lookup=stored_ean_lookup,
        )
    except SourceBlocked as exc:
        # This failure happened before the import started, so a bounded retry
        # cannot repeat an uncertain database commit.
        failure = {"shop": shop["key"], "domain": shop["domain"], "mode": args.mode,
                   "write": args.write, "recovery": retry_evidence(
                       "source_before_import", [transient_source_reason(str(exc))])}
        (args.output / f"{args.shop}-{args.mode}.json").write_text(
            json.dumps(failure, indent=2) + "\n", encoding="utf-8")
        print(f"{shop['domain']}: deferred: {exc}")
        raise SystemExit(2) from exc
    if args.limit:
        rows = rows[: args.limit]
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    summary = {"shop": shop["key"], "domain": shop["domain"], "mode": args.mode,
               "rows": len(rows), "rows_with_ean": sum(bool(row["ean"]) for row in rows),
               "write": args.write, "csv": str(csv_path), "shipping": shipping, "scan": scan}
    (args.output / f"{args.shop}-{args.mode}.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    if not rows:
        raise SystemExit("No usable records found; shop requires review")
    if args.write:
        # PostgreSQL deadlocks abort the transaction. Retry only that specific
        # error, with a small bound; never retry an uncertain commit or network
        # failure where duplicate history could otherwise be created.
        import_with_deadlock_retry(config, csv_path, mapper(config, allow_missing_price=args.mode == "ean"),
                                   skip_prices=args.mode == "ean",
                                   rejects_path=args.output / f"{args.shop}-rejects.csv",
                                   summary_path=args.output / f"{args.shop}-import-summary.json")
        if args.mode == "price":
            persisted = write_shipping_destinations(shop, shipping)
            print(f"Persisted {persisted} confirmed shipping destinations")


if __name__ == "__main__":
    main()
