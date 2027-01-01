"""Refuse ambiguous, unsupported and incomplete credit transfers as a whole."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from artarchivist import catalog, credit_manifest as manifest, metadata
from artarchivist.admission import admission_session


def envelope(payload):
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return json.dumps({"payload": payload, "sha256": hashlib.sha256(canonical).hexdigest()}).encode()


class CreditManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "private-fixture.sqlite3"
        catalog.initialize(self.database)
        with catalog.connect(self.database) as db:
            db.execute("INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
                       "VALUES('legacy','omitted','image/png','legacy',0)")
        entity = metadata.create_entity(self.database, "Character", "Private Fixture")
        metadata.assign_entity(self.database, "legacy", entity["entity_id"])
        self.stream = manifest.export_credits(self.database)
        self.payload = json.loads(self.stream)["payload"]

    def test_even_recomputed_digest_cannot_authorize_ambiguous_data(self):
        entity = self.payload["entities"][0]
        asset = self.payload["assets"][0]
        for reason, changes in [
            ("Conflicting asset", dict(assets=[asset, asset])),
            ("Conflicting entity IDs", dict(entities=[entity, entity])),
            ("Conflicting entity names", dict(entities=[
                entity, dict(entity, entity_id="other", name="Other", aliases=["PRIVATE FIXTURE"])])),
            ("Duplicate credit", dict(assets=[dict(asset, entity_ids=asset["entity_ids"] * 2)])),
            ("Unresolved entity", dict(entities=[])),
            ("Unsupported record", dict(assets=[dict(asset, asset_id=" ")])),
            ("Unsupported entity", dict(entities=[dict(entity, entity_type="Project")])),
            ("Invalid library", dict(library_id="noncanonical")),
            ("Missing or unsupported", dict(assets=[dict(asset, path="unexpected")])),
            ("Unsupported credit format", dict(version=True)),
            ("Unsupported credit format", dict(version=2)),
            ("Unsupported credit format", dict(catalog_schema=9)),
            ("Unsupported credit format", dict(omissions=[])),
            ("Invalid credit label", dict(entities=[dict(entity, name="\ud800")])),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(manifest.ManifestError, reason):
                manifest.reconstruct(envelope(dict(self.payload, **changes)))

    def test_invalid_json_digest_and_truncation(self):
        for data in (b'{"payload":{"a":1,"a":2}}', b'\xff', b"[" * 2000,
                     self.stream[:-4], self.stream.replace(b"Private", b"Changed"),
                     self.stream + self.stream):
            with self.assertRaises(manifest.ManifestError):
                manifest.reconstruct(data)

    def test_both_directions_apply_limits_without_truncation(self):
        with patch.object(manifest, "MAX_RECORDS", 2):
            with self.assertRaisesRegex(manifest.ManifestError, "Too many"):
                manifest.reconstruct(self.stream)
            with self.assertRaisesRegex(manifest.ManifestError, "Too many"):
                manifest.export_credits(self.database)
        with self.assertRaisesRegex(manifest.ManifestError, "size limit"):
            manifest.reconstruct(b" " * manifest.MAX_BYTES + self.stream)
        large = deepcopy(self.payload)
        large["entities"][0]["aliases"] = ["a" * 1025]
        with self.assertRaisesRegex(manifest.ManifestError, "Unsupported credit label"):
            manifest.reconstruct(envelope(large))

    def refused(self, *args, stdin=b"", stdout=subprocess.PIPE):
        process = subprocess.run([sys.executable, "-m", "artarchivist", *map(str, args)],
                                 input=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(process.returncode, 1)
        self.assertFalse(process.stdout)
        self.assertNotIn(self.database.name.encode(), process.stderr)
        self.assertNotIn(b"Private Fixture", process.stderr)
        return json.loads(process.stderr)["error"]

    def test_cli_reports_first_conflict_without_printing_private_input(self):
        self.payload["entities"] *= 2
        self.assertIn("Conflicting entity IDs",
                      self.refused("check-credits", stdin=envelope(self.payload)))

    def test_cli_requires_pipe_and_exclusive_admission(self):
        with tempfile.TemporaryFile() as destination:
            self.assertIn("pipe", self.refused("export-credits", self.database, stdout=destination))
            self.assertEqual(destination.tell(), 0)
        with admission_session(self.database):
            self.refused("export-credits", self.database)
        missing = self.database.with_name("missing.sqlite3")
        self.refused("export-credits", missing)
        self.assertFalse(missing.exists())
        if os.name == "posix":
            loop = self.database.with_name("private-loop.sqlite3")
            loop.symlink_to(loop.name)
            self.assertNotIn(loop.name, self.refused("export-credits", loop))

    def test_closed_reader_is_a_clean_failure(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            self.refused("export-credits", self.database, stdout=pipe)

    def test_damaged_type_cannot_silently_drop_a_credit(self):
        with catalog.connect(self.database) as db:
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("UPDATE entities SET entity_type='character'")
        self.assertIn("integrity", self.refused("export-credits", self.database))

    def test_no_silent_migration_or_dropped_references(self):
        for statement in ("PRAGMA user_version = 7",
                          "UPDATE entities SET normalized_name='mismatched'",
                          "INSERT INTO asset_entities VALUES ('legacy','missing')"):
            with self.subTest(statement=statement):
                with closing(sqlite3.connect(self.database)) as db:
                    db.execute("PRAGMA user_version = 8")
                    db.execute("UPDATE entities SET normalized_name='private fixture'")
                    db.execute(statement)
                    db.commit()
                before = self.database.read_bytes()
                self.refused("export-credits", self.database)
                self.assertEqual(self.database.read_bytes(), before)
