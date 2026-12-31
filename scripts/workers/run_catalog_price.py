"""Run one catalog-price worker with an explicit, safe write switch."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


IMUSIC_GENRES = "30:Country,44:Electronic,51:Folk,60:Gospel-Christian,66:Metal,73:Industrial,74:Instrumental,76:Jazz,94:Musical,98:New-Age,104:Pop,112:Reggae,115:Rock,128:Soundtrack,132:Spoken-Word,151:World-International,157:Easy-Listening,784:Klassiek,808:Kerstmis,2111:Schlager,2460:Hip-Hop-Rap,3018:K-pop,16415:Singer-songwriter,16619:Soul-RnB,16637:Indie,17888:Punk,33988:Downtempo,34057:Nu-Metal,34657:Eurodance,16:Blues"


def command_for(worker: str, limit: int, source_version: str = "current", write: bool = False,
                start_page: int = 1, progress_file: str | None = None) -> list[str]:
    if source_version == "windows-baseline":
        from scripts.workers.run_windows_baseline import command_for as baseline_command
        return baseline_command(worker, "price", limit)
    common = [sys.executable, "-u", "-m"]
    commands: dict[str, list[str]] = {
        "bobsvinyl": common + ["scripts.scrapers.usf.jobs.refresh_bobsvinyl_listing_prices", "--start-page", "1", "--max-pages", str(limit)],
        "basvinyl": common + ["scripts.scrapers.usf.jobs.refresh_basvinyl_listing_prices", "--max-pages", str(limit)],
        "velveteindhoven": common + ["scripts.scrapers.usf.jobs.refresh_velveteindhoven_listing_prices", "--max-pages", str(limit)],
        "velvetbreda": common + ["scripts.scrapers.usf.jobs.refresh_velvet_lpos_listing_prices", "--shop", "velvetbreda", "--max-pages", str(limit)],
        "velvetdonner": common + ["scripts.scrapers.usf.jobs.refresh_velvet_lpos_listing_prices", "--shop", "velvetdonner", "--max-pages", str(limit)],
        "discords": common + ["scripts.scrapers.usf.jobs.refresh_discords_listing_prices", "--max-pages", str(limit),
                               "--start-page", str(start_page), "--delay", "2.0"]
                               + (["--progress-file", progress_file] if progress_file else []),
        "everythingjazz": common + ["scripts.scrapers.usf.jobs.refresh_everythingjazz_listing_prices", "--start-page", "1", "--max-pages", str(limit)],
        "fiftiesstore": common + ["scripts.scrapers.usf.jobs.refresh_fiftiesstore_listing_prices", "--max-products", str(limit), "--vinyl-only", "--skip-delist-missing"],
        "musiconvinyl": common + ["scripts.scrapers.usf.jobs.refresh_musiconvinyl_prices_only", "--max-pages", str(limit), "--listing-limit", "250"],
        "myrecordstore": common + ["scripts.scrapers.usf.jobs.refresh_myrecordstore_listing_prices", "--max-pages", str(limit)],
        "northendhaarlem": common + ["scripts.scrapers.usf.jobs.refresh_northendhaarlem_listing_prices", "--max-pages-per-category", str(limit), "--delay-seconds", "30"] + (["--category-limit", "1"] if limit > 0 else []),
        "platenzaak": common + ["scripts.scrapers.usf.jobs.refresh_platenzaak_listing_prices", "--max-pages", str(limit)],
        "platomania": common + ["scripts.scrapers.usf.jobs.refresh_platomania_listing_prices", "--max-pages-per-seed", str(limit)],
        "recordsonvinyl": common + ["scripts.scrapers.usf.jobs.refresh_recordsonvinyl_listing_prices", "--max-pages", str(limit)],
        "sounds": common + ["scripts.scrapers.usf.jobs.refresh_sounds_listing_prices", "--max-pages", str(limit)],
        "soundshaarlem": common + ["scripts.scrapers.usf.jobs.refresh_soundshaarlem_listing_prices", "--max-pages-per-seed", str(limit)],
        "soundsvenlo": common + ["scripts.scrapers.usf.jobs.refresh_soundsvenlo_listing_prices", "--max-pages", str(limit), "--sleep", "10"],
        "variaworld": common + ["scripts.scrapers.usf.jobs.refresh_variaworld_listing_prices", "--max-pages", str(limit)],
        "atthemovies": common + ["scripts.workers.run_legacy_db", "--worker", "atthemovies", "--lane", "price", "--limit", str(limit)],
        "bestkeptrecords": common + ["scripts.workers.run_legacy_db", "--worker", "bestkeptrecords", "--lane", "price", "--limit", str(limit)],
        "blackvinyl": common + ["scripts.workers.run_legacy_db", "--worker", "blackvinyl", "--lane", "price", "--limit", str(limit)],
        "getbackmusic": common + ["scripts.workers.run_legacy_db", "--worker", "getbackmusic", "--lane", "price", "--limit", str(limit)],
        "rockinoutrecords": common + ["scripts.workers.run_legacy_db", "--worker", "rockinoutrecords", "--lane", "price", "--limit", str(limit)],
        "topnotch": common + ["scripts.workers.run_legacy_db", "--worker", "topnotch", "--lane", "price", "--limit", str(limit)],
        "vinyleers": common + ["scripts.workers.run_legacy_db", "--worker", "vinyleers", "--lane", "price", "--limit", str(limit)],
        "vinylfreaks": common + ["scripts.workers.run_legacy_db", "--worker", "vinylfreaks", "--lane", "price", "--limit", str(limit)],
        "viprecords": common + ["scripts.workers.run_legacy_db", "--worker", "viprecords", "--lane", "price", "--limit", str(limit)],
        "cdhal": common + ["scripts.scrapers.usf.jobs.refresh_cdhal_listing_prices", "--max-pages", str(limit)],
        "colouredvinyl": common + ["scripts.scrapers.usf.jobs.refresh_colouredvinyl_listing_prices", "--max-pages", str(limit)],
        "dgmoutlet": common + ["scripts.scrapers.usf.jobs.discover_dgmoutlet", "--max-pages", str(limit), "--delay", "0.5", "--listing-only"],
        "imusic": common + ["scripts.scrapers.usf.jobs.discover_imusic_genres", "--max-pages-per-genre", str(limit), "--delay", "4.0", "--genre-ids", IMUSIC_GENRES],
        "jpc": common + ["scripts.workers.jpc_price_source", "--limit", str(limit)],
        "suburban": common + ["scripts.scrapers.usf.jobs.refresh_suburban_listing_prices", "--max-pages", str(limit)],
    }
    try:
        return commands[worker]
    except KeyError as exc:
        raise SystemExit(f"Unsupported catalog-price worker: {worker}") from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", required=True)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--approved-source-dir")
    parser.add_argument("--approved-source-run")
    parser.add_argument("--source-version", choices=("current", "windows-baseline"), default="current")
    parser.add_argument("--resume-discords", action="store_true", help="resume the next bounded Discords listing page and checkpoint only after verified writes")
    args = parser.parse_args()
    if bool(args.approved_source_dir) != bool(args.approved_source_run):
        parser.error("Approved source directory and run ID are both required")
    if args.approved_source_run and args.source_version != "current":
        parser.error("Source evidence reuse is only allowed for the current source")
    if args.limit < 0:
        parser.error("--limit must be >= 0; 0 follows native pagination stop conditions")
    if args.resume_discords and (args.worker != "discords" or not 1 <= args.limit <= 200 or not args.write or args.approved_source_run):
        parser.error("--resume-discords requires Discords, 1..200 pages (max 20,000 source products), write=true, and a fresh source scan")
    if args.source_version == "windows-baseline":
        if args.write:
            parser.error("Windows baseline is read-only; write=true is not allowed")
        return subprocess.run(command_for(args.worker, args.limit, args.source_version), check=False).returncode

    from scripts.workers.price_evidence import assess
    from scripts.workers.price_database import update_existing
    progress_store = None
    start_page = 1
    progress_file = None
    if args.resume_discords:
        from scripts.workers.discords_price_progress import GitHubProgress, validate
        progress_store = GitHubProgress()
        checkpoint = validate(progress_store.load())
        start_page = checkpoint["next_page"]
        progress_file = str((Path("output/price-verification") / args.worker / "source-progress.json").resolve())
    started = datetime.now(timezone.utc)
    directory = Path("output/price-verification") / args.worker
    directory.mkdir(parents=True, exist_ok=True)
    evidence = directory / "listing-records.jsonl"
    evidence.write_text("")
    if args.approved_source_run:
        from scripts.workers.approved_price_source import load_approved_source
        records, started = load_approved_source(args.approved_source_dir, args.worker, args.limit, args.approved_source_run, require_green=args.write)
        evidence.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records))
        source_returncode = 0
        print(f"[CUREDPLANT] revalidate source run {args.approved_source_run}; no second catalogue fetch", flush=True)
    else:
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", DATABASE_URL="", CUREDPLANT_PRICE_EVIDENCE=str(evidence.resolve()),
                   PGOPTIONS="-c default_transaction_read_only=on")
        # Native collection never receives a DB credential or a write flag.
        command = command_for(args.worker, args.limit, args.source_version, write=True,
                              start_page=start_page, progress_file=progress_file)
        if args.worker == "myrecordstore" and args.limit == 0:
            from scripts.workers.myrecordstore_targets import registered_offers
            targets = directory / "existing-offers.json"
            targets.write_text(json.dumps(registered_offers()))
            command += ["--existing-offers-file", str(targets.resolve())]
        print("[CUREDPLANT] native listing (database write=false):", " ".join(command), flush=True)
        source_returncode = subprocess.run(command, check=False, env=env).returncode
        records = [json.loads(line) for line in evidence.read_text().splitlines() if line.strip()]
    rows, summary = assess(records)
    terminal_empty_probe = False
    source_progress = None
    if progress_store and Path(progress_file).exists():
        source_progress = json.loads(Path(progress_file).read_text(encoding="utf-8"))
        terminal_empty_probe = (source_returncode == 0 and not records
                                and source_progress.get("stop") == "empty_page"
                                and source_progress.get("pages_processed") == 1
                                and source_progress.get("start_page", 1) > 1)
        if terminal_empty_probe:
            summary.update(status="green", error_count=0, errors=[], catalog_complete=True)
    summary.update(worker=args.worker, write=args.write, limit=args.limit,
                   started_at=started.isoformat(), source_returncode=source_returncode,
                   approved_source_run=args.approved_source_run,
                   run_id=os.environ.get("GITHUB_RUN_ID"), database_writes=0)
    if args.worker == "colouredvinyl" and source_returncode and not args.approved_source_run:
        diagnostic = Path("output/usf-colouredvinyl/listing-diagnostics.json")
        try:
            if diagnostic.stat().st_mtime >= started.timestamp() - 1:
                source_summary = json.loads(diagnostic.read_text(encoding="utf-8"))["summary"]
                reason = source_summary.get("stop_reason")
                safe = reason == "request_failures" and source_summary.get("retry_safe_timeout") is True
                summary["source_diagnostics"] = {"stop_reason": reason}
                summary["recovery"] = {"version": 1, "phase": "source_before_import",
                                       "retry_safe": safe,
                                       "reasons": ["network_timeout"] if safe else []}
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Missing or stale diagnostics never authorize a retry.
    if source_returncode:
        summary["status"] = "red"
        summary["errors"].append({"reason": "native_source_failed", "returncode": source_returncode})
    previous = os.getenv("PRIOR_FULL_PRODUCTS")
    if args.write and args.limit == 0 and previous and int(previous) - len(rows) > 500:
        summary["status"] = "red"
        summary["errors"].append({"reason": "catalogue_loss_over_500", "previous": int(previous), "current": len(rows)})
        summary["error_count"] = len(summary["errors"])
    if args.write and summary["status"] == "green":
        try:
            summary["database_writes"] = None  # A failed post-commit check must not falsely claim zero writes.
            if terminal_empty_probe:
                summary["database"] = {"updated": 0, "note": "confirmed end of Discords catalogue"}
                summary["database_writes"] = 0
            else:
                stats = update_existing(args.worker, rows, started,
                                        allow_no_matches=(args.worker == "discords"))
                summary["database"] = stats
                summary["database_writes"] = stats["updated"]
            if args.worker == "northendhaarlem":
                from scripts.workers.album_draft_prices import update_northend_drafts
                summary["album_pilot_drafts"] = update_northend_drafts(rows, started)
            if progress_store:
                if source_progress is None:
                    source_progress = json.loads(Path(progress_file).read_text(encoding="utf-8"))
                checkpoint.update(next_page=source_progress["next_page"],
                                  last_run_id=os.environ.get("GITHUB_RUN_ID"),
                                  last_completed_at=datetime.now(timezone.utc).isoformat())
                progress_store.save(checkpoint)
                summary["progress"] = source_progress
        except Exception as exc:
            summary["status"] = "red"
            summary["errors"].append({"reason": "database_verification_failed", "error": str(exc)})
    summary["error_count"] = len(summary["errors"])
    (directory / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n")
    (directory / "validated-prices.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str) + "\n")
    print("[PRICE-VERIFICATION]", json.dumps({k:v for k,v in summary.items() if k != "samples"}, default=str), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(f"### {args.worker} | Price | write={args.write}: {summary['status']}\n\n"
                         f"Products with valid prices: {len(rows)}; distinct prices: {summary['distinct_prices']}; "
                         f"database rows updated: {summary['database_writes']}.\n\n"
                         + "\n".join(f"- {error}" for error in summary["errors"]) + "\n")
    return 0 if summary["status"] == "green" else 1


if __name__ == "__main__":
    raise SystemExit(main())
