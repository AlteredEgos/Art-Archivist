"""Character assignment receipts, transaction boundaries and immutable generated originals."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
import unittest
import uuid

from artarchivist import catalog, curation, gallery_query as gallery, metadata as api


def receipt():
    return str(uuid.uuid4())


class CharacterBatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "catalog.sqlite3"
        catalog.initialize(self.db)
        self.originals = {}
        for i in range(3):
            path = self.db.with_name(f"generated-{i}.png")
            self.originals[path] = b"\x89PNG\r\n\x1a\nGenerated" + bytes([i])
            path.write_bytes(self.originals[path])
        self.first, self.existing, self.last = self.ids = tuple(
            catalog.index_file(self.db, path) for path in self.originals)
        self.character = api.create_entity(self.db, "Character", "Robin")["entity_id"]
        artist = api.create_entity(self.db, "Artist", "Robin")["entity_id"]
        second = api.create_entity(self.db, "Character", "Jay")["entity_id"]
        api.assign_entity(self.db, self.existing, self.character)
        api.assign_entity(self.db, self.first, artist)
        api.assign_entity(self.db, self.first, second)
        api.assign_tag(self.db, self.last, api.create_tag(self.db, "Test")["tag_id"])
        self.batch_id = receipt()

    def snapshot(self, path=None):
        with catalog.connect(path or self.db) as db:
            return tuple(db.iterdump())

    def preview(self, ids=None, query=gallery.GalleryQuery()):
        targets = curation.capture_curation(self.db, self.ids if ids is None else ids)
        stat = self.db.stat()
        with catalog.connect(self.db) as db:
            db.execute("BEGIN")
            db.execute("SELECT 1 FROM assets LIMIT 1").fetchone()
            context = SimpleNamespace(data_version=db.execute("PRAGMA data_version").fetchone()[0],
                                      file_identity=(stat.st_dev, stat.st_ino), check=lambda: None)
            token = gallery.count_first_page(db, context, query, 1, "reader").token
            return gallery.preview_character_assignment(
                db, context, query, token, "reader", 1, targets, self.character)

    def apply(self):
        return api.apply_character_batch(self.db, self.preview(), self.batch_id)

    def inspect(self):
        return api.get_character_batch(self.db, self.batch_id)

    def test_reopen_undo_preserves_existing_credits_other_metadata_and_originals(self):
        before = [api.get_asset_metadata(self.db, key) for key in self.ids]
        preview = self.preview()
        self.assertEqual(preview.changed_count, 2)
        with self.assertRaises(FrozenInstanceError):
            preview.effects[0].already_assigned = True
        result = api.apply_character_batch(self.db, preview, self.batch_id)
        self.assertEqual(result, dict(changed=True, batch_id=self.batch_id, target_count=3, changed_count=2))
        self.assertEqual([len(api.get_asset_metadata(self.db, key)["entities"]) for key in self.ids],
                         [3, 1, 1])
        self.assertEqual({path: path.read_bytes() for path in self.originals}, self.originals)
        catalog.initialize(self.db, create=False)
        batch = self.inspect()
        self.assertTrue(batch["eligible"])
        self.assertEqual([m["asset_id"] for m in batch["members"]], list(self.ids))
        self.assertEqual([m["was_assigned"] for m in batch["members"]], [0, 1, 0])
        self.assertEqual([m["current_revision"] for m in batch["members"]], [3, 1, 2])
        self.assertEqual(api.undo_character_batch(self.db, self.batch_id, batch), result)
        self.assertEqual([api.get_asset_metadata(self.db, key) for key in self.ids], before)
        self.assertEqual([m["current_revision"] for m in self.inspect()["members"]], [4, 1, 3])
        self.assertFalse(self.inspect()["eligible"])
        self.assertTrue(api.list_character_batches(self.db)[0]["undone"])
        self.assertEqual({path: path.read_bytes() for path in self.originals}, self.originals)
        undone = self.snapshot()
        for expected in (batch, self.inspect()):
            with self.assertRaises(api.CharacterBatchConflict):
                api.undo_character_batch(self.db, self.batch_id, expected)
        with self.assertRaises(api.CharacterBatchConflict):
            self.apply()  # even a fresh preview cannot reuse the old receipt
        with self.assertRaises(api.CharacterBatchConflict):
            api.apply_character_batch(self.db, preview, receipt())
        self.assertEqual(self.snapshot(), undone)

    def test_all_preexisting_noop_no_history_and_no_replay(self):
        plan = self.preview()
        self.apply()
        snapshot = self.snapshot()
        with self.assertRaises(api.CharacterBatchConflict):
            api.apply_character_batch(self.db, plan, self.batch_id)
        self.assertEqual(api.apply_character_batch(self.db, self.preview(), receipt()),
                         dict(changed=False, batch_id=None, target_count=3, changed_count=0))
        self.assertEqual(self.snapshot(), snapshot)

    def test_reject_forged_or_duplicate_effects_and_invalid_receipts(self):
        plan = self.preview()
        first, existing, last = plan.effects
        before = self.snapshot()
        for effects in ((), [first], (first, first), (first, None), (replace(existing, already_assigned=1),),
                        (replace(first, path=last.path),), (replace(first, credits=()),),
                        (replace(first, already_assigned=True),)):
            with self.subTest(effects=effects), self.assertRaises(ValueError):
                api.apply_character_batch(self.db, replace(plan, effects=effects), self.batch_id)
        for batch_id in ("", "not-a-receipt", "AAAAAAAA-AAAA-4AAA-AAAA-AAAAAAAAAAAA", True):
            with self.assertRaises(ValueError):
                api.apply_character_batch(self.db, plan, batch_id)
        for invalid in (None, replace(plan, character_name="Renamed"), replace(plan, library_id=receipt())):
            with self.assertRaises(ValueError):
                api.apply_character_batch(self.db, invalid, self.batch_id)
        self.assertEqual(self.snapshot(), before)

    def test_unlinked_candidate_renamed_retyped_or_removed_after_preview(self):
        query = gallery.GalleryQuery(character=gallery.CharacterFilter.UNASSIGNED)
        for sql in ("UPDATE entities SET name='New' WHERE entity_id=?",
                    "UPDATE entities SET entity_type='Project' WHERE entity_id=?",
                    "DELETE FROM entities WHERE entity_id=?"):
            self.character = api.create_entity(self.db, "Character", receipt())["entity_id"]
            plan = self.preview((self.last,), query)
            with catalog.connect(self.db) as db:
                db.execute(sql, (self.character,))
            snapshot = self.snapshot()
            with self.subTest(sql=sql), self.assertRaises(api.CharacterBatchConflict):
                api.apply_character_batch(self.db, plan, self.batch_id)
            self.assertEqual(self.snapshot(), snapshot)

    def test_unchanged_member_aba_invalidates_apply_and_undo(self):
        def toggle_twice():
            with catalog.connect(self.db) as db:
                db.execute("UPDATE assets SET favorite=1 WHERE asset_id=?", (self.existing,))
                db.execute("UPDATE assets SET favorite=0 WHERE asset_id=?", (self.existing,))

        plan = self.preview()
        toggle_twice()
        snapshot = self.snapshot()
        with self.assertRaises(api.CharacterBatchConflict):
            api.apply_character_batch(self.db, plan, self.batch_id)
        self.assertEqual(self.snapshot(), snapshot)
        self.apply()
        expected = self.inspect()
        toggle_twice()
        snapshot = self.snapshot()
        self.assertFalse(self.inspect()["eligible"])
        with self.assertRaises(api.CharacterBatchConflict):
            api.undo_character_batch(self.db, self.batch_id, expected)
        self.assertEqual(self.snapshot(), snapshot)

    def test_intervening_credit_removal_and_reassignment_refuses_whole_undo(self):
        self.apply()
        expected = self.inspect()
        api.unassign_entity(self.db, self.last, self.character)
        api.assign_entity(self.db, self.last, self.character)
        before = self.snapshot()
        for group in (expected, self.inspect()):
            with self.assertRaises(api.CharacterBatchConflict):
                api.undo_character_batch(self.db, self.batch_id, group)
        self.assertEqual(self.snapshot(), before)

    def test_changed_path_and_incomplete_revision_tracking_refuse_mutation(self):
        plan = self.preview()
        with catalog.connect(self.db) as db:
            db.execute("UPDATE assets SET current_path='generated-new.png' WHERE asset_id=?", (self.last,))
        before = self.snapshot()
        with self.assertRaises(api.CharacterBatchConflict):
            api.apply_character_batch(self.db, plan, self.batch_id)
        self.assertEqual(self.snapshot(), before)
        with catalog.connect(self.db) as db:
            db.execute("DROP TRIGGER asset_entities_revision_insert")
        before = self.snapshot()
        with self.assertRaises(api.CharacterBatchConflict):
            self.apply()
        self.assertEqual(self.snapshot(), before)

    def test_copy_with_same_library_uuid_needs_new_preview_and_new_undo_inspection(self):
        plan = self.preview()
        copy = self.db.with_name("copy.sqlite3")
        shutil.copyfile(self.db, copy)
        before = self.snapshot(copy)
        with self.assertRaises(api.CharacterBatchConflict):
            api.apply_character_batch(copy, plan, self.batch_id)
        self.assertEqual(self.snapshot(copy), before)
        self.apply()
        expected = self.inspect()
        shutil.copyfile(self.db, copy)
        before = self.snapshot(copy)
        with self.assertRaises(api.CharacterBatchConflict):
            api.undo_character_batch(copy, self.batch_id, expected)
        self.assertEqual(self.snapshot(copy), before)
        api.undo_character_batch(copy, self.batch_id, api.get_character_batch(copy, self.batch_id))
        self.assertTrue(self.inspect()["eligible"])

    def test_stale_inspection_and_corrupt_history_fail_closed(self):
        self.apply()
        expected = self.inspect()
        with catalog.connect(self.db) as db:
            db.execute("UPDATE character_batches SET recorded_at='later'")
        before = self.snapshot()
        with self.assertRaises(api.CharacterBatchConflict):
            api.undo_character_batch(self.db, self.batch_id, expected)
        self.assertEqual(self.snapshot(), before)
        copy = self.db.with_name("damaged.sqlite3")
        for sql in ("UPDATE character_batch_items SET captured_path=hex(zeroblob(1025))",
                    "UPDATE character_batch_items SET position=5 WHERE position=2",
                    "UPDATE character_batches SET changed_count=1",
                    "DELETE FROM character_batch_items WHERE position=1"):
            with self.subTest(sql=sql):
                shutil.copyfile(self.db, copy)
                expected = api.get_character_batch(copy, self.batch_id)
                with catalog.connect(copy) as db:
                    db.execute(sql)
                before = self.snapshot(copy)
                with self.assertRaises(ValueError):
                    api.get_character_batch(copy, self.batch_id)
                with self.assertRaises(ValueError):
                    api.undo_character_batch(copy, self.batch_id, expected)
                self.assertEqual(self.snapshot(copy), before)

    def test_fault_after_first_insert_or_delete_rolls_back_links_revisions_and_receipt(self):
        for event, row, failure in (("INSERT", "NEW", "ABORT,'generated failure'"),
                                    ("DELETE", "OLD", "IGNORE")):
            with catalog.connect(self.db) as db:
                db.execute(f"CREATE TRIGGER fixture BEFORE {event} ON asset_entities "
                           f"WHEN (SELECT COUNT(*) FROM asset_entities WHERE entity_id={row}.entity_id)=2 "
                           f"BEGIN SELECT RAISE({failure}); END")
            before = self.snapshot()
            with self.subTest(event=event), self.assertRaises(ValueError):
                if event == "INSERT":
                    self.apply()
                else:
                    api.undo_character_batch(self.db, self.batch_id, self.inspect())
            self.assertEqual(self.snapshot(), before)
            with catalog.connect(self.db) as db:
                db.execute("DROP TRIGGER fixture")
            if event == "INSERT":
                self.apply()
        self.assertTrue(self.inspect()["eligible"])

    def test_racing_writers_only_one_apply_and_undo_succeeds(self):
        plan = self.preview()
        barrier = threading.Barrier(2, timeout=10)

        def compete(operation):
            barrier.wait()
            try:
                return operation()["changed"]
            except api.CharacterBatchConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            def apply():
                return api.apply_character_batch(self.db, plan, receipt())

            self.assertCountEqual(list(pool.map(compete, (apply, apply))), [True, False])
            history = api.list_character_batches(self.db)
            self.assertEqual(len(history), 1)
            self.batch_id = history[0]["batch_id"]
            expected = self.inspect()

            def undo():
                return api.undo_character_batch(self.db, self.batch_id, expected)

            self.assertCountEqual(list(pool.map(compete, (undo, undo))), [True, False])
        self.assertTrue(self.inspect()["undone"])

    def test_maximum_targets_unrelated_edits_and_bounded_history(self):
        ids = tuple(f"generated-{i}" for i in range(curation.MAX_BATCH_TARGETS))
        with catalog.connect(self.db) as db:
            db.executemany("INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
                           "VALUES(?,?,'image/png','generated',0)", ((key, key) for key in ids))
        plan = self.preview(ids)
        self.apply()  # disjoint from the captured set
        batch_id = receipt()
        result = api.apply_character_batch(self.db, plan, batch_id)
        self.assertEqual(result["changed_count"], len(ids))
        self.assertEqual(api.list_character_batches(self.db, limit=1)[0]["batch_id"], batch_id)
        for limit in (0, True, 101):
            with self.assertRaises(ValueError):
                api.list_character_batches(self.db, limit=limit)
        group = api.get_character_batch(self.db, batch_id)
        self.assertEqual([m["asset_id"] for m in group["members"]], list(ids))
        self.assertEqual(api.undo_character_batch(self.db, batch_id, group), result)
