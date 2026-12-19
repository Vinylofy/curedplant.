"""Isolated round trip. Run with pgserver and psycopg installed, no live DSN."""
import importlib.util
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.workers.database_archive_cleanup import delete_chunk, pending_archives, verified_raw_rows
from scripts.workers.database_archive_cleanup_plan import raw_counts
from scripts.workers.database_archive_full import export_batch, shop_ids, table_schema
from scripts.workers.database_archive_restore_test import restore_file


@unittest.skipUnless(importlib.util.find_spec("pgserver"), "requires disposable pgserver")
class RawRoundTrip(unittest.TestCase):
    def test_only_unchanged_unreferenced_expired_rows_can_leave(self):
        import pgserver
        import psycopg
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "pg"
            data.mkdir()
            server = pgserver.get_server(data)
            table = "raw_shop_scrapes"
            cutoff = datetime.now(timezone.utc) - timedelta(days=7)
            with psycopg.connect(server.get_uri()) as db:
                db.execute("""
                    create table raw_shop_scrapes(id uuid primary key, shop_id text,
                        scraped_at timestamptz, payload jsonb, title text, ean_raw text, source_url text default 'url',
                        parse_status text default 'raw', source_product_id text);
                    create table shop_product_links(shop_id text,source_url text,payload jsonb,
                        ean_enrichment_status text,last_detail_scraped_at timestamptz);
                    create table album_offer_queue(last_raw_id uuid);
                    create table staged_offers(raw_scrape_id uuid references raw_shop_scrapes);
                    insert into raw_shop_scrapes
                    select gen_random_uuid(), 'a', now() - interval '31 days',
                        '{"number":1234567890123456789.123456789}', i::text, null
                    from generate_series(1,5) i;
                    update raw_shop_scrapes set ean_raw='123', payload='{"source":"curedplant_daily_ean"}'
                    where title='5';
                    insert into raw_shop_scrapes values(gen_random_uuid(),'b',now(),null,null,null);
                    insert into staged_offers select id from raw_shop_scrapes where title='2'
                """)
                db.commit()
                self.assertEqual(shop_ids(db, table, cutoff), ["a", "b"])
                schema = table_schema(db, table)
                db.rollback()
                self.assertEqual(export_batch(db, root, table, "a", cutoff, 5, schema)["rows"], 5)
                db.rollback()
                self.assertEqual(export_batch(db, root, table, "a", cutoff, 5, schema)["rows"], 0)
                db.rollback()
                manifest, _, meta, ids = pending_archives(root, table, 1)[0]
                archive = manifest.parent / meta["file"]
                self.assertEqual(restore_file(db, table, meta, archive), 5)
                db.rollback()
                db.execute("update raw_shop_scrapes set payload = null where title='3'")
                db.execute("update raw_shop_scrapes set scraped_at = now() where title='4'")
                lines = verified_raw_rows(manifest, meta, ids)
                self.assertEqual(raw_counts(db.cursor(), ids, lines)["eligible"], 1)
                self.assertEqual(len(delete_chunk(db.cursor(), table, ids, lines)), 1)
                self.assertEqual(delete_chunk(db.cursor(), table, ids, lines), [])
                self.assertEqual(db.execute("select count(*) from raw_shop_scrapes").fetchone()[0], 5)
                db.execute("""insert into shop_product_links values ('a','url',
                    '{"curedplant_daily_ean":{"ean":"123"},"last_successful_ean":"123","last_successful_ean_at":"2026-01-01"}','found',now())""")
                self.assertEqual(len(delete_chunk(db.cursor(), table, ids, lines)), 1)
                archive.write_bytes(b"corrupt")
                with self.assertRaises(ValueError):
                    verified_raw_rows(manifest, meta, ids)
            server.cleanup()
