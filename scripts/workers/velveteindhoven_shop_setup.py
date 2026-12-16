"""Register Velvet Eindhoven as its own NL shop; shipping costs remain unknown."""
from __future__ import annotations

import os

import psycopg

SHOP_NAME = "Velvet Eindhoven"
SHOP_DOMAIN = "velveteindhoven.nl"
HOME_URL = "https://www.velveteindhoven.nl/nl"


def ensure_shop(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("""select id from public.shops
                       where regexp_replace(lower(domain),'^www\\.','')=%s""", (SHOP_DOMAIN,))
        shops = cur.fetchall()
        if len(shops) > 1:
            raise RuntimeError(f"Multiple shop rows normalize to {SHOP_DOMAIN}")
        if shops:
            shop_id = shops[0][0]
            cur.execute("""update public.shops set name=%s,domain=%s,country='NL',is_active=true,
                           shop_type=coalesce(shop_type,'physical_record_store'),updated_at=now()
                           where id=%s""", (SHOP_NAME, SHOP_DOMAIN, shop_id))
        else:
            cur.execute("""insert into public.shops(name,domain,country,is_active,shop_type)
                           values (%s,%s,'NL',true,'physical_record_store') returning id""",
                        (SHOP_NAME, SHOP_DOMAIN))
            shop_id = cur.fetchone()[0]
        cur.execute("""insert into public.shop_shipping_destinations
                       (shop_id,country_code,status,source_url,verified_at,note)
                       values (%s,'NL','confirmed',%s,now(),%s)
                       on conflict (shop_id,country_code) do update set
                         status='confirmed',source_url=excluded.source_url,
                         verified_at=excluded.verified_at,note=excluded.note
                       where (shop_shipping_destinations.status,shop_shipping_destinations.source_url,
                              shop_shipping_destinations.note) is distinct from
                             (excluded.status,excluded.source_url,excluded.note)""",
                    (shop_id, HOME_URL,
                     "Velvet Eindhoven offers delivery within the Netherlands; shipping cost not verified."))
        cur.execute("""select status,source_url from public.shop_shipping_destinations
                       where shop_id=%s and country_code='NL'""", (shop_id,))
        if cur.fetchone() != ("confirmed", HOME_URL):
            raise RuntimeError("Velvet Eindhoven NL shipping destination postcondition failed")
        cur.execute("""insert into public.shop_shipping_rules
                       (shop_id,shop_slug,shop_name,country_code,currency,shipping_cost_cents,
                        free_shipping_threshold_cents,shipping_logic,shipping_note,confidence,
                        source_url,verified_at,active)
                       values (%s,'velveteindhoven',%s,'NL','EUR',750,null,'flat',%s,
                               'verified',%s,now(),true)
                       on conflict (shop_slug,country_code) do update set
                         shop_id=excluded.shop_id,shop_name=excluded.shop_name,currency=excluded.currency,
                         shipping_cost_cents=excluded.shipping_cost_cents,
                         free_shipping_threshold_cents=null,shipping_logic='flat',
                         shipping_note=excluded.shipping_note,confidence='verified',
                         source_url=excluded.source_url,verified_at=now(),active=true,
                         rules_version=public.shop_shipping_rules.rules_version+1,updated_at=now()
                       where (public.shop_shipping_rules.shop_id,public.shop_shipping_rules.shop_name,
                              public.shop_shipping_rules.currency,public.shop_shipping_rules.shipping_cost_cents,
                              public.shop_shipping_rules.free_shipping_threshold_cents,
                              public.shop_shipping_rules.shipping_logic,public.shop_shipping_rules.shipping_note,
                              public.shop_shipping_rules.source_url,public.shop_shipping_rules.active)
                         is distinct from
                             (excluded.shop_id,excluded.shop_name,excluded.currency,
                              excluded.shipping_cost_cents,null,'flat',excluded.shipping_note,
                              excluded.source_url,true)""",
                    (shop_id, SHOP_NAME, "Door gebruiker bevestigd: €7,50 verzending, ongeacht ordergrootte.", HOME_URL))
        cur.execute("""select shipping_cost_cents,free_shipping_threshold_cents,shipping_logic,active
                       from public.shop_shipping_rules where shop_id=%s and shop_slug='velveteindhoven'
                       and country_code='NL'""", (shop_id,))
        if cur.fetchone() != (750, None, "flat", True):
            raise RuntimeError("Velvet Eindhoven NL shipping-rule postcondition failed")
        return {"shop_id": str(shop_id), "shop_type": "physical_record_store",
                "destination": "NL confirmed", "shipping_cost_cents": 750, "shipping_logic": "flat"}


def main() -> None:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        result = ensure_shop(conn)
    print("[VELVET-EINDHOVEN-SHOP-SETUP]", result, flush=True)


if __name__ == "__main__":
    main()
