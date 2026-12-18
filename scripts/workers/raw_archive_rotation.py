"""Expire completed rolling raw copies, retaining the current recovery point."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.workers.database_archive_full import read_checkpoint, source_key

TABLE = "raw_shop_scrapes"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rotate(destination: Path, limit: int, now=None):
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    removed = 0
    base = destination / "v1" / TABLE
    for checkpoint in sorted(base.glob("*/checkpoint.json")):
        root = checkpoint.parent
        state = read(checkpoint)
        shop = state["shop_id"]
        if root.resolve().parent != base.resolve() or root.name != source_key(TABLE, shop):
            raise ValueError("unexpected raw archive path")
        read_checkpoint(root, checkpoint, TABLE, shop)
        for marker in sorted(root.glob("batch-*.manifest.cleanup.json")):
            if removed >= limit:
                return removed
            done = read(marker)
            if done.get("policy") != "rolling-raw-v1":
                continue
            if datetime.fromisoformat(done["completed_at"]) > cutoff:
                continue
            digest = done["sha256"]
            if len(digest) != 64 or set(digest) - set("0123456789abcdef"):
                raise ValueError("invalid digest")
            manifest = root / f"batch-{digest}.manifest.json"
            if state["manifest"] == manifest.name:
                continue
            archive = root / f"batch-{digest}.jsonl"
            retiring = manifest.with_suffix(".retiring")
            if marker != manifest.with_suffix(".cleanup.json") or done["table"] != TABLE:
                raise ValueError("unexpected cleanup identity")
            # Move the manifest out of discovery first. A crash can resume
            # retirement without ever making the batch eligible for DB cleanup.
            if not manifest.exists() and not retiring.exists() and not archive.exists():
                marker.unlink()
                continue
            meta = read(retiring if retiring.exists() else manifest)
            if (meta["table"] != TABLE or meta["shop_id"] != shop or meta["sha256"] != digest
                    or meta["file"] != archive.name or done["archive_file"] != archive.name
                    or meta["count"] != done["archive_count"]
                    or meta["count"] != done["deleted"] + done["retained_by_safety_rule"]
                    or meta["version"] != 1 or done["version"] != 1):
                raise ValueError("inconsistent completed archive")
            if archive.exists() and hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                raise ValueError("raw file checksum mismatch")
            if manifest.exists():
                if retiring.exists() or not archive.is_file():
                    raise ValueError("incomplete raw archive")
                manifest.rename(retiring)
            archive.unlink(missing_ok=True)
            retiring.unlink()
            marker.unlink()
            removed += 1
    return removed
