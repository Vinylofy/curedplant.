"""Conservative extraction of public shipping destinations and charges.

This module intentionally confirms only explicit shipping language.  A shop
address, a currency symbol, or a country mentioned in a privacy policy is not
treated as proof that the shop delivers there.
"""
from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit


COUNTRIES = {
    "US": ("united states", "usa", "u.s.a.", "u.s.", "us"),
    "CA": ("canada",),
    "GB": ("united kingdom", "uk", "great britain"),
    "AU": ("australia",),
    "NZ": ("new zealand",),
    "NL": ("netherlands", "the netherlands", "holland"),
    "BE": ("belgium",),
    "DE": ("germany",),
    "FR": ("france",),
    "ES": ("spain",),
    "IT": ("italy",),
    "AT": ("austria",),
    "CH": ("switzerland",),
    "DK": ("denmark",),
    "SE": ("sweden",),
    "NO": ("norway",),
    "FI": ("finland",),
    "IE": ("ireland",),
}
SHIPPING_WORDS = re.compile(r"\b(?:ship(?:s|ping)?|deliver(?:s|y)?|postage|dispatch(?:es)?|mail(?:ing)?)\b", re.I)
WORLDWIDE = re.compile(r"\b(?:worldwide|world[- ]wide|international(?:ly)?|all countries|everywhere)\b", re.I)
NEGATIVE_SHIPPING = re.compile(r"\b(?:no|not|never|cannot|can't|do not|don't)\s+(?:ship|shipping|deliver|delivery)\b", re.I)
EXPLICIT_COST = re.compile(
    r"(?:(?:shipping|postage|delivery|deliver)\D{0,40})?(?P<currency>[$€£]|USD|EUR|GBP|CAD|AUD)\s*(?P<amount>\d+(?:[.,]\d{1,2})?)",
    re.I,
)
FREE_COST = re.compile(r"\bfree\s+(?:shipping|delivery|postage)\b", re.I)


def visible_text(body: bytes) -> str:
    text = body.decode("utf-8", "replace")
    text = re.sub(r"<script\b[^>]*>.*?</script\s*>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style\s*>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def candidate_links(home_url: str, homepage: bytes) -> list[str]:
    html_body = homepage.decode("utf-8", "replace")
    links = re.findall(r"\bhref\s*=\s*['\"]([^'\"]+)['\"]", html_body, re.I)
    # Some themes use a generic /help or /support URL with a visible
    # "Shipping" label. Include those links too, but still cap the requests.
    for href, label in re.findall(
        r"<a\b[^>]*\bhref\s*=\s*['\"]([^'\"]+)['\"][^>]*>(.*?)</a>",
        html_body, re.I | re.S,
    ):
        if re.search(r"shipping|delivery|postage|freight", re.sub(r"<[^>]+>", " ", label), re.I):
            links.append(href)
    preferred = [home_url]
    for link in links:
        url = urljoin(home_url, html.unescape(link))
        if urlsplit(url).scheme != "https" or urlsplit(url).netloc != urlsplit(home_url).netloc:
            continue
        if re.search(r"(?:shipping|delivery|postage|faq|contact|about|policy|legal|terms)", url, re.I):
            preferred.append(url.split("#", 1)[0])
    origin = f"{urlsplit(home_url).scheme}://{urlsplit(home_url).netloc}"
    for path in ("/shipping", "/delivery", "/pages/shipping", "/policies/shipping-policy",
                 "/pages/delivery", "/pages/faq", "/pages/contact", "/contact", "/faq"):
        preferred.append(origin + path)
    result = []
    for url in preferred:
        if url not in result:
            result.append(url)
    return result[:8]


def _country_mentions(text: str, code: str, names: tuple[str, ...]) -> list[str]:
    found = []
    for name in names:
        pattern = r"\b" + re.escape(name) + r"\b" if name.isalpha() else re.escape(name)
        for match in re.finditer(pattern, text, re.I):
            window = text[max(0, match.start() - 100): match.end() + 100]
            if NEGATIVE_SHIPPING.search(window):
                continue
            if SHIPPING_WORDS.search(window) or WORLDWIDE.search(window):
                found.append(code)
                break
    return found


def verify_shipping(home_url: str, homepage: bytes, fetch, can_fetch=lambda _url: True) -> dict:
    """Return conservative shipping evidence using at most eight public pages.

    ``fetch`` must raise/return no value for blocked pages.  A failed optional
    policy page is recorded as a skipped source; it does not trigger retries.
    """
    evidence = []
    destinations: dict[str, dict] = {}
    for url in candidate_links(home_url, homepage):
        if not can_fetch(url):
            continue
        try:
            body = homepage if url.rstrip("/") == home_url.rstrip("/") else fetch(url)
        except Exception as exc:  # source-specific transport failures are evidence
            evidence.append({"url": url, "status": "unavailable", "reason": type(exc).__name__})
            continue
        text = visible_text(body)
        if not SHIPPING_WORDS.search(text) and not WORLDWIDE.search(text):
            continue
        page_destinations = set()
        for code, names in COUNTRIES.items():
            page_destinations.update(_country_mentions(text, code, names))
        if WORLDWIDE.search(text):
            # Worldwide/international shipping is explicit evidence for common
            # destinations, but does not invent a full country list.
            page_destinations.update({"US", "CA", "GB", "AU", "NZ", "NL", "BE", "DE", "FR"})
        costs = []
        if FREE_COST.search(text):
            costs.append({"kind": "free_shipping", "raw": "free shipping"})
        for match in EXPLICIT_COST.finditer(text):
            costs.append({"kind": "explicit", "currency": match.group("currency").upper(),
                          "amount": match.group("amount"), "raw": match.group(0)})
        for code in sorted(page_destinations):
            destinations.setdefault(code, {"status": "confirmed", "source_url": url, "costs": costs})
        evidence.append({"url": url, "status": "parsed", "destinations": sorted(page_destinations), "costs": costs})
    return {
        "status": "confirmed" if destinations else "unknown",
        "destinations": destinations,
        "sources": evidence,
    }
