import unittest

from scripts.scrapers.velveteindhoven import block_config, page_payload, parse_detail, parse_listing, url_allowed


class VelvetEindhovenParserTests(unittest.TestCase):
    def test_listing_extracts_lp_price_and_release_identity(self):
        html = '''<div>Pagina 1 van totaal 1. Totaal resultaten: 1. (getoond: 1 items)</div>
        <div class="productcard"><a hreflang="nl" href="/nl/release/123/Artist/Album/Artist/1-LP/0199584630519">
        <span class="artist">Artist</span><span>Album</span></a><div class="carrier">1- LP</div>
        <div class="btn-lpos" onclick="add_to_cart(123)" title="In winkelmandje plaatsen">€ 24,95</div></div>'''
        result = parse_listing(html, requested_page=1)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["records"][0]["artist"], "Artist")
        self.assertEqual(result["records"][0]["title"], "Album")
        self.assertEqual(result["records"][0]["price"], "24.95")
        self.assertEqual(result["records"][0]["availability"], "in_stock")
        self.assertEqual(result["records"][0]["source_product_id"], "123")

    def test_detail_requires_matching_canonical_and_explicit_barcode(self):
        url = "https://www.velveteindhoven.nl/nl/release/123/Artist/Album/Artist/1-LP/0199584630519"
        html = '''<link rel="canonical" href="https://www.velveteindhoven.nl/nl/release/123/Artist/Album/Artist/1-LP/0199584630519">
        <h1>Artist - Album</h1><div><small>Barcode</small><strong>0199584630519</strong></div>
        <meta property="og:image" content="https://example.test/cover.jpg">'''
        result = parse_detail(html, source_url=url,
                              listing_payload={"source_product_id": "123", "artist": "Artist", "title": "Album"})
        self.assertEqual(result["ean"], "00199584630519")
        self.assertEqual(result["artist"], "Artist")
        self.assertEqual(result["title"], "Album")

    def test_does_not_allow_cross_product_detail(self):
        url = "https://www.velveteindhoven.nl/nl/release/123/Artist/Album"
        with self.assertRaisesRegex(ValueError, "identity"):
            parse_detail('<link rel="canonical" href="/nl/release/456/Other/Title"><h1>Other</h1>',
                         source_url=url, listing_payload={"source_product_id": "123"})

    def test_listing_uses_discount_price_not_struck_old_price(self):
        html = '''<div>Pagina 1 van totaal 1. Totaal resultaten: 1. (getoond: 1 items)</div>
        <div class="productcard"><a hreflang="nl" href="/nl/release/123/A/A/A/1-LP/0199584630519">
        <span class="artist">A</span><span>A</span></a><div class="carrier">1- LP</div>
        <div class="btn-lpos" onclick="add_to_cart(123)"><del>€ 29,99</del> € 24,95</div></div>'''
        record = parse_listing(html, requested_page=1)["records"][0]
        self.assertEqual(record["price"], "24.95")
        self.assertEqual(record["regular_price"], "29.99")

    def test_catalog_config_uses_lp_only_and_bounded_page_size(self):
        html = '''<meta name="csrfToken" content="token"><div id="items1"><article class="productcard"></article></div>
        <input id="m1" value="true"><input id="pgonly1" value="true"><input id="showreleases1" value="all">
        <input name="media1" type="checkbox" value="32" id="cd"><label for="cd">CD</label>
        <input name="media1" type="checkbox" value="6" id="lp"><label for="lp">LP</label>'''
        config = block_config(html)
        payload = page_payload(config, 4)
        self.assertEqual(payload["media"], "6")
        self.assertEqual(payload["limit"], "100")
        self.assertEqual(payload["page"], "4")

    def test_robots_disallows_search_but_allows_public_release_and_block_endpoint(self):
        robots = "User-agent: *\nDisallow: /products/search/\nDisallow: /api/\n"
        self.assertFalse(url_allowed(robots, "https://www.velveteindhoven.nl/products/search/?q=vinyl"))
        self.assertTrue(url_allowed(robots, "https://www.velveteindhoven.nl/products/blockitems"))
        self.assertTrue(url_allowed(robots, "https://www.velveteindhoven.nl/nl/release/123/artist/album"))


if __name__ == "__main__":
    unittest.main()
