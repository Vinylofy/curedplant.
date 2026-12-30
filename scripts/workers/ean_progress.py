"""Daily EAN budgets and durable catalogue cursors, independent of runner disks."""
from __future__ import annotations

import base64
from datetime import datetime
import json
import os
import re
import random
import subprocess
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

BRANCH = "automation/ean-progress"
DAILY_LIMIT = 100
SHOP_DAILY_LIMITS = {"discords": 20000, "sounds": 500, "basvinyl": 1000,
                     "velveteindhoven": 500, "velvetbreda": 500, "velvetdonner": 500,
                     "variaworld": 1000, "groovespin": 1000}
MAX_SAVE_ATTEMPTS = 10


def daily_limit(shop):
    return SHOP_DAILY_LIMITS.get(shop, DAILY_LIMIT)


def day_key(now=None):
    return (now or datetime.now(ZoneInfo("Europe/Amsterdam"))).astimezone(ZoneInfo("Europe/Amsterdam")).date().isoformat()


def initial_state(shop, budget_limit=None):
    limit = daily_limit(shop) if budget_limit is None else int(budget_limit)
    return {"version": 1, "shop": shop, "cursor": {"page": 1, "seed": 0},
            "budget_limit": limit, "budget": {"date": "", "reserved": 0}}


def validate_state(state, shop):
    if state.get("version") != 1 or state.get("shop") != shop:
        raise ValueError("Wrong EAN checkpoint version or shop; refusing to reset progress")
    budget, cursor = state["budget"], state["cursor"]
    budget_limit = int(state.get("budget_limit", daily_limit(shop)))
    if budget_limit < 1:
        raise ValueError("Invalid EAN budget limit")
    if not isinstance(budget["reserved"], int) or not 0 <= budget["reserved"] <= budget_limit:
        raise ValueError("Invalid daily EAN budget")
    if not isinstance(cursor.get("page"), int) or cursor["page"] < 1 or cursor.get("seed", -1) < 0:
        raise ValueError("Invalid EAN catalogue cursor")
    return state


def reserve(state, requested, today):
    limit = int(state.get("budget_limit", daily_limit(state["shop"])))
    if not 1 <= requested <= limit:
        raise ValueError(f"EAN limit for {state['shop']} must be 1..{limit}")
    budget = state["budget"]
    if budget["date"] != today:
        budget.update(date=today, reserved=0)
    allocated = min(requested, limit - budget["reserved"])
    budget["reserved"] += allocated
    return allocated


class GitHubProgress:
    """A small JSON file per shop on a separate branch, never an Actions cache.

    The workflow supplies GitHub's own token through GH_TOKEN. No token appears
    in command arguments, logs, files, or the checkpoint. A corrupt or forbidden
    checkpoint fails closed instead of silently restarting at page one.
    """
    def __init__(self, shop, repository=None):
        self.shop = shop
        self.repository = repository or os.environ.get("GITHUB_REPOSITORY", "Vinylofy/curedplant.")
        self.path = f"repos/{self.repository}/contents/.state/ean/{shop}.json"
        self.sha = None
        self.conflicted = False

    def _api(self, method, path, payload=None):
        command = ["gh", "api", "--method", method, path]
        if payload is not None:
            command += ["--input", "-"]
        try:
            result = subprocess.run(command, input=json.dumps(payload) if payload is not None else None,
                                    capture_output=True, text=True, check=False)
        except FileNotFoundError:
            # The existing Windows runner has Python but no GitHub CLI.
            import requests

            token = os.environ.get("GH_TOKEN")
            if not token:
                raise RuntimeError("GH_TOKEN is required for the checkpoint API") from None
            response = requests.request(
                method, f"https://api.github.com/{path}", json=payload, timeout=30,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"GitHub checkpoint request failed: HTTP {response.status_code}")
            return response.json()
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "GitHub checkpoint request failed")
        return json.loads(result.stdout)

    def load(self):
        # The dedicated branch is created at rollout. A missing branch/repo is
        # a setup error, not permission to forget previously collected records.
        self._api("GET", f"repos/{self.repository}/git/ref/heads/{BRANCH}")
        try:
            data = self._api("GET", self.path + "?ref=" + quote(BRANCH, safe=""))
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            self.sha = None
            return initial_state(self.shop)
        self.sha = data["sha"]
        return validate_state(json.loads(base64.b64decode(data["content"])), self.shop)

    def save(self, state):
        if self.conflicted:
            raise RuntimeError("This checkpoint changed in another run; refusing all further writes from stale state")
        validate_state(state, self.shop)
        content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        payload = {"message": f"EAN progress: {self.shop} [skip ci]", "branch": BRANCH,
                   "content": base64.b64encode(content.encode()).decode()}
        if self.sha:
            payload["sha"] = self.sha
        for attempt in range(MAX_SAVE_ATTEMPTS):
            try:
                result = self._api("PUT", self.path, payload)
                self.sha = result["content"]["sha"]
                return
            except RuntimeError as exc:
                message = str(exc)
                status = re.search(r"HTTP (\d{3})", message)
                branch_conflict = "HTTP 409" in message
                transient_server_error = bool(status and 500 <= int(status.group(1)) < 600)
                if not (branch_conflict or transient_server_error) or attempt == MAX_SAVE_ATTEMPTS - 1:
                    raise
                old_sha = self.sha
                current = self.load()
                # GitHub can commit a Contents API PUT and return a 5xx before
                # its response reaches the runner. Confirm the file contents
                # before retrying so this ambiguous result cannot create a
                # false checkpoint conflict or duplicate budget reservation.
                if transient_server_error and self.sha is not None and current == state:
                    return
                if self.sha != old_sha:
                    self.conflicted = True
                    raise RuntimeError("Another run changed this shop's checkpoint; refusing to overwrite its budget") from exc
                # Other shops update different files on the same branch. Their
                # ref CAS conflicts are safe to retry, but synchronized fixed
                # waits made a burst of 16 jobs collide repeatedly.
                time.sleep(random.uniform(1, min(8, 2 ** (attempt + 1))))
