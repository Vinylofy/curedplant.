import unittest

from scripts.scrapers import basvinyl
from scripts.scrapers.usf.jobs import detail_basvinyl


class BasVinylSourceTests(unittest.TestCase):
    def test_title_split_removes_pressing_details(self):
        self.assertEqual(
            basvinyl.split_artist_title("Ramones – Ramones (LP Zwart Vinyl 2026)"),
            ("Ramones", "Ramones"),
        )
        self.assertEqual(
            basvinyl.split_artist_title("Within Temptation – Mother Earth Tour (2LP Limited Edition Gatefold Red Vinyl)"),
            ("Within Temptation", "Mother Earth Tour"),
        )

    def test_product_url_is_normalized_and_kept_on_store_domain(self):
        self.assertEqual(
            basvinyl.canonical_product_url("https://www.basvinyl.nl/webshop/test-album/?utm_source=x"),
            "https://basvinyl.nl/webshop/test-album/",
        )
        with self.assertRaises(ValueError):
            basvinyl.canonical_product_url("https://example.com/webshop/test-album/")
        with self.assertRaises(ValueError):
            basvinyl.canonical_product_url("https://basvinyl.nl/product-categorie/nieuw-vinyl/")

    def test_store_api_price_and_category_are_validated(self):
        row = basvinyl.listing_record({
            "id": 10416,
            "name": "Ramones &#8211; Ramones (LP Zwart Vinyl 2026)",
            "permalink": "https://basvinyl.nl/webshop/ramones-ramones-lp-zwart-vinyl-2026/",
            "prices": {"price": "2500", "currency_code": "EUR", "currency_minor_unit": 2},
            "is_in_stock": True,
            "categories": [{"id": 26, "slug": "nieuw-vinyl", "name": "Nieuw Vinyl"}],
            "images": [{"src": "https://basvinyl.nl/wp-content/uploads/cover.jpg"}],
        }, page=1, api_url=basvinyl.page_url(1))
        self.assertEqual((row["artist"], row["title"], row["price"], row["availability"]),
                         ("Ramones", "Ramones", "25", "in_stock"))
        with self.assertRaisesRegex(ValueError, "outside the configured category"):
            basvinyl.listing_record({
                "id": 1, "name": "Artist – Album", "permalink": "/webshop/album/",
                "prices": {"price": "1999", "currency_code": "EUR"},
                "categories": [{"id": 70, "slug": "tweedehands-vinyl"}],
            }, page=1, api_url=basvinyl.page_url(1))

    def test_descendant_categories_belong_to_new_vinyl_scope(self):
        scope = basvinyl.category_ids_from_api([
            {"id": 26, "parent": 0, "slug": "nieuw-vinyl"},
            {"id": 80, "parent": 26, "slug": "populair"},
            {"id": 70, "parent": 0, "slug": "tweedehands-vinyl"},
        ])
        row = basvinyl.listing_record({
            "id": 7895, "name": "Lady Gaga – Mayhem (2LP Zwart Vinyl+Poster 2025)",
            "permalink": "https://basvinyl.nl/webshop/lady-gaga-mayhem/",
            "prices": {"price": "3999", "currency_code": "EUR"},
            "is_in_stock": True, "categories": [{"id": 80, "slug": "populair"}],
        }, page=1, api_url=basvinyl.page_url(1), category_ids=scope)
        self.assertEqual(row["category_slug"], "nieuw-vinyl")
        self.assertNotIn(70, scope)

    def test_product_detail_uses_explicit_checkdigit_validated_ean(self):
        html = '''<html><head><link rel="canonical" href="https://basvinyl.nl/webshop/ramones/">
        <meta property="og:image" content="https://basvinyl.nl/cover.jpg"></head>
        <body><h1>Ramones – Ramones (LP Zwart Vinyl 2026)</h1>
        <div>Productnummer: BV001594 EAN: 0081227802837 Bijzonderheden: Nieuw Geseald</div></body></html>'''
        result = detail_basvinyl.parse_product_page(
            html, "https://basvinyl.nl/webshop/ramones/",
            {"artist": "Ramones", "title": "Ramones", "title_raw": "Ramones – Ramones (LP Zwart Vinyl 2026)"},
        )
        self.assertEqual(result["ean"], "00081227802837")
        self.assertEqual((result["artist"], result["title"]), ("Ramones", "Ramones"))
        self.assertEqual(result["image_url"], "https://basvinyl.nl/cover.jpg")

    def test_conflicting_detail_eans_are_not_selected(self):
        html = '''<html><body><div>EAN: 0081227802837</div><div>EAN: 0602577493942</div></body></html>'''
        self.assertIsNone(basvinyl.extract_ean(html))


if __name__ == "__main__":
    unittest.main()
