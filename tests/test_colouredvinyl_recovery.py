import contextlib
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import requests

from scripts.monitoring import auto_recovery
from scripts.monitoring.auto_recovery import colouredvinyl_retry_safe
from scripts.scrapers.usf.jobs import refresh_colouredvinyl_listing_prices as source
from scripts.workers import run_catalog_price


def response(status=200, text="<html><body>catalog</body></html>", headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = text.encode("utf-8")
    result.url = "https://www.colouredvinyl.nl/vinyl/"
    result.headers.update(headers or {})
    return result


class ColouredVinylRecoveryTests(unittest.TestCase):
    def run_source(self, responses, parser_results=None, *, write=False, limit=0):
        session = MagicMock()
        session.headers = {}
        session.get.side_effect = responses
        arguments = ["worker", "--max-pages", str(limit), "--sleep", "0"]
        if write:
            arguments.append("--write")
        with tempfile.TemporaryDirectory() as folder, contextlib.chdir(folder), \
             patch("sys.argv", arguments), patch.object(source, "_build_resilient_listing_session", return_value=session), \
             patch.object(source, "parse_listing_page", side_effect=parser_results or AssertionError("must not parse restriction")) as parse, \
             patch.object(source, "upsert_discovered_links") as registry, patch.object(source, "sync_offers") as sync, \
             patch.object(source, "mark_missing_links_out_of_stock") as delist:
            try:
                result = source.main()
            except SystemExit as exc:
                result = str(exc)
            diagnostics = json.loads(Path("output/usf-colouredvinyl/listing-diagnostics.json").read_text(encoding="utf-8"))["summary"]
            return result, diagnostics, session.get.call_count, parse.call_count, registry.call_count, sync.call_count, delist.call_count

    @staticmethod
    def page(last=None):
        link = SimpleNamespace(source_url="https://www.colouredvinyl.nl/vinyl/artist/album/",
                               payload={"availability": "in_stock", "price": "20.00"})
        offer = SimpleNamespace(source_url=link.source_url)
        return [link], [offer], {"raw_cards": 1, "declared_last_page": last}

    def test_challenge_and_access_denials_stop_without_retries_or_writes(self):
        restrictions = [(response(403), "http_403"), (response(429), "http_429"),
                        (response(200, "<title>One moment, please...</title>Please wait while your request is being verified"), "access_challenge"),
                        (response(503, headers={"cf-mitigated": "challenge"}), "access_challenge")]
        for item, reason in restrictions:
            with self.subTest(reason=reason):
                result, summary, requests_made, parsed, registry, sync, delist = self.run_source([item], write=True)
                self.assertIn("niet veilig voltooid", result)
                self.assertEqual(summary["stop_reason"], reason)
                self.assertFalse(summary["retry_safe_timeout"])
                self.assertFalse(summary["scan_completed_safely"])
                self.assertEqual((requests_made, parsed, registry, sync, delist), (1, 0, 0, 0, 0))

    def test_challenge_or_unverified_empty_after_first_page_cannot_import_partial_prices(self):
        for second in (response(text="<title>Just a moment...</title>"), response(text="<html>unexpected blank page</html>")):
            results = [self.page(), ([], [], {"raw_cards": 0, "declared_last_page": None})]
            result, summary, count, parsed, registry, sync, delist = self.run_source([response(), second], results, write=True)
            self.assertIn("niet veilig voltooid", result)
            self.assertIn(summary["stop_reason"], {"access_challenge", "unverified_empty_page"})
            self.assertEqual(count, 2)
            self.assertEqual((registry, sync, delist), (0, 0, 0))

    def test_confirmed_last_page_and_safe_bounded_timeout(self):
        result, summary, count, *_ = self.run_source([response()], [self.page(last=1)])
        self.assertEqual(result, 0)
        self.assertTrue(summary["scan_completed_safely"])
        self.assertEqual(count, 1)
        result, summary, count, *_ = self.run_source([requests.ConnectTimeout("timed out"), requests.ConnectTimeout("timed out")])
        self.assertIn("niet veilig voltooid", result)
        self.assertEqual(summary["stop_reason"], "request_failures")
        self.assertTrue(summary["retry_safe_timeout"])
        self.assertEqual(count, 2)

    def test_http_retries_do_not_repeat_rate_limits_or_challenges(self):
        retry = source._build_resilient_listing_session().get_adapter("https://").max_retries
        self.assertNotIn(429, retry.status_forcelist)
        self.assertNotIn(503, retry.status_forcelist)
        self.assertFalse(retry.is_retry("GET", 429, has_retry_after=True))
        self.assertFalse(retry.is_retry("GET", 503, has_retry_after=True))

    def test_price_wrapper_only_authorizes_retry_before_any_import(self):
        for reason, timeout, allowed in (("request_failures", True, True), ("access_challenge", False, False),
                                         ("http_429", False, False), ("unverified_empty_page", False, False)):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder, contextlib.chdir(folder):
                def collect(*_args, **_kwargs):
                    path = Path("output/usf-colouredvinyl/listing-diagnostics.json")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps({"summary": {"stop_reason": reason, "retry_safe_timeout": timeout}}))
                    return SimpleNamespace(returncode=1)
                with patch("sys.argv", ["worker", "--worker", "colouredvinyl", "--limit", "0", "--write"]), \
                     patch.dict(os.environ, {"GITHUB_RUN_ID": "42"}, clear=True), \
                     patch.object(run_catalog_price.subprocess, "run", side_effect=collect), \
                     patch("scripts.workers.price_database.update_existing") as writer:
                    self.assertEqual(run_catalog_price.main(), 1)
                    writer.assert_not_called()
                record = json.loads(Path("output/price-verification/colouredvinyl/summary.json").read_text())
                self.assertEqual(colouredvinyl_retry_safe(record, {"id": 42, "run_attempt": 1}), allowed)
                self.assertEqual(record["database_writes"], 0)
                self.assertEqual(record["error_count"], len(record["errors"]))
                record["database_writes"] = None
                self.assertFalse(colouredvinyl_retry_safe(record, {"id": 42, "run_attempt": 1}))

    def test_repeated_page_cannot_be_accepted_as_full_catalogue(self):
        result, summary, count, parsed, registry, sync, delist = self.run_source(
            [response(), response()], [self.page(), self.page()], write=True)
        self.assertIn("niet veilig voltooid", result)
        self.assertEqual(summary["stop_reason"], "repeated_product_set")
        self.assertFalse(summary["scan_completed_safely"])
        self.assertEqual((count, parsed, registry, sync, delist), (2, 2, 0, 0, 0))

    def test_autorepair_uses_matching_evidence_and_never_blindly_retries(self):
        now = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        record = {"run_id": "42", "worker": "colouredvinyl", "write": True, "limit": 0,
                  "status": "red", "source_returncode": 1, "database_writes": 0,
                  "source_diagnostics": {"stop_reason": "request_failures"},
                  "recovery": {"version": 1, "phase": "source_before_import", "retry_safe": True,
                               "reasons": ["network_timeout"]}}
        archive = BytesIO()
        with ZipFile(archive, "w") as z:
            z.writestr("colouredvinyl/summary.json", json.dumps(record))
        artifact = {"id": 88, "name": "price-evidence-colouredvinyl-42", "expired": False}
        run = {"id": 42, "run_attempt": 1}
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "a/b"}), \
             patch.object(auto_recovery, "api", return_value={"artifacts": [artifact]}), \
             patch.object(auto_recovery.subprocess, "check_output", return_value=archive.getvalue()):
            self.assertTrue(auto_recovery.colouredvinyl_retry_evidence(run))
        for field, value in (("database_writes", None), ("source_returncode", 0), ("run_id", "41")):
            self.assertFalse(colouredvinyl_retry_safe({**record, field: value}, run))
        self.assertFalse(colouredvinyl_retry_safe(record, {"id": 42, "run_attempt": 2}))

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "price-colouredvinyl.yml"
            path.write_text('on:\n  schedule:\n    - cron: "0 1 * * *"\n')
            stamp = (now - timedelta(minutes=30)).isoformat()
            run = {"id": 42, "run_attempt": 1, "path": path.as_posix(), "created_at": stamp,
                   "updated_at": stamp, "status": "completed", "conclusion": "failure", "event": "schedule",
                   "head_branch": "main", "head_repository": {"full_name": "a/b"}}
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": "a/b"}), \
                 patch.object(auto_recovery, "ROOT", folder), patch.object(auto_recovery, "history", return_value=[run]), \
                 patch.object(auto_recovery, "colouredvinyl_retry_evidence", return_value=False), \
                 patch.object(auto_recovery, "api") as api:
                self.assertFalse(auto_recovery.reconcile(now, apply=True))
                api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
