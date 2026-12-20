"""One resumable pass over each source present at kickoff."""
import os
import time
from collections import deque

import psycopg

from scripts.workers.rolling_retention import BOL, PROFILES, batch, shops, ensure_bol_eans

LEDGER = "retention_private.catchup_20261220"


def start(db):
    with db.transaction():
        db.execute(f"""create table {LEDGER}(
            dataset text, shop text, ts timestamptz, key uuid,
            scanned bigint default 0, deleted bigint default 0,
            done boolean default false, primary key(dataset,shop))""")
        for table in PROFILES:
            for shop in shops(db, table):
                db.execute(f"insert into {LEDGER}(dataset,shop) values (%s,%s)", (table,str(shop)))


def ready(db):
    return db.execute("""select last_archived_time > now()-interval '2 hours'
        and (last_failed_time is null or last_failed_time < last_archived_time)
        and (select count(*) filter(where state='active') < 12
             and count(*) filter(where state='active' and wait_event_type in ('IO','Lock')) < 3
             from pg_stat_activity where datname=current_database() and pid<>pg_backend_pid())
        from pg_stat_archiver""").fetchone()[0]


def sweep(db, kickoff):
    db.execute("set statement_timeout='10s'")
    db.execute("set lock_timeout='500ms'")
    if not db.execute("select to_regclass(%s)", (LEDGER,)).fetchone()[0]:
        if not kickoff:
            return False
        start(db)
    with db.transaction():
        if not db.execute("select to_regclass('retention_private.bol_product_eans')").fetchone()[0]:
            ensure_bol_eans(db)
            # One-time replay of previously protected rows. Preserve deletion totals.
            db.execute(f"""update {LEDGER} set ts=null,key=null,done=false
                where dataset='raw_shop_scrapes' and shop=%s""", (BOL,))
    queue = deque(db.execute(f"""select dataset,shop,ts,key from {LEDGER} where not done
        order by row_number() over(partition by dataset order by scanned,shop),dataset""").fetchall())
    if not queue:
        return False
    end = time.monotonic() + 320*60
    steps = failures = 0
    while queue and time.monotonic() < end:
        if steps % 10 == 0 and not ready(db):
            print("Load or WAL pause", flush=True)
            time.sleep(30)
            continue
        table, shop, ts, key = queue.popleft()
        try:
            _, _, pos = batch(db,table,shop,(ts,key) if ts else None,500,True,catchup=True)
        except psycopg.Error as error:
            print(table,repr(shop),error.sqlstate,flush=True)
            failures += 1
            if failures >= 5:
                raise
            queue.append((table,shop,ts,key))
            time.sleep(10)
            continue
        failures = 0
        if pos:
            queue.append((table,shop,*pos))
        steps += 1
        if steps % 100 == 0 or not queue:
            print(db.execute(f"select sum(scanned),sum(deleted),bool_and(done) from {LEDGER}").fetchone(),flush=True)
        time.sleep(0.25)
    return True


if __name__ == "__main__":
    with psycopg.connect(os.environ["DATABASE_URL"],autocommit=True,prepare_threshold=None) as conn:
        active = sweep(conn, os.getenv("MODE") == "catchup")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"active={str(active).lower()}", file=output)
