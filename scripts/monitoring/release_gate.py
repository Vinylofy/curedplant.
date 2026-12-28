"""Local guard for a single Codex scraper repair. Invoked from a clean worktree."""
import argparse
import json
from pathlib import Path
import re
import subprocess

REMOTE = "https://github.com/Vinylofy/curedplant..git"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def comparable(reference, measured):
    require(type(reference) is int and reference > 0 and type(measured) is int and measured >= 0,
            "Missing comparable counts")
    return measured > 0 and reference - measured <= 500 and measured * 100 >= reference * 95


def validate(report, sha):
    require(report["sha"] == sha, "Wrong revision")
    require(re.fullmatch(r"[a-z0-9-]+", report["shop"]), "Invalid shop")
    require(report["kind"] in ("price", "ean"), "Unknown scope")
    for flag in ("low_risk", "reproduced", "tests_passed", "read_only", "quality_passed",
                 "same_scope", "incident_current", "no_active_run"):
        require(report[flag] is True, flag)
    require(comparable(report["baseline"], report["dry_count"]), "Dry run coverage")
    require(all(report[k].strip() for k in ("incident", "baseline_run", "test_log", "dry_log")), "Evidence missing")


def scope(base, sha, shop):
    require(git("rev-list", "--parents", "-1", sha) == f"{sha} {base}", "Expected one commit")
    changes = git("diff", "--no-renames", "--name-only", base, sha).splitlines()
    sources = []
    tests = []
    for path in changes:
        require(git("ls-tree", sha, "--", path).startswith("100644 blob "), "Removed or nonregular file")
        if re.fullmatch(r"tests/test_[a-z0-9_]+\.py", path):
            delta = git("diff", "--numstat", base, sha, "--", path).split()
            require(delta[1] == "0" and int(delta[0]) > 0, "Only additive regression tests")
            tests.append(path)
        else:
            require(re.fullmatch(r"scripts/(?:scrapers/usf/jobs|workers)/[a-z0-9_]+\.py", path),
                    "Outside shop code")
            require(shop.replace("-", "") in Path(path).stem.replace("_", ""), "Wrong shop")
            sources.append(path)
    require(len(sources) == 1 and tests, "One source and regression tests required")
    diff = git("diff", "--unified=0", base, sha, "--", *sources)
    lines = [s for s in diff.splitlines() if s.startswith(("+", "-")) and not s.startswith(("+++", "---"))]
    require(0 < len(lines) <= 100, "Unexpected change size")
    sensitive = r"\b(?:commit|rollback|execute|executemany|delete|update|insert|write|publish|alter|drop|secret|token|password|eval|exec|subprocess|os|sys|open|psycopg|database_url|chmod|unlink|environ)\b"
    require(not re.search(sensitive, "\n".join(lines), re.I), "Sensitive change needs review")


def release(action, report):
    sha = report["sha"]
    require(re.fullmatch("[0-9a-f]{40}", sha) and git("rev-parse", "HEAD") == sha, "Unexpected HEAD")
    require(not git("status", "--porcelain"), "Dirty worktree")
    require(git("remote", "get-url", "--push", "--all", "origin") == REMOTE
            and git("remote", "get-url", "origin") == REMOTE, "Unexpected remote")
    base = git("rev-parse", "HEAD^")
    validate(report, sha)
    scope(base, sha, report["shop"])
    git("fetch", "origin", "main")
    current = git("rev-parse", "FETCH_HEAD")
    if action == "revert":
        require(current == sha and report["production_sha"] == sha, "Check later changes manually")
        require(report["confirmed_regression"] is True and report["production_run"].strip(), "No confirmed regression")
        git("revert", "--no-edit", sha)
        require(git("rev-parse", "HEAD^{tree}") == git("rev-parse", base + "^{tree}"), "Unexpected rollback")
    else:
        require(current == base, "Main changed; re-test")
    if action in ("push", "revert"):
        git("push", "origin", "HEAD:refs/heads/main")
        require(git("ls-remote", "origin", "refs/heads/main").split()[0] == git("rev-parse", "HEAD"), "Check remote")
    print(action, git("rev-parse", "HEAD"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "push", "revert"])
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    release(args.action, json.loads(args.report.read_text()))
