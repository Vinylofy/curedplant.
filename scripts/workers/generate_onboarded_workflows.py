"""Generate the per-shop onboarding workflow files from the reviewed registry."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def workflow_text(shop: dict, mode: str, position: int) -> str:
    if mode not in {"ean", "price"}:
        raise ValueError("Invalid worker mode")
    # Six minutes between starts bounds overlap from 30-minute workers to
    # approximately five per lane. Price starts after the daily EAN window.
    minute_of_day = position * 6 + (0 if mode == "ean" else 360)
    hour, minute = divmod(minute_of_day, 60)
    label = "EAN" if mode == "ean" else "Price"
    limit = "0"
    hours = f"{hour},{hour + 12}" if mode == "ean" else str(hour)
    manual_limit = '''      limit:
        description: "Maximum records for a test; 0 uses the normal run scope"
        required: false
        default: "0"
        type: string
''' if shop.get("manual_limit_input") else ""
    schedule = f'''  schedule:
    - cron: "{minute} {hours} * * *"
''' if not shop.get("disabled_reason") else ""
    limit_value = "${{ inputs.limit || '0' }}" if shop.get("manual_limit_input") else f'"{limit}"'
    return f'''name: Onboarded {shop["name"]} {label}

on:
  workflow_dispatch:
    inputs:
      write:
        description: "Write production data"
        required: false
        default: false
        type: boolean
{manual_limit}{schedule}
permissions:
  contents: write

jobs:
  worker:
    uses: ./.github/workflows/_onboarded-shop-worker.yml
    with:
      shop: "{shop["key"]}"
      mode: "{mode}"
      limit: {limit_value}
      write: ${{{{ github.event_name == 'schedule' || inputs.write || false }}}}
    secrets: inherit
'''


def main() -> None:
    shops = json.loads((ROOT / "config/onboarded-shops.json").read_text(encoding="utf-8"))["shops"]
    keys = [shop["key"] for shop in shops]
    if len(keys) != len(set(keys)) or len(shops) > 60:
        raise ValueError("Duplicate shops or schedule capacity exceeded")
    workflows = ROOT / ".github/workflows"
    for position, shop in enumerate(shops):
        for mode in ("ean", "price"):
            path = workflows / f"onboarded-{mode}-{shop['key']}.yml"
            path.write_text(workflow_text(shop, mode, position), encoding="utf-8", newline="\n")
    print(f"Generated {2 * len(shops)} per-shop workflows for {len(shops)} shops")


if __name__ == "__main__":
    main()
