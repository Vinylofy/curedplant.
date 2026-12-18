import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.workers.database_archive_cleanup import write_marker
from scripts.workers.database_archive_full import paths, write_checkpoint
from scripts.workers.raw_archive_rotation import TABLE, rotate


class RotationTests(unittest.TestCase):
    def test_only_completed_expired_rolling_batches_except_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            root, checkpoint = paths(dest, TABLE, "shop")
            root.mkdir(parents=True)
            archives = []
            for n in range(5):
                body = json.dumps({"id": n}).encode()
                digest = hashlib.sha256(body).hexdigest()
                archive = root / f"batch-{digest}.jsonl"
                archive.write_bytes(body)
                archives.append(archive)
                manifest = archive.with_suffix(".manifest.json")
                metadata = dict(version=1, table=TABLE, shop_id="shop", count=1,
                                sha256=digest, file=archive.name, last_id=str(n),
                                last_timestamp=datetime.now(timezone.utc).isoformat())
                manifest.write_text(json.dumps(metadata))
                write_checkpoint(root, checkpoint, metadata, manifest)
                if n != 1:
                    marker = manifest.with_suffix(".cleanup.json")
                    write_marker(marker, metadata, 1, 0)
                    if n == 2:
                        old = json.loads(marker.read_text())
                        del old["policy"]
                        marker.write_text(json.dumps(old))
            self.assertEqual(rotate(dest, 10), 0)
            future = datetime.now(timezone.utc) + timedelta(days=8)
            self.assertEqual(rotate(dest, 1, future), 1)
            self.assertEqual(rotate(dest, 10, future), 1)
            self.assertEqual([a.exists() for a in archives], [False, True, True, False, True])
            self.assertEqual(rotate(dest, 10, future), 0)
