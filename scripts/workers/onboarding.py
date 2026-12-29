"""Checkpoint the daily intake before any shop request. Patient Seed is data only."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from urllib import error, request, robotparser
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import time
from scripts.workers.shipping_verification import verify_shipping

AGENT = "Vinylofy/1.0 (+https://www.vinylofy.com)"
RUN_LIMIT = 20
CAP = 2_000_000


def blob(repo, rev, path):
    return subprocess.check_output(["git", "-C", str(repo), "show", f"{rev}:{path}"])


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def extract_shopify_currency(body):
    for match in re.finditer(rb"Shopify\.currency\s*=\s*(\{[^}]{0,300}\})", body):
        try:
            value = json.loads(match.group(1))
        except (TypeError, ValueError):
            continue
        active = value.get("active") if isinstance(value, dict) else None
        if isinstance(active, str) and re.fullmatch(r"[A-Z]{3}", active):
            return active
    return None


def reserve(state, quality, moment, run, max_candidates=RUN_LIMIT):
    if type(max_candidates) is not int or not 1 <= max_candidates <= RUN_LIMIT:
        raise ValueError(f"max_candidates must be between 1 and {RUN_LIMIT}")
    day = moment.astimezone(ZoneInfo("Europe/Amsterdam")).date().isoformat()
    # The workflow has a single concurrency group. An abandoned run might
    # already have contacted the store, so never replay its network request.
    for item in list(state["in_progress"]):
        finish(state, item, "deferred", "verification", "interrupted_run", moment)
    # There is deliberately no cumulative daily quota. A run is bounded to 20
    # candidates, while a second run can continue with the next candidates.
    capacity = max_candidates
    # A shop that reached the integration bridge but failed the independent
    # shipping gate is no longer active. Give it one bounded recheck at the
    # back of the onboarding queue; a second identical failure stays deferred.
    for item in list(state.get("awaiting_integration", [])):
        result = item.get("last_result") or {}
        shipping = result.get("shipping") or {}
        if (result.get("phase") == "shipping"
                and shipping.get("status") != "confirmed"
                and not item.get("shipping_recheck_attempted")):
            state["awaiting_integration"].remove(item)
            item.update(deferred_at=moment.isoformat(), reason="shipping_recheck",
                        failure=result)
            state["deferred_tail"].append(item)
    for item in list(state["deferred_tail"]):
        key = item.get("key") or re.sub("[^a-z0-9]+", "_", item["domain"])
        qa = quality.get(key, {})
        observed = qa.get("evidence", {}).get("observed_at")
        approved_refresh = (
            qa.get("domain") == item["domain"] and qa.get("status") == "APPROVED"
            and observed and timestamp(observed) > timestamp(item["deferred_at"])
            and item.get("profile_sha256")
        )
        market_requalification = (
            qa.get("domain") == item["domain"]
            and can_requalify_market_freeze(qa)
            and not item.get("requalification_attempted")
            and item.get("profile_sha256")
        )
        shipping_recheck = (
            item.get("reason") == "shipping_recheck"
            and not item.get("shipping_recheck_attempted")
        )
        if approved_refresh or market_requalification or shipping_recheck:
            state["deferred_tail"].remove(item)
            if market_requalification:
                item["requalification_attempted"] = True
            if shipping_recheck:
                item["shipping_recheck_attempted"] = True
            state["pending"].append(item)
    tried = {a["domain"] for a in state["attempts"] if a["day"] == day}
    available = [item for item in state["pending"] if item["domain"] not in tried]
    for item in available[:max(0, capacity)]:
        state["pending"].remove(item)
        item.update(day=day, reserved_at=moment.isoformat(), onboarding_run=run)
        state["in_progress"].append(item)
        state["attempts"].append(dict(domain=item["domain"], day=day,
                                      reserved_at=item["reserved_at"], outcome="reserved", run=run))


def finish(state, item, outcome, phase, reason, moment, **evidence):
    attempt, = (a for a in state["attempts"] if a["domain"] == item["domain"]
                and a.get("reserved_at") == item["reserved_at"] and a["outcome"] == "reserved")
    state["in_progress"].remove(item)
    detail = dict(phase=phase, reason=reason, **evidence)
    attempt.update(outcome=outcome, completed_at=moment.isoformat(), evidence=detail)
    item.update(last_result=detail)
    if outcome == "deferred":
        item.update(deferred_at=moment.isoformat(), reason=reason, failure=detail)
        state["deferred_tail"].append(item)
    else:
        state.setdefault("awaiting_integration", []).append(item)


class Stop(Exception):
    def __init__(self, phase, reason, **evidence):
        super().__init__(reason)
        self.phase, self.evidence = phase, evidence


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_url(url):
    try:
        req = request.Request(url, headers={"User-Agent": AGENT})
        with request.build_opener(NoRedirect()).open(req, timeout=12) as res:
            data = res.read(CAP + 1)
    except error.HTTPError as ex:
        retry = (ex.headers.get("Retry-After") or "")[:64]
        raise Stop("source", f"HTTP {ex.code}", http_status=ex.code, retry_after=retry,
                   evidence_url=url.split("?")[0]) from ex
    except (OSError, ValueError) as ex:
        raise Stop("source", type(ex).__name__, evidence_url=url.split("?")[0]) from ex
    if len(data) > CAP:
        raise Stop("source", "Response exceeds pilot size")
    return data


def catalog_probe(domain, route, expected_currency=None):
    origin = f"https://{domain}"
    rules = robotparser.RobotFileParser()
    rules.parse(read_url(origin + "/robots.txt").decode("utf-8-sig", "replace").splitlines())
    if not rules.can_fetch(AGENT, route):
        raise Stop("source", "robots.txt disallows catalog")
    home = origin + "/"
    if expected_currency and not rules.can_fetch(AGENT, home):
        raise Stop("price", "robots.txt disallows storefront currency check")
    rate = rules.request_rate(AGENT)
    delay = max(rules.crawl_delay(AGENT) or 0, rate.seconds if rate else 0)
    if delay > 30:
        raise Stop("source", "Robots crawl interval exceeds bounded pilot window")
    time.sleep(max(delay, 1))
    if expected_currency:
        observed_currency = extract_shopify_currency(read_url(home))
        if observed_currency != expected_currency:
            raise Stop("price", f"Live storefront currency is {observed_currency or 'unknown'}, expected {expected_currency}")
    try:
        data = json.loads(read_url(route))
    except (ValueError, UnicodeError) as ex:
        raise Stop("source", "Catalog response is not JSON") from ex
    rows = data.get("products") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not any(isinstance(p, dict) and p.get("variants") for p in rows):
        raise Stop("listing", "First catalog page contains no product variants")
    return len(rows)


def shipping_probe(domain):
    """Require explicit public shipping evidence before integration."""
    origin = f"https://{domain}"
    rules = robotparser.RobotFileParser()
    rules.parse(read_url(origin + "/robots.txt").decode("utf-8-sig", "replace").splitlines())
    homepage = read_url(origin + "/")

    def fetch(url):
        if not rules.can_fetch(AGENT, url):
            raise RuntimeError("robots.txt disallows shipping policy page")
        return read_url(url)

    evidence = verify_shipping(origin + "/", homepage, fetch,
                               can_fetch=lambda url: rules.can_fetch(AGENT, url))
    if evidence["status"] != "confirmed":
        raise Stop("shipping", "No explicit public shipping destination found",
                   shipping=evidence)
    return evidence


def can_requalify_market_freeze(qa):
    """Allow only the freeze caused by missing market/shipping evidence.

    Patient Seed freezes several different failure classes.  Cured Plant may
    independently re-check market eligibility, but it must not bypass a frozen
    EAN, currency, selector or catalogue-quality decision.
    """
    evidence = qa.get("evidence") or {}
    market = evidence.get("market_eligibility") or {}
    return (
        qa.get("status") == "FROZEN"
        and evidence.get("reason") == "market_eligibility_unknown_review"
        and market.get("reason") in {"origin_country_missing_or_invalid", "shipping_destination_missing"}
    )


def inspect(item, state, qa, repo, adapter_rev):
    key, domain = item["key"], item["domain"]
    if not re.fullmatch(r"[a-z0-9_]+", key) or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", domain):
        raise Stop("verification", "Invalid pinned domain or profile key")
    requalifying = can_requalify_market_freeze(qa)
    if (qa.get("status") != "APPROVED" and not requalifying) or qa.get("domain") != domain:
        raise Stop("verification", "Patient Seed QA: " + str(qa.get("status", "missing")))
    if qa.get("admitted") is False and not requalifying:
        raise Stop("verification", "Patient Seed explicitly withheld admission")
    commit = state["patientseed_build_commit"]
    prefix = f"collector/generated/{key}"
    raw = blob(repo, commit, prefix + ".json")
    if sha256(raw).hexdigest() != item["profile_sha256"]:
        raise Stop("verification", "Pinned profile checksum differs")
    profile = json.loads(raw)
    platform = profile.get("platform")
    if platform not in ("shopify", "woocommerce", "squarespace", "bigcommerce"):
        raise Stop("verification", "Unknown adapter")
    wrapper = blob(repo, commit, prefix + ".py")
    adapter = blob(repo, adapter_rev, f"collector/adapters/{platform}_new_vinyl.py")
    digest = sha256(b"\0".join((raw, wrapper, adapter))).hexdigest()
    if digest != qa.get("fingerprint"):
        raise Stop("verification", "Profile, wrapper or adapter differs from tested QA version")
    ev = qa.get("evidence") or {}
    route = ev.get("route", "")
    tested_routes = {profile["catalog_route"]} | {
        row["route"] for row in profile.get("method_candidates", [])
        if row.get("status") == "ADAPTER_PARSED" and row.get("platform") == platform}
    if (profile["domain"] != domain or route not in tested_routes
            or urlsplit(route).netloc != domain or urlsplit(route).scheme != "https"):
        raise Stop("verification", "Tested domain or route differs")
    if (not ev.get("valid_eans") or ev.get("price_quality", {}).get("status") != "pass") and not requalifying:
        raise Stop("verification", "Missing valid EAN or passing price evidence")
    evidence_currencies = ev.get("price_quality", {}).get("currencies") or []
    profile_currency = profile.get("currency")
    if profile_currency and evidence_currencies and evidence_currencies != [profile_currency]:
        raise Stop("price", "Source currency unconfirmed or inconsistent")
    currency = profile_currency or (evidence_currencies[0] if len(evidence_currencies) == 1 else None)
    if not currency or not re.fullmatch(r"[A-Z]{3}", currency):
        raise Stop("price", "Source currency unconfirmed or inconsistent")
    if platform != "shopify":
        raise Stop("listing", "Bounded pilot for this adapter requires integration")
    if route not in {f"https://{domain}{path}?limit=20&page=1"
                     for path in ("/products.json", "/collections/all/products.json")}:
        raise Stop("source", "Catalog route outside reviewed Shopify routes")
    shipping = shipping_probe(domain)
    return dict(catalog_products=catalog_probe(domain, route, expected_currency=currency), route=route, currency=currency,
                shipping=shipping, requalified_from_frozen=requalifying, qa_run=qa["run_id"],
                fingerprint=digest, adapter_commit=adapter_rev)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("reserve", "probe"))
    parser.add_argument("state", type=Path)
    parser.add_argument("repo", type=Path)
    parser.add_argument("quality_rev")
    parser.add_argument("adapter_rev")
    parser.add_argument("run")
    parser.add_argument("--max-candidates", type=int, default=RUN_LIMIT)
    args = parser.parse_args()
    state = json.loads(args.state.read_text(encoding="utf-8"))
    quality = json.loads(blob(args.repo, args.quality_rev, "quality/state.json"))["shops"]
    now = datetime.now(timezone.utc)
    if args.step == "reserve":
        reserve(state, quality, now, args.run, args.max_candidates)
    else:
        for item in list(state["in_progress"]):
            if item["onboarding_run"] != args.run:
                raise ValueError("Unexpected reservation owner")
            try:
                result = inspect(item, state, quality.get(item["key"], {}), args.repo, args.adapter_rev)
            except Stop as ex:
                finish(state, item, "deferred", ex.phase, str(ex), now, **ex.evidence)
                print(item["domain"], ex.phase, str(ex))
            except (KeyError, TypeError, ValueError, AttributeError) as ex:
                finish(state, item, "deferred", "verification",
                       f"Invalid evidence format ({type(ex).__name__})", now)
                print(item["domain"], "invalid evidence format")
            else:
                reason = ("Bounded catalog pilot passed after market eligibility requalification"
                          if result.get("requalified_from_frozen")
                          else "Bounded catalog pilot passed")
                finish(state, item, "awaiting_integration", "listing", reason,
                       now, **result)
                print(item["domain"], "awaiting_integration")
    if args.state.exists() and state == json.loads(args.state.read_text(encoding="utf-8")):
        return
    args.state.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
