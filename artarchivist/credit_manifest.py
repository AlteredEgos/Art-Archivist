"""Private, metadata-only credit interchange. No file publication or catalog import."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3

from .admission import admission_session
from .catalog import (SCHEMA_VERSION, _validate_catalog_schema, require_current_catalog,
                      validate_library_id)
from .metadata import ENTITY_TYPES, _name


MAX_BYTES = 4 * 1024 * 1024
MAX_RECORDS = 25_000  # Assets, entities, aliases and assignments combined.
_FORMAT = "artarchivist.credits"
_OMISSIONS = (
    "media, filenames, paths and fingerprints",
    "sources, provenance and relationships",
    "tags and entity types other than Character and Artist",
    "ratings, favorites and workflow state",
    "collections and ordering",
    "history, undo, rules, models and settings",
)


class ManifestError(ValueError):
    """Public refusal category only. Never interpolate private field values."""


@dataclass
class CreditMap:
    library_id: str
    entities: dict[str, dict]
    credits: dict[str, tuple[str, ...]]

    def report(self):
        return {
            "assets": len(self.credits), "entities": len(self.entities),
            "credits": sum(map(len, self.credits.values())),
            "unresolved_media": len(self.credits), "omissions": _OMISSIONS,
            "conflicts": 0,
        }


def _encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def _digest(payload):
    return hashlib.sha256(_encode(payload)).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError("Duplicate JSON field")
        result[key] = value
    return result


def _fields(record, *fields):
    if not isinstance(record, dict) or record.keys() != set(fields):
        raise ManifestError("Missing or unsupported fields")


def _array(value):
    if not isinstance(value, list):
        raise ManifestError("Expected a list")
    return value


def _id(value):
    # Legacy catalog IDs need not be UUIDs. Refuse unsupported IDs, never rekey.
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value):
        raise ManifestError("Unsupported record ID")
    return value


def _label(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ManifestError("Unsupported credit label")
    try:
        value.encode("utf-8")
        display, key = _name(value)
    except ValueError:
        raise ManifestError("Invalid credit label") from None
    if value != display:
        raise ManifestError("Noncanonical credit label")
    return key


def _rebuild(payload):
    _fields(payload, "format", "version", "catalog_schema", "library_id", "omissions",
            "entities", "assets")
    if (payload["format"] != _FORMAT or type(payload["version"]) is not int
            or payload["version"] != 1 or type(payload["catalog_schema"]) is not int
            or payload["catalog_schema"] != 8 or payload["omissions"] != list(_OMISSIONS)):
        raise ManifestError("Unsupported credit format, schema or omissions")
    try:
        library_id = validate_library_id(payload["library_id"])
    except ValueError:
        raise ManifestError("Invalid library ID") from None

    entities, credits, names = {}, {}, set()
    assets = _array(payload["assets"])
    records = _array(payload["entities"])
    remaining = MAX_RECORDS - len(assets) - len(records)
    if remaining < 0:
        raise ManifestError("Too many credit records")
    for entity in records:
        _fields(entity, "entity_id", "entity_type", "name", "aliases")
        key = _id(entity["entity_id"])
        kind = entity["entity_type"]
        if kind not in ("Character", "Artist"):
            raise ManifestError("Unsupported entity type")
        if key in entities:
            raise ManifestError("Conflicting entity IDs")
        aliases = _array(entity["aliases"])
        remaining -= len(aliases)
        if remaining < 0:
            raise ManifestError("Too many credit records")
        for label in [entity["name"], *aliases]:
            identity = (kind, _label(label))
            if identity in names:
                raise ManifestError("Conflicting entity names or aliases")
            names.add(identity)
        entities[key] = entity
    for asset in assets:
        _fields(asset, "asset_id", "entity_ids")
        key = _id(asset["asset_id"])
        if key in credits:
            raise ManifestError("Conflicting asset IDs")
        assignments = _array(asset["entity_ids"])
        remaining -= len(assignments)
        if remaining < 0:
            raise ManifestError("Too many credit records")
        if any(_id(item) not in entities for item in assignments):
            raise ManifestError("Unresolved entity reference")
        if len(set(assignments)) != len(assignments):
            raise ManifestError("Duplicate credit assignment")
        credits[key] = tuple(sorted(assignments))
    return CreditMap(library_id, entities, credits)


def reconstruct(data: bytes) -> CreditMap:
    """Check the entire stream and rebuild only the isolated credit map."""
    if len(data) > MAX_BYTES:
        raise ManifestError("Credit stream exceeds size limit")
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        _fields(document, "payload", "sha256")
        payload = document["payload"]
        if _digest(payload) != document["sha256"]:
            raise ManifestError("Credit digest mismatch")
        return _rebuild(payload)
    except ManifestError:
        raise
    except (ValueError, RecursionError):
        raise ManifestError("Malformed credit stream") from None


def _snapshot(db):
    db.execute("BEGIN")
    library_id = require_current_catalog(db)
    _validate_catalog_schema(db, SCHEMA_VERSION)
    # Invalid type constraints or damaged indexes can hide rows from the
    # filtered joins even when every foreign key still resolves.
    if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        raise ManifestError("Catalog integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ManifestError("Unresolved catalog reference")

    # Some SQLite builds report integrity success for invalid enum values.
    types = db.execute("SELECT DISTINCT entity_type FROM entities")
    if any(kind not in ENTITY_TYPES for kind, in types):
        raise ManifestError("Catalog entity type integrity check failed")

    remaining, budget = MAX_RECORDS, MAX_BYTES

    def rows(query):
        nonlocal remaining, budget
        for row in db.execute(query):
            remaining -= 1
            if remaining < 0:
                raise ManifestError("Too many credit records")
            if any(not isinstance(value, str) for value in row):
                raise ManifestError("Invalid catalog field")
            budget -= len(_encode(row))
            if budget < 0:
                raise ManifestError("Credit stream exceeds size limit")
            yield row

    entities = {}
    for key, kind, name, normalized in rows(
            "SELECT entity_id,entity_type,name,normalized_name FROM entities "
            "WHERE entity_type IN ('Character','Artist') ORDER BY entity_id"):
        if _label(name) != normalized:
            raise ManifestError("Inconsistent catalog name")
        entities[key] = dict(entity_id=key, entity_type=kind, name=name, aliases=[])
    for key, alias, normalized in rows(
            "SELECT entity_id,alias,normalized_alias FROM entity_aliases "
            "WHERE entity_type IN ('Character','Artist') ORDER BY entity_id,normalized_alias"):
        if _label(alias) != normalized:
            raise ManifestError("Inconsistent catalog alias")
        entities[key]["aliases"].append(alias)
    assets = {key: [] for key, in rows("SELECT asset_id FROM assets ORDER BY asset_id")}
    for asset, entity in rows(
            "SELECT a.asset_id,a.entity_id FROM asset_entities a "
            "JOIN entities e ON e.entity_id=a.entity_id "
            "WHERE e.entity_type IN ('Character','Artist') ORDER BY a.asset_id,a.entity_id"):
        assets[asset].append(entity)
    return {
        "format": _FORMAT, "version": 1, "catalog_schema": SCHEMA_VERSION,
        "library_id": library_id, "omissions": list(_OMISSIONS),
        "entities": list(entities.values()),
        "assets": [dict(asset_id=key, entity_ids=ids) for key, ids in assets.items()],
    }


def export_credits(database) -> bytes:
    """Take one admitted read snapshot. Finish validation before returning bytes."""
    with admission_session(database) as owner:
        with closing(sqlite3.connect(owner.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES)
            payload = _snapshot(db)
        owner.validate()
    _rebuild(payload)
    stream = _encode({"payload": payload, "sha256": _digest(payload)}) + b"\n"
    if len(stream) > MAX_BYTES:
        raise ManifestError("Credit stream exceeds size limit")
    return stream
