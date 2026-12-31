import copy
import tempfile
import unittest
from unittest.mock import patch

from scripts.workers.ean_progress import initial_state
from scripts.workers.onboarded_ean import OnboardedEanSource, execute
from scripts.workers.onboarded_shop import SourceBlocked


class Progress:
    def __init__(self):
        self.state = initial_state("demo", 250)
    def load(self):
        return copy.deepcopy(self.state)
    def save(self, value):
        self.state = copy.deepcopy(value)


class Queue:
    def __init__(self):
        self.rows = [{"id": str(i), "source_url": f"https://demo.com/{i}"} for i in range(3)]
        self.finished = []
    def candidates(self, _shop, limit): return self.rows[:limit]
    def claim(self, _shop, _row): return True
    def finish(self, _shop, row, result): self.finished.append((row, result))


class OnboardedEanSafetyTests(unittest.TestCase):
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
        self.assertEqual(progress.state["budget"]["reserved"], 1)
        self.assertEqual(result["status"], "red")


if __name__ == "__main__":
    unittest.main()
