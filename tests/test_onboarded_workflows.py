import json
import unittest
from pathlib import Path

from scripts.workers.generate_onboarded_workflows import ROOT, workflow_text


class OnboardedWorkflowsTests(unittest.TestCase):
    def test_one_separate_scheduled_workflow_per_shop_and_lane(self):
        shops = json.loads((ROOT / "config/onboarded-shops.json").read_text(encoding="utf-8"))["shops"]
        starts = {"ean": set(), "price": set()}
        for position, shop in enumerate(shops):
            for mode in starts:
                path = ROOT / ".github/workflows" / f"onboarded-{mode}-{shop['key']}.yml"
                self.assertEqual(path.read_text(encoding="utf-8"), workflow_text(shop, mode, position))
                cron = next(line for line in path.read_text(encoding="utf-8").splitlines() if "cron:" in line)
                self.assertNotIn(cron, starts[mode])
                starts[mode].add(cron)
        self.assertEqual(len(starts["ean"]), len(shops))
        self.assertEqual(len(starts["price"]), len(shops))
        for matrix in ("onboarded-ean.yml", "onboarded-shops.yml"):
            self.assertNotIn("  schedule:", (ROOT / ".github/workflows" / matrix).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
