"""Public WooCommerce Store API source for Bas Vinyl's new-vinyl category."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import html
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from scripts.importers.common import strict_normalize_gtin


SHOP_ID = "basvinyl"
SHOP_NAME = "Bas Vinyl"
SHOP_DOMAIN = "basvinyl.nl"
BASE_URL = "https://basvinyl.nl"
STORE_API_URL = f"{BASE_URL}/wp-json/wc/store/v1/products"
STORE_CATEGORIES_URL = f"{BASE_URL}/wp-json/wc/store/v1/products/categories"
CATEGORY_ID = 26
CATEGORY_SLUG = "nieuw-vinyl"
PER_PAGE = 100
MAX_API_PAGES = 100


def clean(value: object) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def canonical_product_url(value: object) -> str:
    raw = clean(value)
    parts = urlsplit(urljoin(BASE_URL + "/", raw))
    if parts.scheme != "https" or (parts.hostname or "").lower().removeprefix("www.") != SHOP_DOMAIN:
        raise ValueError(f"Product URL is outside {SHOP_DOMAIN}")
    if parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError("Invalid Bas Vinyl product URL authority")
    if not parts.path.startswith("/webshop/") or parts.path.rstrip("/") == "/webshop":
        raise ValueError("Unexpected Bas Vinyl product path")
    return urlunsplit(("https", SHOP_DOMAIN, parts.path.rstrip("/") + "/", "", ""))


def split_artist_title(value: object) -> tuple[str, str]:
    name = clean(value)
    # Store titles usually end with the pressing details, which are not part
    # of the album name used for canonical identity.
    name = re.sub(
        r"\s*[\[(][^)\]]*(?:\b[1-9]?\s*LP\b|\bvinyl\b|\b(?:33|45)\s*rpm\b)[^)\]]*[\]\)]\s*$",
        "", name, flags=re.IGNORECASE,
    ).strip()
    for separator in (" – ", " — ", " - ", "–", "—"):
        if separator in name:
            artist, title = (clean(part) for part in name.split(separator, 1))
            if artist and title:
                return artist, title
    return "", name


def money_from_minor(value: object, minor_unit: object = 2) -> str | None:
    try:
        amount = int(str(value))
        unit = int(minor_unit or 2)
    except (TypeError, ValueError):
        return None
    if amount <= 0 or not 0 <= unit <= 4:
        return None
    return str(Decimal(amount) / (Decimal(10) ** unit))


def listing_record(product: dict, *, page: int, api_url: str, seen_at: str | None = None,
                   category_ids: set[int] | None = None) -> dict:
    product_id = str(product.get("id") or "").strip()
    if not product_id:
        raise ValueError("Bas Vinyl Store API returned a product without an ID")
    url = canonical_product_url(product.get("permalink"))
    name = clean(product.get("name"))
    artist, title = split_artist_title(name)
    prices = product.get("prices") or {}
    price = money_from_minor(prices.get("price"), prices.get("currency_minor_unit", 2))
    currency = clean(prices.get("currency_code"))
    if not currency:
        raise ValueError(f"Bas Vinyl product {product_id} has no currency")
    stock = product.get("is_in_stock")
    availability = "in_stock" if stock is True else "out_of_stock" if stock is False else "unknown"
    images = product.get("images") or []
    image = images[0] if images and isinstance(images[0], dict) else {}
    categories = product.get("categories") or []
    included_categories = {int(c["id"]) for c in categories
                           if isinstance(c, dict) and str(c.get("id", "")).isdigit()}
    if not included_categories.intersection(category_ids or {CATEGORY_ID}):
        raise ValueError(f"Bas Vinyl product {product_id} is outside the configured category")
    return {
        "source_url": url,
        "source_product_id": product_id,
        "shop_domain": SHOP_DOMAIN,
        "title_raw": name,
        "artist": artist,
        "title": title,
        "price": price,
        "currency": currency,
        "availability": availability,
        "format": "Vinyl",
        "image_url": clean(image.get("src")) or None,
        "sku": clean(product.get("sku")) or None,
        "category_id": CATEGORY_ID,
        "category_slug": CATEGORY_SLUG,
        "source_page": page,
        "source_api_url": api_url,
        "scraped_at": seen_at or datetime.now(timezone.utc).isoformat(),
    }


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=4, connect=4, read=4, backoff_factor=1.0,
                  status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",), raise_on_status=False)
    session.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4))
    session.headers.update({
        "User-Agent": "Vinylofy-BasVinyl/1.0 (+https://vinylofy.com)",
        "Accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.7",
    })
    return session


def page_url(page: int) -> str:
    return f"{STORE_API_URL}?category={CATEGORY_ID}&per_page={PER_PAGE}&page={page}"


def category_ids_from_api(payload: object) -> set[int]:
    if not isinstance(payload, list):
        raise RuntimeError("Bas Vinyl category API returned a non-list response")
    categories = {}
    for row in payload:
        if not isinstance(row, dict):
            raise RuntimeError("Bas Vinyl category API returned an invalid category")
        try:
            category_id, parent = int(row["id"]), int(row.get("parent") or 0)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("Bas Vinyl category API returned an invalid category ID") from exc
        categories[category_id] = {"parent": parent, "slug": clean(row.get("slug"))}
    roots = [category_id for category_id, row in categories.items() if row["slug"] == CATEGORY_SLUG]
    if len(roots) != 1 or roots[0] != CATEGORY_ID:
        raise RuntimeError(f"Bas Vinyl category slug/ID changed: {roots}")
    allowed = {CATEGORY_ID}
    while True:
        children = {category_id for category_id, row in categories.items() if row["parent"] in allowed}
        if children <= allowed:
            break
        allowed.update(children)
    if not allowed:
        raise RuntimeError("Bas Vinyl new-vinyl category has no reachable IDs")
    return allowed


def fetch_category_ids(session: requests.Session, timeout: float = 30.0) -> set[int]:
    response = session.get(f"{STORE_CATEGORIES_URL}?per_page=100", timeout=timeout)
    if response.status_code == 429:
        raise RuntimeError("Bas Vinyl Store API rate limited while reading categories (HTTP 429)")
    response.raise_for_status()
    return category_ids_from_api(response.json())


def fetch_page(session: requests.Session, page: int, timeout: float = 30.0):
    response = session.get(page_url(page), timeout=timeout)
    if response.status_code == 429:
        raise RuntimeError("Bas Vinyl Store API rate limited (HTTP 429)")
    response.raise_for_status()
    products = response.json()
    if not isinstance(products, list):
        raise RuntimeError("Bas Vinyl Store API returned a non-list response")
    try:
        total = int(response.headers["X-WP-Total"])
        pages = int(response.headers["X-WP-TotalPages"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Bas Vinyl Store API pagination headers are missing or invalid") from exc
    if total < 0 or not 1 <= pages <= MAX_API_PAGES:
        raise RuntimeError(f"Bas Vinyl Store API returned unsafe pagination: total={total}, pages={pages}")
    if page <= pages and not products:
        raise RuntimeError(f"Bas Vinyl Store API page {page}/{pages} was unexpectedly empty")
    return products, total, pages, response.url


def extract_ean(html_text: str) -> str | None:
    """Use explicit EAN/GTIN labels and schema identifiers, never the SKU."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    candidates = set()
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            import json
            data = json.loads(script.string or script.get_text())
        except (TypeError, ValueError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if re.fullmatch(r"gtin(?:8|12|13|14)?", str(key), re.I) and isinstance(value, str):
                        candidates.add(value)
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)
    visible = soup.get_text(" ", strip=True)
    for match in re.finditer(r"\b(?:EAN|GTIN(?:-?1[234])?)\s*[:#]\s*([0-9][0-9\s\u00a0-]{7,20})", visible, re.I):
        candidates.add(match.group(1))
    normalized = {strict_normalize_gtin(value) for value in candidates} - {None}
    return next(iter(normalized)) if len(normalized) == 1 else None
