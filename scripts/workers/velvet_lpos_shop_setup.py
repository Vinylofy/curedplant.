"""Register Velvet Breda and Velvet Donner as separate NL record stores."""
from __future__ import annotations

import os
import argparse

import psycopg

from scripts.scrapers.velvet_lpos import SHOPS


def ensure_shop(conn, shop: str) -> dict:
    cfg = SHOPS[shop]
    domain, name = cfg["domain"], cfg["name"]
    home_url = cfg["base_url"] + cfg["home_path"]
    with conn.cursor() as cur:
        cur.execute("""select id from public.shops
                       where regexp_replace(lower(domain),'^www\\.','')=%s""", (domain,))
        rows = cur.fetchall()
        if len(rows) > 1:
            raise RuntimeError(f"Multiple shop rows normalize to {domain}")
        if rows:
            shop_id = rows[0][0]
            cur.execute("""update public.shops set name=%s,domain=%s,country='NL',is_active=true,
                           shop_type=coalesce(shop_type,'physical_record_store'),updated_at=now()
                           where id=%s""", (name, domain, shop_id))
        else:
            cur.execute("""insert into public.shops(name,domain,country,is_active,shop_type)
                           values (%s,%s,'NL',true,'physical_record_store') returning id""",
                        (name, domain))
            shop_id = cur.fetchone()[0]
        # A destination record enables the NL market. Shipping amounts remain
        # absent until independently verified; no free-shipping rule is guessed.
        cur.execute("""insert into public.shop_shipping_destinations
                       (shop_id,country_code,status,source_url,verified_at,note)
                       values (%s,'NL','confirmed',%s,now(),%s)
                       on conflict (shop_id,country_code) do update set
                         status='confirmed',source_url=excluded.source_url,
                         verified_at=now(),note=excluded.note
                       where (shop_shipping_destinations.status,shop_shipping_destinations.source_url,
                              shop_shipping_destinations.note) is distinct from
                             (excluded.status,excluded.source_url,excluded.note)""",
                    (shop_id, home_url,
                     "Nederlandse fysieke platenzaak/webshop. Verzendtarief niet onafhankelijk geverifieerd; blijft onbekend."))
        cur.execute("""select status,source_url from public.shop_shipping_destinations
                       where shop_id=%s and country_code='NL'""", (shop_id,))
        if cur.fetchone() != ("confirmed", home_url):
            raise RuntimeError(f"{name} NL destination postcondition failed")
        cur.execute("select id,domain,country,is_active,shop_type from public.shops where id=%s", (shop_id,))
        verified = cur.fetchone()
        if not verified or verified[1:] != (domain, "NL", True, "physical_record_store"):
            raise RuntimeError(f"{name} shop registration postcondition failed")
        return {"shop_id": str(verified[0]), "name": name, "domain": domain,
                "country": "NL", "shipping_cost": "unknown"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shop", choices=sorted(SHOPS), required=True)
    args = parser.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        print("[VELVET-SHOP-SETUP]", ensure_shop(conn, args.shop), flush=True)


if __name__ == "__main__":
    main()
