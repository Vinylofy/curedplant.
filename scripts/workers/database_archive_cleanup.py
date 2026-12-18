"""Delete only verified, locally archived historical archive rows."""

import argparse
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.workers.database_archive_full import PROFILES

# Direct PostgreSQL UUID batches; large enough to reduce commit overhead while
# keeping each destructive transaction small and independently resumable.
CHUNK_SIZE = 2000


def require_cleanup_confirmation(value: str):
    expected = "SINGLE_E_COPY_RISK_ACCEPTED"
    if value != expected:
        raise RuntimeError("single-copy cleanup risk has not been explicitly accepted")


def pending_archives(destination: Path, table: str, limit: int):
    result = []
    for manifest in sorted((destination / "v1" / table).glob("*/batch-*.manifest.json")):
        marker = manifest.with_suffix(".cleanup.json")
        if marker.exists():
            continue
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        archive = manifest.parent / metadata["file"]
        body = archive.read_bytes()
        if metadata.get("version") != 1 or metadata.get("table") != table:
            raise ValueError("archive manifest identity mismatch")
        if hashlib.sha256(body).hexdigest() != metadata["sha256"]:
            raise ValueError("archive checksum mismatch")
        rows = [json.loads(line) for line in body.splitlines() if line]
        ids = [str(row["id"]) for row in rows]
        if len(ids) != metadata["count"] or len(set(ids)) != len(ids):
            raise ValueError("archive row count or identity mismatch")
        result.append((manifest, marker, metadata, ids))
        if len(result) >= limit:
            break
    return result


def verified_raw_rows(manifest, metadata, ids):
    body = (manifest.parent / metadata["file"]).read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    if (digest != metadata["sha256"] or manifest.name != f"batch-{digest}.manifest.json"
            or metadata["file"] != f"batch-{digest}.jsonl" or len(body) != metadata["bytes"]):
        raise ValueError("raw archive content mismatch")
    lines = body.decode("utf-8").split("\n")
    if lines[-1] == "":
        lines.pop()
    records = [json.loads(line) for line in lines]
    if ([row["id"] for row in records] != ids
            or any(row["shop_id"] != metadata["shop_id"] for row in records)):
        raise ValueError("raw archive source mismatch")
    return lines


RAW_WHERE = """where r.id = any(%s::uuid[])
               and r.id = (archived.value->>'id')::uuid
               and r.scraped_at < now() - interval '7 days'
               and to_jsonb(r) = archived.value
               and (r.payload->>'source' is distinct from 'curedplant_daily_ean'
                    or nullif(r.ean_raw, '') is null
                    or exists (
                        select 1 from public.shop_product_links l
                         where l.shop_id=r.shop_id and l.source_url=r.source_url
                           and l.payload->>'last_successful_ean'=r.ean_raw
                           and l.payload->>'last_successful_ean_at' is not null
                           and l.payload->'curedplant_daily_ean'->>'ean'=r.ean_raw
                           and l.ean_enrichment_status='found'
                           and l.last_detail_scraped_at is not null
                    ))
               and not exists (
                   select 1 from public.staged_offers s where s.raw_scrape_id = r.id
               )"""


def delete_chunk(cur, table: str, ids: list[str], raw_rows=None):
    if table == "raw_shop_scrapes":
        if not raw_rows or len(raw_rows) != len(ids):
            raise ValueError("verified raw records required")
        cur.execute(f"""
            delete from public.raw_shop_scrapes r
             using jsonb_array_elements(%s::jsonb) archived
             {RAW_WHERE}
            returning r.id::text
        """, ("[" + ",".join(raw_rows) + "]", ids))
    else:
        cur.execute("""
            delete from public.price_history p
             where p.id = any(%s::uuid[])
               and exists (
                   select 1 from public.price_history newer
                    where newer.product_id = p.product_id
                      and newer.shop_id = p.shop_id
                      and (newer.captured_at, newer.id) > (p.captured_at, p.id)
               )
            returning p.id::text
        """, (ids,))
    return [row[0] for row in cur.fetchall()]


def write_marker(marker: Path, metadata: dict, deleted: int, retained: int):
    result = {
        "version": 1, "table": metadata["table"], "sha256": metadata["sha256"],
        "archive_file": metadata["file"], "archive_count": metadata["count"],
        "deleted": deleted, "retained_by_safety_rule": retained,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    if metadata["table"] == "raw_shop_scrapes":
        result["policy"] = "rolling-raw-v1"
    pending = marker.with_suffix(".pending")
    with pending.open("x", encoding="utf-8") as output:
        json.dump(result, output, separators=(",", ":"))
        output.flush()
        os.fsync(output.fileno())
    pending.replace(marker)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--table", choices=sorted(PROFILES), required=True)
    parser.add_argument("--files", type=int, default=10)
    parser.add_argument("--confirm-redundancy", required=True)
    args = parser.parse_args()
    if args.destination.drive.upper() != "E:" or not 1 <= args.files <= 500:
        parser.error("an E: destination and 1..500 files are required")
    require_cleanup_confirmation(args.confirm_redundancy)
    archives = pending_archives(args.destination, args.table, args.files)

    import psycopg
    total_deleted = 0
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=False) as conn:
        for manifest, marker, metadata, ids in archives:
            deleted = 0
            raw = args.table == "raw_shop_scrapes"
            lines = verified_raw_rows(manifest, metadata, ids) if raw else None
            size = 500 if raw else CHUNK_SIZE
            for start in range(0, len(ids), size):
                with conn.cursor() as cur:
                    cur.execute("set local statement_timeout = '30s'")
                    if raw:
                        cur.execute("set local lock_timeout = '2s'")
                    deleted += len(delete_chunk(cur, args.table, ids[start:start + size],
                                                lines[start:start + size] if raw else None))
                conn.commit()
                if raw:
                    time.sleep(0.25)
            retained = metadata["count"] - deleted
            write_marker(marker, metadata, deleted, retained)
            total_deleted += deleted
            print(json.dumps({"table": args.table, "manifest": manifest.name,
                              "deleted": deleted, "retained": retained}), flush=True)
    if args.table == "raw_shop_scrapes":
        from scripts.workers.raw_archive_rotation import rotate
        print(json.dumps({"expired_raw_files": rotate(args.destination, args.files)}), flush=True)
    print(json.dumps({"table": args.table, "files": len(archives),
                      "deleted": total_deleted, "mode": "bounded_cleanup"}), flush=True)


if __name__ == "__main__":
    main()
