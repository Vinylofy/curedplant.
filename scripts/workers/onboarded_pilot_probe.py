"""Bounded read-only source probe for explicitly selected onboarded shops."""
import argparse
import json

from scripts.workers.onboarded_shop import Source, catalog_page_url, is_new_vinyl, load_shop, variant_barcode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shops", nargs="+")
    args = parser.parse_args()
    failed = False
    for key in args.shops:
        try:
            shop = load_shop(key)
            source = Source(shop)
            size = int(shop.get("catalog_page_size", 250))
            page = source.json(catalog_page_url(shop["catalog_route"], 1, size))
            products = page.get("products")
            if not isinstance(products, list):
                raise ValueError("catalog response has no products list")
            candidates = []
            for product in products:
                for variant in product.get("variants", []):
                    if product.get("handle") and is_new_vinyl(product, variant) and not variant_barcode(variant):
                        candidates.append((product["handle"], str(variant.get("id"))))
            results = []
            for handle, variant_id in candidates[:3]:
                data = source.json(f"{source.origin}/products/{handle}.js")
                variants = data.get("variants")
                if not isinstance(variants, list):
                    raise ValueError("detail response has no variants list")
                variant = next((v for v in variants if str(v.get("id")) == variant_id), None)
                results.append({"handle": handle, "variant_present": variant is not None,
                                "ean_found": bool(variant and variant_barcode(variant))})
            print(json.dumps({"shop": key, "catalog_products": len(products), "detail_sample": results}), flush=True)
        except Exception as exc:
            failed = True
            print(json.dumps({"shop": key, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
