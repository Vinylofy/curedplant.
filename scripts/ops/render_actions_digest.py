"""Send one daily GitHub Actions digest for this repository."""
from __future__ import annotations

import json
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def load_runs(repo: str, token: str, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    query = urlencode({"per_page": 100, "created": f">={since}"})
    request = Request(f"https://api.github.com/repos/{repo}/actions/runs?{query}",
                      headers={"Authorization": f"Bearer {token}",
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28"})
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    return payload.get("workflow_runs", [])


def render(repo: str, runs: list[dict], now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    failures = [run for run in runs if run.get("conclusion") in
                {"failure", "cancelled", "timed_out", "action_required"}]
    successes = [run for run in runs if run.get("conclusion") == "success"]
    lines = [
        f"Dagelijkse GitHub Actions-samenvatting — {repo}",
        f"Periode: {(now - timedelta(hours=24)):%Y-%m-%d %H:%M} tot {now:%Y-%m-%d %H:%M} UTC",
        "",
        f"Runs: {len(runs)} totaal, {len(successes)} geslaagd, {len(failures)} niet geslaagd.",
        "",
        "Niet-geslaagde runs:",
    ]
    if failures:
        for run in failures:
            lines.append(f"- {run.get('name', 'workflow')}: {run.get('conclusion')} — {run.get('html_url', '')}")
    else:
        lines.append("- Geen gefaalde, geannuleerde of getime-outte runs.")
    lines += ["", "Geslaagde runs worden alleen geteld; details staan in GitHub Actions."]
    return "\n".join(lines) + "\n"


def send(body: str, subject: str) -> None:
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    username = os.environ["SMTP_USERNAME"]
    password = os.environ["SMTP_PASSWORD"]
    message = EmailMessage()
    message["From"] = username
    message["To"] = os.environ.get("REPORT_TO", "edwindejager@gmail.com")
    message["Subject"] = subject
    message.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(username, password)
            smtp.send_message(message)


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    runs = load_runs(repo, os.environ["GITHUB_TOKEN"])
    now = datetime.now(timezone.utc)
    send(render(repo, runs, now), f"GitHub Actions digest — {repo} — {now:%Y-%m-%d}")


if __name__ == "__main__":
    main()
