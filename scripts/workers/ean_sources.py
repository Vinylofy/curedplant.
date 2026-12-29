"""Shop-specific discovery and detail parsers reused by the daily EAN lane.

No native pipeline main(), importer, listing-price sync or delisting function
is called here. Listing pages only supply the queue; detail results are metadata.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import hashlib
import importlib
import re
import time
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from scripts.importers.common import strict_normalize_gtin
from scripts.scrapers.usf.core.site_transport import get_with_browser

BLOCKED = {"northendhaarlem", "soundsvenlo"}
LEGACY = {"atthemovies", "bestkeptrecords", "blackvinyl", "getbackmusic", "rockinoutrecords",
          "topnotch", "vinyleers", "vinylfreaks", "viprecords", "suburban", "recordsonvinyl", "platomania"}
REVIEWED = {"cdhal", "colouredvinyl", "dgmoutlet", "everythingjazz", "fiftiesstore",
            "myrecordstore", "shop3345", "soundshaarlem", "discords", "basvinyl",
            "velveteindhoven", "velvetbreda", "velvetdonner"}
GREEN = tuple(sorted(LEGACY | REVIEWED | {"bobsvinyl", "platenzaak", "sounds", "variaworld", "imusic", "jpc"}))
PILOT = {"musiconvinyl", "goldsoundz"}  # Gold Soundz remains gated by its workflow until a live pilot passes.
SHOPIFY_PRODUCTS_JSON_MAX_PAGES = 250
TRANSIENT_RETRY_SHOPS = {"cdhal", "dgmoutlet", "jpc", "viprecords", "velvetdonner"}


def module(name):
    return importlib.import_module("scripts.scrapers." + name)


def link_row(link):
    if is_dataclass(link):
        return {"source_url": link.source_url, "source_product_id": link.source_product_id,
                "payload": link.payload}
    url = link.get("product_url") or link.get("url")
    return {"source_url": url, "source_product_id": str(link.get("product_id") or "") or None,
            "payload": dict(link)}


class EanSource:
    def __init__(self, shop, *, sleeper=time.sleep):
        if shop not in set(GREEN) | PILOT:
            raise ValueError(f"Shop is not approved for daily EAN collection: {shop}")
        self.shop, self.sleeper, self.last_request = shop, sleeper, None
        self.events = []
        self.basvinyl_category_ids = None
        self.session = self._session()

    def _session(self):
        if self.shop == "basvinyl":
            return module("basvinyl").make_session()
        if self.shop == "goldsoundz":
            return module("goldsoundz").make_session()
        if self.shop == "velveteindhoven":
            return module("velveteindhoven").make_session()
        if self.shop in {"velvetbreda", "velvetdonner"}:
            return module("velvet_lpos").make_session(self.shop)
        if self.shop == "musiconvinyl":
            return module("musiconvinyl").make_session()
        if self.shop == "bobsvinyl":
            return module("bobsvinyl").make_detail_session()
        if self.shop == "platenzaak":
            return module("legacy.platenzaak_legacy").build_session()
        if self.shop in {"imusic", "jpc"}:
            return module(f"usf.jobs.detail_{self.shop}").build_session()
        if self.shop in LEGACY - {"platomania", "recordsonvinyl"}:
            native = module(self.shop)
            for name in ("make_session", "build_session"):
                if hasattr(native, name):
                    return getattr(native, name)()
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                                "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8"})
        if self.shop in {"rockinoutrecords", "vinylfreaks"}:
            # Keep the explicit identity used by the native HTTP workers.
            session.headers["User-Agent"] = {"rockinoutrecords": "Vinylofy-RockinOut-Pilot/1.0",
                                             "vinylfreaks": "Vinylofy-VinylFreaks/1.0"}[self.shop]
        return session

    def get(self, url):
        if self.shop == "velveteindhoven" and not hasattr(self, "velveteindhoven_robots"):
            source = module("velveteindhoven")
            robots = self.session.get(source.BASE_URL + "/robots.txt", timeout=(10, 30), allow_redirects=False)
            robots.raise_for_status()
            self.velveteindhoven_robots = robots.text
            self.events.append({"url": robots.url, "status": robots.status_code,
                                "sha256": hashlib.sha256(robots.content).hexdigest()})
            self.last_request = time.monotonic()
        if self.shop == "velveteindhoven":
            source = module("velveteindhoven")
            source.safe_url(url)
            if not source.url_allowed(self.velveteindhoven_robots, url):
                raise RuntimeError("robots.txt disallows " + url)
        if self.shop in {"velvetbreda", "velvetdonner"}:
            source = module("velvet_lpos")
            cfg = source.config(self.shop)
            if not hasattr(self, "velvet_robots"):
                robots = self.session.get(cfg["base_url"] + "/robots.txt", timeout=(10, 30), allow_redirects=False)
                robots.raise_for_status()
                self.velvet_robots = robots.text
                self.events.append({"url": robots.url, "status": robots.status_code,
                                    "sha256": hashlib.sha256(robots.content).hexdigest()})
                self.last_request = time.monotonic()
            source.safe_url(self.shop, url)
            if not source.url_allowed(self.shop, self.velvet_robots, url):
                raise RuntimeError("robots.txt disallows " + url)
        if self.last_request is not None:
            delay = (3.0 if self.shop in {"velveteindhoven", "velvetbreda", "velvetdonner"}
                     else 30.0 if self.shop == 'musiconvinyl' and '/products.json?' in url
                     else 3.0 if self.shop == 'musiconvinyl' else 2.0 if self.shop == "cdhal"
                     else 0.25 if self.shop == "discords" else 1.0)
            remaining = delay - (time.monotonic() - self.last_request)
            if remaining > 0:
                self.sleeper(remaining)
        # A few observed sources intermittently time out, close the connection,
        # or return a 5xx for the catalogue/detail request. Retry only these
        # known cases, with a small bounded backoff; never retry 404/410 or
        # rate limits, and do not increase traffic for every EAN source.
        attempts = 3 if self.shop in TRANSIENT_RETRY_SHOPS else 1
        response = None
        for attempt in range(attempts):
            self.last_request = time.monotonic()
            try:
                # Retain CDHal's already verified ordinary rendering/429 policy.
                if self.shop == "musiconvinyl" and urlparse(url).path.startswith("/products/"):
                    # Match the native worker: detail responses must not inherit catalog
                    # cookies/context. A controlled hosted-runner comparison reproduced
                    # false 404s with the generic shared session, but not this profile.
                    with self._session() as detail_session:
                        response = detail_session.get(url, timeout=(10, 30))
                else:
                    response = get_with_browser(self.session, url, timeout=(10, 30)) if self.shop == "cdhal" else self.session.get(url, timeout=(10, 30))
            except (requests.Timeout, requests.ConnectionError) as exc:
                self.events.append({"url": url, "attempt": attempt + 1,
                                    "error": type(exc).__name__})
                if attempt + 1 >= attempts:
                    raise
                self.sleeper(5 * (2 ** attempt))
                continue
            if response.status_code not in {500, 502, 503, 504} or attempt + 1 >= attempts:
                break
            self.events.append({"url": url, "attempt": attempt + 1,
                                "status": response.status_code, "retry": "transient_server_error"})
            self.sleeper(5 * (2 ** attempt))
        if self.shop == "cdhal" and response.status_code == 429:
            self.events.append({"url": url, "status": 429, "retry": "native bounded Retry-After policy"})
            response = module("usf.jobs.detail_cdhal").request_detail_page(self.session, url, max_attempts=2)
        self.events.append({"url": url, "status": response.status_code,
                            "sha256": hashlib.sha256(response.content).hexdigest()})
        if self.shop in {"velvetbreda", "velvetdonner"}:
            source = module("velvet_lpos")
            source.safe_url(self.shop, response.url)
            if not source.url_allowed(self.shop, self.velvet_robots, response.url):
                raise RuntimeError("robots.txt disallows redirected URL " + response.url)
        response.raise_for_status()
        return response

    def post(self, url, *, data, headers):
        if self.shop == "velveteindhoven":
            source = module("velveteindhoven")
            source.safe_url(url)
            if not hasattr(self, "velveteindhoven_robots"):
                raise RuntimeError("Fetch robots.txt before a Velvet Eindhoven POST")
            if not source.url_allowed(self.velveteindhoven_robots, url):
                raise RuntimeError("robots.txt disallows " + url)
        if self.shop in {"velvetbreda", "velvetdonner"}:
            source = module("velvet_lpos")
            cfg = source.config(self.shop)
            source.safe_url(self.shop, url)
            if not hasattr(self, "velvet_robots"):
                raise RuntimeError("Fetch robots.txt before a Velvet listing POST")
            if not source.url_allowed(self.shop, self.velvet_robots, url):
                raise RuntimeError("robots.txt disallows " + url)
        attempts = 3 if self.shop == "velvetdonner" else 1
        response = None
        for attempt in range(attempts):
            if self.last_request is not None:
                remaining = 3.0 - (time.monotonic() - self.last_request)
                if remaining > 0:
                    self.sleeper(remaining)
            self.last_request = time.monotonic()
            try:
                response = self.session.post(url, data=data, headers=headers,
                    timeout=(10, 30), allow_redirects=False)
            except (requests.Timeout, requests.ConnectionError) as exc:
                self.events.append({"url": url, "method": "POST", "attempt": attempt + 1,
                                    "error": type(exc).__name__})
                if attempt + 1 >= attempts:
                    raise
                self.sleeper(2 ** attempt)
                continue
            if response.status_code not in {502, 503, 504} or attempt + 1 >= attempts:
                break
            self.events.append({"url": url, "method": "POST", "attempt": attempt + 1,
                                "status": response.status_code, "retry": "transient_server_error"})
            self.sleeper(2 ** attempt)
        self.events.append({"url": url, "status": response.status_code,
                            "sha256": hashlib.sha256(response.content).hexdigest(), "method": "POST"})
        if self.shop in {"velvetbreda", "velvetdonner"} and response.status_code != 200:
            raise RuntimeError(f"Velvet listing POST returned unexpected HTTP {response.status_code}")
        response.raise_for_status()
        return response

    def close(self):
        self.session.close()

    def terminal(self, cursor):
        counts = {"soundshaarlem": lambda: len(module("usf.jobs.refresh_soundshaarlem_listing_prices").SEED_URLS),
                  "sounds": lambda: 2,
                  "variaworld": lambda: len(module("usf.jobs.refresh_variaworld_listing_prices").SEEDS),
                  "platomania": lambda: len(module("legacy.platomania_legacy").SEED_URLS),
                  "velvetbreda": lambda: len(module("velvet_lpos").config("velvetbreda")["catalog_paths"]),
                  "velvetdonner": lambda: len(module("velvet_lpos").config("velvetdonner")["catalog_paths"])}
        seed = cursor.get("seed", 0) + 1
        if seed >= counts.get(self.shop, lambda: 1)():
            return {"page": 1, "seed": 0, "exhausted": True}
        return {"page": 1, "seed": seed}

    def catalog(self, cursor):
        """Return rows and next cursor; never fetch product detail during discovery."""
        page, seed = cursor.get("page", 1), cursor.get("seed", 0)
        shop, now = self.shop, datetime.now(timezone.utc)
        next_cursor = {"page": page + 1, "seed": seed}
        rows, seeds = [], 1
        if shop in {"imusic", "jpc"}:
            # Their large exposure queues are supplied by the existing source
            # discovery jobs. Do not replace those with an unbounded search crawl.
            return [], {**cursor, "registry_only": True}
        if shop == 'musiconvinyl':
            native = module('musiconvinyl')
            url = f'{native.BASE_URL}/products.json?limit=100&page={page}'
            products = self.get(url).json()['products']
            for product in products:
                # Source-proven type; no CD/merch/title-only inference.
                if str(product.get('product_type', '')).strip().casefold() != 'vinyl':
                    continue
                tags = str(product.get('tags', ''))
                if re.search(r'\b(?:used|second[ -]?hand|tweedehands)\b', tags, re.I):
                    continue
                record = native.product_to_record(product, collection='all-products')
                row = link_row(record)
                row['payload']['format'] = 'Vinyl'
                rows.append(row)
            if products and not rows:
                return [], next_cursor
            signature = hashlib.sha256('\n'.join(sorted({row['source_url'] for row in rows})).encode()).hexdigest()
            if not products or signature == cursor.get('signature'):
                return [], {'page': 1, 'seed': 0, 'exhausted': True}
            return rows, {**next_cursor, 'signature': signature}
        elif shop == "fiftiesstore":
            source = module("usf.jobs.refresh_fiftiesstore_listing_prices")
            products = source.fetch_batch((page - 1) * 100, 100).get("product_data", [])
            rows = [{"source_url": source.normalize_url(p["url"]), "payload": {
                "title": p.get("name"), "ean": source.ean_from_sku(p.get("sku")),
                "sku": p.get("sku"), "price": source.price(p.get("price"))}} for p in products]
            if not products:
                next_cursor["exhausted"] = True
            return rows, next_cursor
        if shop == "everythingjazz":
            source = module("usf.jobs.refresh_everythingjazz_listing_prices")
            url = source.listing_url_for_page(page, 100)
            products = self.get(url).json().get("products", [])
            rows = [link_row(link) for p in products if (link := source.parse_product(p, page=page, seen_at=now)[0])]
            if products and not rows:
                return [], next_cursor
        elif shop == "discords":
            source = module("discords")
            # Shopify's legacy products.json pagination exposes at most 25,000
            # records (250 pages at 100/page). Page 251 returns HTTP 400; mark
            # the known source boundary instead of failing every later run.
            if page > SHOPIFY_PRODUCTS_JSON_MAX_PAGES:
                return [], {"page": 1, "seed": 0, "exhausted": True}
            products = self.get(source.collection_url(page, source.PAGE_SIZE)).json().get("products", [])
            for product in products:
                parsed = source.listing_record(product, page=page, seen_at=now)
                if parsed:
                    rows.append({"source_url": parsed["product_url"],
                                 "source_product_id": parsed["product_id"], "payload": parsed})
            if products and not rows:
                return [], next_cursor
            if page >= SHOPIFY_PRODUCTS_JSON_MAX_PAGES:
                next_cursor = {"page": 1, "seed": 0, "exhausted": True}
        elif shop == "goldsoundz":
            source = module("goldsoundz")
            if page > 500:
                raise ValueError("Gold Soundz catalogue exceeded the reviewed 500-page cap")
            listing = self.get(source.collection_url(page)).json()
            if not isinstance(listing, dict) or set(listing) != {"products"} or not isinstance(listing["products"], list):
                raise ValueError("Gold Soundz Shopify listing contract changed")
            products = listing["products"]
            for product in products:
                for parsed in source.listing_records(product, now):
                    rows.append({"source_url": parsed["product_url"],
                                 "source_product_id": parsed["product_id"], "payload": parsed})
            if products and not rows:
                return [], next_cursor
            if len(products) < source.PAGE_SIZE:
                next_cursor = {"page": 1, "seed": 0, "exhausted": True}
        elif shop == "shop3345":
            products = self.get(f"https://3345.nl/products.json?limit=100&page={page}&currency=EUR").json()["products"]
            for p in products:
                title, tags = p.get("title", ""), str(p.get("tags", ""))
                if not re.search(r"\b(?:LP|vinyl|12[ -]?inch|7[ -]?inch)\b", title, re.I):
                    continue
                if re.search(r"\b(?:used|second[ -]?hand|tweedehands)\b", title + " " + tags, re.I):
                    continue
                rows.append({"source_url": "https://3345.nl/products/" + p["handle"],
                             "payload": {"title": title, "currency": "EUR", "is_secondhand": False}})
            if products and not rows:
                # A non-vinyl page is not the end of the complete product feed.
                return [], next_cursor
        elif shop in {"cdhal", "colouredvinyl", "myrecordstore", "soundshaarlem", "sounds", "variaworld"}:
            source = module(f"usf.jobs.refresh_{shop}_listing_prices")
            if shop == "cdhal":
                url = source.listing_url(page)
                parsed = source.parse_listing_page(self.get(url).text, page=page, source_listing_url=url, seen_at=now)
            elif shop == "colouredvinyl":
                url = source.listing_url_for_page(page)
                parsed = source.parse_listing_page(self.get(url).text, page=page, listing_url=url, seen_at=now, debug=False)
            elif shop == "myrecordstore":
                url = source.page_url(page)
                parsed = source.parse_listing_page(self.get(url).text, page=page, listing_url=url, seen_at=now)
            elif shop == "soundshaarlem":
                seeds = len(source.SEED_URLS)
                start = source.SEED_URLS[seed]
                url = start + ("&" if "?" in start else "?") + f"page={page}"
                parsed = source.parse_collection_page(self.get(url).text, seed_url=start, listing_url=url, page=page, seen_at=now)
            elif shop == "sounds":
                sections = ["bestsellers", "nieuw"]
                seeds = len(sections)
                url = f"https://sounds.nl/{sections[seed]}/{page}/lp/all"
                parsed = source.parse_listing_page(self.get(url).text, page=page, listing_url=url, seen_at=now)
            else:
                keys = list(source.SEEDS)
                seeds = len(keys)
                url = source.SEEDS[keys[seed]].format(page=page)
                parsed = source.parse_listing_page(self.get(url).text, seed_key=keys[seed], page=page, listing_url=url, seen_at=now)
            rows = [link_row(link) for link in parsed[0]]
        elif shop == "bobsvinyl":
            source = module("bobsvinyl")
            url = source.collection_page_url(page)
            soup = BeautifulSoup(self.get(url).text, "html.parser")
            rows = [link_row(row) for card in soup.select("div.card-wrapper.product-card-wrapper")
                    if (row := source.parse_listing_card(card, url))]
        elif shop == "platenzaak":
            source = module("legacy.platenzaak_legacy")
            url = source.COLLECTION_URL + f"?page={page}"
            soup = BeautifulSoup(self.get(url).text, "html.parser")
            parsed = source.parse_listing_page(soup, page)
            if not parsed and page <= source.discover_last_page(soup):
                raise ValueError("Platenzaak catalog page has no recognized products; refusing to mark catalogue exhausted")
            rows = [link_row(asdict(row) if is_dataclass(row) else row) for row in parsed]
        elif shop == "platomania":
            source = module("legacy.platomania_legacy")
            seeds = len(source.SEED_URLS)
            url = source.page_url(source.SEED_URLS[seed], page)
            soup = BeautifulSoup(self.get(url).text, "html.parser")
            rows = [link_row(row) for article in source.listing_cards(soup)
                    if (row := source.parse_article(article, source.category_name_from_url(source.SEED_URLS[seed]), url, False))]
        elif shop == "recordsonvinyl":
            url = f"https://recordsonvinyl.nl/collections/all?page={page}"
            soup = BeautifulSoup(self.get(url).text, "html.parser")
            rows = [{"source_url": urljoin(url, a["href"]).split("?", 1)[0],
                     "payload": {"title": a.get_text(" ", strip=True)}}
                    for a in soup.select('a.grid-product__link[href*="/products/"]')]
        elif shop == "blackvinyl":
            source = module(shop)
            url = f"{source.STORE_API_URL}?category={source.DEFAULT_CATEGORY_ID}&per_page=100&page={page}"
            response = self.get(url)
            products = response.json()
            if response.headers.get("X-WP-TotalPages") and page >= int(response.headers["X-WP-TotalPages"]):
                next_cursor["exhausted"] = True
            rows = [link_row(source.listing_row(p, page=page, category_id=source.DEFAULT_CATEGORY_ID,
                       category_slug="lp-nieuw", scraped_at=now.isoformat(), source_api_url=url)) for p in products]
        elif shop == "basvinyl":
            source = module("basvinyl")
            if self.basvinyl_category_ids is None:
                categories_response = self.get(f"{source.STORE_CATEGORIES_URL}?per_page=100")
                self.basvinyl_category_ids = source.category_ids_from_api(categories_response.json())
            url = source.page_url(page)
            response = self.get(url)
            products = response.json()
            try:
                total_pages = int(response.headers["X-WP-TotalPages"])
                total = int(response.headers["X-WP-Total"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Bas Vinyl Store API pagination headers are missing or invalid") from exc
            if not isinstance(products, list) or not 1 <= total_pages <= source.MAX_API_PAGES or total < 1:
                raise ValueError("Bas Vinyl Store API returned invalid catalogue metadata")
            if page <= total_pages and not products:
                raise ValueError(f"Bas Vinyl catalogue page {page}/{total_pages} was unexpectedly empty")
            if page >= total_pages:
                next_cursor["exhausted"] = True
            rows = []
            for product in products:
                record = source.listing_record(product, page=page, api_url=url, seen_at=now.isoformat(),
                                               category_ids=self.basvinyl_category_ids)
                rows.append({"source_url": record["source_url"],
                             "source_product_id": record["source_product_id"],
                             "payload": record})
        elif shop == "velveteindhoven":
            source = module("velveteindhoven")
            if not hasattr(self, "velveteindhoven_config"):
                home = self.get(source.HOME_URL)
                self.velveteindhoven_config = source.block_config(home.text)
                self.velveteindhoven_home = home.url
            url = source.BLOCK_URL
            response = self.post(url, data=source.page_payload(self.velveteindhoven_config, page),
                                 headers=source.post_headers(self.velveteindhoven_config, self.velveteindhoven_home))
            parsed = source.parse_listing(response.text, requested_page=page, listing_url=response.url)
            rows = [{"source_url": record["source_url"], "source_product_id": record["source_product_id"],
                     "payload": record} for record in parsed["records"]]
            if page >= parsed["pages"]:
                next_cursor["exhausted"] = True
        elif shop in {"velvetbreda", "velvetdonner"}:
            source = module("velvet_lpos")
            seeds = len(source.config(shop)["catalog_paths"])
            if not hasattr(self, "velvet_configs"):
                self.velvet_configs = {}
                self.velvet_referrers = {}
                self.velvet_pages = {}
            if seed not in self.velvet_configs:
                listing = source.listing_page_url(shop, seed)
                page_response = self.get(listing)
                self.velvet_configs[seed] = source.block_config(shop, page_response.text)
                self.velvet_referrers[seed] = page_response.url
                self.velvet_pages[seed] = page_response.text
            endpoint = source.config(shop)["base_url"] + "/products/blockitems"
            if self.velvet_configs[seed] is None:
                if page != 1:
                    raise ValueError("Static Velvet category unexpectedly requested a later page")
                listing = source.listing_page_url(shop, seed)
                parsed = source.parse_catalog_page(shop, self.velvet_pages[seed], listing_url=listing,
                                                   requested_page=1)
            else:
                response = self.post(endpoint, data=source.page_payload(self.velvet_configs[seed], page),
                                     headers=source.post_headers(self.velvet_configs[seed], self.velvet_referrers[seed]))
                parsed = source.parse_block_listing(shop, response.text, listing_url=endpoint,
                                                    requested_page=page)
            rows = [{"source_url": record["source_url"],
                     "source_product_id": record["source_product_id"], "payload": record}
                    for record in parsed["records"]]
            if self.velvet_configs[seed] is None or page >= parsed["pages"]:
                next_cursor = {"page": 1, "seed": seed + 1}
                if seed + 1 >= len(source.config(shop)["catalog_paths"]):
                    next_cursor.update(seed=0, exhausted=True)
        elif shop == "dgmoutlet":
            source = module("dgmoutlet")
            class ListingOnly(source.DGMOutletLPScraper):
                def _fetch(self, url):
                    return ""  # _parse_card's optional detail-stock fallback must not make requests.
            native = ListingOnly("unused.csv", max_pages=1)
            url = source.BASE_URL.format(page=page)
            soup = BeautifulSoup(self.get(url).text, "html.parser")
            for card in soup.select("div.card.product-box.box-standard"):
                row = native._parse_card(card, page, url, now.isoformat())
                if row:
                    payload = asdict(row)
                    payload.update(price=row.price_current, title=row.raw_name)
                    rows.append({"source_url": row.url, "payload": payload})
        else:
            source = module(shop)
            if shop == "atthemovies":
                url = source.DEFAULT_COLLECTION_URL + f"?page={page}"
                parsed = source.parse_listing_page(self.get(url).text, collection_url=url)
            else:
                if shop == "rockinoutrecords":
                    url = source.CATEGORY_URL if page == 1 else source.CATEGORY_URL + f"page/{page}/"
                elif shop == "vinylfreaks":
                    url = source.CATEGORY_URL if page == 1 else source.CATEGORY_URL + f"page/{page}/"
                elif shop == "viprecords":
                    url = source.LISTING_URL + f"?page={page}"
                else:
                    url = source.listing_page_url(page)
                parsed = source.parse_listing_page(self.get(url).text, page)
            rows = [link_row(row) for row in (parsed[0] if isinstance(parsed, tuple) else parsed)]
        rows = [row for row in rows if row.get("source_url")]
        signature = hashlib.sha256("\n".join(sorted({row["source_url"] for row in rows})).encode()).hexdigest()
        if not rows or signature == cursor.get("signature"):
            next_cursor = {"page": 1, "seed": seed + 1}
            if seed + 1 >= seeds:
                next_cursor.update(seed=0, exhausted=True)
        else:
            next_cursor["signature"] = signature
        return rows, next_cursor

    def detail(self, row):
        shop, url, payload = self.shop, row["source_url"], row.get("payload") or {}
        title = payload.get("title_raw") or payload.get("title") or payload.get("raw_name")
        result = {"title": title, "domain": urlparse(url).hostname.removeprefix("www."),
                  "is_secondhand": str(payload.get("is_secondhand", "false")).lower() in {"true", "yes", "ja", "1"}}
        if shop == "goldsoundz":
            source = module("goldsoundz")
            parsed_url = urlparse(url)
            variant = parse_qs(parsed_url.query).get("variant")
            if (parsed_url.scheme != "https" or parsed_url.netloc != "goldsoundz.it"
                    or not re.fullmatch(r"/products/[^/]+", parsed_url.path)
                    or variant != [str(payload.get("variant_id"))]):
                raise ValueError("Invalid Gold Soundz queued variant URL")
            detail_url = f"https://goldsoundz.it{parsed_url.path}.js"
            response = self.get(detail_url)
            parsed = source.detail_record(response.json(), {"product_url": url, **payload})
            return {**result, "ean": parsed.get("ean") or None,
                    "artist": parsed.get("artist"), "title": parsed.get("title"),
                    "detail_url": response.url,
                    "detail_sha256": hashlib.sha256(response.content).hexdigest(),
                    "issue": None if parsed.get("ean") else "missing_or_invalid_variant_gtin"}
        if shop == "fiftiesstore":
            result["ean_parser_version"] = 2
        if shop == "shop3345":
            native = module("usf.jobs.detail_shop3345")
            try:
                response = self.get(native.product_json_url(url))
            except requests.HTTPError as exc:
                response = exc.response
                # Shopify returns 404/410 for deleted handles. Keep these out
                # of the recurring retry queue; do not suppress server or
                # transport errors that may be temporary.
                if response is None or response.status_code not in {404, 410}:
                    raise
                return {**result, "ean": None, "unavailable": True,
                        "http_status": response.status_code, "issue": "removed_product",
                        "detail_url": response.url,
                        "detail_sha256": hashlib.sha256(response.content).hexdigest()}
            ean = native.extract_ean(response, url, payload)
            if ean and not title:
                result["title"] = response.json().get("title")
            return {**result, "ean": ean, "detail_url": response.url,
                    "detail_sha256": hashlib.sha256(response.content).hexdigest(),
                    "issue": None if ean else "missing_or_ambiguous_variant_gtin"}
        if shop in {"everythingjazz", "atthemovies", "recordsonvinyl", "discords"}:
            detail_url = url.rstrip("/") + ".js"
            if shop == "recordsonvinyl":
                detail_url = module(shop).shopify_product_js_url(url)
                if not detail_url:
                    raise ValueError(f"Invalid Records on Vinyl product URL: {url}")
            try:
                response = self.get(detail_url)
            except requests.HTTPError as exc:
                response = exc.response
                if response is None or response.status_code not in {404, 410}:
                    raise
                if shop == "discords":
                    # The Shopify JSON endpoint can disappear with an old
                    # handle. Verify the public page before retiring its queue
                    # row; a live HTML page plus missing JSON remains a source
                    # error so we never mistake an API/layout change for a
                    # deleted album.
                    try:
                        self.get(url)
                    except requests.HTTPError as page_exc:
                        page_response = page_exc.response
                        if page_response is None or page_response.status_code not in {404, 410}:
                            raise
                        return {**result, "ean": None, "unavailable": True,
                                "http_status": page_response.status_code, "issue": "removed_product",
                                "detail_url": page_response.url,
                                "detail_sha256": hashlib.sha256(page_response.content).hexdigest()}
                    raise RuntimeError("Discords product page is available but its product JSON endpoint returned "
                                       f"HTTP {response.status_code}")
                if shop != "recordsonvinyl":
                    raise
                return {**result, "ean": None, "unavailable": True,
                        "http_status": response.status_code, "issue": "removed_product",
                        "detail_url": response.url,
                        "detail_sha256": hashlib.sha256(response.content).hexdigest()}
            data = response.json()
            variants = data.get("variants") or []
            if payload.get("variant_id"):
                variants = [v for v in variants if str(v.get("id")) == str(payload["variant_id"])]
            if shop == "everythingjazz":
                native = module("usf.jobs.detail_everythingjazz")
                parsed = native.parse_detail(link=row, payload=data, detail_url=response.url)
                raw = parsed["ean_raw"]
                result["title"] = parsed["title_raw"]
            elif shop == "discords":
                parsed = module("discords").detail_record(data, {"product_url": url, **payload})
                raw = parsed.get("ean")
                result.update(title=parsed.get("title") or title, artist=parsed.get("artist"),
                              image_url=parsed.get("image_url"), ean_parser_version=1,
                              issue=parsed.get("detail_issue") or None)
            else:
                codes = {strict_normalize_gtin(v.get("barcode")) for v in variants} - {None}
                raw = next(iter(codes)) if len(codes) == 1 else None
                result["issue"] = None if raw else "missing_or_ambiguous_variant_gtin"
                result["title"] = data.get("title") or title
        else:
            try:
                response = self.get(url)
            except requests.HTTPError as exc:
                response = exc.response
                if shop == 'musiconvinyl' and response is not None and response.status_code == 404:
                    # Some current MOV products return HTML 404 specifically
                    # from hosted runners. This is not proof of removal. Try
                    # the ordinary public product JSON once; never on 403/429.
                    alternate = self.get(url.rstrip('/') + '.js')
                    data = alternate.json()
                    expected = payload.get('shopify_product_id')
                    if expected and str(data.get('id')) != str(expected):
                        raise ValueError('Music On Vinyl fallback product identity mismatch')
                    if str(data.get('type') or data.get('product_type') or '').casefold() != 'vinyl':
                        return {**result, 'ean': None, 'excluded_reason': 'format_not_proven_vinyl',
                                'detail_url': alternate.url,
                                'detail_sha256': hashlib.sha256(alternate.content).hexdigest()}
                    variants = data.get('variants') or []
                    variant_id = payload.get('shopify_variant_id')
                    if variant_id:
                        variants = [v for v in variants if str(v.get('id')) == str(variant_id)]
                        if not variants:
                            raise ValueError('Music On Vinyl fallback variant identity mismatch')
                    codes = {strict_normalize_gtin(v.get('barcode')) for v in variants} - {None}
                    listing_code = strict_normalize_gtin(payload.get('ean') or payload.get('barcode'))
                    if listing_code:
                        codes.add(listing_code)
                    return {**result, 'ean': next(iter(codes)) if len(codes) == 1 else None,
                            'title': data.get('title') or title, 'artist': data.get('vendor') or payload.get('artist'),
                            'issue': None if len(codes) == 1 else 'missing_or_conflicting_product_gtins',
                            'ean_source': 'shopify_product_js', 'ean_parser_version': 2,
                            'html_http_status': 404, 'detail_url': alternate.url,
                            'detail_sha256': hashlib.sha256(alternate.content).hexdigest()}
                # Confirmed stale product links in these shop queues are
                # terminal detail results, not three transport failures. Never
                # apply this to discovery, access blocks, or other shops.
                if shop not in {"basvinyl", "bobsvinyl", "cdhal", "fiftiesstore", "soundshaarlem", "velveteindhoven", "velvetbreda", "velvetdonner"} or response is None or response.status_code not in {404, 410}:
                    raise
                return {**result, "ean": None, "unavailable": True,
                        "http_status": response.status_code, "issue": "removed_product",
                        "detail_url": response.url,
                        "detail_sha256": hashlib.sha256(response.content).hexdigest()}
            html, soup = response.text, BeautifulSoup(response.text, "html.parser")
            if shop == "soundshaarlem" and "/products/" not in urlparse(response.url).path:
                return {**result, "ean": None, "unavailable": True,
                        "http_status": response.status_code, "issue": "product_redirected_to_catalogue",
                        "detail_url": response.url,
                        "detail_sha256": hashlib.sha256(response.content).hexdigest()}
            if shop == 'musiconvinyl':
                if '/products/' not in urlparse(response.url).path:
                    raise ValueError('Music On Vinyl product redirected to non-product page')
                parsed = module('musiconvinyl').extract_detail_metadata_from_html(html, source_url=url)
                if parsed.get('ean_source') == 'conflicting_product_gtins':
                    raw = None
                    result['issue'] = 'conflicting_product_gtins'
                else:
                    codes = {strict_normalize_gtin(parsed.get('ean')),
                             strict_normalize_gtin(payload.get('ean') or payload.get('barcode'))} - {None}
                    raw = next(iter(codes)) if len(codes) == 1 else None
                    if len(codes) > 1:
                        result['issue'] = 'listing_detail_gtin_conflict'
                result['artist'] = payload.get('artist')
                result['ean_source'] = parsed.get('ean_source')
                result['ean_parser_version'] = 2
                if str(payload.get('product_type') or payload.get('format') or '').casefold() != 'vinyl':
                    return {**result, 'ean': None, 'excluded_reason': 'format_not_proven_vinyl',
                            'detail_url': response.url,
                            'detail_sha256': hashlib.sha256(response.content).hexdigest()}
            elif shop in REVIEWED:
                # Only the reviewed parsers' source-scoped pure helpers below.
                if shop == "cdhal":
                    parsed = module("usf.jobs.detail_cdhal").parse_detail_html(html, source_url=url, payload=payload)
                    raw, result["title"] = parsed["ean_raw"], parsed["title_raw"]
                elif shop == "colouredvinyl":
                    parsed = module("usf.jobs.detail_colouredvinyl").parse_detail(html=html, source_url=url, listing_payload=payload)
                    raw, result["title"] = parsed["ean"], parsed["title_raw"]
                elif shop == "myrecordstore":
                    native = module("usf.jobs.detail_myrecordstore")
                    raw = native.extract_ean(soup, native.clean(soup.get_text(" ", strip=True)))
                elif shop == "soundshaarlem":
                    native = module("usf.jobs.detail_soundshaarlem")
                    parsed = native.parse_product_page(html, url, payload)
                    raw, result["title"] = parsed["ean_raw"], native.title_raw_from_detail(parsed, payload)
                elif shop == "basvinyl":
                    native = module("usf.jobs.detail_basvinyl")
                    from scripts.scrapers.basvinyl import canonical_product_url
                    try:
                        same_product = canonical_product_url(response.url) == canonical_product_url(url)
                    except ValueError:
                        same_product = False
                    if not same_product:
                        return {**result, "ean": None, "unavailable": True,
                                "http_status": response.status_code,
                                "issue": "product_redirected_to_different_item",
                                "detail_url": response.url,
                                "detail_sha256": hashlib.sha256(response.content).hexdigest()}
                    try:
                        parsed = native.parse_product_page(html, url, payload)
                    except ValueError as exc:
                        if "canonical URL does not match" not in str(exc):
                            raise
                        return {**result, "ean": None, "unavailable": True,
                                "http_status": response.status_code,
                                "issue": "product_canonical_changed",
                                "detail_url": response.url,
                                "detail_sha256": hashlib.sha256(response.content).hexdigest()}
                    raw = parsed["ean"]
                    result.update(artist=parsed["artist"], title=parsed["title"],
                                  image_url=parsed["image_url"], format="Vinyl",
                                  source_title_raw=parsed["source_title_raw"])
                elif shop == "fiftiesstore":
                    own = soup.select_one(".product-info-main")
                    h1 = own.select_one("h1") if own else soup.select_one("h1")
                    if h1:
                        result["title"] = h1.get_text(" ", strip=True)
                    if (re.search(r"\bposter\b", result.get("title") or "", re.I)
                            and not re.search(r"\b(?:LP|vinyl)\b", result.get("title") or "", re.I)):
                        return {**result, "ean": None, "excluded_reason": "non_vinyl_poster",
                                "detail_url": response.url,
                                "detail_sha256": hashlib.sha256(response.content).hexdigest()}
                    values = [payload.get("ean"), payload.get("sku")]
                    # The Hyva layout uses td/td EAN rows and div/div specs;
                    # the old parser only recognized a Magento th/td table.
                    for root in [node for node in (own, soup.select_one("#product-attribute-specs-table")) if node]:
                        for block in root.select("tr, div"):
                            cells = block.find_all(["th", "td", "div"], recursive=False)
                            if len(cells) == 2 and re.fullmatch(r"(?:ean|barcode|gtin(?:-?1[234])?)\s*:?", cells[0].get_text(" ", strip=True), re.I):
                                values.append(cells[1].get_text(" ", strip=True))
                    codes = {strict_normalize_gtin(v) for v in values} - {None}
                    raw = next(iter(codes)) if len(codes) == 1 else None
                elif shop == "velveteindhoven":
                    parsed = module("velveteindhoven").parse_detail(html, source_url=url,
                                                                      listing_payload=payload)
                    raw = parsed["ean"]
                    result.update(artist=parsed["artist"], title=parsed["title"],
                                  image_url=parsed["image_url"], format=payload.get("format") or "LP",
                                  source_title_raw=parsed["source_title_raw"], ean_parser_version=1)
                elif shop in {"velvetbreda", "velvetdonner"}:
                    parsed = module("velvet_lpos").parse_detail(shop, html, source_url=url,
                                                                  listing_payload=payload)
                    raw = parsed["ean"]
                    result.update(artist=parsed["artist"], title=parsed["title"],
                                  image_url=parsed["image_url"], format=payload.get("format") or "LP",
                                  source_title_raw=parsed["source_title_raw"], ean_parser_version=1)
                else:  # DGM's proved product SKU belongs to the same product URL.
                    raw = payload.get("ean")
            elif shop in {"imusic", "jpc"}:
                parsed = module(f"usf.jobs.detail_{shop}").parse_offer(html, final_url=response.url, status_code=response.status_code)
                raw, result["title"] = parsed.ean, parsed.title_raw
                result["image_url"] = parsed.image_url
                if shop == "imusic":
                    result.update(artist=parsed.artist, title=parsed.title or parsed.title_raw,
                                  source_title_raw=parsed.title_raw)
            elif shop == "sounds":
                native = module("usf.jobs.detail_sounds")
                source_title = native.extract_title(html) or title
                artist, album_title = native.extract_artist_title(source_title)
                raw = native.extract_ean(html)
                result.update(artist=artist, title=album_title or source_title,
                              source_title_raw=source_title)
            elif shop == "variaworld":
                native = module(f"usf.jobs.detail_{shop}")
                raw, result["title"] = native.extract_ean(html), native.extract_title(html) or title
            elif shop == "platenzaak":
                details = module("legacy.platenzaak_legacy").extract_detail_table(soup)
                raw = details.get("ean")
                result.update(details=details)
            elif shop == "bobsvinyl":
                valid, raw, used, issue = module(shop).parse_detail_result(soup)
                if not valid:
                    raise ValueError(f"Bob product page failed identity validation: {issue}")
                result["is_secondhand"] = str(used).lower() in {"yes", "ja", "true", "1"}
            elif shop == "platomania":
                parsed = module("legacy.platomania_legacy").parse_details_from_content(soup)
                raw = parsed.get("ean")
                result["details"] = parsed
                result["ean_parser_version"] = 2
            elif shop == "blackvinyl":
                value = module(shop).detail_ean_from_html(html)
                codes = {strict_normalize_gtin(value[0]) if value else None,
                         strict_normalize_gtin(payload.get("ean"))} - {None}
                raw = next(iter(codes)) if len(codes) == 1 else None
            elif shop == "suburban":
                parsed = module(shop).extract_detail_page(html)
                raw = parsed.get("ean")
                result["details"] = parsed
            else:
                parsed = module(shop).parse_detail_page(html, url) if shop == "vinylfreaks" else module(shop).parse_detail_page(html)
                raw = parsed.get("ean") if isinstance(parsed, dict) else parsed
                if isinstance(parsed, dict):
                    result["details"] = parsed
            h1 = soup.select_one("h1")
            result["title"] = result.get("title") or (h1.get_text(" ", strip=True) if h1 else None)
        result.update(ean=strict_normalize_gtin(raw), detail_url=response.url,
                      detail_sha256=hashlib.sha256(response.content).hexdigest())
        return result
