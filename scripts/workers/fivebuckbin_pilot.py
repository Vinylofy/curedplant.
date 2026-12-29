"""Atomic first US pilot for the reviewed, locally verified Five Buck Bin variant."""
import argparse
from decimal import Decimal
import os
from pathlib import Path

import psycopg

from scripts.importers.common import read_and_filter, upsert_product, upsert_price, maybe_insert_history, now_utc
from scripts.importers.import_fivebuckbin import SHOP_DEFINITION

DOMAIN = "fivebuckbin.com"
GTIN = "00602465149753"
URL = "https://fivebuckbin.com/products/baby-face-willette-stop-and-listen?variant=52098607317287"
SHIP = "https://fivebuckbin.com/pages/how-we-ship"


def reviewed_record():
    records, _ = read_and_filter(Path(SHOP_DEFINITION.files.csv_output_path), SHOP_DEFINITION.row_mapper)
    matches = [r for r in records if r.gtin_normalized == GTIN and r.product_url == URL]
    if len(matches) != 1:
        raise ValueError("Reviewed variant missing or conflicting in current pilot")
    record = matches[0]
    if (record.currency, record.price, record.availability) != ("USD", 27, "in_stock"):
        raise ValueError("Reviewed variant price, currency or availability changed")
    return record


def verify(cur):
    cur.execute("""select pr.price,pr.currency,pr.availability,pr.product_url,pr.is_active
        from public.shops s join public.prices pr on pr.shop_id=s.id
        join public.products p on p.id=pr.product_id
        join public.shop_shipping_destinations d on d.shop_id=s.id and d.country_code='US'
        where s.domain=%s and s.is_active and s.country='US' and d.status='confirmed'
        and p.gtin_normalized=%s""", (DOMAIN, GTIN))
    if cur.fetchall() != [(Decimal("27"), "USD", "in_stock", URL, True)]:
        raise ValueError("Pilot postcondition failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    record = reviewed_record()
    if not args.write:
        print("Verified one unique new-vinyl variant, 27 USD, in stock.")
        return
    with psycopg.connect(os.environ["DATABASE_URL"], prepare_threshold=None) as conn, conn.cursor() as cur:
        cur.execute("set local lock_timeout='5s'")
        cur.execute("set local statement_timeout='30s'")
        cur.execute("select pg_advisory_xact_lock(hashtext(%s))", ("shop-onboarding:" + DOMAIN,))
        cur.execute("select status,currency from public.markets where country_code='US'")
        if cur.fetchone() not in (("prepared", "USD"), ("active", "USD")):
            raise ValueError("US market contract differs")
        cur.execute("""select domain from public.shops where
                    regexp_replace(lower(domain),'^www\\.','')=%s or
                    regexp_replace(lower(name),'[^a-z0-9]','','g')='fivebuckbin'""", (DOMAIN,))
        existing = cur.fetchall()
        if existing:
            if existing != [(DOMAIN,)]:
                raise ValueError("Existing alias or ambiguous store")
            verify(cur)
            print("Pilot already present and verified.")
            return
        cur.execute("""insert into public.shops(name,domain,country,is_active,shop_type)
                       values ('Five Buck Bin',%s,'US',true,'online_shop') returning id""", (DOMAIN,))
        shop_id = cur.fetchone()[0]
        cur.execute("""insert into public.shop_shipping_destinations
                       (shop_id,country_code,status,source_url,verified_at,note)
                       values (%s,'US','confirmed',%s,now(),'USPS domestic. Rates calculated at checkout.')""",
                    (shop_id, SHIP))
        product_id, _ = upsert_product(cur, record)
        upsert_price(cur, product_id, shop_id, record, now_utc())
        maybe_insert_history(cur, product_id, shop_id, record)
        verify(cur)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        cur.execute("set transaction read only")
        verify(cur)
    print("Committed and independently verified one US shop, one confirmed destination and one USD offer.")


if __name__ == "__main__":
    main()
