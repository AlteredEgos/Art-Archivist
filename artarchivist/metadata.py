"""Explicit local tags/entities. Identity and assignments never depend on paths."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
import json
import sqlite3
import unicodedata
import uuid

from .catalog import connect, library_identity
from .curation import MAX_BATCH_TARGETS

if TYPE_CHECKING:
    from .gallery_query import CharacterAssignmentPreview


ENTITY_TYPES = ("Character", "Artist", "Project", "Location", "Client", "Franchise")


def _name(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Metadata name must be text")
    if any(unicodedata.category(char) == "Cc" and not char.isspace() for char in value):
        raise ValueError("Metadata name contains a control character")
    display = " ".join(unicodedata.normalize("NFC", value).split())
    if not display:
        raise ValueError("Metadata name must not be empty")
    return display, unicodedata.normalize("NFC", display.casefold())


def _entity_type(value: str) -> str:
    if value not in ENTITY_TYPES:
        raise ValueError("Unknown entity type")
    return value


@contextmanager
def _transaction(database: Path, *, write=False):
    with connect(database) as db:
        # Reserve writes before name/hierarchy validation, and keep reads of
        # records+aliases on one snapshot. No pragmas/durability settings change.
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield db
        except sqlite3.IntegrityError as exc:
            raise ValueError("Metadata name, hierarchy or reference constraint failed") from exc


def _record(db, kind: str, record_id: str) -> dict:
    table, key = ("tags", "tag_id") if kind == "tag" else ("entities", "entity_id")
    row = db.execute(f"SELECT * FROM {table} WHERE {key}=?", (record_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown {kind}")
    fields = ("tag_id", "name", "parent_id") if kind == "tag" else ("entity_id", "entity_type", "name")
    result = {field: row[field] for field in fields}
    result["aliases"] = [item[0] for item in db.execute(
        f"SELECT alias FROM {kind}_aliases WHERE {key}=? ORDER BY normalized_alias", (record_id,))]
    return result


def _records(db, kind: str, *, asset_id=None, entity_type=None) -> list[dict]:
    table, key = ("tags", "tag_id") if kind == "tag" else ("entities", "entity_id")
    clauses, values = [], []
    if asset_id is not None:
        assignments = "asset_tags" if kind == "tag" else "asset_entities"
        clauses.append(f"{key} IN (SELECT {key} FROM {assignments} WHERE asset_id=?)")
        values.append(asset_id)
    if entity_type is not None:
        clauses.append("entity_type=?")
        values.append(entity_type)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    order = "normalized_name," + key if kind == "tag" else "entity_type,normalized_name," + key
    rows = db.execute(f"SELECT * FROM {table}{where} ORDER BY {order}", values).fetchall()
    aliases = {}
    # Two batched queries keep listing independent of the number of records.
    for row in db.execute(f"SELECT {key},alias FROM {kind}_aliases ORDER BY normalized_alias"):
        aliases.setdefault(row[key], []).append(row["alias"])
    fields = ("tag_id", "name", "parent_id") if kind == "tag" else ("entity_id", "entity_type", "name")
    return [{**{field: row[field] for field in fields}, "aliases": aliases.get(row[key], [])}
            for row in rows]


def _asset_metadata(db, asset_id: str) -> dict:
    if db.execute("SELECT 1 FROM assets WHERE asset_id=?", (asset_id,)).fetchone() is None:
        raise ValueError("Unknown asset")
    return {"asset_id": asset_id, "tags": _records(db, "tag", asset_id=asset_id),
            "entities": _records(db, "entity", asset_id=asset_id)}


def create_tag(database: Path, name: str, *, parent_id: str | None = None) -> dict:
    display, normalized = _name(name)
    record_id = str(uuid.uuid4())
    with _transaction(database, write=True) as db:
        if parent_id is not None:
            _record(db, "tag", parent_id)
        db.execute("INSERT INTO tags(tag_id,name,normalized_name,parent_id) VALUES(?,?,?,?)",
                   (record_id, display, normalized, parent_id))
        return _record(db, "tag", record_id)


def get_tag(database: Path, tag_id: str) -> dict:
    with _transaction(database) as db:
        return _record(db, "tag", tag_id)


def rename_tag(database: Path, tag_id: str, name: str) -> dict:
    display, normalized = _name(name)
    with _transaction(database, write=True) as db:
        _record(db, "tag", tag_id)
        db.execute("UPDATE tags SET name=?,normalized_name=? WHERE tag_id=?",
                   (display, normalized, tag_id))
        return _record(db, "tag", tag_id)


def list_tags(database: Path) -> list[dict]:
    with _transaction(database) as db:
        return _records(db, "tag")


def set_tag_parent(database: Path, tag_id: str, parent_id: str | None) -> dict:
    with _transaction(database, write=True) as db:
        _record(db, "tag", tag_id)
        if parent_id is not None:
            _record(db, "tag", parent_id)
        # A schema trigger enforces descendant cycles as well as API callers.
        db.execute("UPDATE tags SET parent_id=? WHERE tag_id=?", (parent_id, tag_id))
        return _record(db, "tag", tag_id)


def _edit_alias(database: Path, kind: str, record_id: str, alias: str, *, remove=False) -> dict:
    display, normalized = _name(alias)
    key = "tag_id" if kind == "tag" else "entity_id"
    with _transaction(database, write=True) as db:
        record = _record(db, kind, record_id)
        if remove:
            db.execute(f"DELETE FROM {kind}_aliases WHERE {key}=? AND normalized_alias=?",
                       (record_id, normalized))
        else:
            if kind == "tag":
                previous = db.execute("SELECT tag_id FROM tag_aliases WHERE normalized_alias=?",
                                      (normalized,)).fetchone()
            else:
                previous = db.execute("SELECT entity_id FROM entity_aliases "
                                      "WHERE entity_type=? AND normalized_alias=?",
                                      (record["entity_type"], normalized)).fetchone()
            if previous is not None:
                if previous[0] != record_id:
                    raise ValueError("Alias already names another record")
                return record
            if kind == "tag":
                db.execute("INSERT INTO tag_aliases(tag_id,alias,normalized_alias) VALUES(?,?,?)",
                           (record_id, display, normalized))
            else:
                db.execute("INSERT INTO entity_aliases(entity_id,entity_type,alias,normalized_alias) "
                           "VALUES(?,?,?,?)", (record_id, record["entity_type"], display, normalized))
        return _record(db, kind, record_id)


def add_tag_alias(database: Path, tag_id: str, alias: str) -> dict:
    return _edit_alias(database, "tag", tag_id, alias)


def remove_tag_alias(database: Path, tag_id: str, alias: str) -> dict:
    return _edit_alias(database, "tag", tag_id, alias, remove=True)


def create_entity(database: Path, entity_type: str, name: str) -> dict:
    entity_type = _entity_type(entity_type)
    display, normalized = _name(name)
    record_id = str(uuid.uuid4())
    with _transaction(database, write=True) as db:
        db.execute("INSERT INTO entities(entity_id,entity_type,name,normalized_name) VALUES(?,?,?,?)",
                   (record_id, entity_type, display, normalized))
        return _record(db, "entity", record_id)


def get_entity(database: Path, entity_id: str) -> dict:
    with _transaction(database) as db:
        return _record(db, "entity", entity_id)


def rename_entity(database: Path, entity_id: str, name: str) -> dict:
    display, normalized = _name(name)
    with _transaction(database, write=True) as db:
        _record(db, "entity", entity_id)
        db.execute("UPDATE entities SET name=?,normalized_name=? WHERE entity_id=?",
                   (display, normalized, entity_id))
        return _record(db, "entity", entity_id)


def list_entities(database: Path, *, entity_type: str | None = None) -> list[dict]:
    if entity_type is not None:
        _entity_type(entity_type)
    with _transaction(database) as db:
        return _records(db, "entity", entity_type=entity_type)


def add_entity_alias(database: Path, entity_id: str, alias: str) -> dict:
    return _edit_alias(database, "entity", entity_id, alias)


def remove_entity_alias(database: Path, entity_id: str, alias: str) -> dict:
    return _edit_alias(database, "entity", entity_id, alias, remove=True)


def _assignment(database: Path, asset_id: str, kind: str, record_id: str, *, remove=False) -> dict:
    table, key = ("asset_tags", "tag_id") if kind == "tag" else ("asset_entities", "entity_id")
    with _transaction(database, write=True) as db:
        _record(db, kind, record_id)
        if db.execute("SELECT 1 FROM assets WHERE asset_id=?", (asset_id,)).fetchone() is None:
            raise ValueError("Unknown asset")
        if remove:
            db.execute(f"DELETE FROM {table} WHERE asset_id=? AND {key}=?", (asset_id, record_id))
        else:
            db.execute(f"INSERT INTO {table}(asset_id,{key}) VALUES(?,?) "
                       f"ON CONFLICT(asset_id,{key}) DO NOTHING", (asset_id, record_id))
        return _asset_metadata(db, asset_id)


def assign_tag(database: Path, asset_id: str, tag_id: str) -> dict:
    return _assignment(database, asset_id, "tag", tag_id)


def unassign_tag(database: Path, asset_id: str, tag_id: str) -> dict:
    return _assignment(database, asset_id, "tag", tag_id, remove=True)


def assign_entity(database: Path, asset_id: str, entity_id: str) -> dict:
    return _assignment(database, asset_id, "entity", entity_id)


def unassign_entity(database: Path, asset_id: str, entity_id: str) -> dict:
    return _assignment(database, asset_id, "entity", entity_id, remove=True)


def get_asset_metadata(database: Path, asset_id: str) -> dict:
    with _transaction(database) as db:
        return _asset_metadata(db, asset_id)


def find_tag(database: Path, name: str) -> dict | None:
    _, normalized = _name(name)
    with _transaction(database) as db:
        row = db.execute("SELECT tag_id FROM tags WHERE normalized_name=? "
                         "UNION SELECT tag_id FROM tag_aliases WHERE normalized_alias=?",
                         (normalized, normalized)).fetchone()
        return _record(db, "tag", row[0]) if row is not None else None


def find_entity(database: Path, entity_type: str, name: str) -> dict | None:
    entity_type = _entity_type(entity_type)
    _, normalized = _name(name)
    with _transaction(database) as db:
        row = db.execute("SELECT entity_id FROM entities WHERE entity_type=? AND normalized_name=? "
                         "UNION SELECT entity_id FROM entity_aliases "
                         "WHERE entity_type=? AND normalized_alias=?",
                         (entity_type, normalized, entity_type, normalized)).fetchone()
        return _record(db, "entity", row[0]) if row is not None else None


# A name-only preview, not a portable export/sidecar schema.
NAME_PREVIEW_FIELDS = (("tags", "Tag names"),) + tuple(
    (kind, f"{kind} names") for kind in ENTITY_TYPES)


def preview_metadata_names(asset_metadata: dict, included_fields=()) -> dict:
    """Project explicit fields from an already-read snapshot; perform no I/O.

    IDs, aliases, hierarchy and all other metadata are deliberately excluded.
    Label text itself can be sensitive, so the default projection is empty.
    """
    allowed = {key for key, _ in NAME_PREVIEW_FIELDS}
    if (not isinstance(included_fields, (tuple, list))
            or any(type(key) is not str or key not in allowed for key in included_fields)
            or len(set(included_fields)) != len(included_fields)):
        raise ValueError("Choose only the available name fields, once each")
    if not isinstance(asset_metadata, dict):
        raise ValueError("Name preview requires a captured metadata snapshot")
    tags, entities = asset_metadata.get("tags"), asset_metadata.get("entities")
    if not isinstance(tags, list) or not isinstance(entities, list):
        raise ValueError("Name preview requires a captured metadata snapshot")
    if len(tags) + len(entities) > 256:
        raise ValueError("Name preview is limited to 256 assigned tags and entities")
    names = {key: [] for key, _ in NAME_PREVIEW_FIELDS}
    for record in tags:
        if not isinstance(record, dict) or type(record.get("name")) is not str:
            raise ValueError("Invalid captured tag name")
        names["tags"].append(record["name"])
    for record in entities:
        if (not isinstance(record, dict) or record.get("entity_type") not in ENTITY_TYPES
                or type(record.get("name")) is not str):
            raise ValueError("Invalid captured entity name")
        names[record["entity_type"]].append(record["name"])
    # Bound the captured names even when they are currently omitted.
    if len(json.dumps(names, ensure_ascii=False).encode("utf-8")) > 65536:
        raise ValueError("Name preview exceeds the 64 KiB text limit")
    return {key: list(names[key]) for key, _ in NAME_PREVIEW_FIELDS if key in included_fields}


class CharacterBatchConflict(ValueError):
    """A captured preview or inspected undo group is no longer current."""


def _batch_id(value: str) -> str:
    if type(value) is not str or len(value) != 36 or str(uuid.UUID(value, version=4)) != value:
        raise ValueError("Character batch ID must be canonical UUID4 text")
    return value


def _file_identity(database: Path) -> tuple[int, int]:
    info = Path(database).stat()
    return info.st_dev, info.st_ino


@contextmanager
def _batch_transaction(database: Path, *, write=False):
    # A copy can have the same library UUID, asset IDs, revisions and receipts.
    # Never carry a preview or inspected undo across a file replacement.
    identity = _file_identity(database)
    with _transaction(database, write=write) as db:
        if _file_identity(database) != identity:
            raise CharacterBatchConflict("Catalog file changed while opening")
        yield db, identity
        if _file_identity(database) != identity:
            raise CharacterBatchConflict("Catalog file changed during Character operation")


def apply_character_batch(database: Path, plan: CharacterAssignmentPreview, batch_id: str) -> dict:
    """Add only missing Character links. The caller retains a unique receipt ID."""
    # The gallery reader imports this module's entity vocabulary.
    from .gallery_query import recheck_character_assignment

    _batch_id(batch_id)
    with _batch_transaction(database, write=True) as (db, identity):
        if db.execute("SELECT 1 FROM character_batches WHERE batch_id=?", (batch_id,)).fetchone():
            raise CharacterBatchConflict("Character batch ID already recorded. Inspect its history.")
        try:
            current = recheck_character_assignment(db, plan, identity)
        except ValueError as exc:
            raise CharacterBatchConflict("Character preview changed or invalid. Preview again.") from exc
        count, changed = len(current.effects), current.changed_count
        if not changed:
            return {"changed": False, "batch_id": None, "target_count": count, "changed_count": 0}

        db.execute("INSERT INTO character_batches(batch_id,character_id,character_name,"
                   "target_count,changed_count) VALUES(?,?,?,?,?)",
                   (batch_id, current.character_id, current.character_name, count, changed))
        db.executemany(
            "INSERT INTO character_batch_items(batch_id,asset_id,position,captured_path,"
            "was_assigned,before_revision,expected_revision) VALUES(?,?,?,?,?,?,?)",
            ((batch_id, effect.target.asset_id, index, effect.path, int(effect.already_assigned),
              effect.target.revision, effect.target.revision + int(not effect.already_assigned))
             for index, effect in enumerate(current.effects)))
        added = db.execute(
            "INSERT INTO asset_entities(asset_id,entity_id) "
            "SELECT asset_id,? FROM character_batch_items WHERE batch_id=? AND was_assigned=0 "
            "ORDER BY position", (current.character_id, batch_id))
        if added.rowcount != changed or not _character_batch(db, batch_id, identity)["eligible"]:
            raise CharacterBatchConflict("Character assignments or resulting revisions incomplete")
        return {"changed": True, "batch_id": batch_id, "target_count": count, "changed_count": changed}


def _history_text(field: str, cap: int) -> str:
    # Bound even damaged local history before transferring text out of SQLite.
    return (f"CASE WHEN typeof({field})='text' AND length({field}) BETWEEN 1 AND {cap} "
            f"AND instr({field},char(0))=0 THEN {field} END")


_HEADERS = (f"SELECT {_history_text('batch_id', 36)} AS batch_id,"
            f"{_history_text('character_id', 256)} AS character_id,"
            f"{_history_text('character_name', 256)} AS character_name,"
            f"{_history_text('recorded_at', 64)} AS recorded_at,"
            "target_count,changed_count,undone FROM character_batches ")


def _header(row) -> dict:
    if row is None:
        raise ValueError("Unknown Character batch")
    if (None in tuple(row) or any(type(row[k]) is not int for k in ("target_count", "changed_count", "undone"))
            or not 1 <= row["changed_count"] <= row["target_count"] <= MAX_BATCH_TARGETS
            or row["undone"] not in (0, 1)):
        raise ValueError("Character history is incomplete or oversized")
    _batch_id(row["batch_id"])
    return dict(row)


def list_character_batches(database: Path, *, limit: int = 50) -> list[dict]:
    """Newest groups first, independent of gallery filters and selection."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("History limit must be an integer from 1 to 100")
    with _transaction(database) as db:
        return [_header(row) for row in db.execute(
            _HEADERS + "ORDER BY recorded_at DESC,rowid DESC LIMIT ?", (limit,))]


