import unittest

from scripts.workers.onboarded_shop import is_new_vinyl, variant_barcode, first_price, mapper
from scripts.importers.common import ImportConfig


class OnboardedShopTests(unittest.TestCase):
    def test_new_vinyl_filter_rejects_used_and_cd(self):
        self.assertTrue(is_new_vinyl({"title": "Artist - Album", "product_type": "Vinyl LP"}, {}))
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


if __name__ == "__main__":
    unittest.main()
