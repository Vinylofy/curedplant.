import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ArchiveWorkflowTests(unittest.TestCase):
    def test_archive_is_manual_only(self):
        workflow = (ROOT / ".github/workflows/database-archive-e-pilot.yml").read_text(encoding="utf-8")
        self.assertNotIn("schedule", workflow)
        self.assertIn("default: status", workflow)
        self.assertIn("--confirm-redundancy $env:CONFIRM_CLEANUP", workflow)
        self.assertIn("SINGLE_E_COPY_RISK_ACCEPTED", workflow)


if __name__ == "__main__":
    unittest.main()
