import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from scripts.workers import restore_shop3345_prices as recovery


class Shop3345RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.product = {
            "id": 101, "handle": "album", "title": "Artist - Album (LP)",
            "vendor": "Artist", "product_type": "LP", "available": True,
            "variants": [{"id": 42, "available": True, "price": "27.99", "barcode": "8719262044807"}],
        }
        self.catalogue = {
            "handle": "album",
            "variants": [{"id": 42, "available": True, "price": 2799, "barcode": "8719262044807"}],
        }
        self.transport = Mock()
        self.transport.get.side_effect = lambda url: json.dumps(self.catalogue) if url.endswith(".js") else (
            '<form action="/cart/add"><input name="id" value="42">'
            '<button name="add">Add to cart</button></form>'
        )

    def verify(self):
        return recovery.verified_offer(
            self.product, 1, 1, datetime.now(timezone.utc), self.transport
        )

    def test_exact_variant_listing_price_and_enabled_buy_button(self):
        offer, reason = self.verify()
        self.assertIsNone(reason)
        self.assertEqual((offer.ean, offer.price, offer.availability),
                         ("08719262044807", "27.99", "in_stock"))

    def test_divergent_price_and_disabled_button_fail_closed(self):
        self.catalogue["variants"][0]["price"] = 2999
        self.assertEqual(self.verify(), (None, "price_or_stock_conflict"))
        self.catalogue["variants"][0]["price"] = 2799
        self.transport.get.side_effect = [json.dumps(self.catalogue),
            '<form action="/cart/add"><input name="id" value="42">'
            '<button name="add" disabled>Sold out</button></form>']
        self.assertEqual(self.verify(), (None, "price_or_stock_conflict"))

    def test_mismatched_variant_barcode_and_ambiguous_listing_are_rejected(self):
        self.catalogue["variants"][0]["barcode"] = "5055869552431"
        self.assertEqual(self.verify(), (None, "unconfirmed_variant_ean"))
        second = dict(self.product["variants"][0], id=43)
        self.product["variants"].append(second)
        self.assertEqual(self.verify(), (None, "used_or_ambiguous_listing"))

    def test_dry_run_does_not_open_database(self):
        offer, _ = self.verify()
        with (
            patch.object(recovery, "collect", return_value=([offer], {})),
            patch.object(recovery, "db_connection") as connection,
            patch("sys.argv", ["worker", "--limit", "1"]),
        ):
            self.assertEqual(recovery.main(), 0)
        connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
