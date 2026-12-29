import unittest

from scripts.workers.promote_awaiting import sync_config


class PromoteAwaitingTests(unittest.TestCase):
    def test_sync_is_idempotent_and_preserves_unknown_origin(self):
        ledger = {"awaiting_integration": [{
            "key": "demo_com", "domain": "demo.com", "onboarding_run": "123",
            "last_result": {"route": "https://demo.com/products.json?limit=20&page=1", "currency": "USD"},
        }]}
        config = {"schema_version": 1, "shops": []}
        first, summary = sync_config(ledger, config)
        second, summary2 = sync_config(ledger, first)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary2["added"], 0)
        self.assertIsNone(second["shops"][0]["country"])
        self.assertEqual(second, first)


if __name__ == "__main__":
    unittest.main()