def _character_batch(db, batch_id, identity):
    header = _header(db.execute(_HEADERS + "WHERE batch_id=?", (batch_id,)).fetchone())
    candidate = db.execute(
        "SELECT 1 FROM entities WHERE entity_id=? AND entity_type='Character' AND name=?",
        (header["character_id"], header["character_name"])).fetchone()
    rows = db.execute(
        f"SELECT i.batch_id,{_history_text('i.asset_id', 256)} AS asset_id,i.position,"
        f"{_history_text('i.captured_path', 1024)} AS captured_path,i.was_assigned,"
        "i.before_revision,i.expected_revision,a.revision AS current_revision,"
        "(a.current_path=i.captured_path AND a.revision=i.expected_revision "
        "AND ae.entity_id IS NOT NULL) AS eligible "
        "FROM character_batch_items i LEFT JOIN assets a ON a.asset_id=i.asset_id "
        "LEFT JOIN asset_entities ae ON ae.asset_id=i.asset_id AND ae.entity_id=? "
        "WHERE i.batch_id=? ORDER BY i.position LIMIT ?",
        (header["character_id"], batch_id, MAX_BATCH_TARGETS + 1))
    members = []
    for index, row in enumerate(rows):
        if (any(type(row[k]) is not int for k in ("position", "was_assigned", "before_revision", "expected_revision"))
                or row["position"] != index or not row["asset_id"] or not row["captured_path"]
                or row["was_assigned"] not in (0, 1) or row["before_revision"] < 0
                or row["expected_revision"] != row["before_revision"] + 1 - row["was_assigned"]):
            raise ValueError("Invalid Character history member")
        members.append({**dict(row), "eligible": bool(row["eligible"] and candidate)})
    if (len(members) != header["target_count"]
            or len({m["asset_id"] for m in members}) != len(members)
            or sum(not m["was_assigned"] for m in members) != header["changed_count"]):
        raise ValueError("Character group journal is incomplete")
    eligible = not header["undone"] and all(m["eligible"] for m in members)
    return {**header, "members": members, "eligible": eligible,
            "library_id": library_identity(db), "file_identity": identity}


