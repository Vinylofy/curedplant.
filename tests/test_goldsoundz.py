"""Synthetic, source-free checks for the staged Gold Soundz handoff."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch
import requests

from scripts.importers.common import read_and_filter
from scripts.importers.import_goldsoundz import SHOP_DEFINITION, map_goldsoundz_row
from scripts.importers.registry import get_shop_importer
from scripts.scrapers import goldsoundz
from scripts.workers.price_evidence import assess, url_key
from scripts.workers.price_database import _ensure_goldsoundz_destinations
from scripts.workers.run_catalog_price import command_for as price_command
from scripts.workers.run_ean_detail import command_for as detail_command
from scripts.workers.ean_sources import EanSource, PILOT
from scripts.workers.ean_queue import EanQueue


NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)


def product(**overrides):
    value = {
        "id": 1234, "handle": "artist-album-lp", "title": "Artist - Album LP",
        "product_type": "Vinyl", "tags": ["new"],
        "variants": [
            {"id": 11, "price": "29.95", "compare_at_price": "34.95",
             "available": True, "barcode": "602517341289"},
            {"id": 12, "price": "31.00", "available": False, "barcode": None},
        ],
    }
    value.update(overrides)
    return value


class GoldsoundzTests(unittest.TestCase):
    def test_new_vinyl_and_variant_specific_listing_prices(self):
        rows = goldsoundz.listing_records(product(), NOW)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["price"] for row in rows], ["29.95", "31.00"])
        self.assertEqual([row["availability"] for row in rows], ["in_stock", "out_of_stock"])
        self.assertEqual([row["product_url"] for row in rows], [
            "https://goldsoundz.it/products/artist-album-lp?variant=11",
            "https://goldsoundz.it/products/artist-album-lp?variant=12",
        ])
        self.assertEqual(goldsoundz.listing_records(product(tags=["used"]), NOW), [])
        self.assertEqual(goldsoundz.listing_records(product(product_type="CD"), NOW), [])
        self.assertEqual(goldsoundz.listing_records(product(product_type="Vinyl", tags=["cassette"]), NOW), [])
        mixed = product(variants=[
            {"id": 11, "title": "Vinyl", "price": "29.95", "available": True},
            {"id": 12, "title": "CD", "price": "12.00", "available": True},
        ])
        self.assertEqual([row["variant_id"] for row in goldsoundz.listing_records(mixed, NOW)], ["11"])

    def test_detail_ean_gate_and_listing_price_authority(self):
        row = goldsoundz.listing_records(product(), NOW)[0]
        original = copy.deepcopy(row)
        detail = product(variants=[{"id": 11, "barcode": "602517341289", "price": "19.95"}])
        enriched = goldsoundz.detail_record(detail, row)
        self.assertEqual(row, original)
        self.assertEqual((enriched["ean"], enriched["price"], enriched["detail_status"]),
                         ("00602517341289", "29.95", "ok"))
        record, reason = map_goldsoundz_row(enriched, 2)
        self.assertIsNone(reason)
        self.assertEqual((record.shop_country, record.currency, record.is_secondhand),
                         ("IT", "EUR", False))
        missing = goldsoundz.detail_record(product(variants=[{"id": 11, "barcode": ""}]), row)
        self.assertEqual((missing["ean"], missing["detail_status"]), ("", "missing_ean"))
        self.assertEqual(map_goldsoundz_row(missing, 2)[1], "detail_not_verified")
        self.assertEqual(map_goldsoundz_row({**enriched, "product_url": "https://elsewhere.test/products/x?variant=11"}, 2)[1],
                         "invalid_variant_url")
        with self.assertRaisesRegex(ValueError, "identity"):
            goldsoundz.detail_record(product(id=999), row)
        with self.assertRaisesRegex(ValueError, "variant"):
            goldsoundz.detail_record(product(variants=[]), row)

    def test_variant_keys_and_price_evidence_are_distinct(self):
        rows = goldsoundz.listing_records(product(), NOW)
        keys = [url_key(row["product_url"]) for row in rows]
        self.assertEqual(len(set(keys)), 2)
        evidence = [{"source_url": row["product_url"], "price": row["price"],
                     "currency": row["currency"], "availability": row["availability"]} for row in rows]
        valid, summary = assess(evidence)
        self.assertEqual((len(valid), summary["status"]), (2, "green"))
        self.assertEqual(url_key("https://goldsoundz.it/products/artist-album-lp"), "")

    def test_pagination_stops_and_repetition_fails_closed(self):
        session = Mock()
        with patch.object(goldsoundz, "fetch_page", side_effect=[[product()], []]) as fetch, \
             patch.object(goldsoundz.time, "sleep"):
            rows = goldsoundz.collect(session, max_pages=0, detail_limit=0, delay=0.5)
        self.assertEqual(len(rows), 2)
        self.assertEqual(fetch.call_count, 1)  # Partial first page stops before an empty probe.
        full_page = [product(id=i, handle=f"artist-album-{i}-lp") for i in range(20)]
        with patch.object(goldsoundz, "fetch_page", side_effect=[full_page, full_page]), \
             patch.object(goldsoundz.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "repeated"):
                goldsoundz.collect(session, max_pages=0, detail_limit=0, delay=0.5)

    def test_source_block_stops_after_one_request(self):
        session = Mock()
        session.get.return_value.raise_for_status.side_effect = requests.HTTPError("429")
        with self.assertRaises(requests.HTTPError):
            goldsoundz.collect(session, max_pages=1, detail_limit=0, delay=0.5)
        session.get.assert_called_once()
        with goldsoundz.make_session() as configured:
            self.assertNotIn(429, configured.adapters["https://"].max_retries.status_forcelist)

    def test_import_rejects_missing_ean_and_duplicate_conflicts(self):
        row = goldsoundz.detail_record(product(), goldsoundz.listing_records(product(), NOW)[0])
        other = {**row, "variant_id": "12", "product_url": row["product_url"].replace("11", "12"),
                 "price": "31.00"}
        missing = {**row, "ean": "", "detail_status": "missing_ean"}
        import csv
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sample.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=goldsoundz.OUTPUT_COLUMNS)
                writer.writeheader()
                writer.writerows([row, other, missing])
            accepted, rejects = read_and_filter(path, map_goldsoundz_row)
        self.assertEqual(len(accepted), 0)
        self.assertEqual([r["reason"] for r in rejects].count("conflicting_duplicate_ean"), 2)
        self.assertEqual([r["reason"] for r in rejects].count("detail_not_verified"), 1)

    def test_worker_dispatch_and_registry(self):
        self.assertIs(get_shop_importer("goldsoundz"), SHOP_DEFINITION)
        self.assertIn("scripts.workers.run_legacy_db", price_command("goldsoundz", 1))
        self.assertIn("scripts.workers.run_legacy_db", detail_command("goldsoundz", 2))

    def test_daily_ean_cursor_and_variant_detail(self):
        source = EanSource.__new__(EanSource)
        source.shop = "goldsoundz"
        response = Mock()
        response.json.return_value = {"products": [product()]}
        response.url = "https://goldsoundz.it/products/artist-album-lp.js"
        response.content = b"synthetic-detail"
        source.get = Mock(return_value=response)
        rows, following = source.catalog({"page": 1, "seed": 0})
        self.assertEqual(len(rows), 2)
        self.assertTrue(following["exhausted"])
        self.assertEqual(rows[0]["source_url"],
                         "https://goldsoundz.it/products/artist-album-lp?variant=11")
        response.json.return_value = product()
        detail = source.detail(rows[0])
        self.assertEqual((detail["ean"], detail["artist"], detail["title"]),
                         ("00602517341289", "Artist", "Album LP"))
        self.assertNotIn("price", detail)
        self.assertIn("goldsoundz", PILOT)
        with self.assertRaisesRegex(ValueError, "queued variant URL"):
            source.detail({**rows[0], "source_url": "https://elsewhere.test/products/x?variant=11"})
        self.assertEqual(source.get.call_count, 2)

    def test_verified_destinations_leave_shipping_rates_unknown(self):
        cursor = Mock()
        _ensure_goldsoundz_destinations(cursor, "shop-id")
        self.assertEqual(cursor.execute.call_count, 3)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(all("shop_shipping_rules" not in statement for statement in statements))
        self.assertEqual([call.args[1][1] for call in cursor.execute.call_args_list[1:]], ["NL", "BE"])

    def test_daily_ean_product_uses_italy_without_price_write(self):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.cursor.return_value = cursor
        row = {"id": "link", "source_url": "https://goldsoundz.it/products/x?variant=11",
               "source_product_id": "1234", "payload": {"artist": "Artist", "title": "Album LP", "currency": "EUR"}}
        result = {"ean": "00602517341289", "artist": "Artist", "title": "Album LP",
                  "domain": "goldsoundz.it", "is_secondhand": False}
        with patch("scripts.workers.ean_queue.db_connection", return_value=connection), \
             patch("scripts.workers.ean_queue.upsert_product") as upsert:
            EanQueue().finish("goldsoundz", row, result)
        record = upsert.call_args.args[1]
        self.assertEqual((record.shop_country, record.shop_name, record.price),
                         ("IT", "Gold Soundz Dischi", 0.0))
        self.assertEqual(cursor.execute.call_count, 2)

    def test_schedules_are_dormant_until_explicit_enable(self):
        base = Path(__file__).parents[1] / ".github/workflows"
        for filename in ("price-goldsoundz.yml", "ean-detail-goldsoundz.yml"):
            workflow = (base / filename).read_text(encoding="utf-8")
            self.assertIn("vars.GOLDSOUNDZ_ENABLED == 'true'", workflow)
            self.assertIn("default: false", workflow)
            self.assertIn("worker: goldsoundz", workflow)


if __name__ == "__main__":
    unittest.main()
