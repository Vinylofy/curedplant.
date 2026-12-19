import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.workers.database_archive_cleanup import delete_chunk, pending_archives
from scripts.workers.database_archive_cleanup_plan import raw_counts
from scripts.workers.raw_retention import defer, deferred_state, next_check


class ScheduleTest(unittest.TestCase):
    def test_future_marker_skips_work_and_keeps_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'v1/raw_shop_scrapes/a'
            directory.mkdir(parents=True)
            manifest = directory / "batch-hash.manifest.json"
            manifest.write_text('{}')
            marker = manifest.with_suffix('.cleanup.json')
            after = datetime.now(timezone.utc) + timedelta(days=1)
            defer(marker, after, 12)
            self.assertEqual(deferred_state(marker), (after, 12))
            self.assertEqual(pending_archives(Path(tmp), 'raw_shop_scrapes', 5), [])


@unittest.skipUnless(importlib.util.find_spec("pgserver"), "requires disposable pgserver")
class MixedExpiry(unittest.TestCase):
    def test_mixed_age_windows_and_references(self):
        import pgserver
        import psycopg
        with tempfile.TemporaryDirectory() as tmp:
            server = pgserver.get_server(Path(tmp))
            try:
                with psycopg.connect(server.get_uri()) as db:
                    db.execute("""
                        create table raw_shop_scrapes(id uuid default gen_random_uuid(), shop_id text default 'shop',
                            source_url text default 'url',source_product_id text default '123',
                            ean_raw text, payload jsonb, scraped_at timestamptz,parse_status text);
                        create table album_offer_queue(last_raw_id uuid);
                        create table staged_offers(raw_scrape_id uuid);
                        create table shop_product_links(shop_id text,source_url text,payload jsonb,
                            ean_enrichment_status text,last_detail_scraped_at timestamptz);
                        insert into shop_product_links values ('shop','url',
                            '{"last_successful_ean":"123","last_successful_ean_at":"today"}','found',now());
                    """)
                    cases = [
                        ('bol_affiliate_evidence', '123', 48, False),
                        ('bol_affiliate_evidence', '123', 49, True),
                        ('raw', '123', 72, False), ('raw', '123', 73, True),
                        ('error', None, 168, False), ('error', None, 169, True),
                        ('raw', None, 720, False), ('raw', None, 721, True),
                        ('raw', '456', 800, False), ('raw', '123', 800, False)]
                    lines, ids, expected = [], [], set()
                    for status, ean, age, allowed in cases:
                        row = db.execute("""insert into raw_shop_scrapes as r
                            (parse_status,ean_raw,payload,scraped_at)
                            values(%s,%s,jsonb_build_object('bol_import_digest',repeat('a',64)),
                                   now() - %s * interval '1 hour') returning row_to_json(r)::text""",
                                         (status,ean,age)).fetchone()[0]
                        lines.append(row)
                        ids.append(json.loads(row)['id'])
                        if allowed:
                            expected.add(ids[-1])
                    db.execute("insert into album_offer_queue values (%s)", (ids[-1],))
                    cur = db.cursor()
                    self.assertIsNotNone(next_check(cur, lines))
                    self.assertEqual(raw_counts(cur, ids, lines)['eligible'],len(expected))
                    self.assertEqual(set(delete_chunk(cur, 'raw_shop_scrapes', ids, lines)),expected)
                    self.assertEqual(delete_chunk(cur, 'raw_shop_scrapes', ids, lines),[])
            finally:
                server.cleanup()
