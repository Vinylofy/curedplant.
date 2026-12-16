"""Robots-aware public catalogue parsers for the Velvet LPos webshops.

Velvet Breda and Velvet Donner are separate shops, but use the same public
LPos page and release-detail markup. This module shares only parsing and
transport; each shop keeps its own domain, catalogue seeds and checkpoints.
"""
from __future__ import annotations

from decimal import Decimal
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from scripts.importers.common import strict_normalize_gtin

MIN_REQUEST_INTERVAL = 3.0
USER_AGENT = "VinylofyVelvetPublicCatalog/1.0 (+https://www.vinylofy.com/)"
VINYL_FORMAT = re.compile(
    r"^(?:\d+\s*-?\s*)?(?:LP|7\s*-?\s*inch(?:\s+single)?|10\s*-?\s*inch(?:\s+single)?|"
    r"12\s*-?\s*inch(?:\s+maxi(?:-single)?)?)$", re.I
)
BLOCK_PAGER = re.compile(
    r"Page\s+(\d+)\s+of\s+([\d.,]+),\s+showing\s+([\d.,]+)\s+record\(s\)\s+out\s+of\s+([\d.,]+)\s+total",
    re.I,
)
SHOPS = {
    "velvetbreda": {
        "domain": "velvetbreda.nl", "name": "Velvet Breda",
        "base_url": "https://www.velvetbreda.nl", "home_path": "/en",
        "catalog_paths": ("/en/page/lp",),
    },
    "velvetdonner": {
        "domain": "velvetdonner.nl", "name": "Velvet Donner",
        "base_url": "https://www.velvetdonner.nl", "home_path": "/en",
        # Donner's /lp route is a new-release block, so also walk its public
        # LP category pages. Duplicates across categories are deduplicated by
        # the persistent EAN queue / price evidence URL key.
        "catalog_paths": (
            "/en/page/lp", "/en/page/PopLP", "/en/page/lpsale",
            "/en/page/altlp", "/en/page/hiphoplp", "/en/page/jazzlp",
            "/en/page/classicallp", "/en/page/dutchlp", "/en/page/soullp",
            "/en/page/soundtracklp", "/en/page/worldlp", "/en/page/lppreorder",
        ),
    },
}


def config(shop: str) -> dict:
    try:
        return SHOPS[shop]
    except KeyError as exc:
        raise ValueError(f"Unsupported Velvet shop: {shop}") from exc


def make_session(shop: str) -> requests.Session:
    cfg = config(shop)
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-NL,en;q=0.9,nl;q=0.8",
        "Referer": cfg["base_url"] + cfg["home_path"],
    })
    return session


def safe_url(shop: str, url: str, *, product: bool = False) -> str:
    cfg = config(shop)
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in {cfg["domain"], "www." + cfg["domain"]}
            or parsed.username or parsed.password or parsed.port not in (None, 443) or parsed.fragment):
        raise ValueError(f"Unsafe {cfg['name']} source URL")
    if product and not re.match(r"^/(?:en|nl)/release/[1-9]\d*/", parsed.path):
        raise ValueError(f"Invalid {cfg['name']} release URL")
    if parsed.path.startswith(("/products/search", "/api/", "/search/", "/detail/")):
        raise ValueError(f"Disallowed {cfg['name']} source route")
    return url


def url_allowed(shop: str, robots_text: str, url: str) -> bool:
    cfg = config(shop)
    safe_url(shop, url)
    parsed = urlsplit(url)
    path = parsed.path + ("?" + parsed.query if parsed.query else "")
    parser = RobotFileParser()
    parser.set_url(cfg["base_url"] + "/robots.txt")
    parser.parse(robots_text.splitlines())
    if not parser.can_fetch(USER_AGENT, url):
        return False
    # RobotFileParser handles the published rules; this second check preserves
    # wildcard and user-agent precedence on the storefronts' richer robots file.
    applies = False
    best, allowed = -1, True
    for raw in robots_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key.casefold() == "user-agent":
            applies = value == "*" or value.casefold() in USER_AGENT.casefold()
        elif applies and key.casefold() in {"allow", "disallow"} and value:
            pattern = re.escape(value).replace(r"\*", ".*")
            if pattern.endswith(r"\$"):
                pattern = pattern[:-2] + "$"
            if re.match(pattern, path) and len(value) >= best:
                best, allowed = len(value), key.casefold() == "allow"
    return allowed


