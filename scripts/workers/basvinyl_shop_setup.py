"""Register Bas Vinyl plus its source-verified NL/BE shipping destinations."""
from __future__ import annotations

import os

import psycopg


SHOP_NAME = "Bas Vinyl"
SHOP_DOMAIN = "basvinyl.nl"
SHOP_SLUG = "basvinyl"
POLICY_URL = "https://basvinyl.nl/verzenden-retour/"

SHIPPING = (
    ("NL", 695, 7500, "threshold",
     "LP-pakket: €6,95; gratis verzending vanaf €75 volgens de verzendpagina."),
    ("BE", 1250, None, "flat",
     "PostNL-checkoutrate voor 1 LP naar postcode 1000, Brussel: €10,33 excl. btw + €2,17 btw = €12,50 totaal; gratis winkelafhaling is apart."),
)


def ensure_shop_and_shipping(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("""select id from public.shops
                       where regexp_replace(lower(domain),'^www\\.','')=%s""", (SHOP_DOMAIN,))
        shops = cur.fetchall()
        if len(shops) > 1:
            raise RuntimeError(f"Multiple shop rows normalize to {SHOP_DOMAIN}")
        if not shops:
            cur.execute("""insert into public.shops(name,domain,country,is_active,shop_type)
                           values (%s,%s,'NL',true,'physical_record_store') returning id""",
                        (SHOP_NAME, SHOP_DOMAIN))
            shop_id = cur.fetchone()[0]
        else:
            shop_id = shops[0][0]
            cur.execute("""update public.shops set name=%s,domain=%s,country='NL',is_active=true,
                           shop_type=coalesce(shop_type,'physical_record_store'),updated_at=now()
                           where id=%s""", (SHOP_NAME, SHOP_DOMAIN, shop_id))

        for country, cost, threshold, logic, note in SHIPPING:
            cur.execute("""insert into public.shop_shipping_destinations
                           (shop_id,country_code,status,source_url,verified_at,note)
                           values (%s,%s,'confirmed',%s,now(),%s)
                           on conflict (shop_id,country_code) do update set
                             status='confirmed',source_url=excluded.source_url,
                             verified_at=excluded.verified_at,note=excluded.note
                           where (shop_shipping_destinations.status,shop_shipping_destinations.source_url,
                                  shop_shipping_destinations.note) is distinct from
                                 (excluded.status,excluded.source_url,excluded.note)""",
                        (shop_id, country, POLICY_URL, note))
            cur.execute("""insert into public.shop_shipping_rules
                           (shop_id,shop_slug,shop_name,country_code,currency,shipping_cost_cents,
                            free_shipping_threshold_cents,shipping_logic,shipping_note,confidence,
                            source_url,verified_at,active)
                           values (%s,%s,%s,%s,'EUR',%s,%s,%s,%s,'verified',%s,now(),true)
                           on conflict (shop_slug,country_code) do update set
                             shop_id=excluded.shop_id,shop_name=excluded.shop_name,currency=excluded.currency,
                             shipping_cost_cents=excluded.shipping_cost_cents,
                             free_shipping_threshold_cents=excluded.free_shipping_threshold_cents,
                             shipping_logic=excluded.shipping_logic,shipping_note=excluded.shipping_note,
                             confidence=excluded.confidence,source_url=excluded.source_url,
                             verified_at=excluded.verified_at,active=true,
                             rules_version=public.shop_shipping_rules.rules_version+1,updated_at=now()
                           where (public.shop_shipping_rules.shop_id,public.shop_shipping_rules.shop_name,
                                  public.shop_shipping_rules.currency,public.shop_shipping_rules.shipping_cost_cents,
                                  public.shop_shipping_rules.free_shipping_threshold_cents,
                                  public.shop_shipping_rules.shipping_logic,public.shop_shipping_rules.shipping_note,
                                  public.shop_shipping_rules.confidence,public.shop_shipping_rules.source_url,
                                  public.shop_shipping_rules.active) is distinct from
                                 (excluded.shop_id,excluded.shop_name,excluded.currency,excluded.shipping_cost_cents,
                                  excluded.free_shipping_threshold_cents,excluded.shipping_logic,
                                  excluded.shipping_note,excluded.confidence,excluded.source_url,excluded.active)""",
                        (shop_id, SHOP_SLUG, SHOP_NAME, country, cost, threshold, logic, note, POLICY_URL))

            cur.execute("""select shipping_cost_cents,free_shipping_threshold_cents,shipping_logic,confidence,active
                           from public.shop_shipping_rules
                           where shop_id=%s and shop_slug=%s and country_code=%s""",
                        (shop_id, SHOP_SLUG, country))
            if cur.fetchone() != (cost, threshold, logic, "verified", True):
                raise RuntimeError(f"Bas Vinyl shipping postcondition failed for {country}")
        return {"shop_id": str(shop_id), "shipping_rules": len(SHIPPING), "shop_type": "physical_record_store"}


def main() -> None:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        summary = ensure_shop_and_shipping(conn)
    print(f"[BASVINYL-SHOP-SETUP] {summary}", flush=True)


if __name__ == "__main__":
    main()
