"""Independent, robots-aware LPos catalogue and explicit-EAN parser for Velvet Eindhoven."""
from __future__ import annotations

from decimal import Decimal
import re
from urllib.parse import urljoin, urlsplit, parse_qs
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from scripts.importers.common import strict_normalize_gtin

BASE_URL = "https://www.velveteindhoven.nl"
HOME_URL = BASE_URL + "/nl"
BLOCK_URL = BASE_URL + "/products/blockitems"
SHOP_DOMAIN = "velveteindhoven.nl"
USER_AGENT = "VinylofyVelvetEindhoven/1.0 (+https://www.vinylofy.com/)"
MIN_REQUEST_INTERVAL = 3.0
VINYL_MEDIA = {"6": "LP"}
VINYL_FORMAT = re.compile(r"^(?:\d+\s*-?\s*)?(?:LP|7\s*-?\s*inch(?:\s+single)?|10\s*-?\s*inch(?:\s+single)?|12\s*-?\s*inch(?:\s+maxi(?:-single)?)?)$", re.I)
PAGER = re.compile(r"Pagina\s+(\d+)\s+van totaal\s+([\d.]+)\.\s*Totaal resultaten:\s*([\d.]+)\.\s*\(getoond:\s*(\d+)\s+items\)", re.I)


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8"})
    return session


def _text(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def safe_url(url: str, *, product: bool = False) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in {SHOP_DOMAIN, "www." + SHOP_DOMAIN}
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.fragment):
        raise ValueError("Unsafe Velvet Eindhoven source URL")
    if product and not re.match(r"^/(?:nl|en)/release/[1-9]\d*/", parsed.path):
        raise ValueError("Invalid Velvet Eindhoven release URL")
    return url


def _robots_rules(text: str, url: str) -> bool:
    parsed = urlsplit(url)
    path = parsed.path + ("?" + parsed.query if parsed.query else "")
    applies = False
    best = -1
    allowed = True
    for raw in text.splitlines():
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


def robots_allowed(session: requests.Session, url: str) -> bool:
    safe_url(url)
    response = session.get(BASE_URL + "/robots.txt", timeout=(10, 30), allow_redirects=False)
    response.raise_for_status()
    return url_allowed(response.text, url)


def url_allowed(robots_text: str, url: str) -> bool:
    safe_url(url)
    parser = RobotFileParser()
    parser.set_url(BASE_URL + "/robots.txt")
    parser.parse(robots_text.splitlines())
    return parser.can_fetch(USER_AGENT, url) and _robots_rules(robots_text, url)


def block_config(home_html: str) -> dict:
    soup = BeautifulSoup(home_html, "html.parser")
    block = next((node for node in soup.select('[id^="items"]') if node.select(".productcard")), None)
    if not block:
        raise ValueError("Velvet Eindhoven public catalogue block was not found")
    block_id = block.get("id", "").removeprefix("items")
    if not block_id.isdigit():
        raise ValueError("Invalid public catalogue block identity")
    payload = {}
    for key in ("g", "t", "m", "s", "d", "v", "l", "p", "fsmin", "fsmax", "pricemin", "pricemax",
                "releasemin", "releasemax", "onlistonly", "pgonly", "eas", "ets", "ssb", "view", "sort",
                "direction", "showreleases", "wholesalers"):
        field = soup.find(id=key + block_id)
        if field and field.get("value"):
            payload[key] = field["value"]
    media = {}
    for field in soup.select(f'input[name="media{block_id}"][type="checkbox"]'):
        label = soup.find("label", attrs={"for": field.get("id")})
        if label:
            media[field.get("value", "")] = _text(label)
    if media.get("6", "").casefold() != "lp" or media.get("32", "").casefold() != "cd":
        raise ValueError("Public media controls changed; refusing to collect a mixed catalog")
    token = soup.select_one('meta[name="csrfToken"],input[name="_csrfToken"]')
    csrf = (token.get("content") or token.get("value")) if token else None
    if not csrf:
        raise ValueError("Velvet Eindhoven public session token missing")
    # The interface exposes limits through 192, but this endpoint currently
    # caps the response at 100. Stay at the observed response limit.
    return {"block_id": block_id, "payload": payload, "csrf": csrf,
            "formats": media, "limit": 100}


def page_payload(config: dict, page: int) -> dict:
    if not 1 <= page <= 1000:
        raise ValueError("Unsafe Velvet Eindhoven page number")
    return {**config["payload"], "blockid": config["block_id"], "media": "6",
            "instockonly": "false", "p": "true", "limit": str(config["limit"]), "page": str(page)}


def post_headers(config: dict, referer: str) -> dict:
    return {"X-CSRF-Token": config["csrf"], "X-Requested-With": "XMLHttpRequest", "Referer": referer}