def listing_page_url(shop: str, seed: int) -> str:
    cfg = config(shop)
    if not 0 <= seed < len(cfg["catalog_paths"]):
        raise ValueError("Invalid Velvet catalogue cursor")
    return cfg["base_url"] + cfg["catalog_paths"][seed]


def block_config(shop: str, html: str) -> dict:
    """Capture a public AJAX-paginated listing block, or return None for static blocks."""
    cfg = config(shop)
    soup = BeautifulSoup(html, "html.parser")
    blocks = [node for node in soup.select('[id^="items"]') if node.select(".productcard")]
    if not blocks:
        return None
    # LPos category pages often render one or more curated strips before the
    # actual paginated results. The public page marks its full list with p=true.
    paginated = []
    for node in blocks:
        candidate_id = node.get("id", "").removeprefix("items")
        p_field = soup.find(id="p" + candidate_id)
        if p_field and p_field.get("value", "").casefold() == "true":
            paginated.append(node)
    if not paginated:
        return None
    block = max(paginated, key=lambda node: len(node.select(".productcard")))
    block_id = block.get("id", "").removeprefix("items")
    if not block_id.isdigit():
        raise ValueError(f"Invalid {cfg['name']} public block identity")
    payload = {}
    fields = ("g", "t", "m", "s", "d", "v", "l", "p", "fsmin", "fsmax", "pricemin", "pricemax",
              "releasemin", "releasemax", "onlistonly", "pgonly", "eas", "ets", "ssb", "view", "sort",
              "direction", "showreleases", "wholesalers")
    for key in fields:
        field = soup.find(id=key + block_id)
        if field and field.get("value") not in (None, ""):
            payload[key] = field["value"]
    for key in ("genres", "tags", "media"):
        fields_for_key = soup.select(f'input[name="{key}{block_id}"]')
        values = [field.get("value", "") for field in fields_for_key if field.get("value")]
        checked = [field.get("value", "") for field in fields_for_key
                   if field.get("checked") and field.get("value")]
        values = checked or values
        if values:
            payload[key] = ",".join(dict.fromkeys(values))
    # The format is the user-requested LP inventory, including box sets and
    # multi-LP packages. Do not let a mixed home-page block add CDs.
    payload["media"] = "6"
    token = soup.select_one('meta[name="csrfToken"],input[name="_csrfToken"]')
    csrf = (token.get("content") or token.get("value")) if token else None
    if not csrf:
        raise ValueError(f"{cfg['name']} public CSRF token missing")
    return {"block_id": block_id, "payload": payload, "csrf": csrf,
            "limit": 100}


def page_payload(config_value: dict, page: int) -> dict:
    if not 1 <= page <= 1000:
        raise ValueError("Unsafe Velvet catalogue page number")
    return {**config_value["payload"], "blockid": config_value["block_id"], "media": "6",
            "instockonly": "false", "p": "true", "limit": str(config_value["limit"]), "page": str(page)}


def post_headers(config_value: dict, referer: str) -> dict:
    return {"X-CSRF-Token": config_value["csrf"], "X-Requested-With": "XMLHttpRequest", "Referer": referer}


def _text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _euro_amount(value: str) -> Decimal:
    value = value.strip().replace(" ", "")
    if "," in value and "." in value:
        decimal_sep = "," if value.rfind(",") > value.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        value = value.replace(thousands_sep, "").replace(decimal_sep, ".")
    elif "," in value:
        value = value.replace(".", "")
        value = value.replace(",", ".") if re.search(r",\d{2}$", value) else value.replace(",", "")
    elif "." in value and not re.search(r"\.\d{2}$", value):
        value = value.replace(".", "")
    try:
        amount = Decimal(value)
    except Exception as exc:
        raise ValueError(f"Invalid Velvet euro amount: {value!r}") from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Velvet listing contained a non-positive price")
    return amount.quantize(Decimal("0.01"))


