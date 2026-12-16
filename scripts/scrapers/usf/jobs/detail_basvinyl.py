"""Pure HTML parser for Bas Vinyl's product-detail EAN evidence."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from scripts.importers.common import strict_normalize_gtin
from scripts.scrapers import basvinyl


def parse_product_page(html: str, source_url: str, listing_payload: dict | None = None) -> dict:
    payload = listing_payload or {}
    requested = urlsplit(basvinyl.canonical_product_url(source_url))
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    final_url = urlsplit(basvinyl.canonical_product_url(canonical.get("href"))) if canonical and canonical.get("href") else requested
    if final_url.hostname != requested.hostname or final_url.path.rstrip("/") != requested.path.rstrip("/"):
        raise ValueError("Bas Vinyl detail page canonical URL does not match the catalog listing")

    ean = basvinyl.extract_ean(html)
    source_title_raw = basvinyl.clean(payload.get("title_raw") or payload.get("name"))
    h1 = soup.select_one("h1.product_title, h1")
    detail_title_raw = basvinyl.clean(h1.get_text(" ", strip=True)) if h1 else ""
    title_source = detail_title_raw or source_title_raw
    page_artist, page_title = basvinyl.split_artist_title(title_source)
    artist = basvinyl.clean(payload.get("artist")) or page_artist
    title = basvinyl.clean(payload.get("title")) or page_title or title_source
    image = soup.select_one(".woocommerce-product-gallery__image a[href], .woocommerce-product-gallery img")
    image_url = (image.get("href") or image.get("src") or "") if image else ""
    if not image_url:
        og_image = soup.select_one('meta[property="og:image"]')
        image_url = og_image.get("content", "") if og_image else ""
    if image_url:
        parsed_image = urlsplit(image_url)
        if parsed_image.scheme != "https" or (parsed_image.hostname or "").lower().removeprefix("www.") != basvinyl.SHOP_DOMAIN:
            image_url = ""
    return {"ean": ean, "artist": artist, "title": title, "image_url": image_url or payload.get("image_url"),
            "source_title_raw": title_source, "ean_source": "explicit_detail_label_or_product_schema" if ean else None}
