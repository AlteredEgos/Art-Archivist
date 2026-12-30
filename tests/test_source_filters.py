import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from artarchivist.__main__ import main
from artarchivist.catalog import (connect, index_file, initialize, list_assets,
                                  restored_root_review_detail)
from artarchivist.sources import add_source, list_sources, scan_sources, set_source_enabled


PNG = b"\x89PNG\r\n\x1a\nsource filter fixture"


class SourceFilterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.db = root / "library.sqlite3"
        self.art = root / "art"
        self.art.mkdir()
        initialize(self.db)
        self.source = add_source(self.db, self.art, existing_file_policy="reviewed")
        self.sid = self.source["source_id"]

    def scan(self, **kwargs):
        return scan_sources(self.db, source_id=self.sid, quiet_seconds=0, **kwargs)

    def entries(self):
        with connect(self.db) as db:
            return {Path(row["current_path"]).name: dict(row)
                    for row in db.execute("SELECT * FROM source_entries")}

    def test_cli_basename_filters_are_case_sensitive_and_apply_to_one_pass(self):
        nested = self.art / "skip-folder"
        nested.mkdir()
        for name in ("art1.png", "cover.png", "ART2.png", "art3.png", "art4.png", "other.png"):
            (nested / name).write_bytes(PNG + name.encode())
        args = [
            "scan-sources", str(self.db), "--source-id", self.sid, "--quiet-seconds", "0",
            "--include-name", "art?.png", "--include-name", "cover.png",
            "--exclude-name", "*3.png", "--exclude-name", "art[45].png",
        ]
        for count in ("pending", "indexed"):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args), 0)
            result = json.loads(output.getvalue())
            self.assertTrue(result["filtered"])
            self.assertTrue(result["filter_complete"])
            self.assertFalse(result["complete"])
            self.assertEqual(result["totals"][count], 2)
            self.assertEqual(result["totals"]["filtered_out"], 4)
        self.assertEqual(set(self.entries()), {"art1.png", "cover.png"})
        source, = list_sources(self.db)
        self.assertFalse(source["initial_scan_completed"])
        self.assertIsNone(source["last_scan_at"])
        self.assertEqual(self.scan()["totals"]["pending"], 4)
        self.assertEqual(self.scan()["totals"]["indexed"], 4)
        self.assertEqual({a["workflow_state"] for a in list_assets(self.db)}, {"reviewed"})

    def test_filtered_pass_never_reconciles_absences_or_changes_excluded_entries(self):
        for name in ("gone.png", "skip.png", "keep.png"):
            (self.art / name).write_bytes(PNG + name.encode())
        self.scan()
        self.assertEqual(self.scan()["totals"]["indexed"], 3)
        before = self.entries()
        previous_scan = list_sources(self.db)[0]["last_scan_at"]
        (self.art / "gone.png").unlink()
        (self.art / "skip.png").write_bytes(PNG + b"edited externally")
        result = self.scan(exclude_names=("skip*",))
        self.assertEqual(result["totals"]["unchanged"], 1)
        self.assertEqual(result["totals"]["missing"], 0)
        after = self.entries()
        for name in ("gone.png", "skip.png"):
            self.assertEqual(after[name], before[name])
        self.assertEqual(list_sources(self.db)[0]["last_scan_at"], previous_scan)
        self.assertEqual(self.scan()["totals"]["missing"], 1)
        self.assertEqual(self.scan()["totals"]["updated"], 1)
        self.assertEqual(self.entries()["skip.png"]["asset_id"], before["skip.png"]["asset_id"])

    def test_filtered_first_pass_does_not_consume_ignored_baseline(self):
        art = self.art.parent / "ignore"
        art.mkdir()
        sid = add_source(self.db, art, existing_file_policy="ignore_until_modified")["source_id"]
        for name in ("first.png", "second.png"):
            (art / name).write_bytes(PNG)
        result = scan_sources(self.db, source_id=sid, include_names=["first*"])
        self.assertEqual(result["totals"]["ignored_existing"], 1)
        self.assertEqual(set(self.entries()), {"first.png"})
        result = scan_sources(self.db, source_id=sid)
        self.assertEqual(result["totals"]["ignored_existing"], 2)
        self.assertEqual(list_assets(self.db), [])

    def test_rename_from_excluded_name_waits_for_full_scan(self):
        old = self.art / "old.png"
        old.write_bytes(PNG)
        self.scan()
        self.scan()
        before = self.entries()
        old.rename(self.art / "new.png")
        result = self.scan(include_names=["new*"])
        self.assertEqual(result["totals"]["deferred"], 1)
        self.assertEqual(self.entries(), before)
        self.assertEqual(self.scan()["totals"]["renamed"], 1)
        self.assertEqual(self.entries()["new.png"]["asset_id"], before["old.png"]["asset_id"])

    def test_filtered_pass_preserves_ownership_across_nested_roots(self):
        nested = self.art / "nested"
        nested.mkdir()
        (nested / "old.png").write_bytes(PNG)
        self.scan()
        self.scan()
        before = self.entries()
        child = add_source(self.db, nested, existing_file_policy="inbox")
        (nested / "new.png").write_bytes(PNG + b"new")
        parent = self.scan(include_names=["old*"])
        self.assertEqual(parent["totals"]["overlap_skipped"], 2)
        self.assertEqual(parent["totals"]["filtered_out"], 0)
        result = scan_sources(self.db, source_id=child["source_id"], exclude_names=["new*"])
        self.assertEqual(result["totals"]["deferred"], 1)
        self.assertEqual(result["totals"]["filtered_out"], 1)
        self.assertEqual(self.entries(), before)

    def test_cancellation_after_last_observation_keeps_initial_policy(self):
        (self.art / "first.png").write_bytes(PNG)
        canceled = threading.Event()

        def progress(state):
            if state["phase"] == "processing" and state["processed"] == 1:
                canceled.set()

        result = self.scan(include_names=["*.png"], cancel_event=canceled, progress=progress)
        self.assertTrue(result["canceled"])
        self.assertFalse(result["filter_complete"])
        self.assertIsNone(result["resume_after"])
        self.assertFalse(result["complete"])
        self.assertEqual(self.entries()["first.png"]["disposition"], "pending")
        self.assertFalse(list_sources(self.db)[0]["initial_scan_completed"])
        self.assertEqual(self.scan()["totals"]["indexed"], 1)
        self.assertEqual(list_assets(self.db)[0]["workflow_state"], "reviewed")

    def test_filtered_pass_cannot_claim_directly_indexed_assets(self):
        path = self.art / "standalone.png"
        path.write_bytes(PNG)
        index_file(self.db, path)
        before = list_assets(self.db)
        for _ in range(2):
            self.assertEqual(self.scan(include_names=["*"])["totals"]["deferred"], 1)
        self.assertEqual(self.entries(), {})
        self.assertEqual(list_assets(self.db), before)

    def test_filtered_pass_cannot_reactivate_missing_asset_or_read_excluded_bytes(self):
        path = self.art / "missing.png"
        path.write_bytes(PNG)
        self.scan()
        self.scan()
        path.unlink()
        self.assertEqual(self.scan()["totals"]["missing"], 1)
        before = self.entries()
        (self.art / "excluded.png").write_bytes(PNG)
        (self.art / "possible-copy.png").write_bytes(PNG)
        with patch("artarchivist.sources.index_file") as index, \
                patch("artarchivist.sources._sha256_if_unchanged") as hash_file:
            result = self.scan(exclude_names=["excluded*"])
            self.assertEqual(result["totals"]["deferred"], 1)
            path.write_bytes(PNG)
            result = self.scan(include_names=["missing*"])
            self.assertEqual(result["totals"]["deferred"], 1)
            index.assert_not_called()
            hash_file.assert_not_called()
        self.assertEqual(self.entries(), before)

    def test_failure_blocks_filtered_recovery_until_full_scan(self):
        with patch("artarchivist.sources.os.scandir", side_effect=PermissionError):
            result = self.scan(exclude_names=["*"])
        self.assertFalse(result["filter_complete"])
        self.assertEqual(result["sources"][0]["health"], "permission_denied")
        with self.assertRaisesRegex(ValueError, "full scan"):
            self.scan(include_names=["*"])
        self.assertEqual(list_sources(self.db)[0]["health"], "permission_denied")
        self.assertTrue(self.scan()["complete"])
        self.assertTrue(self.scan(exclude_names=["*"])["filter_complete"])

    def test_filters_cannot_bypass_restored_root_review(self):
        child = add_source(self.db, self.art / "held")
        detail = restored_root_review_detail(child["source_id"], child["root_path"])
        with connect(self.db) as db:
            db.execute("UPDATE sources SET enabled=0,health_detail=? WHERE source_id=?",
                       (detail, child["source_id"]))
        with patch("artarchivist.sources._iter_candidates") as inventory:
            with self.assertRaisesRegex(ValueError, "unreviewed restored root"):
                self.scan(exclude_names=["*"])
            inventory.assert_not_called()

    def test_invalid_filters_and_scan_modes_fail_before_observation(self):
        (self.art / "file.png").write_bytes(PNG)
        for patterns in ("*.png", [1], [""], [" "], ["a/b"], [r"a\b"], ["\0"],
                         ["x" * 256], [str(i) for i in range(33)]):
            with self.subTest(patterns=patterns), self.assertRaises(ValueError):
                self.scan(include_names=patterns)
        with self.assertRaises(ValueError):
            scan_sources(self.db, exclude_names=["skip*"])
        with self.assertRaises(ValueError):
            self.scan(include_names=["*"], inventory_cache={}, max_candidates=1)
        self.assertEqual(list_sources(self.db), [self.source])
        set_source_enabled(self.db, self.sid, False)
        with self.assertRaises(ValueError):
            self.scan(include_names=["*"])
        self.assertEqual(self.entries(), {})
