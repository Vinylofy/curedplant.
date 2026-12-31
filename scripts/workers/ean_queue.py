"""New-only EAN selection and metadata writes using existing USF tables."""
from __future__ import annotations

from datetime import datetime, timezone
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from scripts.importers.common import CanonicalRecord, infer_artist_title, strict_normalize_gtin, upsert_product
from scripts.scrapers.usf.core.db import db_connection


class EanQueue:
    def repair_sounds_deferred_identities(self, limit=500):
        """Promote exact-EAN Sounds observations deferred by the old title parser.

        This is metadata-only: no offer, price, availability or history row is
        created.  Rows that cannot be parsed unambiguously remain untouched.
        """
        from scripts.scrapers.usf.jobs.detail_sounds import extract_artist_title

        repaired = 0
        with db_connection() as conn:
            with conn.cursor(row_factory=dict_row) as select_cur:
                select_cur.execute("""
                    select id,source_url,source_product_id,payload
                    from public.shop_product_links
                    where shop_id='sounds' and status='active'
                      and payload->'curedplant_daily_ean'->>'metadata_deferred'='missing_artist'
                      and nullif(payload->'curedplant_daily_ean'->>'ean','') is not null
                    order by last_detail_scraped_at asc nulls last,id
                    limit %s
                """, (limit,))
                rows = [dict(row) for row in select_cur.fetchall()]
            # Canonical helpers use tuple-style positional result access.
            with conn.cursor() as cur:
                for row in rows:
                    observed = dict((row["payload"] or {}).get("curedplant_daily_ean") or {})
                    artist, title = extract_artist_title(observed.get("source_title_raw") or observed.get("title"))
                    ean = strict_normalize_gtin(observed.get("ean"))
                    if not artist or not title or not ean:
                        continue
                    record = CanonicalRecord(source_row_number=0, shop_name="sounds",
                        shop_domain="sounds.nl", shop_country="NL", ean=ean, artist=artist, title=title,
                        format_label=None, cover_url=observed.get("image_url"), product_url=row["source_url"],
                        price=0.0, currency="EUR", availability="unknown",
                        captured_at=datetime.now(timezone.utc), product_handle=None, detail_status="ok",
                        is_secondhand=False, raw=observed, gtin_normalized=ean)
                    upsert_product(cur, record)
                    observed.update(artist=artist, title=title, identity_parser_version=2,
                                    identity_repaired_at=datetime.now(timezone.utc).isoformat())
                    observed.pop("metadata_deferred", None)
                    cur.execute("""update public.shop_product_links
                        set payload=coalesce(payload,'{}'::jsonb) || %s
                        where id=%s and shop_id='sounds'""",
                        (Jsonb({"curedplant_daily_ean": observed}), row["id"]))
                    repaired += 1
        return repaired

    def requeue_fifties_layout_misses(self):
        """Repair only the false misses from the 18 October layout regression.

        Old raw evidence and the previous detail result stay intact. Version 2
        misses never requeue themselves. This does not reset the daily budget.
        """
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                update public.shop_product_links
                set last_detail_scraped_at=null, ean_enrichment_status='pending',
                    ean_next_attempt_at=null, ean_last_result='fifties_layout_requeued',
                    payload=payload || jsonb_build_object('ean_layout_repair',
                        jsonb_build_object('parser_version',2,'requeued_at',now(),
                                           'reason','fifties_hyva_layout_2026_10_18'))
                where shop_id='fiftiesstore' and status='active'
                  and ean_enrichment_status='not_found'
                  and payload->'curedplant_daily_ean'->>'day'='2026-10-18'
                  and payload->'curedplant_daily_ean'->>'ean_parser_version' is null
                  and nullif(payload->'curedplant_daily_ean'->>'ean','') is null
                  and nullif(payload->'curedplant_daily_ean'->>'error','') is null
                  and nullif(payload->'curedplant_daily_ean'->>'detail_sha256','') is not null
            """)
            return cur.rowcount

    def requeue_platomania_layout_misses(self):
        """Retry only false misses produced during the 19 November redesign.

        The raw observation remains available as provenance. Parser-v2 results
        cannot requeue themselves, so this repair is bounded and idempotent.
        """
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                update public.shop_product_links
                set last_detail_scraped_at=null, ean_enrichment_status='pending',
                    ean_next_attempt_at=null, ean_last_result='platomania_layout_requeued',
                    payload=payload || jsonb_build_object('ean_layout_repair',
                        jsonb_build_object('parser_version',2,'requeued_at',now(),
                                           'reason','platomania_layout_2026_11_19'))
                where shop_id='platomania' and status='active'
                  and ean_enrichment_status='not_found'
                  and payload->'curedplant_daily_ean'->>'day'='2026-11-19'
                  and payload->'curedplant_daily_ean'->>'ean_parser_version' is null
                  and nullif(payload->'curedplant_daily_ean'->>'ean','') is null
                  and nullif(payload->'curedplant_daily_ean'->>'error','') is null
                  and nullif(payload->'curedplant_daily_ean'->>'detail_sha256','') is not null
            """)
            return cur.rowcount

    def fresh_catalog_rows(self, shop, rows):
        if not rows:
            return []
        urls = [row["source_url"] for row in rows]
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                select source_url from public.shop_product_links
                where shop_id=%s and source_url=any(%s)
                  and (last_detail_scraped_at is not null or ean_next_attempt_at>now()
                       or ean_enrichment_status='found')
                union select source_url from public.raw_shop_scrapes
                where shop_id=%s and source_url=any(%s) and nullif(ean_raw,'') is not null
            """, (shop, urls, shop, urls))
            done = {row[0] for row in cur.fetchall()}
        return [row for row in rows if row["source_url"] not in done]

    def stored_eans(self, shop, urls):
        """Return only unambiguous EAN evidence already collected for URLs.

        Price workers use this lookup instead of opening detail pages again.
        A URL with conflicting observations is deliberately omitted so an
        ambiguous identity cannot create a price offer.
        """
        urls = list(dict.fromkeys(url for url in urls if url))
        if not urls:
            return {}
        with db_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                select source_url, array_agg(distinct ean_raw) as eans
                from (
                    select source_url, ean_raw
                    from public.raw_shop_scrapes
                    where shop_id=%s and source_url=any(%s)
                      and payload->>'source'='curedplant_daily_ean'
                    union all
                    select source_url, payload->>'last_successful_ean'
                    from public.shop_product_links
                    where shop_id=%s and source_url=any(%s)
                      and nullif(payload->>'last_successful_ean','') is not null
                ) evidence
                where nullif(ean_raw,'') is not null
                group by source_url
            """, (shop, urls, shop, urls))
            resolved = {}
            for row in cur.fetchall():
                codes = {strict_normalize_gtin(value) for value in row["eans"]} - {None}
                if len(codes) == 1:
                    resolved[row["source_url"]] = next(iter(codes))
            return resolved

    def candidates(self, shop, limit):
        order = ("l.last_seen_at desc nulls last, l.first_seen_at asc, l.id asc"
                 if shop == "soundshaarlem" else "l.first_seen_at asc, l.id asc")
        with db_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"""
                select l.id, l.source_url, l.source_product_id, l.payload
                from public.shop_product_links l
                where l.shop_id = %s and l.status = 'active'
                  and l.last_detail_scraped_at is null
                  and coalesce(l.ean_enrichment_status,'pending') <> 'found'
                  and (l.ean_next_attempt_at is null or l.ean_next_attempt_at <= now())
                  and not exists (
                    select 1 from public.raw_shop_scrapes r
                    where r.shop_id = l.shop_id and r.source_url = l.source_url
                      and nullif(r.ean_raw, '') is not null)
                order by {order} limit %s
            """, (shop, limit))
            return [dict(row) for row in cur.fetchall()]

    def register(self, shop, rows):
        # Merge payloads so existing enrichment/counters survive rediscovery.
        # last_detail_scraped_at and next-attempt fields are never reset here.
        with db_connection() as conn, conn.cursor() as cur:
            for row in rows:
                cur.execute("""
                    insert into public.shop_product_links
                        (shop_id, source_url, source_product_id, first_seen_at, last_seen_at, status, payload)
                    values (%s,%s,%s,now(),now(),'active',%s)
                    on conflict (shop_id, source_url) do update set
                        last_seen_at=now(), status='active',
                        source_product_id=coalesce(excluded.source_product_id,shop_product_links.source_product_id),
                        payload=coalesce(shop_product_links.payload,'{}'::jsonb) || excluded.payload
                """, (shop, row["source_url"], row.get("source_product_id"), Jsonb(row["payload"])))

    def claim(self, shop, row):
        # Same two-hour lease fields already used by the native Bob worker.
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                update public.shop_product_links l
                set ean_next_attempt_at=now()+interval '2 hours', ean_last_result='processing'
                where l.id=%s and l.shop_id=%s and l.status='active'
                  and l.last_detail_scraped_at is null
                  and coalesce(l.ean_enrichment_status,'pending') <> 'found'
                  and (l.ean_next_attempt_at is null or l.ean_next_attempt_at<=now())
                  and not exists (select 1 from public.raw_shop_scrapes r
                    where r.shop_id=l.shop_id and r.source_url=l.source_url
                      and nullif(r.ean_raw,'') is not null)
                returning l.id
            """, (row["id"], shop))
            return cur.fetchone() is not None

    def finish(self, shop, row, result):
        ean = result.get("ean")
        outcome = "technical_error" if result.get("error") else "not_applicable" if result.get("unavailable") or result.get("excluded_reason") else "found" if ean else "not_found"
        data = row.get("payload") or {}
        artist, title = infer_artist_title(result.get("artist") or data.get("artist_raw") or data.get("artist"), result.get("title"))
        if ean and (not artist or not title):
            # Keep the observed EAN, but never send incomplete identity to the
            # canonical helper: blank + blank currently becomes SQL NULL there.
            result["metadata_deferred"] = "missing_artist" if not artist else "missing_title"
        payload = {"curedplant_daily_ean": result}
        if ean:
            payload.update(last_successful_ean=ean, last_successful_ean_at=datetime.now(timezone.utc).isoformat())
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("""
                insert into public.raw_shop_scrapes
                    (run_id, shop_id, source_url, source_product_id, title_raw, ean_raw,
                     price_raw, availability_raw, image_url_raw, payload)
                values (null,%s,%s,%s,%s,%s,null,null,%s,%s)
            """, (shop, row["source_url"], row.get("source_product_id"), result.get("title"),
                  ean, result.get("image_url"), Jsonb({"source":"curedplant_daily_ean", **result})))
            cur.execute("""
                update public.shop_product_links
                set last_detail_scraped_at=case when %s='technical_error' then null else now() end,
                    ean_enrichment_status=%s,
                    ean_technical_failure_count=case when %s='technical_error'
                        then coalesce(ean_technical_failure_count,0)+1
                        else coalesce(ean_technical_failure_count,0) end,
                    ean_last_result=%s,
                    ean_next_attempt_at=case when %s='technical_error'
                        then now()+least(interval '24 hours', interval '15 minutes' *
                             power(2, least(coalesce(ean_technical_failure_count,0), 6)))
                        else null end,
                    payload=coalesce(payload,'{}'::jsonb) || %s
                where id=%s and shop_id=%s
            """, (outcome, outcome, outcome, outcome, outcome, Jsonb(payload), row["id"], shop))
            # EAN updates may create/enrich product identity, never an offer,
            # price, availability or price-history row. Price is an unused
            # CanonicalRecord field in this metadata-only call.
            if ean and artist and title:
                record = CanonicalRecord(source_row_number=0,
                    shop_name={"basvinyl": "Bas Vinyl", "velveteindhoven": "Velvet Eindhoven",
                               "velvetbreda": "Velvet Breda", "velvetdonner": "Velvet Donner"}.get(shop, shop),
                    shop_domain=result["domain"], shop_country=result.get("country") or "NL", ean=ean, artist=artist, title=title,
                    format_label=data.get("format") or data.get("carrier"), cover_url=result.get("image_url"),
                    product_url=row["source_url"], price=0.0, currency=data.get("currency") or "EUR",
                    availability="unknown", captured_at=datetime.now(timezone.utc), product_handle=None,
                    detail_status="ok", is_secondhand=result.get("is_secondhand", False), raw=result,
                    gtin_normalized=ean)
                upsert_product(cur, record)
