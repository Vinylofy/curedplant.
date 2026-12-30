"""Synchronise approved onboarding entries into the Cured Plant shop registry.

This is the bridge between the onboarding ledger and the separate price/EAN
Actions. It is idempotent and never marks a shop integrated; that transition
belongs after both production workers report healthy runs.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


COUNTRY_TLDS = {
    "uk": "GB", "au": "AU", "ca": "CA", "se": "SE", "de": "DE", "dk": "DK",
    "jp": "JP", "in": "IN", "ie": "IE", "nl": "NL", "fr": "FR", "es": "ES",
    "it": "IT", "be": "BE", "at": "AT", "ch": "CH", "no": "NO", "fi": "FI",
    "pl": "PL", "pt": "PT", "cz": "CZ", "gr": "GR", "nz": "NZ", "za": "ZA",
    "br": "BR", "mx": "MX", "ar": "AR", "cl": "CL", "co": "CO", "us": "US",
    "ru": "RU", "ua": "UA", "tr": "TR", "il": "IL", "sg": "SG", "my": "MY",
    "id": "ID", "kr": "KR", "hk": "HK", "tw": "TW", "cn": "CN", "is": "IS",
    "ro": "RO", "hu": "HU", "sk": "SK", "si": "SI", "hr": "HR", "bg": "BG",
    "lt": "LT", "lv": "LV", "ee": "EE", "rs": "RS", "ba": "BA", "mt": "MT",
    "cy": "CY", "lu": "LU", "li": "LI", "ae": "AE", "sa": "SA",
}


def infer_origin_country(domain: str) -> str | None:
    """Use a country-code TLD as origin evidence; generic TLDs stay unknown."""
    labels = domain.lower().rstrip(".").split(".")
    return COUNTRY_TLDS.get(labels[-1]) if labels else None


def display_name(domain: str) -> str:
    value = re.sub(r"\.(?:com|net|org|co\.uk|com\.au|ca|de|dk|jp|shop)$", "", domain, flags=re.I)
    return re.sub(r"[-_]+", " ", value).strip().title()


def sync_config(ledger: dict, config: dict, limit: int = 20) -> tuple[dict, dict]:
    shops = {item["key"]: dict(item) for item in config.get("shops", [])}
    added = updated = pending_shipping = 0
    candidates = []
    for entry in ledger.get("awaiting_integration", []):
        result = entry.get("last_result") or {}
        route = result.get("route")
        currency = result.get("currency") or entry.get("currency")
        shipping = result.get("shipping") or {}
        current = shops.get(entry["key"])
        confirmed = bool(route and currency and shipping.get("status") == "confirmed")
        inferred_country = infer_origin_country(entry["domain"])
        # Do not let old awaiting entries consume every run. Revisit an active
        # shop only when its new result is unverified (so it can be removed),
        # or revisit a confirmed entry only when its onboarding run changed.
        needs_sync = (
            (current is None and confirmed)
            or (current is not None and not confirmed)
            or (confirmed and current is not None
                and (current.get("source_run") != entry.get("onboarding_run")
                     or (not current.get("country") and inferred_country)))
        )
        if needs_sync:
            candidates.append(entry)
    for entry in candidates[:limit]:
        result = entry.get("last_result") or {}
        route = result.get("route")
        currency = result.get("currency") or entry.get("currency")
        shipping = result.get("shipping") or {}
        if not route or not currency or shipping.get("status") != "confirmed":
            # Keep unverified shops out of the active registry. They remain in
            # the ledger and can be re-promoted after shipping requalification.
            shops.pop(entry["key"], None)
            pending_shipping += 1
            continue
        current = shops.get(entry["key"])
        if current is None:
            current = {
                "key": entry["key"],
                "name": display_name(entry["domain"]),
                "domain": entry["domain"],
                "country": inferred_country,
                "currency": currency,
                "catalog_route": route,
                "source_run": entry.get("onboarding_run"),
            }
            added += 1
        else:
            updated += 1
            current["currency"] = currency
            current["catalog_route"] = route
            current["source_run"] = entry.get("onboarding_run")
            if not current.get("country"):
                current["country"] = infer_origin_country(entry["domain"])
        shops[entry["key"]] = current
    output = dict(config)
    output["shops"] = sorted(shops.values(), key=lambda item: item["key"])
    return output, {"added": added, "updated": updated, "shipping_pending": pending_shipping,
                    "total": len(output["shops"])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/onboarded-shops.json"))
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--write", action="store_true", help="replace the config file")
    args = parser.parse_args()
    if not 1 <= args.limit <= 20:
        parser.error("limit must be between 1 and 20")
    ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
    config = json.loads(args.config.read_text(encoding="utf-8"))
    output, summary = sync_config(ledger, config, args.limit)
    if args.write:
        args.config.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
