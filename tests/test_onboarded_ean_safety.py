import copy
import contextlib
import tempfile
import unittest
from unittest.mock import patch

from scripts.workers.ean_progress import initial_state
from scripts.workers.onboarded_ean import OnboardedEanSource, execute
from scripts.workers.onboarded_shop import SourceBlocked
from scripts.workers.ean_queue import EanQueue


class Progress:
    def __init__(self):
        self.state = initial_state("demo", 250)
    def load(self):
        return copy.deepcopy(self.state)
    def save(self, value):
        self.state = copy.deepcopy(value)


class Queue:
    def __init__(self):
        self.rows = [{"id": str(i), "source_url": f"https://demo.com/{i}",
                      "payload": {"product_id": i + 1, "variant_id": i + 1,
                                  "title_raw": "Artist - Album Vinyl LP", "format": "Vinyl LP"}} for i in range(3)]
        self.finished = []
    def candidates(self, _shop, limit): return self.rows[:limit]
    def claim(self, _shop, _row): return True
    def finish(self, _shop, row, result): self.finished.append((row, result))
    def onboarded_page_evidence(self, _shop, _rows): return {}


class OnboardedEanSafetyTests(unittest.TestCase):
    def test_removed_404_page_is_marked_unavailable_without_retry(self):
        class MissingSource:
            calls = 0
            def __init__(self, shop): self.shop = shop
            def detail(self, _row):
                MissingSource.calls += 1
                raise SourceBlocked("HTTP 404: https://demo.com/gone.js")
            def close(self): pass
        progress, queue = Progress(), Queue()
        queue.rows = queue.rows[:1]
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=MissingSource, today="2026-12-31")
        self.assertEqual(MissingSource.calls, 1)
        self.assertEqual(result["unavailable"], 1)
        self.assertEqual(result["technical_errors"], 0)
        self.assertTrue(queue.finished[0][1]["unavailable"])
    def test_existing_exhausted_daily_ledger_does_not_block_new_run(self):
        class FakeSource:
            calls = 0
            def __init__(self, shop): self.shop = shop
            def detail(self, row):
                FakeSource.calls += 1
                return {"ean": "08719262044807", "domain": "demo.com", "country": "NL",
                        "variant_gtins": {"1": "08719262044807"}}
            def close(self): pass
        progress, queue = Progress(), Queue()
        queue.rows = queue.rows[:1]
        progress.state["budget"] = {"date": "2026-12-31", "reserved": 250}
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com", "country": "NL", "currency": "EUR"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(FakeSource.calls, 1)
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(progress.state["budget"]["reserved"], 250)

    def test_existing_price_and_legacy_evidence_never_becomes_complete_page(self):
        class Cursor:
            def __init__(self): self.query = 0
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def execute(self, *_): self.query += 1
            def fetchall(self):
                if self.query == 1:
                    return [{"source_product_id": "7:1", "ean_raw": "08719262044807",
                             "variant_gtins": None, "page_evidence_kind": None}]
                return [{"product_url": "https://demo.com/products/a?variant=2",
                         "price_gtin": "08719262044814", "product_gtin": "08719262044814", "product_ean": None}]
        class Connection:
            def cursor(self, **_): return Cursor()
        @contextlib.contextmanager
        def db():
            yield Connection()
        rows = [{"source_url": "https://demo.com/products/a?variant=2",
                 "payload": {"domain": "demo.com", "product_id": 7, "variant_id": 2}}]
        with patch("scripts.workers.ean_queue.db_connection", db):
            found = EanQueue().onboarded_page_evidence("demo", rows)
        self.assertEqual(found["7"]["kind"], "legacy")
        self.assertEqual(found["7"]["variants"]["1"], "08719262044807")
        self.assertEqual(found["7"]["variants"]["2"], "08719262044814")

    def test_legacy_partial_result_remains_partial_across_runs(self):
        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def execute(self, *_): pass
            def fetchall(self):
                return [{"source_product_id": "7:1", "ean_raw": "08719262044807",
                         "variant_gtins": {"1": "08719262044807"}, "page_evidence_kind": "legacy"}]
        class Connection:
            def cursor(self, **_): return Cursor()
        @contextlib.contextmanager
        def db(): yield Connection()
        rows = [{"source_url": "https://demo.com/a?variant=2", "payload": {"product_id": 7}}]
        with patch("scripts.workers.ean_queue.db_connection", db):
            found = EanQueue().onboarded_page_evidence("demo", rows)
        self.assertEqual(found["7"]["kind"], "legacy")
        self.assertNotIn("2", found["7"]["variants"])

    def test_encoded_price_url_matches_unicode_candidate(self):
        class Cursor:
            def __init__(self): self.query = 0
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def execute(self, *_): self.query += 1
            def fetchall(self):
                if self.query == 1: return []
                return [{"product_url": "https://demo.com/products/hbo%C2%AE?variant=1",
                         "price_gtin": "08719262044807", "product_gtin": "08719262044807", "product_ean": None}]
        class Connection:
            def cursor(self, **_): return Cursor()
        @contextlib.contextmanager
        def db(): yield Connection()
        rows = [{"source_url": "https://demo.com/products/hbo®?variant=1",
                 "payload": {"domain": "demo.com", "product_id": 7, "variant_id": 1}}]
        with patch("scripts.workers.ean_queue.db_connection", db):
            found = EanQueue().onboarded_page_evidence("demo", rows)
        self.assertEqual(found["7"]["variants"]["1"], "08719262044807")

    def test_persisted_page_evidence_is_reused_on_later_run(self):
        class FakeSource:
            def __init__(self, shop): self.shop = shop
            def detail(self, row): raise AssertionError("saved page must not be fetched")
            def close(self): pass
        class SavedQueue(Queue):
            def __init__(self):
                super().__init__()
                self.rows = self.rows[:1]
            def onboarded_page_evidence(self, _shop, _rows):
                return {"1": {"kind": "complete", "variants": {"1": "08719262044807"}}}
        progress, queue = Progress(), SavedQueue()
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com", "country": "NL", "currency": "EUR"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(result["valid_eans"], 1)
        self.assertEqual(progress.state["budget"]["reserved"], 0)

    def test_one_product_page_is_fetched_once_for_multiple_variants(self):
        class FakeSource:
            calls = 0
            def __init__(self, shop): self.shop = shop
            def detail(self, row):
                FakeSource.calls += 1
                return {"ean": "08719262044807", "domain": "demo.com", "country": "NL",
                        "variant_gtins": {"1": "08719262044807", "2": "08719262044814"}}
            def close(self): pass
        progress, queue = Progress(), Queue()
        queue.rows = [
            {"id": "1", "source_url": "https://demo.com/record?variant=1", "payload": {"product_id": 9, "variant_id": 1, "format": "Vinyl LP"}},
            {"id": "2", "source_url": "https://demo.com/record?variant=2", "payload": {"product_id": 9, "variant_id": 2, "format": "Vinyl LP"}},
        ]
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com", "country": "NL", "currency": "EUR"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 2, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(FakeSource.calls, 1)
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(result["cached_variants"], 1)
        self.assertEqual(result["valid_eans"], 2)
        self.assertEqual(progress.state["budget"]["reserved"], 0)

    def test_legacy_page_is_held_for_review_without_source_request(self):
        class FakeSource:
            def __init__(self, shop): self.shop = shop
            def detail(self, row): raise AssertionError("known page must not be fetched")
            def close(self): pass
        class LegacyQueue(Queue):
            def __init__(self):
                super().__init__()
                self.rows = self.rows[:1]
                self.reviewed = []
            def onboarded_page_evidence(self, _shop, _rows): return {"1": {"kind": "legacy", "variants": {}}}
            def defer_onboarded_page_review(self, _shop, row): self.reviewed.append(row)
        progress, queue = Progress(), LegacyQueue()
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(result["legacy_page_review"], 1)
        self.assertEqual(result["status"], "red")
        self.assertEqual(progress.state["budget"]["reserved"], 0)

    def test_old_non_vinyl_candidate_is_held_without_detail_or_import(self):
        class FakeSource:
            def __init__(self, shop): self.shop = shop
            def detail(self, row): raise AssertionError("non-vinyl page must not be fetched")
            def close(self): pass
        class ReviewQueue(Queue):
            def __init__(self):
                super().__init__()
                self.rows = self.rows[:1]
                self.rows[0]["payload"].update(title_raw="Magical Overtures: 10 Exciting Piano Solos", format="Print Music")
                self.reviewed = []
            def defer_onboarded_vinyl_review(self, _shop, row): self.reviewed.append(row)
        progress, queue = Progress(), ReviewQueue()
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(result["vinyl_review"], 1)
        self.assertEqual(result["status"], "red")
        self.assertEqual(len(queue.reviewed), 1)
        self.assertEqual(queue.finished, [])

    def test_preview_reads_queue_without_source_or_progress_writes(self):
        progress, queue = Progress(), Queue()
        initial = copy.deepcopy(progress.state)
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", side_effect=AssertionError("no source access")):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 3, write=False, progress=progress, queue=queue, today="2026-12-31")
        self.assertEqual(result["selected"], 3)
        self.assertEqual(result["attempted"], 0)
        self.assertEqual(progress.state, initial)
        self.assertEqual(queue.finished, [])

    def test_missing_variant_is_technical_failure_not_permanent_no_ean(self):
        source = object.__new__(OnboardedEanSource)
        source.source = type("Source", (), {"origin": "https://demo.com", "json": lambda *_: {"variants": []}})()
        source.shop = {"domain": "demo.com", "country": "NL", "currency": "EUR"}
        with self.assertRaisesRegex(SourceBlocked, "variant missing"):
            source.detail({"source_url": "https://demo.com/x", "payload": {"handle": "x", "variant_id": 1}})

    def test_429_stops_batch_and_refunds_unspent_reservation(self):
        class BlockedSource:
            def __init__(self, shop): self.shop = shop
            def detail(self, _row): raise SourceBlocked("HTTP 429: https://demo.com/x")
            def close(self): pass
        progress, queue = Progress(), Queue()
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 3, progress=progress, queue=queue, source_factory=BlockedSource, today="2026-12-31")
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(len(queue.finished), 1)
        self.assertEqual(progress.state["budget"]["reserved"], 0)
        self.assertEqual(result["status"], "red")
        self.assertFalse(result["recovery"]["retry_safe"])

    def test_transient_detail_failure_produces_durable_queue_retry_evidence(self):
        class FakeSource:
            def __init__(self, shop): self.shop = shop
            def detail(self, row): raise SourceBlocked("HTTP 503: https://demo.com/x")
            def close(self): pass
        progress, queue = Progress(), Queue()
        queue.rows = queue.rows[:1]
        with tempfile.TemporaryDirectory() as output, \
             patch("scripts.workers.onboarded_ean.Path") as path, \
             patch("scripts.workers.onboarded_ean.load_shop", return_value={"domain": "demo.com"}):
            from pathlib import Path
            path.return_value = Path(output)
            result = execute("demo", 1, progress=progress, queue=queue, source_factory=FakeSource, today="2026-12-31")
        self.assertEqual(result["recovery"], {"version": 1, "phase": "ean_durable_queue", "retry_safe": True, "reasons": ["http_503"]})
        self.assertEqual(len(queue.finished), 1)


if __name__ == "__main__":
    unittest.main()