def parse_listing(html: str, *, requested_page: int, listing_url: str = BLOCK_URL) -> dict:
    safe_url(listing_url)
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".productcard")
    pager = PAGER.search(soup.get_text(" ", strip=True))
    if not pager:
        raise ValueError("Velvet Eindhoven listing pagination metadata missing")
    page, pages, total, shown = (int(value.replace(".", "")) for value in pager.groups())
    if page != requested_page or not 1 <= page <= pages or shown != len(cards) or total < shown:
        raise ValueError("Velvet Eindhoven listing page/count mismatch")
    rows = []
    seen = set()
    for card in cards:
        anchor = card.select_one('a[href*="/release/"][hreflang]') or card.select_one('a[href*="/release/"]')
        if not anchor:
            raise ValueError("Velvet Eindhoven product card lost its release URL")
        url = safe_url(urljoin(BASE_URL, anchor["href"]), product=True)
        product_id = re.match(r"^/(?:nl|en)/release/(\d+)/", urlsplit(url).path).group(1)
        if url in seen:
            raise ValueError("Duplicate Velvet Eindhoven product URL on one page")
        seen.add(url)
        title_bits = anchor.select("span")
        artist = _text(anchor.select_one(".artist"))
        title = _text(title_bits[-1]) if len(title_bits) > 1 else _text(anchor)
        carrier = _text(card.select_one(".carrier"))
        if not artist or not title or not VINYL_FORMAT.fullmatch(carrier):
            raise ValueError("Velvet Eindhoven artist/title/vinyl format could not be verified")
        button = card.select_one('[onclick^="add_to_cart"], [onclick^="add_to_cart_limited"]')
        if button is None:
            price_nodes = [node for node in card.select(".btn-lpos") if "€" in _text(node)]
            button = price_nodes[0] if len(price_nodes) == 1 else None
        regular_price = None
        if button:
            price_copy = BeautifulSoup(str(button), "html.parser")
            old_values = []
            for old in price_copy.select("del,s,strike,.old-price,[style*=line-through]"):
                old_values.extend(re.findall(r"€\s*([\d.]+,[\d]{2})", _text(old)))
                old.decompose()
            amounts = re.findall(r"€\s*([\d.]+,[\d]{2})", _text(price_copy))
            if old_values:
                regular_price = old_values[0].replace(".", "").replace(",", ".")
        else:
            amounts = []
        price = Decimal(amounts[0].replace(".", "").replace(",", ".")) if len(amounts) == 1 else None
        if price is not None and price <= 0:
            raise ValueError("Velvet Eindhoven listing contained a non-positive price")
        tooltip = " ".join((button.get("title", ""), button.get("data-original-title", ""))) if button else ""
        if button is None:
            availability = "out_of_stock"
        elif re.search(r"voor(?:notering|bestelling)|pre[ -]?order", tooltip, re.I):
            availability = "preorder"
        else:
            availability = "in_stock"
        image = card.select_one("img[src]")
        rows.append({"source_url": url, "source_product_id": product_id, "artist": artist, "title": title,
                     "format": carrier, "price": str(price) if price is not None else None,
                     "regular_price": regular_price,
                     "currency": "EUR", "availability": availability,
                     "image_url": image.get("src") if image else None,
                     "listing_url": listing_url})
    return {"records": rows, "page": page, "pages": pages, "total": total, "shown": shown}


def parse_detail(html: str, *, source_url: str, listing_payload: dict) -> dict:
    safe_url(source_url, product=True)
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    if not canonical:
        raise ValueError("Velvet Eindhoven detail canonical URL missing")
    canonical_url = safe_url(urljoin(BASE_URL, canonical.get("href", "")), product=True)
    expected_id = listing_payload.get("source_product_id")
    canonical_id = re.match(r"^/(?:nl|en)/release/(\d+)/", urlsplit(canonical_url).path).group(1)
    source_id = re.match(r"^/(?:nl|en)/release/(\d+)/", urlsplit(source_url).path).group(1)
    if canonical_id != source_id or (expected_id and str(expected_id) != source_id):
        raise ValueError("Velvet Eindhoven detail identity does not match listing product")
    heading = soup.select_one("h1")
    if not heading:
        raise ValueError("Velvet Eindhoven product title missing")
    labels = [node for node in soup.select("small") if _text(node).casefold() in {"barcode", "ean", "gtin", "upc"}]
    explicit = []
    for label in labels:
        value = label.parent.select_one("strong") if label.parent else None
        if value:
            explicit.append(_text(value))
    codes = {strict_normalize_gtin(value) for value in explicit}
    codes.discard(None)
    if len(codes) > 1:
        raise ValueError("Velvet Eindhoven detail has conflicting explicit barcodes")
    ean = next(iter(codes), None)
    name = _text(heading)
    artist = _text(soup.select_one(".artist")) or listing_payload.get("artist")
    title = listing_payload.get("title") or name
    image = soup.select_one('meta[property="og:image"]')
    return {"ean": ean, "artist": artist, "title": title, "source_title_raw": name,
            "image_url": image.get("content") if image else listing_payload.get("image_url"),
            "ean_source": "explicit_detail_barcode" if ean else "missing_explicit_detail_barcode"}

