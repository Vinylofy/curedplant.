"""EAN-gated Five Buck Bin import; product and price writes use the existing contract."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from scripts.importers.common import (CanonicalRecord, ImportConfig, infer_artist_title,
    normalize_text, parse_price, parse_timestamp, strict_normalize_gtin)
from scripts.importers.contracts import ImportFileLayout, ShopImporterDefinition
from scripts.importers.runner import run_registered_importer


CONFIG = ImportConfig(shop_name="Five Buck Bin", shop_domain="fivebuckbin.com",
                      shop_country="US", currency="USD")


def map_fivebuckbin_row(row: dict, line_number: int):
    if row.get("product_type") != "New Vinyl Record":
        return None, "new_vinyl_not_verified"
    if normalize_text(row.get("detail_status")) != "ok":
        return None, "detail_not_verified"
    ean = strict_normalize_gtin(row.get("ean"))
    price = parse_price(row.get("price"))
    url = normalize_text(row.get("product_url"))
    variant_id = normalize_text(row.get("variant_id"))
    artist, title = infer_artist_title(row.get("artist"), row.get("title"))
    if not ean or not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", row.get("ean", "")):
        return None, "missing_or_invalid_ean"
    parsed = urlsplit(url)
    variant = parse_qs(parsed.query).get("variant")
    if (parsed.scheme != "https" or parsed.netloc != "fivebuckbin.com"
            or not re.fullmatch(r"/products/[^/]+", parsed.path)
            or not re.fullmatch(r"[1-9][0-9]*", variant_id)
            or variant != [variant_id]):
        return None, "invalid_variant_url"
    if price is None or price <= 0 or normalize_text(row.get("currency")) != "USD":
        return None, "invalid_price_or_currency"
    if not artist or not title:
        return None, "missing_artist_or_title"
    availability = normalize_text(row.get("availability"))
    if availability not in {"in_stock", "out_of_stock"}:
        return None, "invalid_availability"
    return CanonicalRecord(
        source_row_number=line_number, shop_name=CONFIG.shop_name,
        shop_domain=CONFIG.shop_domain, shop_country=CONFIG.shop_country,
        ean=ean, artist=artist, title=title, format_label="Vinyl", cover_url=None,
        product_url=url, price=price, currency="USD", availability=availability,
        captured_at=parse_timestamp(row.get("scraped_at")),
        product_handle=variant_id,
        detail_status="ok", is_secondhand=False, raw=row,
        gtin_normalized=ean,
    ), None


SHOP_DEFINITION = ShopImporterDefinition(
    key="fivebuckbin", config=CONFIG,
    importer_module="scripts.importers.import_fivebuckbin",
    scraper_command_env="VINYLOFY_SCRAPER_CMD_FIVEBUCKBIN", storage_prefix="fivebuckbin",
    files=ImportFileLayout(csv_output_path="data/raw/fivebuckbin/fivebuckbin_products.csv",
                           rejects_path="output/fivebuckbin_rejects.csv",
                           summary_path="output/fivebuckbin_import_summary.json"),
    row_mapper=map_fivebuckbin_row,
    description="Import Five Buck Bin new-vinyl, variant-specific EAN records",
    required_columns=("product_type", "product_url", "variant_id", "ean", "artist", "title", "price",
                      "currency", "availability", "scraped_at", "detail_status"),
    tags=("vinyl", "shopify", "listing-first", "barcode-gated"),
    include_in_all=False,
)


def main() -> None:
    run_registered_importer(SHOP_DEFINITION)


if __name__ == "__main__":
    main()
