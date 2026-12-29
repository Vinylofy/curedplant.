import unittest

from scripts.workers.shipping_verification import verify_shipping


class ShippingVerificationTests(unittest.TestCase):
    def test_explicit_destination_and_free_shipping_are_captured(self):
        homepage = b'<a href="/pages/shipping">Shipping</a>'
        pages = {
            "https://shop.example/pages/shipping": (
                b"We ship within the United States and Canada. Free shipping over USD 50."
            )
        }
        result = verify_shipping(
            "https://shop.example/", homepage,
            lambda url: pages[url],
        )
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(set(result["destinations"]), {"CA", "US"})
        self.assertTrue(any(item["kind"] == "free_shipping" for item in result["destinations"]["US"]["costs"]))

    def test_address_without_shipping_language_is_not_confirmation(self):
        result = verify_shipping(
            "https://shop.example/",
            b"Visit us in the United States. No shipping information here.",
            lambda url: b"",
        )
        self.assertEqual(result["status"], "unknown")

    def test_robots_denied_policy_is_skipped(self):
        result = verify_shipping(
            "https://shop.example/",
            b'<a href="/pages/shipping">Shipping</a>',
            lambda url: (_ for _ in ()).throw(RuntimeError("blocked")),
            can_fetch=lambda url: False,
        )
        self.assertEqual(result["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
