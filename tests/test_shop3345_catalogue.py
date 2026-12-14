from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch

from scripts.workers import shop3345_catalogue as catalogue


URL = "https://3345.nl/products/album"


def product_card(label="Add to cart", price="€ 24,99", variant="42", attributes=""):
    return f"""
        <div class="card-information">
          <h3><a href="/products/album">Artist - Album</a></h3>
          <div data-product-bottom>
            <div>{price}</div>
            <cart-add-button data-id="{variant}" data-purchase-type="instant" {attributes}>
              {label}
            </cart-add-button>
          </div>
        </div>
    """


class CatalogueTests(unittest.TestCase):
    def test_scoped_card_requires_one_price_and_one_enabled_button(self):
        self.assertEqual(catalogue.stock_cards(product_card()), ({URL: ("42", "24.99")}, None))
        next_link = '<link rel="next" href="/collections/all?page=2">'
        self.assertEqual(catalogue.stock_cards(next_link + product_card())[1], "/collections/all?page=2")
        for html in (
            product_card(label="Sold out"),
            product_card(attributes="disabled"),
            product_card(price="€ 29,99 € 24,99"),
            product_card() + product_card(variant="99"),
        ):
            self.assertEqual(catalogue.stock_cards(html)[0], {URL: None})

    def test_variant_inventory_must_be_positive_even_when_available_is_true(self):
        today = datetime.now(timezone.utc)
        variant = {"id": 42, "available": True, "price": "24.99", "barcode": "8719262044807",
                   "inventory_quantity": 3, "inventory_management": "shopify"}
        product = {"id": 1, "handle": "album", "title": "Artist - Album (LP)",
                   "product_type": "LP", "available": True, "variants": [variant]}
        self.assertEqual(catalogue.listing_candidate(product, 1, 1, today),
                         {"url": URL, "ean": "08719262044807", "price": "24.99", "variant": "42"})
        for quantity in (0, -1, None, "3", True):
            with self.subTest(quantity=quantity):
                variant["inventory_quantity"] = quantity
                self.assertIsNone(catalogue.listing_candidate(product, 1, 1, today))

    def test_card_variant_and_price_must_match_the_listing(self):
        candidate = {"url": URL, "ean": "08719262044807", "price": "24.99", "variant": "42"}
        listings = {URL: (candidate, {}, 1, 1)}
        for html, expected in ((product_card(), {URL: candidate}),
                               (product_card(variant="99"), {}), (product_card(price="€ 25,99"), {})):
            transport = Mock()
            transport.get.return_value = html
            self.assertEqual(catalogue.match_stock(listings, transport, 1)[0], expected)

    def test_independent_stock_conflict_aborts_publication(self):
        today = datetime.now(timezone.utc)
        candidate = {"url": URL, "ean": "08719262044807", "price": "24.99", "variant": "42"}
        with patch.object(catalogue, "verified_offer", return_value=(None, "price_or_stock_conflict")):
            with self.assertRaisesRegex(RuntimeError, "audit differs"):
                catalogue.audit_product_pages({URL: candidate}, {URL: (candidate, {}, 1, 1)}, today, Mock())


if __name__ == "__main__":
    unittest.main()
