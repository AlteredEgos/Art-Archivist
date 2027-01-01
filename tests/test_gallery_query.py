"""Generated schema-6 tests for the dormant bounded gallery query executor."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

from artarchivist import metadata
from artarchivist.catalog import initialize
from artarchivist.curation import (
    MAX_BATCH_TARGETS, CapturedTarget, FavoriteFilter, RatingFilter, RatingMode,
)
from artarchivist.gallery_query import (
    CharacterFilter, GalleryOrder, GalleryQuery, LookupKind, StaleFilter, StaleTarget, ViewChanged,
    DETAIL_LIST_SIZE, MAX_PREVIEW_CREDITS, MAX_PREVIEW_TEXT_BYTES, PAGE_SIZE, OVERFLOW_TEXT,
    compile_query, count_first_page, detail_for_asset,
    later_page, lookup_sources, lookup_taxonomy, normalize_lookup_text,
    preview_character_assignment, rank_for_asset,
)


@dataclass(frozen=True)
class SnapshotContext:
    data_version: int
    file_identity: tuple[int, int]
    cancel: threading.Event
    deadline: float

    def check(self):
        if self.cancel.is_set():
            raise RuntimeError("generated cancellation")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("generated read deadline")


@contextmanager
def snapshot(db, path, *, seconds=2):
    # Match the gateway: BEGIN alone is deferred. The first catalog SELECT
    # establishes the snapshot before data_version is sampled.
    db.execute("BEGIN")
    db.execute("SELECT 1 FROM assets LIMIT 1").fetchone()
    stat = os.stat(path)
    context = SnapshotContext(db.execute("PRAGMA data_version").fetchone()[0],
                              (stat.st_dev, stat.st_ino), threading.Event(),
                              time.monotonic() + seconds)
    try:
        yield context
    finally:
        db.rollback()


class GalleryQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gallery-query-generated-")
        self.path = Path(self.temp.name) / "catalog.sqlite3"
        initialize(self.path)
        self.writer = sqlite3.connect(self.path)
        self.writer.execute("PRAGMA foreign_keys=ON")
        self.writer.row_factory = sqlite3.Row
        self.reader = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        self.reader.row_factory = sqlite3.Row
        self.reader.execute("PRAGMA busy_timeout=50")
        self.incarnation = "generated-reader-1"
        self._fixture()

    def tearDown(self):
        self.reader.close()
        self.writer.close()
        self.temp.cleanup()

    def _fixture(self):
        self.writer.executemany(
            "INSERT INTO sources(source_id,name,root_path,existing_file_policy) VALUES(?,?,?,?)",
            (("source-1", "Primary", "/generated/primary", "inbox"),
             ("source-2", "Secondary", "/generated/secondary", "reviewed")))
        assets = (
            ("asset-0", "/gallery/literal%_\\thing.png", "image/png", "shared-digest", 10,
             "new", "source-1", "2026-01-01", 5, 1),
            ("asset-1", "/gallery/literalAXthing.png", "image/png", "shared-digest", 11,
             "new", "source-1", "2026-01-01", 5, 1),
            ("asset-2", "/gallery/second.jpg", "image/jpeg", "other-digest", 12,
             "reviewed", "source-2", "2026-01-02", None, 0),
            ("asset-3", "/gallery/third.png", "image/png", "shared-digest", 13,
             "new", "source-1", "2026-01-03", 4, 1),
        )
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size,"
            "workflow_state,source_id,discovered_at,rating,favorite) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", assets)
        self.writer.executemany(
            "INSERT INTO tags(tag_id,name,normalized_name,parent_id) VALUES(?,?,?,?)",
            (("tag-root", "Sky", "sky", None),
             ("tag-child", "Cloud", "cloud", "tag-root"),
             ("tag-empty", "Empty", "empty", None)))
        self.writer.executemany(
            "INSERT INTO tag_aliases(tag_id,alias,normalized_alias) VALUES(?,?,?)",
            (("tag-root", "Blue Sky", "blue sky"),
             ("tag-root", "Azure", "azure")))
        self.writer.executemany(
            "INSERT INTO entities(entity_id,entity_type,name,normalized_name) VALUES(?,?,?,?)",
            (("entity-character", "Character", "Robin", "robin"),
             ("entity-artist", "Artist", "Robin", "robin"),
             ("entity-empty", "Project", "Vacant", "vacant")))
        self.writer.execute(
            "INSERT INTO entity_aliases(entity_id,entity_type,alias,normalized_alias) "
            "VALUES('entity-character','Character','Bird','bird')")
        self.writer.executemany("INSERT INTO asset_tags(asset_id,tag_id) VALUES(?,?)",
                                (("asset-0", "tag-root"), ("asset-1", "tag-root"),
                                 ("asset-2", "tag-child")))
        self.writer.executemany("INSERT INTO asset_entities(asset_id,entity_id) VALUES(?,?)",
                                (("asset-0", "entity-character"),
                                 ("asset-1", "entity-artist"),
                                 ("asset-2", "entity-character")))
        self.writer.execute("INSERT INTO collections(collection_id,name,normalized_name) "
                            "VALUES('collection-1','Favorites','favorites')")
        self.writer.executemany(
            "INSERT INTO collection_members(collection_id,asset_id,position) VALUES(?,?,?)",
            (("collection-1", "asset-2", 0), ("collection-1", "asset-0", 1)))
        self.writer.execute(
            "INSERT INTO source_entries(current_path,source_id,byte_size,modified_ns,device,"
            "inode,stable_since_ns,observed_at_ns,preexisting,disposition,asset_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (assets[0][1], "source-1", 10, 0, "device", "inode", 0, 0, 0, "indexed", "asset-0"))
        self.writer.commit()

    def _first(self, query=GalleryQuery(), generation=1):
        with snapshot(self.reader, self.path) as context:
            return count_first_page(self.reader, context, query, generation, self.incarnation)

    def test_closed_query_and_literal_input_validation(self):
        for kwargs in ({"state": "all"}, {"media_type": "image/tiff"},
                       {"source_id": ""}, {"tag_id": "x" * 257},
                       {"path_text": "x" * 513}, {"path_text": "bad\x00path"},
                       {"duplicate_digest": "x" * 257},
                       {"rating": "five"}, {"favorite": "favorites"},
                       {"character": "assigned"}, {"character": None}, {"character": True},
                       {"collection_id": "collection-1"},
                       {"order": GalleryOrder.MANUAL_COLLECTION}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                GalleryQuery(**kwargs)
        query = GalleryQuery(path_text="  literal%_\\  ",
                             duplicate_digest="not-hex")
        self.assertEqual(query.path_text, "literal%_\\")
        self.assertEqual(query.with_facets(path_text="").duplicate_digest, "not-hex")
        self.assertIsNone(query.clear_filters().duplicate_digest)
        self.assertIn("ESCAPE '\\'", compile_query(query).where_sql)

    def test_metadata_text_validation_and_filter_round_trip(self):
        for invalid in (None, 0, "a\tb", "a\x00", "\ud800", " " * 512 + "a"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                GalleryQuery(metadata_text=invalid)
        query = GalleryQuery(metadata_text="ß" * 512).with_facets(path_text="literal")
        self.assertEqual(query.metadata_text, "ß" * 512)
        self.assertIn("ss" * 512, compile_query(query).params)
        cleared = query.with_facets(metadata_text="  \u2003 ")
        self.assertEqual(cleared, GalleryQuery(path_text="literal"))
        self.assertEqual(query.clear_filters(), GalleryQuery())

    def test_metadata_text_matches_direct_names_and_aliases_as_literal_substrings(self):
        metadata.add_entity_alias(self.path, "entity-artist", "Café Straße")
        metadata.add_tag_alias(self.path, "tag-child", "100%_complete")
        for text, expected in (
            ("ky", ["asset-0", "asset-1"]),  # no implicit parent for Cloud
            ("zur", ["asset-0", "asset-1"]),
            ("obi", ["asset-0", "asset-1", "asset-2"]),  # Artist and Character
            ("irD", ["asset-0", "asset-2"]),
            ("  FE\u0301   STRASS ", ["asset-1"]),
            ("%_", ["asset-2"]),
            ("' OR 1=1 --", []),
            ("literal", []),  # path only
            ("Vacant", []),  # unassigned
        ):
            with self.subTest(text=text):
                first = self._first(GalleryQuery(metadata_text=text))
                self.assertEqual([r["asset_id"] for r in first.rows], expected)
                self.assertEqual(first.token.count, len(expected))

    def test_metadata_text_intersects_path_exact_facets_and_collection(self):
        query = GalleryQuery(metadata_text="sky", path_text="literal",
                             entity_id="entity-character", duplicate_digest="shared-digest")
        self.assertEqual([r["asset_id"] for r in self._first(query).rows], ["asset-0"])
        self.assertEqual(self._first(query.with_facets(path_text="AX")).token.count, 0)
        entity_hit = GalleryQuery(metadata_text="Bird", path_text="AX")
        self.assertEqual(self._first(entity_hit).token.count, 0)
        collection = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION)
        selected = collection.with_facets(metadata_text="Robin")
        self.assertEqual([r["asset_id"] for r in self._first(selected).rows], ["asset-2", "asset-0"])
        self.assertEqual(selected.clear_filters(), collection)

    def test_metadata_text_multiple_matches_keep_unique_count_pages_and_rank(self):
        metadata.add_entity_alias(self.path, "entity-character", "Sky bird")
        ids = [f"match-{i:04}" for i in range(PAGE_SIZE)]
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,'image/png','generated',1)",
            ((key, f"/generated/{key}.png") for key in reversed(ids)))
        self.writer.executemany(
            "INSERT INTO asset_tags(asset_id,tag_id) VALUES(?,'tag-root')", ((key,) for key in ids))
        self.writer.commit()
        # Sky and Blue Sky both match each tagged asset. Sky bird also hits
        # asset-0 and independently includes asset-2 through its Character.
        query = GalleryQuery(metadata_text="sky", order=GalleryOrder.PATH_ASC)
        expected = ["asset-0", "asset-1", "asset-2", *ids]
        first = self._first(query)
        self.assertEqual(first.token.count, len(expected))
        with snapshot(self.reader, self.path) as context:
            second = later_page(self.reader, context, query, first.token, self.incarnation, 1, 1)
            self.assertEqual([r["asset_id"] for r in (*first.rows, *second.rows)], expected)
            for index in (0, PAGE_SIZE - 1, PAGE_SIZE, len(expected) - 1):
                rank = rank_for_asset(self.reader, context, query, first.token,
                                      self.incarnation, 1, expected[index])
                self.assertEqual(rank.row, index)
            missing = rank_for_asset(self.reader, context, query, first.token,
                                     self.incarnation, 1, "asset-3")
            self.assertIsNone(missing.row)

    def test_sort_pages_and_rank_agree_with_independent_expected_order(self):
        records = []
        for number in range(600):
            asset_id = f"sorted-{number:04}"
            path = f"/generated/{number:04}/{['Z.png', 'a.png', '10.png'][number % 3]}"
            imported = f"2026-02-{number % 9 + 1:02}"
            rating = None if number % 6 == 0 else number % 5 + 1
            records.append((asset_id, path, imported, rating))
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,discovered_at,rating,media_type,sha256,byte_size) "
            "VALUES(?,?,?,?,'image/png','generated',1)", records)
        self.writer.commit()
        # Restrict to the generated cohort; include ties on both sides of pages.
        keys = {
            GalleryOrder.LIBRARY: lambda r: r[2],
            GalleryOrder.NEWEST: lambda r: r[2],
            GalleryOrder.PATH_ASC: lambda r: r[1],
            GalleryOrder.PATH_DESC: lambda r: r[1],
            GalleryOrder.FILENAME_ASC: lambda r: r[1].rsplit('/', 1)[-1],
            GalleryOrder.FILENAME_DESC: lambda r: r[1].rsplit('/', 1)[-1],
            GalleryOrder.RATING_HIGH: lambda r: 1 if r[3] is None else -r[3],
            GalleryOrder.RATING_LOW: lambda r: 6 if r[3] is None else r[3],
        }
        for order, key in keys.items():
            with self.subTest(order=order):
                expected = sorted(sorted(records), key=key, reverse=order in (
                    GalleryOrder.NEWEST, GalleryOrder.PATH_DESC, GalleryOrder.FILENAME_DESC))
                query = GalleryQuery(path_text="/generated/", order=order)
                first = self._first(query)
                rows = list(first.rows)
                with snapshot(self.reader, self.path) as context:
                    for page in (1, 2):
                        rows.extend(later_page(self.reader, context, query, first.token,
                                               self.incarnation, 1, page).rows)
                    self.assertEqual([r['asset_id'] for r in rows], [r[0] for r in expected])
                    for index in (0, 1, 255, 256, 511, 512, 599):
                        rank = rank_for_asset(self.reader, context, query, first.token,
                                              self.incarnation, 1, expected[index][0])
                        self.assertEqual(rank.row, index)
                self.assertEqual(query.clear_filters().order, order)

    def test_character_sort_canonical_names_and_uuid_ties_across_pages(self):
        query = GalleryQuery(order=GalleryOrder.CHARACTER_ASC)
        # After normalization, mira precedes Robin but follows Robin's alias
        # Bird. Asset 2 has both characters and must appear only once.
        mira = metadata.create_entity(self.path, "Character", "mira")
        metadata.assign_entity(self.path, "asset-2", mira["entity_id"])
        ties = [f"tie-{i:04}" for i in range(PAGE_SIZE)]
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,'image/png','generated',1)",
            ((key, f"/generated/{key}.png") for key in reversed(ties)))
        self.writer.executemany(
            "INSERT INTO asset_entities(asset_id,entity_id) VALUES(?,'entity-character')",
            ((key,) for key in reversed(ties)))
        self.writer.commit()

        # Asset 1 has only the Artist Robin, and asset 3 has no assignments.
        expected = ["asset-2", "asset-0", *ties, "asset-1", "asset-3"]
        first = self._first(query)
        with snapshot(self.reader, self.path) as context:
            second = later_page(self.reader, context, query, first.token, self.incarnation, 1, 1)
            self.assertEqual([r["asset_id"] for r in (*first.rows, *second.rows)], expected)
            for index in (0, 1, PAGE_SIZE - 1, PAGE_SIZE, len(expected) - 2, len(expected) - 1):
                rank = rank_for_asset(self.reader, context, query, first.token,
                                      self.incarnation, 1, expected[index])
                self.assertEqual(rank.row, index)
        # Filtering by Robin still sorts each match by its first character.
        robin = self._first(query.with_facets(entity_id="entity-character"))
        self.assertEqual(robin.token.count, len(ties) + 2)
        self.assertEqual([row["asset_id"] for row in robin.rows[:2]], ["asset-2", "asset-0"])

        single = query.with_facets(character=CharacterFilter.SINGLE)
        first = self._first(single)
        self.assertEqual(first.token.count, PAGE_SIZE + 1)
        with snapshot(self.reader, self.path) as context:
            second = later_page(self.reader, context, single, first.token, self.incarnation, 1, 1)
            self.assertEqual([r["asset_id"] for r in (*first.rows, *second.rows)], ["asset-0", *ties])
            rank = rank_for_asset(self.reader, context, single, first.token,
                                  self.incarnation, 1, ties[-1])
            self.assertEqual(rank.row, PAGE_SIZE)
            with self.assertRaises(ViewChanged):
                later_page(self.reader, context, single.with_facets(character=CharacterFilter.MULTIPLE),
                           first.token, self.incarnation, 1, 1)

    def test_character_sort_refreshes_after_rename_and_unassignment(self):
        query = GalleryQuery(order=GalleryOrder.CHARACTER_ASC, media_type="image/png")
        mira = metadata.create_entity(self.path, "Character", "Mira")
        metadata.assign_entity(self.path, "asset-3", mira["entity_id"])
        first = self._first(query)
        self.assertEqual([r["asset_id"] for r in first.rows], ["asset-3", "asset-0", "asset-1"])
        metadata.rename_entity(self.path, "entity-character", "Ash")
        with snapshot(self.reader, self.path) as context, self.assertRaises(ViewChanged):
            rank_for_asset(self.reader, context, query, first.token, self.incarnation, 1, "asset-0")
        self.assertEqual([r["asset_id"] for r in self._first(query).rows],
                         ["asset-0", "asset-3", "asset-1"])
        metadata.unassign_entity(self.path, "asset-0", "entity-character")
        self.assertEqual([r["asset_id"] for r in self._first(query).rows],
                         ["asset-3", "asset-0", "asset-1"])

    def test_sort_change_invalidates_old_token_and_collections_refuse_nonmanual_order(self):
        first = self._first()
        with snapshot(self.reader, self.path) as context:
            with self.assertRaises(ViewChanged):
                later_page(self.reader, context, GalleryQuery(order=GalleryOrder.NEWEST),
                           first.token, self.incarnation, 1, 1)
        for order in GalleryOrder:
            if order is not GalleryOrder.MANUAL_COLLECTION:
                with self.subTest(order=order), self.assertRaises(ValueError):
                    GalleryQuery(collection_id="collection-1", order=order)
        query = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION)
        self.assertEqual([r['asset_id'] for r in self._first(query).rows], ['asset-2', 'asset-0'])

    def test_filename_sort_handles_windows_paths_unicode_and_duplicate_names(self):
        paths = ('C:\\generated\\same.png', '/generated/same.png', '/generated/É.png', 'plain.png')
        for number, path in enumerate(paths):
            self.writer.execute('UPDATE assets SET current_path=? WHERE asset_id=?',
                                (path, f'asset-{number}'))
        self.writer.commit()
        for order, expected in ((GalleryOrder.FILENAME_ASC, [3, 0, 1, 2]),
                                (GalleryOrder.FILENAME_DESC, [2, 0, 1, 3])):
            first = self._first(GalleryQuery(order=order))
            self.assertEqual([r['asset_id'] for r in first.rows], [f'asset-{i}' for i in expected])

    def test_exact_full_conjunction_direct_assignments_and_no_join_duplicates(self):
        query = GalleryQuery(
            state="new", source_id="source-1", media_type="image/png",
            tag_id="tag-root", entity_id="entity-character",
            rating=RatingFilter(RatingMode.EXACT, 5),
            favorite=FavoriteFilter.FAVORITES,
            path_text="literal%_\\", duplicate_digest="shared-digest")
        first = self._first(query)
        self.assertEqual(first.token.count, 1)
        self.assertEqual([row["asset_id"] for row in first.rows], ["asset-0"])
        self.assertEqual(first.rows[0]["entry_disposition"], "indexed")
        self.assertEqual(first.rows[0]["source_relation_count"], 1)
        self.assertTrue(first.rows[0]["targetable"])
        self.assertEqual(self._first(GalleryQuery(tag_id="tag-root")).token.count, 2)
        self.assertEqual(self._first(GalleryQuery(tag_id="tag-child")).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(entity_id="entity-artist")).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(path_text="literal%_")).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(path_text="LITERAL%_")).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(path_text="literalAX")).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(rating=RatingFilter(RatingMode.UNRATED))).token.count, 1)
        self.assertEqual(self._first(GalleryQuery(rating=RatingFilter(RatingMode.AT_LEAST, 4))).token.count, 3)
        self.assertEqual(self._first(GalleryQuery(favorite=FavoriteFilter.NOT_FAVORITES)).token.count, 1)

    def test_second_entity_requires_distinct_valid_selection(self):
        with self.assertRaises(ValueError):
            GalleryQuery(second_entity_id="entity-character")
        first = GalleryQuery(entity_id="entity-artist")
        for invalid in ("entity-artist", "", 1, "x" * 257, "bad\x00id"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                first.with_facets(second_entity_id=invalid)
        with self.assertRaises(StaleFilter):
            self._first(first.with_facets(second_entity_id="missing"))
        self.assertEqual(self._first(first.with_facets(second_entity_id="entity-empty")).token.count, 0)

    def test_entity_pair_uses_alias_identity_and_intersects_collection_and_facets(self):
        mira = metadata.create_entity(self.path, "Character", "Mira")["entity_id"]
        for key in ("asset-0", "asset-1", "asset-2", "asset-3"):
            metadata.assign_entity(self.path, key, mira)
        with snapshot(self.reader, self.path) as context:
            bird = lookup_taxonomy(self.reader, context, LookupKind.ENTITY, "Bird")
        base = GalleryQuery(entity_id=mira, source_id="source-1")
        pair = base.with_facets(second_entity_id=bird.rows[0]["id"])
        artist = pair.with_facets(second_entity_id="entity-artist")
        manual = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION)
        both = manual.with_facets(entity_id=mira, second_entity_id="entity-character")
        for query, expected in (
                (pair, ["asset-0"]), (artist, ["asset-1"]),
                (artist.with_facets(character=CharacterFilter.MULTIPLE), []),
                (pair.with_facets(second_entity_id=None), ["asset-0", "asset-1", "asset-3"]),
                (both, ["asset-2", "asset-0"])):
            with self.subTest(query=query):
                first = self._first(query)
                self.assertEqual(first.token.count, len(expected))
                self.assertEqual([row["asset_id"] for row in first.rows], expected)
        self.assertEqual(both.clear_filters(), manual)

    def test_pair_page_rank_and_token_require_both_entities(self):
        keys = [f"pair-{i:04}" for i in range(PAGE_SIZE + 1)]
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,'image/png','generated',1)",
            ((key, f"/generated/{key}.png") for key in reversed(keys)))
        self.writer.executemany(
            "INSERT INTO asset_entities(asset_id,entity_id) VALUES(?,?)",
            ((key, entity) for key in keys for entity in ("entity-character", "entity-artist")))
        self.writer.commit()
        query = GalleryQuery(entity_id="entity-character", second_entity_id="entity-artist",
                             order=GalleryOrder.CHARACTER_ASC)
        first = self._first(query)
        self.assertEqual(first.token.count, len(keys))
        with snapshot(self.reader, self.path) as context:
            second = later_page(self.reader, context, query, first.token, self.incarnation, 1, 1)
            self.assertEqual([r["asset_id"] for r in (*first.rows, *second.rows)], keys)
            for key, expected in ((keys[-1], PAGE_SIZE), ("asset-0", None)):
                rank = rank_for_asset(self.reader, context, query, first.token,
                                      self.incarnation, 1, key)
                self.assertEqual(rank.row, expected)
            with self.assertRaises(ViewChanged):
                later_page(self.reader, context, query.with_facets(second_entity_id=None),
                           first.token, self.incarnation, 1, 1)

    def test_character_assignment_counts_assets_and_intersects_exact_entities(self):
        self.writer.execute(
            "INSERT INTO entities(entity_id,entity_type,name,normalized_name) "
            "VALUES('second','Character','Finch','finch')")
        self.writer.executemany("INSERT INTO asset_entities(asset_id,entity_id) VALUES(?,?)",
                                (("asset-0", "second"), ("asset-0", "entity-artist")))
        self.writer.commit()
        assigned = GalleryQuery(character=CharacterFilter.ASSIGNED)
        unassigned = assigned.with_facets(character=CharacterFilter.UNASSIGNED)
        for query, expected in (
                (assigned, ["asset-0", "asset-2"]),
                (unassigned, ["asset-1", "asset-3"]),
                (assigned.with_facets(entity_id="entity-artist"), ["asset-0"]),
                (unassigned.with_facets(entity_id="entity-artist"), ["asset-1"]),
                (unassigned.with_facets(entity_id="entity-character"), [])):
            with self.subTest(query=query):
                first = self._first(query)
                self.assertEqual(first.token.count, len(expected))
                self.assertEqual([row["asset_id"] for row in first.rows], expected)

    def test_character_counts_ignore_aliases_and_other_types_before_entity_intersection(self):
        self.writer.executemany(
            "INSERT INTO entities(entity_id,entity_type,name,normalized_name) "
            "VALUES(?,'Character',?,?)",
            (("second", "Finch", "finch"), ("third", "Wren", "wren")))
        self.writer.execute(
            "INSERT INTO entity_aliases(entity_id,entity_type,alias,normalized_alias) "
            "VALUES('entity-character','Character','Redbreast','redbreast')")
        # Asset 1 has only the Artist Robin. Asset 3 has both Robins, but
        # only one Character even though that character has two aliases.
        self.writer.executemany(
            "INSERT INTO asset_entities(asset_id,entity_id) VALUES(?,?)",
            (("asset-0", "second"), ("asset-2", "second"), ("asset-2", "third"),
             ("asset-3", "entity-character"), ("asset-3", "entity-artist")))
        self.writer.commit()
        single = GalleryQuery(character=CharacterFilter.SINGLE)
        multiple = GalleryQuery(character=CharacterFilter.MULTIPLE)
        manual = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION,
                              character=CharacterFilter.MULTIPLE)
        for query, expected in (
                (single, ["asset-3"]),
                (multiple, ["asset-0", "asset-2"]),
                (single.with_facets(entity_id="entity-artist"), ["asset-3"]),
                (single.with_facets(entity_id="entity-character"), ["asset-3"]),
                (multiple.with_facets(entity_id="entity-character"), ["asset-0", "asset-2"]),
                (multiple.with_facets(entity_id="third"), ["asset-2"]),
                (manual, ["asset-2", "asset-0"])):
            with self.subTest(query=query):
                first = self._first(query)
                self.assertEqual(first.token.count, len(expected))
                self.assertEqual([row["asset_id"] for row in first.rows], expected)

    def test_character_filter_preserves_manual_order_and_filtered_rank(self):
        self.writer.execute("UPDATE collection_members SET position=2 WHERE asset_id='asset-0'")
        self.writer.execute("INSERT INTO collection_members(collection_id,asset_id,position) "
                            "VALUES('collection-1','asset-1',1)")
        self.writer.commit()
        manual = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION)
        query = manual.with_facets(character=CharacterFilter.ASSIGNED)
        first = self._first(query)
        self.assertEqual([row["asset_id"] for row in first.rows], ["asset-2", "asset-0"])
        with snapshot(self.reader, self.path) as context:
            for asset_id, expected in (("asset-0", 1), ("asset-1", None)):
                rank = rank_for_asset(self.reader, context, query, first.token,
                                      self.incarnation, 1, asset_id)
                self.assertEqual(rank.row, expected)
        self.assertIs(manual.character, CharacterFilter.ALL)
        self.assertEqual(query.clear_filters(), manual)

    def test_valid_zero_missing_selected_id_and_collection_clear(self):
        zero = self._first(GalleryQuery(tag_id="tag-empty", entity_id="entity-empty"))
        self.assertEqual((zero.token.count, zero.rows), (0, ()))
        for kwargs in ({"tag_id": "deleted"}, {"entity_id": "deleted"},
                       {"source_id": "deleted"},
                       {"collection_id": "deleted", "order": GalleryOrder.MANUAL_COLLECTION}):
            with self.subTest(kwargs=kwargs), self.assertRaises(StaleFilter):
                self._first(GalleryQuery(**kwargs))
        query = GalleryQuery(collection_id="collection-1",
                             order=GalleryOrder.MANUAL_COLLECTION,
                             duplicate_digest="shared-digest", state="new")
        cleared = query.clear_filters()
        self.assertEqual((cleared.collection_id, cleared.order, cleared.duplicate_digest),
                         ("collection-1", GalleryOrder.MANUAL_COLLECTION, None))
        first = self._first(cleared)
        self.assertEqual([row["asset_id"] for row in first.rows], ["asset-2", "asset-0"])

    def test_rank_detail_revision_and_stable_order(self):
        query = GalleryQuery()
        first = self._first(query)
        self.assertEqual([row["asset_id"] for row in first.rows],
                         ["asset-0", "asset-1", "asset-2", "asset-3"])
        with snapshot(self.reader, self.path) as context:
            rank = rank_for_asset(self.reader, context, query, first.token,
                                  self.incarnation, 1, "asset-2")
            missing = rank_for_asset(self.reader, context, query, first.token,
                                     self.incarnation, 1, "no-such-asset")
            detail = detail_for_asset(self.reader, context, query, first.token,
                                      self.incarnation, 1, "asset-0", first.rows[0]["revision"])
            with self.assertRaises(StaleTarget):
                detail_for_asset(self.reader, context, query, first.token,
                                 self.incarnation, 1, "asset-0", 9_999)
        self.assertEqual(rank.row, 2)
        self.assertIsNone(missing.row)
        self.assertEqual(detail.value["metadata"]["tags"][0]["aliases"], ["Azure", "Blue Sky"])
        self.assertEqual(detail.value["source"]["name"], "Primary")
        self.assertFalse(detail.incomplete)
        filtered = GalleryQuery(tag_id="tag-root", entity_id="entity-character")
        filtered_first = self._first(filtered)
        with snapshot(self.reader, self.path) as context:
            filtered_detail = detail_for_asset(
                self.reader, context, filtered, filtered_first.token,
                self.incarnation, 1, "asset-0", filtered_first.rows[0]["revision"])
        self.assertEqual(filtered_detail.value["asset"]["asset_id"], "asset-0")
        manual = GalleryQuery(collection_id="collection-1", order=GalleryOrder.MANUAL_COLLECTION)
        manual_first = self._first(manual)
        with snapshot(self.reader, self.path) as context:
            manual_rank = rank_for_asset(self.reader, context, manual, manual_first.token,
                                         self.incarnation, 1, "asset-0")
        self.assertEqual(manual_rank.row, 1)

    def _capture(self, asset_id):
        revision, = self.reader.execute("SELECT revision FROM assets WHERE asset_id=?",
                                        (asset_id,)).fetchone()
        return CapturedTarget(asset_id, revision)

    def _preview(self, targets, character_id="entity-character", query=GalleryQuery()):
        token = self._first(query).token
        with snapshot(self.reader, self.path) as context:
            preview = preview_character_assignment(
                self.reader, context, query, token, self.incarnation, 1, targets, character_id)
            self.assertTrue(self.reader.in_transaction)
            return preview

    def test_character_preview_preserves_capture_order_and_all_credits_without_writes(self):
        self.writer.execute("INSERT INTO asset_entities VALUES('asset-2','entity-artist')")
        self.writer.commit()
        before = tuple(self.writer.iterdump())
        targets = tuple(self._capture(key) for key in ("asset-3", "asset-2", "asset-1"))
        preview = self._preview(targets)
        artist = ("entity-artist", "Artist", "Robin")
        character = ("entity-character", "Character", "Robin")
        self.assertEqual((preview.character_id, preview.character_name), ("entity-character", "Robin"))
        self.assertIsInstance(preview.effects, tuple)
        self.assertEqual([(e.target, e.path, e.credits, e.already_assigned) for e in preview.effects],
                         [(targets[0], "/gallery/third.png", (), False),
                          (targets[1], "/gallery/second.jpg", (artist, character), True),
                          (targets[2], "/gallery/literalAXthing.png", (artist,), False)])
        self.assertEqual(tuple(self.writer.iterdump()), before)

    def test_character_preview_rejects_invalid_character_or_any_stale_target(self):
        valid = self._capture("asset-1")
        for entity_id in ("entity-artist", "missing"):
            with self.subTest(entity_id=entity_id), self.assertRaises(StaleFilter):
                self._preview((valid,), entity_id)
        query = GalleryQuery(character=CharacterFilter.UNASSIGNED)
        for stale in (CapturedTarget("asset-3", 1), CapturedTarget("missing", 0),
                      self._capture("asset-2")):
            with self.subTest(stale=stale), self.assertRaises(StaleTarget):
                self._preview((valid, stale), query=query)

    def test_character_preview_checks_view_and_cancellation(self):
        query = GalleryQuery()
        token = self._first(query).token
        targets = (self._capture("asset-1"),)

        def read(context, view=query, generation=1):
            return preview_character_assignment(self.reader, context, view, token, self.incarnation,
                                                generation, targets, "entity-character")

        with snapshot(self.reader, self.path) as context:
            with self.assertRaises(ViewChanged):
                read(context, GalleryQuery(state="new"))
            with self.assertRaises(ViewChanged):
                read(context, generation=2)
            context.cancel.set()
            with self.assertRaisesRegex(RuntimeError, "cancellation"):
                read(context)
        self.writer.execute("DELETE FROM asset_entities WHERE asset_id='asset-1'")
        self.writer.commit()
        with snapshot(self.reader, self.path) as context, self.assertRaises(ViewChanged):
            read(context)

    def test_character_preview_requires_bounded_unique_captures(self):
        valid = self._capture("asset-1")
        for targets in ((), [valid], (valid, valid), (valid, "asset-2")):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                self._preview(targets)
        batch = tuple(CapturedTarget(f"extra-{i}", 0) for i in range(MAX_BATCH_TARGETS + 1))
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,'image/png','generated',0)",
            ((t.asset_id, f"/generated/{t.asset_id}.png") for t in batch))
        self.writer.commit()
        self.assertEqual(len(self._preview(batch[:-1]).effects), MAX_BATCH_TARGETS)
        with self.assertRaises(ValueError):
            self._preview(batch)

    def test_character_preview_refuses_incomplete_or_malformed_credits(self):
        def targets():
            return self._capture("asset-3"), self._capture("asset-1")

        self.writer.executemany(
            "INSERT INTO entities(entity_id,entity_type,name,normalized_name) VALUES(?,'Artist',?,?)",
            ((f"id-{i}", f"credit-{i}", f"credit-{i}") for i in range(DETAIL_LIST_SIZE)))
        self.writer.execute("INSERT INTO asset_entities SELECT 'asset-1',entity_id FROM entities "
                            "WHERE entity_id LIKE 'id-%'")
        self.writer.commit()
        with self.assertRaisesRegex(ValueError, "Too many existing credits"):
            self._preview(targets())
        self.writer.execute("DELETE FROM asset_entities WHERE entity_id='id-0'")
        self.writer.commit()
        self.assertEqual(len(self._preview(targets()).effects[1].credits), DETAIL_LIST_SIZE)
        self.writer.execute("UPDATE entities SET name=? WHERE entity_id='entity-artist'",
                            ("Robin\x00hidden",))
        self.writer.commit()
        with self.assertRaisesRegex(ValueError, "credit is incomplete"):
            self._preview(targets())

    def test_character_preview_limits_total_credits_and_utf8_text_across_targets(self):
        keys = tuple(f"batch-{i}" for i in range(MAX_PREVIEW_CREDITS // DETAIL_LIST_SIZE))
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,'image/png','generated',0)", ((k, f"/generated/{k}.png") for k in keys))
        self.writer.executemany(
            "INSERT INTO entities(entity_id,entity_type,name,normalized_name) VALUES(?,'Artist',?,?)",
            ((f"id-{i}", f"credit-{i}", f"credit-{i}") for i in range(DETAIL_LIST_SIZE)))
        self.writer.executemany(
            "INSERT INTO asset_entities SELECT ?,entity_id FROM entities WHERE entity_id LIKE 'id-%'",
            ((k,) for k in keys))
        self.writer.commit()
        targets = tuple(self._capture(k) for k in keys)
        preview = self._preview(targets)
        self.assertEqual(sum(len(e.credits) for e in preview.effects), MAX_PREVIEW_CREDITS)
        with self.assertRaisesRegex(ValueError, "Too many existing credits"):
            self._preview(targets + (self._capture("asset-1"),))

        # Names fit individually. Repeated across the batch they exceed the
        # byte budget even though the character count remains well below it.
        prefix = "界" * (MAX_PREVIEW_TEXT_BYTES // MAX_PREVIEW_CREDITS // 3 + 1)
        self.writer.execute("UPDATE entities SET name=? || name,normalized_name=? || normalized_name "
                            "WHERE entity_id LIKE 'id-%'", (prefix, prefix))
        self.writer.commit()
        targets = tuple(self._capture(k) for k in keys)
        self.assertEqual(len(self._preview(targets[:-1]).effects), len(keys) - 1)
        with self.assertRaisesRegex(ValueError, "exceeds .* of text"):
            self._preview(targets)

    def test_read_context_contract_keeps_transaction_with_caller(self):
        with snapshot(self.reader, self.path) as context:
            first = count_first_page(self.reader, context, GalleryQuery(), 1,
                                     self.incarnation)
            self.assertEqual(first.token.count, 4)
            self.assertTrue(self.reader.in_transaction)
        self.assertFalse(self.reader.in_transaction)

    def test_snapshot_version_generation_and_file_identity(self):
        first = self._first()
        with snapshot(self.reader, self.path) as context:
            with self.assertRaises(ViewChanged):
                rank_for_asset(self.reader, context, GalleryQuery(), first.token,
                               "other-reader", 1, "asset-0")
            with self.assertRaises(ViewChanged):
                later_page(self.reader, context, GalleryQuery(state="new"), first.token,
                           self.incarnation, 1, 1)
            with self.assertRaises(ViewChanged):
                rank_for_asset(self.reader, context, GalleryQuery(), first.token,
                               self.incarnation, 2, "asset-0")
        self.writer.execute("UPDATE assets SET favorite=0 WHERE asset_id='asset-0'")
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            self.assertGreater(context.data_version, first.token.data_version)
            with self.assertRaises(ViewChanged):
                rank_for_asset(self.reader, context, GalleryQuery(), first.token,
                               self.incarnation, 1, "asset-0")
        replacement = Path(self.temp.name) / "replacement.sqlite3"
        initialize(replacement)
        if os.name == "nt":
            # Windows cannot replace a database while these fixture handles
            # are open.  Unix keeps its live-reader replacement coverage.
            self.reader.close()
            self.writer.close()
        os.replace(replacement, self.path)
        if os.name == "nt":
            self.writer = sqlite3.connect(self.path)
            self.writer.execute("PRAGMA foreign_keys=ON")
            self.writer.row_factory = sqlite3.Row
            self.reader = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            self.reader.row_factory = sqlite3.Row
            self.reader.execute("PRAGMA busy_timeout=50")
        with snapshot(self.reader, self.path) as context:
            self.assertNotEqual(context.file_identity, first.token.file_identity)
            with self.assertRaises(ViewChanged):
                rank_for_asset(self.reader, context, GalleryQuery(), first.token,
                               self.incarnation, 1, "asset-0")

    def test_oversized_stored_text_and_detail_are_non_targetable(self):
        huge = "/gallery/" + "x" * 500_000
        self.writer.execute(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,?,?,?)", ("huge-path", huge, "image/png", "huge-digest", 0))
        self.writer.execute(
            "INSERT INTO provenance(provenance_id,asset_id,source_kind,details_json) "
            "VALUES(?,?,?,?)", ("huge-prov", "asset-0", "generated", "x" * 500_000))
        self.writer.execute(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
            "VALUES(?,?,?,?,?)", ("nul-path", "/gallery/a\x00b.png", "image/png", "nul-digest", 0))
        self.writer.commit()
        first = self._first()
        overflow_rows = [row for row in first.rows if row["overflow"]]
        self.assertEqual(len(overflow_rows), 2)
        self.assertTrue(all(row["current_path"] == OVERFLOW_TEXT and not row["targetable"]
                            for row in overflow_rows))
        self.assertLess(len(str(first.rows).encode("utf-8")), 2 * 1024 * 1024)
        with snapshot(self.reader, self.path) as context:
            detail = detail_for_asset(self.reader, context, GalleryQuery(), first.token,
                                      self.incarnation, 1, "asset-0", first.rows[0]["revision"])
        self.assertTrue(detail.incomplete)
        self.assertEqual(detail.value["provenance"][0]["details_json"], OVERFLOW_TEXT)
        self.assertLess(len(str(detail.value).encode("utf-8")), 65_536)

    def test_alias_canonical_keyset_entity_category_and_source_only(self):
        self.writer.execute(
            "INSERT INTO tag_aliases(tag_id,alias,normalized_alias) VALUES(?,?,?)",
            ("tag-root", "Amazing Sky", "amazing sky"))
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            alias = lookup_taxonomy(self.reader, context, LookupKind.TAG, "  BLUE   sky  ")
            two_aliases = lookup_taxonomy(self.reader, context, LookupKind.TAG, "A")
            same_name = lookup_taxonomy(self.reader, context, LookupKind.ENTITY, "Rob")
            bird = lookup_taxonomy(self.reader, context, LookupKind.ENTITY, "Bird",
                                   entity_type="Character")
        self.assertEqual([row["id"] for row in alias.rows], ["tag-root"])
        self.assertEqual([row["id"] for row in two_aliases.rows], ["tag-root"])
        self.assertEqual({(row["id"], row["entity_type"]) for row in same_name.rows},
                         {("entity-character", "Character"), ("entity-artist", "Artist")})
        self.assertEqual([row["id"] for row in bird.rows], ["entity-character"])
        self.writer.execute("INSERT INTO tags(tag_id,name,normalized_name) VALUES(?,?,?)",
                            ("marker-tag", OVERFLOW_TEXT, OVERFLOW_TEXT.casefold()))
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            marker = lookup_taxonomy(self.reader, context, LookupKind.TAG,
                                     "[unavailable")
        self.assertEqual([row["id"] for row in marker.rows], ["marker-tag"])
        self.assertTrue(marker.rows[0]["selectable"])
        self.assertEqual(normalize_lookup_text("  RO\tBIN  "), "ro bin")
        with self.assertRaises(ValueError):
            normalize_lookup_text("x" * 129)
        with self.assertRaises(ValueError):
            normalize_lookup_text("bad\x00name")
        for number in range(70):
            self.writer.execute("INSERT INTO tags(tag_id,name,normalized_name) VALUES(?,?,?)",
                                (f"bulk-{number:03d}", f"Bulk {number:03d}",
                                 f"bulk {number:03d}"))
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            page1 = lookup_taxonomy(self.reader, context, LookupKind.TAG, "Bulk")
            page2 = lookup_taxonomy(self.reader, context, LookupKind.TAG, "Bulk",
                                    cursor=page1.next_cursor)
        self.assertEqual((len(page1.rows), len(page2.rows)), (64, 6))
        self.assertEqual(len({row["id"] for row in (*page1.rows, *page2.rows)}), 70)
        def deny_source_entries(action, arg1, _arg2, _database, _trigger):
            if action == sqlite3.SQLITE_READ and arg1 == "source_entries":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.reader.set_authorizer(deny_source_entries)
        try:
            with snapshot(self.reader, self.path) as context:
                sources = lookup_sources(self.reader, context, "Pri")
        finally:
            self.reader.set_authorizer(None)
        self.assertEqual([row["id"] for row in sources.rows], ["source-1"])

    def test_source_hints_span_page_boundary_without_changing_prefix_or_cursor(self):
        roots = [(f"item-{i:03}", f"Art {i:03}", f"/generated/folder-{i}") for i in range(63)]
        roots.extend([("item-063", "Art Exports", "/generated/local/Exports"),
                      ("item-064", "Art Exports", r"Z:\generated\share\Exports")])
        self.writer.executemany(
            "INSERT INTO sources(source_id,name,root_path,existing_file_policy) "
            "VALUES(?,?,?,'inbox')", roots)
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            first = lookup_sources(self.reader, context, "Art")
            self.assertEqual(first.next_cursor, ("Art Exports", "item-063"))
            second = lookup_sources(self.reader, context, "Art", first.next_cursor)
            self.assertFalse(lookup_sources(self.reader, context, "local").rows)
        self.assertIsNone(second.next_cursor)
        self.assertEqual([row["id"] for row in (*first.rows, *second.rows)],
                         [row[0] for row in roots])
        self.assertFalse(first.rows[0].get("location_hint"))
        for row, parent in ((first.rows[-1], "local"), (second.rows[0], "share")):
            self.assertEqual(row["name"], "Art Exports")
            self.assertIn(parent, row["location_hint"])
            self.assertNotIn("generated", str(row))
            self.assertTrue(row["selectable"])

    def test_source_hints_are_bounded_and_optional_even_for_unusable_locations(self):
        paths = ["/generated/local/Exports", "/other/local/Exports",
                 "/generated/" + "x" * 500 + "/Exports",
                 "/generated/" + "y" * 5000 + "/Exports",
                 "/generated/a\0b/Exports", "/generated/a\n\u202eb/Exports"]
        self.writer.executemany(
            "INSERT INTO sources(source_id,name,root_path,existing_file_policy) "
            "VALUES(?,'Exports',?,'inbox')",
            ((f"item-{i:03}", path) for i, path in enumerate(paths)))
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            page = lookup_sources(self.reader, context, "Exports")
        self.assertFalse(page.incomplete)
        hints = [row["location_hint"] for row in page.rows]
        self.assertEqual(len(set(hints)), len(paths))
        for row, hint in zip(page.rows, hints):
            self.assertTrue(row["selectable"])
            self.assertLessEqual(len(hint), 64)
            self.assertTrue(hint.isprintable())
            self.assertNotIn("generated", str(row))
            self.assertNotIn(OVERFLOW_TEXT, hint)

    def test_unusable_source_ids_cannot_break_neighboring_hints(self):
        self.writer.executemany(
            "INSERT INTO sources(source_id,name,root_path,existing_file_policy) "
            "VALUES(?,'Exports',?,'inbox')",
            ((identifier, f"/generated/place-{i}/Exports")
             for i, identifier in enumerate((None, "", "a\nb", "valid"))))
        self.writer.commit()
        with snapshot(self.reader, self.path) as context:
            page = lookup_sources(self.reader, context, "Exports")
        self.assertTrue(page.incomplete)
        self.assertEqual([row["id"] for row in page.rows if row["selectable"]], ["valid"])
        self.assertIn("place-3", page.rows[-1]["location_hint"])
        self.assertFalse(any(row.get("location_hint") for row in page.rows[:-1]))

    def test_context_cancel_and_deadline_refuse(self):
        with snapshot(self.reader, self.path) as context:
            context.cancel.set()
            with self.assertRaisesRegex(RuntimeError, "cancellation"):
                count_first_page(self.reader, context, GalleryQuery(), 1, self.incarnation)
        with snapshot(self.reader, self.path, seconds=-1) as context:
            with self.assertRaises(TimeoutError):
                count_first_page(self.reader, context, GalleryQuery(), 1, self.incarnation)

    def test_hundred_thousand_rows_only_project_requested_page(self):
        rows = ((f"mass-{number:06d}", f"/mass/{number:06d}.png", "image/png",
                 "mass-digest", 0, "2026-01-04") for number in range(100_000))
        self.writer.executemany(
            "INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size,discovered_at) "
            "VALUES(?,?,?,?,?,?)", rows)
        self.writer.commit()
        # This fixture checks deep-page correctness, not a two-second latency budget.
        # The separate deadline test keeps the bounded-read refusal contract.
        with snapshot(self.reader, self.path, seconds=20) as context:
            first = count_first_page(self.reader, context, GalleryQuery(),
                                     1, self.incarnation)
        self.assertEqual(first.token.count, 100_004)
        self.assertEqual(len(first.rows), PAGE_SIZE)
        self.assertEqual(first.rows[0]["asset_id"], "asset-0")
        with snapshot(self.reader, self.path, seconds=20) as context:
            page = later_page(self.reader, context, GalleryQuery(), first.token,
                              self.incarnation, 1, 390)
        self.assertEqual(len(page.rows), 164)
        self.assertEqual(page.rows[0]["asset_id"], "mass-099836")


class JournalSnapshotTests(unittest.TestCase):
    def test_wal_and_rollback_snapshots_keep_count_and_first_page_together(self):
        for mode in ("delete", "wal"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(
                prefix="gallery-journal-generated-") as directory:
                path = Path(directory) / "catalog.sqlite3"
                initialize(path)
                writer = sqlite3.connect(path, check_same_thread=False)
                reader = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                reader.row_factory = sqlite3.Row
                try:
                    self.assertEqual(writer.execute(f"PRAGMA journal_mode={mode}").fetchone()[0], mode)
                    writer.execute("INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
                                   "VALUES('before','/before.png','image/png','digest',0)")
                    writer.commit()
                    with snapshot(reader, path) as context:
                        completed = threading.Event()
                        def append_asset():
                            writer.execute("INSERT INTO assets(asset_id,current_path,media_type,sha256,byte_size) "
                                           "VALUES('after','/after.png','image/png','digest',0)")
                            writer.commit()
                            completed.set()
                        thread = threading.Thread(target=append_asset)
                        thread.start()
                        if mode == "wal":
                            self.assertTrue(completed.wait(1))
                        else:
                            self.assertFalse(completed.wait(.05))
                        first = count_first_page(reader, context, GalleryQuery(), 1, "reader-1")
                        self.assertEqual(first.token.count, 1)
                        self.assertEqual([row["asset_id"] for row in first.rows], ["before"])
                    thread.join(timeout=2)
                    self.assertFalse(thread.is_alive())
                    with snapshot(reader, path) as context:
                        self.assertGreater(context.data_version, first.token.data_version)
                        with self.assertRaises(ViewChanged):
                            rank_for_asset(reader, context, GalleryQuery(), first.token,
                                           "reader-1", 1, "before")
                finally:
                    reader.close()
                    writer.close()


if __name__ == "__main__":
    unittest.main()
