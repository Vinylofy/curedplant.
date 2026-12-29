import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from scripts.workers import onboarding as flow

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


def state(count):
    return dict(pending=[dict(domain=f"shop{i}.com", key=f"shop{i}_com", profile_sha256="hash")
                         for i in range(count)], attempts=[], in_progress=[], deferred_tail=[])


class ShopOnboardingTests(unittest.TestCase):
    def test_extracts_live_shopify_currency(self):
        body = b'<script>Shopify.currency = {"active":"USD","rate":"1.0"}</script>'
        self.assertEqual(flow.extract_shopify_currency(body), "USD")
        self.assertIsNone(flow.extract_shopify_currency(b'<script>Shopify.currency = {}</script>'))

    def test_each_run_is_bounded_without_a_cumulative_daily_cap(self):
        ledger = state(103)
        flow.reserve(ledger, {}, NOW, "first")
        self.assertEqual(len(ledger["in_progress"]), 20)
        flow.reserve(ledger, {}, NOW, "restart")
        self.assertEqual(len(ledger["deferred_tail"]), 20)
        self.assertEqual(len(ledger["in_progress"]), 20)
        self.assertEqual(len(ledger["attempts"]), 40)
        flow.reserve(ledger, {}, NOW.replace(hour=23), "tomorrow")
        self.assertEqual(len(ledger["in_progress"]), 20)

    def test_run_limit_can_be_lower_than_per_run_cap(self):
        ledger = state(103)
        flow.reserve(ledger, {}, NOW, "limited", max_candidates=20)
        self.assertEqual(len(ledger["in_progress"]), 20)
        self.assertEqual(len(ledger["attempts"]), 20)

    def test_blocked_store_needs_later_evidence_and_goes_last(self):
        ledger = state(1)
        flow.reserve(ledger, {}, NOW, "1")
        item, = ledger["in_progress"]
        flow.finish(ledger, item, "deferred", "source", "HTTP 429", NOW, http_status=429)
        qa = dict(status="APPROVED", domain=item["domain"], evidence=dict(observed_at=NOW.isoformat()))
        flow.reserve(ledger, {item["key"]: qa}, NOW, "2")
        self.assertEqual(len(ledger["deferred_tail"]), 1)
        qa["evidence"]["observed_at"] = (NOW + timedelta(minutes=10)).isoformat()
        flow.reserve(ledger, {item["key"]: qa}, NOW + timedelta(hours=1), "3")
        self.assertFalse(ledger["in_progress"])
        flow.reserve(ledger, {item["key"]: qa}, NOW + timedelta(days=1), "4")
        self.assertEqual(len(ledger["in_progress"]), 1)

    def test_block_does_not_consume_other_store_or_activate(self):
        ledger = state(2)
        flow.reserve(ledger, {}, NOW, "1")
        blocked, ready = ledger["in_progress"]
        flow.finish(ledger, blocked, "deferred", "source", "HTTP 429", NOW, http_status=429)
        flow.finish(ledger, ready, "awaiting_integration", "listing", "Pilot passed", NOW)
        self.assertEqual(ledger["deferred_tail"][0]["failure"]["http_status"], 429)
        self.assertEqual([x["domain"] for x in ledger["awaiting_integration"]], [ready["domain"]])

    def test_robots_denial_ends_source_requests(self):
        with patch.object(flow, "read_url", return_value=b"User-agent: *\nDisallow: /catalog") as get:
            with self.assertRaisesRegex(flow.Stop, "robots"):
                flow.catalog_probe("shop.com", "https://shop.com/catalog")
        get.assert_called_once_with("https://shop.com/robots.txt")

    def test_only_market_eligibility_freeze_can_be_requalified(self):
        qa = {
            "status": "FROZEN",
            "admitted": False,
            "evidence": {
                "reason": "market_eligibility_unknown_review",
                "market_eligibility": {"reason": "origin_country_missing_or_invalid"},
            },
        }
        self.assertTrue(flow.can_requalify_market_freeze(qa))
        qa["evidence"]["reason"] = "detail_price_currency_not_proven_or_mismatch"
        self.assertFalse(flow.can_requalify_market_freeze(qa))

    def test_market_freeze_is_requeued_once_for_cured_requalification(self):
        ledger = state(0)
        item = dict(domain="shop.com", key="shop_com", profile_sha256="hash",
                    deferred_at=NOW.isoformat(), reason="market_eligibility_unknown_review")
        ledger["deferred_tail"] = [item]
        qa = {"status": "FROZEN", "domain": "shop.com", "evidence": {
            "reason": "market_eligibility_unknown_review",
            "market_eligibility": {"reason": "origin_country_missing_or_invalid"},
        }}
        flow.reserve(ledger, {"shop_com": qa}, NOW, "requalify", max_candidates=1)
        self.assertEqual(len(ledger["in_progress"]), 1)
        self.assertTrue(ledger["in_progress"][0]["requalification_attempted"])

    def test_shipping_failure_returns_once_to_end_of_queue(self):
        ledger = state(1)
        item = dict(domain="failed.com", key="failed_com", profile_sha256="hash",
                    last_result={"phase": "shipping", "reason": "No destination",
                                 "shipping": {"status": "unknown"}})
        ledger["awaiting_integration"] = [item]
        flow.reserve(ledger, {}, NOW, "shipping-recheck", max_candidates=1)
        self.assertEqual(len(ledger["in_progress"]), 1)
        self.assertEqual(ledger["in_progress"][0]["domain"], "shop0.com")
        self.assertEqual(ledger["pending"][-1]["domain"], "failed.com")
        self.assertTrue(ledger["pending"][-1]["shipping_recheck_attempted"])
