"""One PostgreSQL policy shared by export scheduling, preview and cleanup."""
from datetime import datetime, timezone
import json
import os

# Unknown statuses and unresolved matches must not inherit the short success window.
HOURS = """case
    when r.parse_status in ('error','failed','parse_error','technical_error')
      or coalesce(r.payload->>'error','') not in ('','false','0') then 168
    when nullif(btrim(r.ean_raw),'') is null
      or nullif(r.payload->>'metadata_deferred','') is not null
      or r.payload->>'match_status' in ('pending','unresolved','review','ambiguous') then 720
    when r.parse_status='bol_affiliate_evidence'
      and nullif(r.source_product_id,'') is not null
      and r.payload->>'bol_import_digest' ~ '^[0-9a-f]{64}$' then 48
    when r.parse_status in ('raw','ok','success','parsed') then 72
    else 720 end"""

DUE = f"(r.scraped_at + ({HOURS}) * interval '1 hour')"
SAFE = """not exists (select 1 from public.staged_offers s where s.raw_scrape_id=r.id)
    and not exists (select 1 from public.album_offer_queue q where q.last_raw_id=r.id)
    and (nullif(btrim(r.ean_raw),'') is null
      or (r.parse_status='bol_affiliate_evidence'
          and r.payload->>'bol_import_digest' ~ '^[0-9a-f]{64}$'
          and nullif(r.source_product_id,'') is not null)
      or exists (
          select 1 from public.shop_product_links l
          where l.shop_id=r.shop_id and l.source_url=r.source_url
            and l.payload->>'last_successful_ean'=r.ean_raw
            and l.payload->>'last_successful_ean_at' is not null
            and (r.payload->>'source' is distinct from 'curedplant_daily_ean'
                 or l.payload->'curedplant_daily_ean'->>'ean'=r.ean_raw)
            and l.ean_enrichment_status='found' and l.last_detail_scraped_at is not null
      ))"""
RAW_WHERE = f"""where r.id = any(%s::uuid[])
    and r.id = (archived.value->>'id')::uuid
    and to_jsonb(r) = archived.value
    and {DUE} < now()
    and {SAFE}"""


def next_check(cur, lines):
    # Evaluate against the immutable export, using the same clock and classifier.
    # Group by class so a mixed file needs at most one retry per age band.
    cur.execute(f"""
        select min(last_due) from (
            select max({DUE}) last_due
            from jsonb_populate_recordset(null::public.raw_shop_scrapes, %s::jsonb) r
            where {DUE} >= now() group by {HOURS}
        ) pending
    """, ("[" + ",".join(lines) + "]",))
    return cur.fetchone()[0]


def deferred_state(marker):
    path = marker.with_suffix(".deferred")
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding="utf-8"))
    return datetime.fromisoformat(state["after"]), state["deleted"]


def defer(marker, after, deleted):
    state = marker.with_suffix(".deferred")
    pending = state.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as output:
        json.dump({"after": after.astimezone(timezone.utc).isoformat(), "deleted": deleted}, output)
        output.flush()
        os.fsync(output.fileno())
    pending.replace(state)
