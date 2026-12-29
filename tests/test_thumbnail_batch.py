"""Generated Linux batch/cache equivalence checks for the ordinary core suite."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

from artarchivist import admission, cached_preview, catalog, linux_thumbnails, thumbnail_batch
from artarchivist.thumbnail import thumbnail_for


@unittest.skipUnless(sys.platform == "linux", "Gallery batching is enabled on Linux only")
class ThumbnailBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.db = self.root / "generated.sqlite3"
        self.cache = self.root / "cache"
        registry = self.root / "registry"
        for hook in (patch.object(admission, "registry_path", return_value=registry),
                     patch.object(linux_thumbnails, "default_authority_root",
                                  return_value=self.root / "authority")):
            hook.start()
            self.addCleanup(hook.stop)
        catalog.initialize(self.db)

    def item(self, number, *, size=96, edge=144, cache=True):
        source = self.root / f"{number}.png"
        Image.new("RGB", (size, size), (number * 20, 80, 190)).save(source)
        asset = catalog.index_file(self.db, source)
        output = thumbnail_for(self.db, asset, self.cache, max_edge=edge) if cache else None
        with catalog.connect(self.db) as connection:
            row = dict(connection.execute("SELECT * FROM assets WHERE asset_id=?", (asset,)).fetchone())
        return (cached_preview.capture_target(row), 144), output

    def equivalent(self, batched, regular):
        attributes = ("status", "target", "width", "height", "requested_edge", "cache_edge",
                      "catalog_drift", "pixels")
        self.assertEqual(tuple(getattr(batched, key) for key in attributes),
                         tuple(getattr(regular, key) for key in attributes))

    def test_distinct_warm_missing_and_corrupt_match_serial(self):
        warm, _ = self.item(1)
        missing, _ = self.item(2, cache=False)
        corrupt, entry = self.item(3)
        Path(entry["path"]).write_bytes(b"not a valid preview")
        items = [warm, missing, corrupt]
        with admission.admission_session(self.db) as owner:
            serial = [cached_preview.read_cached_preview(self.db, target, self.cache, edge)
                      for target, edge in items]
            results = thumbnail_batch.read_batch(self.db, self.cache, items)
            self.assertEqual([result.status for result in results], ["ready", "no_cache", "refused"])
            for batched, regular in zip(results, serial):
                self.equivalent(batched, regular)
                self.assertTrue(batched.cleanup_complete)
                self.assertTrue(batched.address_space_enforced)
            self.assertTrue(results[0].pixels)
            self.assertTrue(all(not result.pixels for result in results[1:]))
            self.assertEqual(owner.reap_owned_processes(), 0)
            self.assertFalse(cached_preview._ORPHANS)

    def test_oversized_variant_defers_and_pre_cancel_returns_no_pixels(self):
        large, _ = self.item(1, size=512, edge=512)
        warm, _ = self.item(2)
        items = [large, warm]
        with admission.admission_session(self.db) as owner:
            results = thumbnail_batch.read_batch(self.db, self.cache, items)
            self.assertEqual([result.status for result in results], ["defer", "ready"])
            self.assertFalse(results[0].pixels)
            original = cached_preview.read_cached_preview(self.db, large[0], self.cache, large[1])
            self.assertEqual((original.status, original.cache_edge, original.width, original.height,
                              len(original.pixels)), ("ready", 512, 512, 512, 512 * 512 * 4))
            stop = threading.Event()
            stop.set()
            cancelled = thumbnail_batch.read_batch(self.db, self.cache, items, stop)
            self.assertEqual([result.status for result in cancelled], ["cancelled", "cancelled"])
            self.assertTrue(all(result.cleanup_complete for result in results + cancelled))
            self.assertTrue(all(not result.pixels for result in cancelled))
            self.assertEqual(owner.reap_owned_processes(), 0)
            self.assertFalse(cached_preview._ORPHANS)
