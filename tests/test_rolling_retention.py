import tempfile
import unittest
from pathlib import Path
import importlib.util


@unittest.skipUnless(importlib.util.find_spec("pgserver"), "requires disposable pgserver")
class SweepTest(unittest.TestCase):
    def test_retention(self):
        import pgserver
        import psycopg
        from scripts.workers.rolling_retention import batch, shops
        with tempfile.TemporaryDirectory() as tmp:
            server = pgserver.get_server(Path(tmp))
            with psycopg.connect(server.get_uri(), autocommit=True) as db:
                db.execute("""
                    create schema retention_private;
                    create table retention_private.sweep_cursor(dataset text,shop text,ts timestamptz,key uuid,
                        primary key(dataset,shop));
                    create table retention_private.bol_state(shop_id text,source_product_id text,ean text);
                    create table raw_shop_scrapes(id uuid primary key default gen_random_uuid(), shop_id text default 'a',
                        scraped_at timestamptz, payload jsonb default '{}', ean_raw text, source_url text default 'url',
                        parse_status text, source_product_id text);
                    create table shop_product_links(shop_id text,source_url text,payload jsonb,
                        ean_enrichment_status text,last_detail_scraped_at timestamptz);
                    create table album_offer_queue(last_raw_id uuid);
                    create table staged_offers(raw_scrape_id uuid references raw_shop_scrapes);
                    insert into raw_shop_scrapes(scraped_at,parse_status)
                      select now()-d*interval '1 day',s from (values (8,'error'),(6,'error'),
                        (40,'raw'),(40,'unknown'),(10,'failed'),(9,'error')) v(d,s);
                    insert into staged_offers select id from raw_shop_scrapes where parse_status='failed';
                    insert into album_offer_queue select id from raw_shop_scrapes order by scraped_at offset 3 limit 1;
                    insert into raw_shop_scrapes(scraped_at,parse_status,ean_raw,payload,source_product_id)
                      select now()-d*interval '1 hour','bol_affiliate_evidence','123',
                        jsonb_build_object('bol_import_digest',repeat('a',64)),p
                        from (values (49,'yes'),(47,'yes'),(80,'no')) v(d,p);
                    insert into retention_private.bol_state values('a','yes','123');
                    create table price_history(id uuid primary key default gen_random_uuid(), shop_id uuid,
                        product_id int,captured_at timestamptz);
                    insert into price_history(shop_id,product_id,captured_at)
                      select md5(s)::uuid,p,now()-d*interval '1 day' from (values
                        ('a',1,40),('a',1,40),('a',2,45),('b',1,50),('a',3,33),('a',3,1)) v(s,p,d);
                """)
                raw = 'raw_shop_scrapes'
                self.assertEqual(shops(db, raw), ['a'])
                self.assertEqual(batch(db, raw, 'a', None, 50, False)[:2], (8,2))
                self.assertEqual(batch(db, raw, 'a', None, 50, True)[:2], (8,2))
                self.assertEqual(batch(db, raw, 'a', None, 50, True)[:2], (6,0))
                db.execute("""
                    insert into shop_product_links values('a','url',
                        '{"last_successful_ean":"456","last_successful_ean_at":"2026-01-01"}','found',now());
                    insert into raw_shop_scrapes(scraped_at,parse_status,ean_raw,payload)
                        select now()-h*interval '1 hour','parsed',ean,p::jsonb from (values
                        (73,'456','{}'),(71,'456','{}'),(800,'456','{"match_status":"pending"}'),
                        (800,'123','{}')) v(h,ean,p)
                """)
                self.assertEqual(batch(db, raw, 'a', None, 50, True)[:2], (10,1))
                deleted = 0
                for shop in shops(db, 'price_history'):
                    cursor = None
                    for _ in range(10):
                        _, hits, cursor = batch(db,'price_history',shop,cursor,1,True)
                        deleted += hits
                        if not cursor:
                            break
                self.assertEqual(deleted,1)
                from scripts.workers.catchup import start, LEDGER
                start(db)
                batch(db, raw, "a", None, 500, True, catchup=True)
                self.assertEqual(db.execute(f"select scanned,deleted,done from {LEDGER} where dataset='raw_shop_scrapes'").fetchone(),(9,0,True))
                self.assertEqual(db.execute("select count(*) from retention_private.sweep_cursor").fetchone()[0],0)

                from scripts.workers.rolling_retention import BOL, ensure_bol_eans
                db.execute("""insert into raw_shop_scrapes(shop_id,scraped_at,parse_status,ean_raw,payload,source_product_id)
                    select %s,now()-h*interval '1 hour','bol_affiliate_evidence','1234567890123',
                        jsonb_build_object('bol_import_digest',repeat('a',64)), 'old'
                    from (values (49),(50),(47)) v(h)""",(BOL,))
                with self.assertRaises(psycopg.errors.UndefinedTable):
                    batch(db,raw,BOL,None,500,True)
                ensure_bol_eans(db)
                self.assertEqual(batch(db,raw,BOL,None,500,True)[:2], (2,2))
                self.assertEqual(db.execute("select * from retention_private.bol_product_eans").fetchall(),
                                 [('old','1234567890123')])
                self.assertEqual(db.execute("select count(*) from raw_shop_scrapes where shop_id=%s",(BOL,)).fetchone()[0],1)
