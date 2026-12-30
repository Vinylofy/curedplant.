import unittest

from scripts.workers.promote_awaiting import infer_origin_country, sync_config


class PromoteAwaitingTests(unittest.TestCase):
    def test_country_code_tlds_are_origin_evidence(self):
        self.assertEqual(infer_origin_country("shop.co.uk"), "GB")
        self.assertEqual(infer_origin_country("shop.com.au"), "AU")
        self.assertIsNone(infer_origin_country("shop.com"))
        self.assertIsNone(infer_origin_country("shop.net"))

    def test_sync_is_idempotent_and_preserves_unknown_origin(self):
        ledger = {"awaiting_integration": [{
            "key": "demo_com", "domain": "demo.com", "onboarding_run": "123",
            "last_result": {"route": "https://demo.com/products.json?limit=20&page=1", "currency": "USD",
                            "shipping": {"status": "confirmed"}},
        }]}
        config = {"schema_version": 1, "shops": []}
        first, summary = sync_config(ledger, config)
        second, summary2 = sync_config(ledger, first)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary2["added"], 0)
        self.assertIsNone(second["shops"][0]["country"])
        self.assertEqual(second, first)

    def test_unconfirmed_shipping_is_removed_from_active_registry(self):
        ledger = {"awaiting_integration": [{
            "key": "bad_com", "domain": "bad.com", "last_result": {
                "route": "https://bad.com/products.json?limit=20&page=1", "currency": "USD"
            },
        }]}
        config = {"schema_version": 1, "shops": [{
            "key": "bad_com", "name": "Bad", "domain": "bad.com", "country": None,
            "currency": "USD", "catalog_route": "https://bad.com/products.json?limit=20&page=1",
        }]}
        output, summary = sync_config(ledger, config)
        self.assertEqual(output["shops"], [])
        self.assertEqual(summary["shipping_pending"], 1)

    def test_new_entry_after_historical_entries_is_promoted(self):
        ledger = {"awaiting_integration": [
            {"key": "old_com", "domain": "old.com", "onboarding_run": "1",
             "last_result": {"route": "https://old.com/products.json?limit=20&page=1",
                             "currency": "USD", "shipping": {"status": "confirmed"}}},
            {"key": "new_com", "domain": "new.com", "onboarding_run": "2",
             "last_result": {"route": "https://new.com/products.json?limit=20&page=1",
                             "currency": "USD", "shipping": {"status": "confirmed"}}},
        ]}
        config = {"schema_version": 1, "shops": [{
            "key": "old_com", "name": "Old", "domain": "old.com", "country": None,
            "currency": "USD", "catalog_route": "https://old.com/products.json?limit=20&page=1",
            "source_run": "1",
        }]}
        output, summary = sync_config(ledger, config, limit=1)
        self.assertEqual(summary["added"], 1)
        self.assertEqual([shop["key"] for shop in output["shops"]], ["new_com", "old_com"])


if __name__ == "__main__":
    unittest.main()
