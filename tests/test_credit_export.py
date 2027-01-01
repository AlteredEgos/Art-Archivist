"""Credit portability through the installed Python interpreter and generated data."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from artarchivist import catalog, metadata
from artarchivist.credit_manifest import reconstruct


class CreditExportTests(unittest.TestCase):
    def cli(self, *arguments, data=b""):
        result = subprocess.run(
            [sys.executable, "-m", "artarchivist", *map(str, arguments)],
            input=data, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        return result.stdout

    def test_distinct_credits_round_trip_without_media_or_catalog_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "fixture-library.sqlite3"
            catalog.initialize(database)
            media = root / "fixture-media"
            media.mkdir()
            png = media / "fixture-pair.png"
            jpeg = media / "fixture-pair.jpg"
            copy = media / "fixture-renamed.png"
            other = media / "fixture-other.png"
            Image.new("RGB", (8, 8), "red").save(png)
            Image.new("RGB", (8, 8), "blue").save(jpeg)
            copy.write_bytes(png.read_bytes())
            Image.new("RGB", (8, 8), "green").save(other)
            first, second, duplicate = (catalog.index_file(database, p) for p in (png, jpeg, copy))

            # Supported legacy catalogs can contain non-UUID asset IDs.
            legacy = "legacy-Asset-07"
            with catalog.connect(database) as db:
                library_id = catalog.library_identity(db)
                db.execute(
                    "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
                    "VALUES(?,?,'image/png',?,?)",
                    (legacy, str(other.resolve()), hashlib.sha256(other.read_bytes()).hexdigest(),
                     other.stat().st_size),
                )

            def named(kind):
                entity = metadata.create_entity(database, kind, "Lumi")
                return metadata.add_entity_alias(database, entity["entity_id"], "Étoile")

            character = named("Character")
            artist = named("Artist")
            companion = metadata.create_entity(database, "Character", "Comet")
            project = metadata.create_entity(database, "Project", "Omitted fixture project")
            for asset_id, entity in ((first, character), (first, companion), (second, artist),
                                     (duplicate, companion), (duplicate, artist), (legacy, project)):
                metadata.assign_entity(database, asset_id, entity["entity_id"])

            def snapshot(folder):
                return {p.name: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns)
                        for p in (database, *folder.iterdir())}

            before = snapshot(media)
            data = self.cli("export-credits", database)
            self.assertEqual(snapshot(media), before)
            offline = media.rename(root / "offline")
            self.assertEqual(self.cli("export-credits", database), data)
            report = json.loads(self.cli("check-credits", data=data))
            self.assertEqual(snapshot(offline), before)

            payload = json.loads(data)["payload"]
            for excluded in (*before, media.name, project["name"], project["entity_id"]):
                self.assertNotIn(excluded, json.dumps(payload))
            self.assertEqual(len({first, second, duplicate, legacy}), 4)
            restored = reconstruct(data)
            self.assertEqual(restored.library_id, library_id)
            self.assertEqual(restored.entities, {
                entity["entity_id"]: entity for entity in (character, artist, companion)
            })
            self.assertEqual(restored.credits, {
                first: tuple(sorted((character["entity_id"], companion["entity_id"]))),
                second: (artist["entity_id"],),
                duplicate: tuple(sorted((companion["entity_id"], artist["entity_id"]))),
                legacy: (),
            })
            self.assertTrue(payload["omissions"])
            self.assertEqual(report["omissions"], payload["omissions"])
            self.assertEqual(report["assets"], 4)
            self.assertEqual(report["entities"], 3)
            self.assertEqual(report["credits"], 5)
            self.assertEqual(report["unresolved_media"], 4)
            self.assertEqual(report["conflicts"], 0)


if __name__ == "__main__":
    unittest.main()
