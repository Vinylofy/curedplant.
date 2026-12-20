"""Bounded per-shop sweeps. Preview unless explicitly invoked with --write."""
import argparse
import os
import time
from collections import deque

import psycopg

from scripts.workers.raw_retention import HOURS, SAFE, DUE

PROFILES = {"price_history": ("captured_at", 816), "raw_shop_scrapes": ("scraped_at", 48)}
STATE = "retention_private.sweep_cursor"
BOL = "f08437c2-1d85-47a6-94f9-33a55612d5cc"


def ensure_bol_eans(db):
    db.execute("""create table if not exists retention_private.bol_product_eans(
        source_product_id text not null, ean text not null,
        primary key(source_product_id,ean))""")


RAW = f"""({HOURS}) < 720 and {DUE} < now() and {SAFE}
    and (r.parse_status is distinct from 'bol_affiliate_evidence' or
        (r.shop_id='{BOL}' and r.ean_raw ~ '^[0-9]{{8,14}}$'
         and nullif(btrim(r.source_product_id),'') is not null
         and r.payload->>'bol_import_digest' ~ '^[0-9a-f]{{64}}$')
        or exists (
        select 1 from retention_private.bol_state b
        where b.shop_id=r.shop_id and b.source_product_id=r.source_product_id
          and b.ean=r.ean_raw))
    and nullif(r.payload->>'metadata_deferred','') is null
    and coalesce(r.payload->>'match_status','') not in ('pending','unresolved','review','ambiguous')"""
PRICE = """exists (select 1 from public.price_history n
    where n.product_id=r.product_id and n.shop_id=r.shop_id
      and (n.captured_at,n.id) > (r.captured_at,r.id))"""


def shops(db, table):
    # One index seek per shop, including newly added sources.
    return [row[0] for row in db.execute(f"""
        with recursive sources(shop_id) as (
          (select shop_id from public.{table} where shop_id is not null order by shop_id limit 1)
          union all
          select n.shop_id from sources s cross join lateral (
            select shop_id from public.{table} where shop_id>s.shop_id order by shop_id limit 1
          ) n
        ) select shop_id from sources
    """)]


def batch(db, table, shop, cursor, size, write, *, catchup=False):
    stamp, hours = PROFILES[table]
    policy = RAW if table == "raw_shop_scrapes" else PRICE
    after = f"and (r.{stamp},r.id) > (%s,%s)" if cursor else ""
    action = (f"delete from public.{table} r using page p where r.id=p.id and {policy} returning r.id"
              if write else f"select r.id from public.{table} r join page p on r.id=p.id where {policy}")
    # Persist only the identity pairs, never overwrite the live importer hash.
    evidence = ""
    if write and table == "raw_shop_scrapes" and shop == BOL:
        action += ",r.source_product_id,r.ean_raw,r.parse_status"
        evidence = """, saved as (
            insert into retention_private.bol_product_eans(source_product_id,ean)
            select distinct source_product_id,ean_raw from matched
            where parse_status='bol_affiliate_evidence'
            on conflict do nothing
        )"""
    locking = 'for update' if catchup else ('for update skip locked' if write else '')
    with db.transaction():
        count, eligible, ts, key, review = db.execute(f"""
            with page as materialized (
              select r.id,r.{stamp} from public.{table} r
              where r.shop_id=%s and r.{stamp}<now()-interval '{hours} hours' {after}
              order by r.{stamp},r.id limit %s {locking}
            ), matched as ({action}){evidence}
            select (select count(*) from page),(select count(*) from matched),
                   last_row.{stamp},last_row.id,
                   (select count(*) from page p left join matched m on p.id=m.id
                    where p.{stamp}<now()-interval '720 hours' and m.id is null)
            from (values(1)) dummy(x) left join lateral
              (select * from page order by {stamp} desc,id desc limit 1) last_row on true
        """, (shop, *(cursor or ()), size)).fetchone()
        # A completed pass starts again next run to revisit protected and locked rows.
        if catchup:
            db.execute("""update retention_private.catchup_20261220
                set ts=%s, key=%s, deleted=deleted+%s, scanned=scanned+%s, done=%s
                where dataset=%s and shop=%s and not done""",
                (ts,key,eligible,count,count<size,table,str(shop)))
        if write:
            if count == size:
                db.execute(f"""insert into {STATE} values (%s,%s,%s,%s)
                    on conflict(dataset,shop) do update set ts=excluded.ts,key=excluded.key""",
                           (table, str(shop), ts, key))
            else:
                db.execute(f"delete from {STATE} where dataset=%s and shop=%s", (table, str(shop)))
    if review and table == "raw_shop_scrapes":
        print("protected_over_30d", repr(shop), review, flush=True)
    return count, eligible, (ts, key) if count == size else None


def run(db, table, write, size, batches):
    db.execute("set statement_timeout='10s'")
    db.execute("set lock_timeout='500ms'")
    if write:
        if not db.execute("""select last_archived_time > now()-interval '2 hours'
                 and (last_failed_time is null or last_failed_time < last_archived_time)
                 from pg_stat_archiver""").fetchone()[0]:
            raise RuntimeError("WAL archiving stale or failed")
        if table == "raw_shop_scrapes":
            ensure_bol_eans(db)
        db.execute(f"""create table if not exists {STATE}(
            dataset text, shop text, ts timestamptz not null, key uuid not null,
            primary key(dataset,shop))""")
    positions = {}
    if db.execute("select to_regclass(%s)", (STATE,)).fetchone()[0]:
        positions = {shop: (ts, key) for shop, ts, key in db.execute(
            f"select shop,ts,key from {STATE} where dataset=%s", (table,))}
    sources = shops(db, table)
    if not sources:
        return
    offset = int(os.getenv("GITHUB_RUN_NUMBER", "0")) % len(sources)
    queue = deque(sources[offset:] + sources[:offset])
    scanned = matched = errors = 0
    for _ in range(batches):
        if not queue:
            break
        shop = queue.popleft()
        try:
            rows, hits, pos = batch(db, table, shop, positions.get(str(shop)), size, write)
        except psycopg.Error as error:
            print(table, repr(shop), "SQLSTATE", error.sqlstate, flush=True)
            errors += 1
            if errors >= 3:
                break
            continue
        scanned += rows
        matched += hits
        if pos:
            positions[str(shop)] = pos
            queue.append(shop)
        time.sleep(0.25)
    summary = (f"{table} shops {len(sources)} scanned {scanned} eligible {matched} "
               f"deleted {matched if write else 0} unfinished {len(queue)} errors {errors}")
    print(summary)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            print(summary, file=output)
    if errors:
        raise RuntimeError("Shop sweep incomplete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("table", choices=PROFILES)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None) as conn:
        if not args.write:
            conn.execute("set default_transaction_read_only=on")
        run(conn, args.table, args.write, 50 if args.pilot else 500, 60 if args.pilot else 200)
