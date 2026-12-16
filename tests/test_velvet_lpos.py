from __future__ import annotations

import unittest

from scripts.scrapers import velvet_lpos
from scripts.workers.ean_progress import daily_limit
from scripts.workers.run_catalog_price import command_for


def card(url="/en/release/123/Artist/Album/1-LP/4006381333931", price="19.99", fmt="1-LP"):
    return f'''
    <div class="productcard">
      <a href="{url}" hreflang="en"><span class="artist">Artist</span><span>Album</span></a>
      <div class="carrier">{fmt}</div>
      <div class="btn-lpos" onclick="add_to_cart(123)">€{price}</div>
    </div>'''


class VelvetLposTests(unittest.TestCase):
    def test_shop_domains_and_separate_catalog_routes(self):
        self.assertEqual(velvet_lpos.config("velvetbreda")["domain"], "velvetbreda.nl")
        self.assertEqual(velvet_lpos.config("velvetdonner")["domain"], "velvetdonner.nl")
        self.assertNotEqual(velvet_lpos.config("velvetbreda")["catalog_paths"],
                            velvet_lpos.config("velvetdonner")["catalog_paths"])

    def test_public_block_config_prefers_paginated_listing_and_preserves_filters(self):
        html = '''<meta name="csrfToken" content="token">
        <div id="items1"><div class="productcard"></div></div>
        <div id="items2"><div class="productcard"></div><div class="productcard"></div></div>
        <input id="g2" value="true"><input id="p2" value="true">
        <input id="genres2" name="genres2" value="944">
        <input name="media2" type="checkbox" value="6" checked>
        <input id="sort2" value="name">'''
        parsed = velvet_lpos.block_config("velvetdonner", html)
        self.assertEqual(parsed["block_id"], "2")
        payload = velvet_lpos.page_payload(parsed, 3)
        self.assertEqual(payload["genres"], "944")
        self.assertEqual(payload["media"], "6")
        self.assertEqual(payload["page"], "3")

    def test_both_shops_have_independent_price_commands_and_ean_budgets(self):
        for shop in ("velvetbreda", "velvetdonner"):
            self.assertEqual(daily_limit(shop), 500)
            command = command_for(shop, 0)
            self.assertIn(shop, command)
            self.assertEqual(command[command.index("--max-pages") + 1], "0")

    def test_price_parser_accepts_dot_and_comma_decimals(self):
        self.assertEqual(velvet_lpos._euro_amount("19.99"), velvet_lpos.Decimal("19.99"))
        self.assertEqual(velvet_lpos._euro_amount("1.234,56"), velvet_lpos.Decimal("1234.56"))
        self.assertEqual(velvet_lpos._euro_amount("1,234.56"), velvet_lpos.Decimal("1234.56"))

    def test_ajax_page_parser_checks_pagination_and_keeps_current_price(self):
        html = card() + '<p>Page 1 of 2, showing 1 record(s) out of 2 total</p>'
        parsed = velvet_lpos.parse_block_listing(
            "velvetbreda", html,
            listing_url="https://www.velvetbreda.nl/products/blockitems", requested_page=1,
        )
        self.assertEqual(parsed["pages"], 2)
        self.assertEqual(parsed["total"], 2)
        self.assertEqual(parsed["records"][0]["price"], "19.99")
        self.assertEqual(parsed["records"][0]["format"], "1-LP")

    def test_non_vinyl_is_not_added_as_a_record(self):
        html = card(fmt="1-CD") + '<p>Page 1 of 1, showing 1 record(s) out of 1 total</p>'
        parsed = velvet_lpos.parse_block_listing(
            "velvetdonner", html,
            listing_url="https://www.velvetdonner.nl/products/blockitems", requested_page=1,
        )
        self.assertEqual(parsed["records"], [])

    def test_static_category_deduplicates_same_release_with_carrier_spacing_variants(self):
        product_url = "/en/release/123/Artist/Album/1-LP/4006381333931"
        html = card(url=product_url, fmt="2-LP") + card(url=product_url, fmt="2- LP")
        parsed = velvet_lpos.parse_catalog_page(
            "velvetdonner", html, listing_url="https://www.velvetdonner.nl/en/page/worldlp",
            requested_page=1,
        )
        self.assertEqual(len(parsed["records"]), 1)
        self.assertEqual(parsed["records"][0]["format"], "2-LP")

    def test_explicit_detail_ean_is_canonical_and_cross_checked(self):
        source_url = "https://www.velvetbreda.nl/en/release/123/Artist/Album/1-LP/4006381333931"
        detail = f'''
        <link rel="canonical" href="{source_url}"><h1>Album</h1>
        <small>Barcode</small><span><strong>4006381333931</strong></span>
        <meta property="og:image" content="https://images.example/album.jpg">
        '''
        parsed = velvet_lpos.parse_detail(
            "velvetbreda", detail, source_url=source_url,
            listing_payload={"source_product_id": "123", "artist": "Artist", "title": "Album"},
        )
        self.assertEqual(parsed["ean"], "04006381333931")
        self.assertEqual(parsed["ean_source"], "explicit_detail_barcode")

    def test_robots_and_domain_checks_fail_closed(self):
        rules = "User-agent: *\nDisallow: /api/\nDisallow: /products/search/\n"
        self.assertTrue(velvet_lpos.url_allowed("velvetbreda", rules,
                                               "https://www.velvetbreda.nl/en/page/lp"))
        with self.assertRaises(ValueError):
            velvet_lpos.url_allowed("velvetbreda", rules,
                                    "https://www.velvetbreda.nl/api/feed")
        with self.assertRaises(ValueError):
            velvet_lpos.safe_url("velvetbreda", "https://www.velvetdonner.nl/en/page/lp")


if __name__ == "__main__":
    unittest.main()
