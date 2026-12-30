import unittest
from scripts.ops.render_actions_digest import render


class ActionsDigestTests(unittest.TestCase):
    def test_digest_groups_failures_and_successes(self):
        body = render("Vinylofy/curedplant.", [
            {"name": "ok", "conclusion": "success"},
            {"name": "bad", "conclusion": "failure", "html_url": "https://example.test/run"},
        ])
        self.assertIn("1 geslaagd, 1 niet geslaagd", body)
        self.assertIn("bad: failure", body)
        self.assertNotIn("ok: success", body)

    def test_digest_reports_clean_day(self):
        body = render("Vinylofy/curedplant.", [])
        self.assertIn("Geen gefaalde", body)