def get_character_batch(database: Path, batch_id: str) -> dict:
    """Inspect the entire captured group, including originally unchanged members."""
    with _batch_transaction(database) as (db, identity):
        return _character_batch(db, _batch_id(batch_id), identity)


def undo_character_batch(database: Path, batch_id: str, expected: dict) -> dict:
    """Undo the exact displayed group once, preserving every preexisting link."""
    with _batch_transaction(database, write=True) as (db, identity):
        batch = _character_batch(db, _batch_id(batch_id), identity)
        if not batch["eligible"] or type(expected) is not dict or batch != expected:
            raise CharacterBatchConflict("Undo refused. Group already undone or inspected state changed.")
        removed = db.execute(
            "DELETE FROM asset_entities WHERE entity_id=? AND asset_id IN "
            "(SELECT asset_id FROM character_batch_items WHERE batch_id=? AND was_assigned=0)",
            (batch["character_id"], batch_id))
        marked = db.execute("UPDATE character_batches SET undone=1 WHERE batch_id=? AND undone=0",
                            (batch_id,))
        # Check the trigger-driven revision advance on each deletion. No-op
        # members must still have the original link and identical revision.
        verified = db.execute(
            "SELECT COUNT(*) FROM character_batch_items i JOIN assets a ON a.asset_id=i.asset_id "
            "LEFT JOIN asset_entities ae ON ae.asset_id=i.asset_id AND ae.entity_id=? "
            "WHERE i.batch_id=? AND a.revision=i.expected_revision+(1-i.was_assigned) "
            "AND (ae.entity_id IS NOT NULL)=i.was_assigned", (batch["character_id"], batch_id)).fetchone()[0]
        if (removed.rowcount != batch["changed_count"] or marked.rowcount != 1
                or verified != batch["target_count"]):
            raise CharacterBatchConflict("Character undo or resulting revisions incomplete")
        return {"changed": True, "batch_id": batch_id, "target_count": batch["target_count"],
                "changed_count": batch["changed_count"]}
