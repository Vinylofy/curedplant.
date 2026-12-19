"""Report deletion eligibility for verified archive files without deleting rows."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from scripts.workers.database_archive_full import PROFILES
from scripts.workers.database_archive_cleanup import RAW_WHERE, verified_raw_rows, pending_archives


def verified_manifests(destination: Path, table: str, limit: int):
    selected = []
    for manifest in sorted((destination / "v1" / table).glob("*/batch-*.manifest.json")):
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        archive = manifest.parent / metadata["file"]
        if metadata.get("version") != 1 or metadata.get("table") != table:
            raise ValueError("archive manifest identity mismatch")
        if not archive.is_file():
            raise ValueError("archive file is missing")
        if hashlib.sha256(archive.read_bytes()).hexdigest() != metadata["sha256"]:
            raise ValueError("archive checksum mismatch")
        selected.append((metadata, archive))
        if len(selected) >= limit:
            break
    return selected


def archive_ids(metadata: dict, archive: Path):
    rows = [json.loads(line) for line in archive.read_bytes().splitlines() if line]
    ids = [str(row["id"]) for row in rows]
    if len(ids) != metadata["count"] or len(set(ids)) != len(ids):
        raise ValueError("archive row count or identity mismatch")
    return ids


def raw_counts(cur, ids, lines):
    present = eligible = 0
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        cur.execute("select count(*) from public.raw_shop_scrapes where id = any(%s::uuid[])", (chunk,))
        present += cur.fetchone()[0]
        cur.execute(f"""
            select count(*) from public.raw_shop_scrapes r,
                jsonb_array_elements(%s::jsonb) archived
            {RAW_WHERE}
        """, ("[" + ",".join(lines[start:start + 500]) + "]", chunk))
        eligible += cur.fetchone()[0]
    return {"present": present, "protected": present - eligible, "eligible": eligible}


def price_counts(cur, ids: list[str]):
    cur.execute("""
        select count(*)::bigint,
               count(*) filter (where not exists (
                   select 1
                     from public.price_history newer
                    where newer.product_id = p.product_id
                      and newer.shop_id = p.shop_id
                      and (newer.captured_at, newer.id) > (p.captured_at, p.id)
               ))::bigint
          from public.price_history p
         where p.id = any(%s::uuid[])
    """, (ids,))
    present, protected = cur.fetchone()
    return {"present": present, "protected": protected,
            "eligible": present - protected}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--table", choices=sorted(PROFILES), required=True)
    parser.add_argument("--files", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.files <= 100 or args.destination.drive.upper() != "E:":
        parser.error("1..100 files and an E: destination are required")
    if args.table == "raw_shop_scrapes":
        manifests = [(metadata, manifest.parent / metadata["file"])
                     for manifest, _, metadata, _ in pending_archives(args.destination, args.table, args.files)]
        if not manifests:
            print(json.dumps({"table": args.table, "files": 0, "eligible": 0, "deleted": 0}))
            return
    else:
        manifests = verified_manifests(args.destination, args.table, args.files)
    if not manifests:
        raise SystemExit("no verified archives found")

    import psycopg
    all_ids = []
    lines = []
    for metadata, archive in manifests:
        ids = archive_ids(metadata, archive)
        all_ids.extend(ids)
        if args.table == "raw_shop_scrapes":
            lines.extend(verified_raw_rows(archive.with_suffix(".manifest.json"), metadata, ids))
        print(json.dumps({"table": args.table, "file": archive.name,
                          "archived": len(ids), "verified": True,
                          "deleted": 0}), flush=True)
    if len(set(all_ids)) != len(all_ids):
        raise ValueError("duplicate row identity across archive files")

    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("set transaction read only")
            cur.execute("set local statement_timeout = '60s'")
            if lines:
                cur.execute("""select has_table_privilege(current_user,'retention_private.bol_state',
                               'SELECT') and has_table_privilege(current_user,'retention_private.bol_state',
                               'INSERT') and has_table_privilege(current_user,'retention_private.bol_state','UPDATE')""")
                if not cur.fetchone()[0]:
                    raise RuntimeError("Compact Bol state unavailable for the database role")
            counts = raw_counts(cur, all_ids, lines) if lines else price_counts(cur, all_ids)
        conn.rollback()
    print(json.dumps({"table": args.table, "files": len(manifests),
                      "archived": len(all_ids), **counts,
                      "deleted": 0, "mode": "read_only_cleanup_plan"}), flush=True)


if __name__ == "__main__":
    main()
