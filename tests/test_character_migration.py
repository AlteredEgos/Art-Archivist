"""Disposable v7 upgrades and recoverable Character assignment journals."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from artarchivist import catalog, gallery_query, metadata, recovery
from artarchivist.curation import CapturedTarget
from artarchivist.recovery_storage import private_local_parent
from artarchivist.snapshot_operations import ScheduleError, SnapshotOperations


class CharacterMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "generated.sqlite3"
        self.package = self.root / "point.dmbackup"
        self.target = self.root / "restored.sqlite3"
        self.library_id = str(uuid.uuid4())
        self.source_root = str(self.root / "generated-media")
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(catalog.SCHEMA_V7)
            db.execute("INSERT INTO library_identity VALUES(1,?)", (self.library_id,))
            db.execute("INSERT INTO sources(source_id,name,root_path,existing_file_policy) "
                       "VALUES('source','Generated',?,'inbox')", (self.source_root,))
            db.executemany(
                "INSERT INTO assets(rowid,asset_id,current_path,media_type,sha256,byte_size,source_id) "
                "VALUES(?,?,?,'image/png','generated',1,'source')",
                [(position, key, str(Path(self.source_root) / f"{key}.png"))
                 for position, key in ((12, "one"), (45, "two"))])
            db.execute("INSERT INTO provenance VALUES('origin','one','generated','{}','initial')")
            db.execute("INSERT INTO entities VALUES('character','Character','Robin','robin')")
            db.execute("INSERT INTO entities VALUES('artist','Artist','Robin','robin')")
            db.execute("INSERT INTO asset_entities VALUES('one','character'),('two','artist')")
            db.execute("UPDATE assets SET favorite=1 WHERE asset_id='one'")
            db.execute("INSERT INTO curation_batches(batch_id,target_count,changed_count) "
                       "VALUES('prior',1,1)")
            db.execute("INSERT INTO curation_batch_items "
                       "SELECT 'prior',asset_id,0,current_path,NULL,0,NULL,1,revision "
                       "FROM assets WHERE asset_id='one'")
            db.commit()

    def require_publication(self):
        try:
            with private_local_parent(self.package):
                pass
        except ValueError as exc:
            if str(exc) in ("Recovery publication has no reviewed native adapter on this platform",
                            "Recovery requires a verified durable local filesystem"):
                self.skipTest(str(exc))
            raise

    def check_pending(self, path):
        with catalog.connect(path) as db:
            self.assertEqual(catalog.library_identity(db), self.library_id)
            self.assertEqual(catalog.catalog_state(db), "restore_pending")
            self.assertEqual(tuple(db.execute("SELECT enabled,health,health_detail FROM sources").fetchone()),
                             (0, "paused", catalog.restored_root_review_detail("source", self.source_root)))
            with self.assertRaisesRegex(ValueError, "browse-only"):
                catalog.require_original_access(db, "source")

    def test_populated_v7_upgrade_keeps_identity_rows_rowids_holds_and_verified_backup(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(f"PRAGMA application_id={catalog.RESTORE_PENDING_APPLICATION_ID}")
            db.execute("UPDATE sources SET enabled=0,health_detail=?",
                       (catalog.restored_root_review_detail("source", self.source_root),))
            db.commit()
        before = recovery._logical_fingerprint(self.path)
        with self.assertRaisesRegex(ValueError, "Unsupported catalog schema"):
            with catalog.connect(self.path):
                self.fail("Ordinary reads must not silently migrate")
        result = catalog.initialize(self.path, create=False)
        self.assertEqual((result["previous_version"], result["schema_version"]), (7, 8))
        backup = Path(result["backup_path"])
        previous = recovery._verify_snapshot(backup, 7)
        self.assertEqual((previous["library_id"], previous["state"]), (self.library_id, "restore_pending"))
        self.assertEqual(recovery._logical_fingerprint(backup), before)
        self.assertEqual(recovery._logical_fingerprint(self.path, source_schema=7), before)
        self.check_pending(self.path)
        with catalog.connect(self.path) as db:
            rows = db.execute("SELECT rowid,asset_id,revision FROM assets ORDER BY rowid")
            self.assertEqual([tuple(row) for row in rows], [(12, "one", 2), (45, "two", 1)])
            self.assertEqual(db.execute("SELECT provenance_id FROM provenance").fetchone()[0], "origin")
            self.assertEqual(db.execute("SELECT batch_id FROM curation_batches").fetchone()[0], "prior")
        self.assertFalse(catalog.initialize(self.path, create=False)["migrated"])
        self.assertEqual(list(self.root.glob("*.backup.sqlite3")), [backup])

    def test_failure_after_ddl_rolls_back_data_version_and_tables(self):
        original = self.path.read_bytes()
        before = recovery._logical_fingerprint(self.path)
        migrate = catalog._migrate_seven_to_eight

        def fail(db):
            migrate(db)
            db.execute("DELETE FROM asset_entities")
            raise OSError("generated failure after journal creation")

        with patch.object(catalog, "_migrate_seven_to_eight", side_effect=fail):
            with self.assertRaises(catalog.CatalogMigrationError) as error:
                catalog.initialize(self.path, create=False)
        self.assertEqual(self.path.read_bytes(), original)
        backup = Path(error.exception.backup_path)
        self.assertEqual(recovery._verify_snapshot(backup, 7)["library_id"], self.library_id)
        self.assertEqual(recovery._logical_fingerprint(backup), before)

    def test_misdeclared_or_missing_journal_refused_without_repair(self):
        script = catalog.BULK_CHARACTER_SCHEMA
        for index, mutation in enumerate((
            script.replace("before_revision+(1-was_assigned)", "before_revision+1"),
            script.replace("UNIQUE(batch_id,position)", "UNIQUE(position)"),
            script.replace("REFERENCES assets(asset_id) ON DELETE RESTRICT", ""),
            script.replace(");\nPRAGMA user_version", ") WITHOUT ROWID;\nPRAGMA user_version"),
            "PRAGMA user_version=8;",
        )):
            with self.subTest(index=index):
                other = self.root / f"invalid-{index}.sqlite3"
                with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(other)) as db:
                    source.backup(db)
                    db.executescript(mutation)
                before = other.read_bytes()
                with self.assertRaises(ValueError):
                    catalog.initialize(other, create=False)
                with self.assertRaises(ValueError):
                    recovery._verify_snapshot(other)
                self.assertEqual(other.read_bytes(), before)

    def apply(self):
        info = self.path.stat()
        query = gallery_query.GalleryQuery()
        with catalog.connect(self.path) as db:
            db.execute("BEGIN")
            targets = tuple(CapturedTarget(*row) for row in db.execute(
                "SELECT asset_id,revision FROM assets ORDER BY asset_id"))
            context = SimpleNamespace(data_version=db.execute("PRAGMA data_version").fetchone()[0],
                                      file_identity=(info.st_dev, info.st_ino), check=lambda: None)
            page = gallery_query.count_first_page(db, context, query, 1, "reader")
            plan = gallery_query.preview_character_assignment(
                db, context, query, page.token, "reader", 1, targets, "character")
        batch_id = str(uuid.uuid4())
        self.assertEqual(metadata.apply_character_batch(self.path, plan, batch_id)["changed_count"], 1)
        return batch_id

    def test_recovery_checks_complete_member_set_counts_positions_and_revision_deltas(self):
        catalog.initialize(self.path, create=False)
        self.apply()
        with self.assertRaisesRegex(recovery.RecoveryError, "populated"):
            recovery._logical_fingerprint(self.path, source_schema=7)
        with catalog.connect(self.path) as db:
            for clause in ("was_assigned=2", "before_revision=-1", "expected_revision=expected_revision+1",
                           "position=256", "position=1-position"):
                with self.subTest(clause=clause), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"UPDATE character_batch_items SET {clause}")
        for index, mutation in enumerate((
            "DELETE FROM character_batch_items WHERE was_assigned=1",
            "UPDATE character_batches SET changed_count=2",
            "UPDATE character_batch_items SET position=5 WHERE position=1",
            "UPDATE character_batches SET undone=1",
        )):
            with self.subTest(index=index):
                damaged = self.root / f"damaged-{index}.sqlite3"
                with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(damaged)) as db:
                    source.backup(db)
                    db.execute(mutation)
                    db.commit()
                with self.assertRaisesRegex(ValueError, "journal"):
                    recovery._verify_snapshot(damaged)

    def legacy_package(self, library_id):
        snapshot = self.path.read_bytes()
        manifest = {"kind": "metadata-only", "package_version": 2, "catalog_schema": 7,
                    "library_id": library_id, "snapshot_bytes": len(snapshot),
                    "snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
                    "created_utc": "2026-10-16T00:00:00+00:00", "omissions": recovery.OMISSIONS,
                    "source_paths_unverified": True}
        raw = recovery._canonical_json(manifest)
        data = recovery.HEADER.pack(recovery.MAGIC, len(raw), len(snapshot)) + raw + snapshot
        self.package.write_bytes(data)
        return manifest, data

    def test_legacy_package_refuses_identity_mismatch_and_rolls_back_failed_stage(self):
        self.require_publication()
        self.legacy_package(str(uuid.uuid4()))
        with self.assertRaisesRegex(recovery.RecoveryError, "identity differs"):
            recovery.restore_metadata(self.package, self.target, cache_roots=(), live_catalog=self.path)
        self.assertFalse(self.target.exists())
        _, data = self.legacy_package(self.library_id)
        stage = self.root / ".stage.sqlite3"
        migrate = recovery._migrate_seven_to_eight

        def fail(db):
            migrate(db)
            raise ValueError("generated stage failure")

        with patch.object(recovery, "_migrate_seven_to_eight", side_effect=fail):
            with self.assertRaisesRegex(ValueError, "generated stage failure"):
                recovery._restore_worker(self.package, self.target, stage, (), self.path, threading.Event())
        self.assertFalse(self.target.exists())
        self.assertEqual(self.package.read_bytes(), data)
        self.assertEqual(recovery._verify_snapshot(stage, 7)["library_id"], self.library_id)
        self.assertEqual(recovery._logical_fingerprint(stage), recovery._logical_fingerprint(self.path))

    def test_legacy_package_preserves_identity_reconciles_ledger_and_restores_to_v8(self):
        self.require_publication()
        snapshot = self.path.read_bytes()
        manifest, data = self.legacy_package(self.library_id)
        inspected = recovery.inspect_package(self.package)
        self.assertEqual(inspected["manifest"], manifest)
        self.check_registered_snapshot(inspected, legacy=True)
        result = recovery.restore_metadata(self.package, self.target, cache_roots=(), live_catalog=self.path)
        self.assertEqual(result["restored"]["schema_version"], 8)
        self.check_pending(self.target)
        self.assertEqual(recovery._logical_fingerprint(self.target, source_schema=7),
                         recovery._logical_fingerprint(self.path))
        self.assertEqual(self.package.read_bytes(), data)
        self.assertEqual(self.path.read_bytes(), snapshot)
        self.assertFalse(list(self.root.glob("*.backup.sqlite3")))

    def check_registered_snapshot(self, inspected, *, legacy):
        binding = SimpleNamespace(library_id=self.library_id)
        actor = SnapshotOperations(SimpleNamespace(owner=None))
        actor.state = SimpleNamespace(locator=SimpleNamespace(binding=binding))
        actor.managed = SimpleNamespace(directory=self.root)
        facts = ((1, 2), self.package.stat().st_size, hashlib.sha256(self.package.read_bytes()).hexdigest())
        expected = SimpleNamespace(file_identity=facts[0], size=facts[1], sha256=facts[2])
        with patch.object(actor, "_facts", return_value=facts), \
                patch.object(recovery, "inspect_package", return_value=inspected):
            self.assertEqual(actor._inspect(self.package.name, expected), facts)
            if legacy:
                with self.assertRaises(ScheduleError):
                    actor._inspect(self.package.name)
            else:
                self.assertEqual(actor._inspect(self.package.name), facts)
            binding.library_id = str(uuid.uuid4())
            with self.assertRaises(ScheduleError):
                actor._inspect(self.package.name, expected)

    def test_applied_and_undone_journals_round_trip_and_undo_requires_restored_review(self):
        self.require_publication()
        catalog.initialize(self.path, create=False)
        batch_id = self.apply()
        original = metadata.get_character_batch(self.path, batch_id)
        before = recovery._logical_fingerprint(self.path)
        recovery.backup_metadata(self.path, self.package, cache_roots=())
        self.check_registered_snapshot(recovery.inspect_package(self.package), legacy=False)
        recovery.restore_metadata(self.package, self.target, cache_roots=(), live_catalog=self.path)
        self.check_pending(self.target)
        self.assertEqual(recovery._logical_fingerprint(self.target), before)
        with self.assertRaises(metadata.CharacterBatchConflict):
            metadata.undo_character_batch(self.target, batch_id, original)
        restored = metadata.get_character_batch(self.target, batch_id)
        self.assertTrue(restored["eligible"])
        metadata.undo_character_batch(self.target, batch_id, restored)
        with catalog.connect(self.target) as db:
            credits = [tuple(row) for row in db.execute("SELECT * FROM asset_entities ORDER BY asset_id")]
        self.assertEqual(credits, [("one", "character"), ("two", "artist")])
        undone = self.root / "undone.dmbackup"
        reopened = self.root / "reopened.sqlite3"
        recovery.backup_metadata(self.target, undone, cache_roots=())
        recovery.restore_metadata(undone, reopened, cache_roots=(), live_catalog=self.target)
        self.assertEqual(recovery._logical_fingerprint(reopened), recovery._logical_fingerprint(self.target))
        reviewed = metadata.get_character_batch(reopened, batch_id)
        self.assertTrue(reviewed["undone"])
        with self.assertRaises(metadata.CharacterBatchConflict):
            metadata.undo_character_batch(reopened, batch_id, reviewed)
        self.assertEqual(recovery._logical_fingerprint(self.path), before)