def _last_page(soup: BeautifulSoup, listing_url_value: str) -> int:
    expected_path = urlsplit(listing_url_value).path
    pages = [1]
    for anchor in soup.select('a[href*="page="]'):
        candidate = urlsplit(urljoin(listing_url_value, anchor.get("href", "")))
        if candidate.hostname not in {urlsplit(listing_url_value).hostname} or candidate.path != expected_path:
            continue
        try:
            page = int(parse_qs(candidate.query).get("page", ["1"])[0])
        except (TypeError, ValueError):
            continue
        if 1 <= page <= 1000:
            pages.append(page)
    return max(pages)


def _parse_cards(shop: str, html: str, *, listing_url: str, allow_duplicate_urls: bool = False) -> list[dict]:
    safe_url(shop, listing_url)
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".productcard")
    if not cards:
        raise ValueError(f"{config(shop)['name']} listing has no recognized product cards")
    rows, seen = [], {}
    for card in cards:
        anchor = card.select_one('a[href*="/release/"][hreflang]') or card.select_one('a[href*="/release/"]')
        if not anchor:
            raise ValueError(f"{config(shop)['name']} product card lost its release URL")
        url = safe_url(shop, urljoin(config(shop)["base_url"], anchor["href"]), product=True)
        match = re.match(r"^/(?:en|nl)/release/(\d+)/", urlsplit(url).path)
        product_id = match.group(1) if match else None
        artist = _text(anchor.select_one(".artist"))
        if artist.strip() in {"@", "-"}:
            artist = ""
        spans = anchor.select("span")
        title = _text(spans[-1]) if len(spans) > 1 else _text(anchor)
        # LPos uses both `2-LP` and `2- LP` for the same carrier on duplicate
        # cards rendered by curated blocks. Normalize spacing so these
        # duplicates do not look like conflicting product data.
        carrier = re.sub(r"\s*-\s*", "-", _text(card.select_one(".carrier")).strip())
        if not title or not VINYL_FORMAT.fullmatch(carrier):
            # A public LP category may contain other media. Do not feed CDs,
            # lightsticks, or unrecognized formats into vinyl EAN matching.
            continue
        price_button = card.select_one('[onclick^="add_to_cart"], [onclick^="add_to_cart_limited"]')
        if price_button is None:
            candidates = [node for node in card.select(".btn-lpos") if "€" in _text(node)]
            price_button = candidates[0] if len(candidates) == 1 else None
        regular_price = None
        price = None
        if price_button:
            price_copy = BeautifulSoup(str(price_button), "html.parser")
            old_values = []
            for old in price_copy.select("del,s,strike,.old-price,[style*=line-through]"):
                old_values.extend(re.findall(r"€\s*([\d.,]+)", _text(old)))
                old.decompose()
            amounts = re.findall(r"€\s*([\d.,]+)", _text(price_copy))
            if old_values:
                regular_price = str(_euro_amount(old_values[0]))
            if len(amounts) == 1:
                price = _euro_amount(amounts[0])
        tooltip = " ".join((price_button.get("title", ""), price_button.get("data-original-title", ""))) if price_button else ""
        availability = ("out_of_stock" if price_button is None else
                        "preorder" if re.search(r"voor(?:notering|bestelling)|pre[ -]?order", tooltip, re.I) else
                        "in_stock")
        image = card.select_one("img[src]")
        record = {
            "source_url": url, "source_product_id": product_id, "artist": artist, "title": title,
            "format": carrier, "price": str(price) if price is not None else None,
            "regular_price": regular_price, "currency": "EUR", "availability": availability,
            "image_url": image.get("src") if image else None, "listing_url": listing_url,
            "shop_domain": config(shop)["domain"],
        }
        if url in seen:
            previous = seen[url]
            same = all(previous.get(key) == record.get(key)
                       for key in ("artist", "title", "format", "price", "availability"))
            if not (allow_duplicate_urls and same):
                raise ValueError(f"Duplicate or conflicting {config(shop)['name']} URL on one listing page")
            continue
        seen[url] = record
        rows.append(record)
    return rows


