import unittest
from unittest.mock import patch
import psycopg
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError

from scripts.workers.onboarded_shop import (
    CATALOG_PAGE_SIZE,
    catalogue_rows,
    catalog_page_url,
    first_price,
    is_new_vinyl,
    load_shop,
    mapper,
    variant_barcode,
    Source,
    SourceBlocked,
    import_with_deadlock_retry,
)
from scripts.importers.common import ImportConfig


class OnboardedShopTests(unittest.TestCase):
    def test_out_of_scope_portland_is_blocked_before_source_access(self):
        with self.assertRaisesRegex(SourceBlocked, "Not a verified record shop"):
            load_shop("portlandmusiccompany_com")

    def test_deadlock_retry_is_bounded_and_other_errors_not_retried(self):
        args = (ImportConfig("Demo", "demo.com", "US", "USD"), "file.csv", lambda *_: None)
        kwargs = {"skip_prices": False, "rejects_path": "rejects.csv", "summary_path": "summary.json"}
        with patch("scripts.workers.onboarded_shop.run_import", side_effect=[psycopg.errors.DeadlockDetected(), None]) as run, \
             patch("scripts.workers.onboarded_shop.time.sleep"):
            import_with_deadlock_retry(*args, **kwargs)
            self.assertEqual(run.call_count, 2)
        with patch("scripts.workers.onboarded_shop.run_import", side_effect=psycopg.OperationalError("connection lost")) as run:
            with self.assertRaises(psycopg.OperationalError):
                import_with_deadlock_retry(*args, **kwargs)
            self.assertEqual(run.call_count, 1)

    def test_transient_500_retries_once_but_429_does_not_retry(self):
        source = object.__new__(Source)
        source.shop = {"domain": "demo.com"}
        source.last_request = 0
        source.delay = 0
        source.rules = type("Rules", (), {"can_fetch": lambda *_: True})()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self, *_): return b'{}'
        err500 = HTTPError("https://demo.com/", 500, "error", {}, None)
        with patch("scripts.workers.onboarded_shop.request.urlopen", side_effect=[err500, Response()]) as get, \
             patch("scripts.workers.onboarded_shop.time.sleep"):
            self.assertEqual(source.get("https://demo.com/"), b'{}')
            self.assertEqual(get.call_count, 2)
        err429 = HTTPError("https://demo.com/", 429, "error", {}, None)
        with patch("scripts.workers.onboarded_shop.request.urlopen", side_effect=err429) as get, \
             patch("scripts.workers.onboarded_shop.time.sleep"):
            with self.assertRaisesRegex(SourceBlocked, "HTTP 429"):
                source.get("https://demo.com/")
            self.assertEqual(get.call_count, 1)

    def test_unicode_detail_handle_is_encoded_before_request(self):
        source = object.__new__(Source)
        source.shop = {"domain": "demo.com"}
        source.last_request = 0
        source.delay = 0
        source.rules = type("Rules", (), {"can_fetch": lambda *_: True})()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self, *_): return b'{}'
        with patch("scripts.workers.onboarded_shop.request.urlopen", return_value=Response()) as urlopen:
            source.get("https://demo.com/products/hbo®-record.js")
        self.assertIn("hbo%C2%AE-record.js", urlopen.call_args.args[0].full_url)

    def test_full_catalogue_fails_closed_at_page_cap(self):
        shop = {"domain": "demo.com", "currency": "USD", "catalog_route": "https://demo.com/products.json"}
        class FakeSource:
            origin = "https://demo.com"
            rules = type("Rules", (), {"can_fetch": lambda *_: True})()
            def get(self, *_args, **_kwargs): return b'Shopify.currency = {"active":"USD"}'
            def json(self, _url): return {"products": [{}] * CATALOG_PAGE_SIZE}
        with patch("scripts.workers.onboarded_shop.verify_shipping", return_value={"status": "confirmed"}), \
             patch("scripts.workers.onboarded_shop.MAX_CATALOG_PAGES", 2):
            with self.assertRaisesRegex(SourceBlocked, "scan incomplete"):
                catalogue_rows(shop, FakeSource(), "price", 0, None)
    def test_new_vinyl_filter_rejects_used_and_cd(self):
        self.assertTrue(is_new_vinyl({"title": "Artist - Album", "product_type": "Vinyl LP"}, {}))
        self.assertTrue(is_new_vinyl({"title": 'Artist - Single 12"', "product_type": ""}, {}))
        self.assertFalse(is_new_vinyl({"title": "10 keys kid kalimba", "product_type": "instrument"}, {}))
        self.assertFalse(is_new_vinyl({"title": "12 stave music writing book", "product_type": "book"}, {}))
        self.assertFalse(is_new_vinyl({"title": '12 Stave Music Writing Book 9 x 12"', "product_type": "Print Music"}, {}))
        self.assertFalse(is_new_vinyl({"title": '12" steel tongue drum', "product_type": "Hand Percussion"}, {}))
        self.assertFalse(is_new_vinyl({"title": "Artist - Album", "product_type": "Used LP"}, {}))
        self.assertFalse(is_new_vinyl({"title": "Artist - Album", "product_type": "CD"}, {}))

    def test_barcode_requires_valid_gtin(self):
        self.assertEqual(variant_barcode({"barcode": "8719262044807"}), "08719262044807")
        self.assertIsNone(variant_barcode({"barcode": "not-an-ean"}))

    def test_price_accepts_shopify_numeric_string(self):
        self.assertEqual(first_price({"price": "27.99"}), 27.99)
        self.assertIsNone(first_price({"price": ""}))

    def test_mapper_prefers_artist_in_title_over_shopify_vendor_label(self):
        fn = mapper(ImportConfig("Demo", "demo.com", "US", "USD"))
        record, reason = fn({
            "ean": "8719262044807", "price": "27.99",
            "product_url": "https://demo.com/products/album", "artist": "",
            "title": "Artist - Album", "availability": "in_stock",
            "format": "Vinyl", "scraped_at": "2026-12-29T20:00:00+00:00",
            "handle": "album", "image_url": "https://demo.com/a.jpg",
        }, 2)
        self.assertIsNone(reason)
        self.assertEqual(record.artist, "Artist")

    def test_ean_mapper_accepts_missing_price_when_prices_are_skipped(self):
        fn = mapper(ImportConfig("Demo", "demo.com", "US", "USD"), allow_missing_price=True)
        record, reason = fn({
            "ean": "8719262044807", "price": "",
            "product_url": "https://demo.com/products/album", "artist": "Artist",
            "title": "Album", "availability": "in_stock", "format": "Vinyl",
            "scraped_at": "2026-12-29T20:00:00+00:00", "handle": "album",
            "image_url": "",
        }, 1)
        self.assertIsNone(reason)
        self.assertEqual(record.ean, "08719262044807")
        self.assertEqual(record.price, 0.0)

    def test_catalog_route_replaces_configured_pagination(self):
        self.assertEqual(
            catalog_page_url("https://demo.com/products.json?limit=20&page=1&foo=bar", 3),
            "https://demo.com/products.json?foo=bar&limit=250&page=3",
        )

    def test_catalogue_scans_next_page_for_usable_ean(self):
        shop = {"domain": "demo.com", "currency": "USD",
                "catalog_route": "https://demo.com/products.json?limit=20&page=1"}

        class FakeSource:
            origin = "https://demo.com"

            def __init__(self):
                self.rules = type("Rules", (), {"can_fetch": lambda *_: True})()
                self.pages = []

            def get(self, url, **_):
                return b'Shopify.currency = {"active":"USD"}'

            def json(self, url):
                page = int(parse_qs(urlsplit(url).query)["page"][0])
                self.pages.append(url)
                if page == 1:
                    # A full page of excluded products must not make the worker
                    # conclude that the catalog itself ended.
                    return {"products": [
                        {"id": i, "handle": f"cd-{i}", "title": "Album CD",
                         "product_type": "CD", "variants": [{"id": i, "barcode": str(i), "price": "10"}]}
                        for i in range(CATALOG_PAGE_SIZE)
                    ]}
                if page == 2:
                    return {"products": [{
                        "id": 999, "handle": "album", "title": "Artist - Album Vinyl",
                        "product_type": "Vinyl LP", "variants": [{
                            "id": 999, "barcode": "8719262044807", "price": "",
                            "available": True,
                        }],
                    }]}
                return {"products": []}

        with patch("scripts.workers.onboarded_shop.verify_shipping",
                   return_value={"status": "confirmed", "destinations": {}}):
            rows, _, scan = catalogue_rows(shop, FakeSource(), "ean", 0, 1)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ean"], "08719262044807")
        self.assertEqual(scan["pages_scanned"], 2)

    def test_catalogue_none_limit_scans_until_catalog_end(self):
        shop = {"domain": "demo.com", "currency": "USD",
                "catalog_route": "https://demo.com/products.json?limit=20&page=1"}

        class FakeSource:
            origin = "https://demo.com"

            def __init__(self):
                self.rules = type("Rules", (), {"can_fetch": lambda *_: True})()

            def get(self, url, **_):
                return b'Shopify.currency = {"active":"USD"}'

            def json(self, url):
                page = int(parse_qs(urlsplit(url).query)["page"][0])
                if page == 1:
                    return {"products": [{
                        "id": 1, "handle": "one", "title": "Artist - One Vinyl",
                        "product_type": "Vinyl LP", "variants": [{
                            "id": 1, "barcode": "8719262044807", "price": "27.99",
                        }],
                    }] * CATALOG_PAGE_SIZE}
                if page == 2:
                    return {"products": [{
                        "id": 2, "handle": "two", "title": "Artist - Two Vinyl",
                        "product_type": "Vinyl LP", "variants": [{
                            "id": 2, "barcode": "8719262044814", "price": "19.99",
                        }],
                    }]}
                return {"products": []}

        with patch("scripts.workers.onboarded_shop.verify_shipping",
                   return_value={"status": "confirmed", "destinations": {}}):
            rows, _, scan = catalogue_rows(shop, FakeSource(), "price", 0, None)

        self.assertEqual(len(rows), 2)
        self.assertEqual(scan["pages_scanned"], 2)
        self.assertTrue(all(row["availability"] == "unknown" for row in rows))

    def test_price_uses_stored_ean_without_reopening_detail_page(self):
        shop = {"domain": "demo.com", "currency": "USD",
                "catalog_route": "https://demo.com/products.json?limit=20&page=1"}

        class FakeSource:
            origin = "https://demo.com"

            def __init__(self):
                self.rules = type("Rules", (), {"can_fetch": lambda *_: True})()
                self.detail_calls = 0

            def get(self, url, **_):
                return b'Shopify.currency = {"active":"USD"}'

            def json(self, url):
                if "/products/" in url:
                    self.detail_calls += 1
                    raise AssertionError("price worker must not reopen an EAN detail page")
                page = int(parse_qs(urlsplit(url).query)["page"][0])
                if page == 1:
                    return {"products": [{
                        "id": 1, "handle": "one", "title": "Artist - One Vinyl",
                        "product_type": "Vinyl LP", "variants": [{
                            "id": 1, "barcode": "", "price": "27.99", "available": True,
                        }],
                    }]}
                return {"products": []}

        source = FakeSource()
        with patch("scripts.workers.onboarded_shop.verify_shipping",
                   return_value={"status": "confirmed", "destinations": {}}):
            rows, _, scan = catalogue_rows(
                shop, source, "price", 25, None,
                stored_ean_lookup=lambda urls: {urls[0]: "08719262044807"},
            )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ean"], "08719262044807")
        self.assertEqual(scan["detail_pages_fetched"], 0)
        self.assertEqual(source.detail_calls, 0)

        # A preview without database credentials must also never fetch details.
        with patch("scripts.workers.onboarded_shop.verify_shipping",
                   return_value={"status": "confirmed", "destinations": {}}):
            rows, _, scan = catalogue_rows(shop, source, "price", 25, None)
        self.assertEqual(rows, [])
        self.assertEqual(scan["vinyl_candidates"], 1)
        self.assertEqual(scan["missing_ean_candidates"], 1)
        self.assertEqual(source.detail_calls, 0)


if __name__ == "__main__":
    unittest.main()