def parse_block_listing(shop: str, html: str, *, listing_url: str, requested_page: int) -> dict:
    safe_url(shop, listing_url)
    soup = BeautifulSoup(html, "html.parser")
    pager = BLOCK_PAGER.search(soup.get_text(" ", strip=True))
    if not pager:
        raise ValueError(f"{config(shop)['name']} AJAX listing pagination metadata missing")
    page, pages, shown, total = [int(re.sub(r"\D", "", value)) for value in pager.groups()]
    cards = soup.select(".productcard")
    if page != requested_page or not 1 <= page <= pages or shown != len(cards) or total < shown:
        raise ValueError(f"{config(shop)['name']} AJAX listing page/count mismatch")
    rows = _parse_cards(shop, html, listing_url=listing_url)
    return {"records": rows, "page": page, "pages": pages, "total": total,
            "shown": shown, "cards": len(cards)}


def parse_catalog_page(shop: str, html: str, *, listing_url: str, requested_page: int) -> dict:
    """Parse a static route made from one or more small public product blocks."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".productcard")
    pages = _last_page(soup, listing_url)
    if pages > 1:
        raise ValueError(f"{config(shop)['name']} static LP route has pagination but no AJAX listing block")
    records = _parse_cards(shop, html, listing_url=listing_url, allow_duplicate_urls=True) if cards else []
    return {"records": records, "page": requested_page, "pages": 1,
            "total": len(cards), "shown": len(cards), "cards": len(cards)}


def parse_detail(shop: str, html: str, *, source_url: str, listing_payload: dict) -> dict:
    cfg = config(shop)
    safe_url(shop, source_url, product=True)
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    if not canonical:
        raise ValueError(f"{cfg['name']} detail canonical URL missing")
    canonical_url = safe_url(shop, urljoin(cfg["base_url"], canonical.get("href", "")), product=True)
    source_id = re.match(r"^/(?:en|nl)/release/(\d+)/", urlsplit(source_url).path).group(1)
    canonical_id = re.match(r"^/(?:en|nl)/release/(\d+)/", urlsplit(canonical_url).path).group(1)
    if source_id != canonical_id or str(listing_payload.get("source_product_id") or source_id) != source_id:
        raise ValueError(f"{cfg['name']} detail canonical identity differs from listing")
    heading = soup.select_one("h1")
    if not heading:
        raise ValueError(f"{cfg['name']} product title missing")
    labels = [node for node in soup.select("small") if _text(node).casefold() in {"barcode", "ean", "gtin", "upc"}]
    explicit = []
    for label in labels:
        value = label.parent.select_one("strong") if label.parent else None
        if value:
            explicit.append(_text(value))
    codes = {strict_normalize_gtin(value) for value in explicit} - {None}
    if len(codes) > 1:
        raise ValueError(f"{cfg['name']} detail has conflicting explicit barcodes")
    ean = next(iter(codes), None)
    final_segment = urlsplit(source_url).path.rstrip("/").rsplit("/", 1)[-1]
    route_ean = strict_normalize_gtin(final_segment) if re.fullmatch(r"\d{8,14}", final_segment) else None
    if route_ean and ean and route_ean != ean:
        raise ValueError(f"{cfg['name']} route EAN conflicts with explicit detail barcode")
    og_image = soup.select_one('meta[property="og:image"]')
    detail_artist = _text(soup.select_one(".artist"))
    if detail_artist.strip() in {"@", "-"}:
        detail_artist = ""
    return {"ean": ean, "artist": detail_artist or listing_payload.get("artist"),
            "title": listing_payload.get("title") or _text(heading), "source_title_raw": _text(heading),
            "image_url": og_image.get("content") if og_image else listing_payload.get("image_url"),
            "ean_source": "explicit_detail_barcode" if ean else "missing_explicit_detail_barcode"}
