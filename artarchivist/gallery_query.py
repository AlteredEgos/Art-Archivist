"""Immutable gallery predicates and bounded, snapshot-owned catalog reads.

The caller owns one established SQLite read transaction. In the Qt path that
owner is CatalogGateway: it executes the first SELECT before creating the
ReadContext, and closes the transaction after a handler returns. This module
never opens a connection or a transaction, and never reads source media.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import json
import sqlite3
import unicodedata
from typing import Any, Callable

from .curation import MAX_BATCH_TARGETS, CapturedTarget, FavoriteFilter, RatingFilter, RatingMode
from .metadata import ENTITY_TYPES
from .catalog import library_identity, require_current_catalog, is_restored_root_review_detail


PAGE_SIZE = 256
LOOKUP_SIZE = 64
DETAIL_LIST_SIZE = 64
MAX_ROW_TEXT_BYTES = 6_144
MAX_DETAIL_BYTES = 65_536
MAX_PREVIEW_CREDITS = 1_024
MAX_PREVIEW_TEXT_BYTES = 512 * 1_024
OVERFLOW_TEXT = "[unavailable: oversized catalog text]"
REVIEW_STATES = frozenset(("new", "needs_review", "reviewed", "organized", "ignored", "error"))
MEDIA_TYPES = frozenset(("image/png", "image/jpeg", "image/gif", "image/webp"))


class GalleryOrder(str, Enum):
    LIBRARY = "library"
    MANUAL_COLLECTION = "manual_collection"
    NEWEST = "newest"
    PATH_ASC = "path_asc"
    PATH_DESC = "path_desc"
    FILENAME_ASC = "filename_asc"
    FILENAME_DESC = "filename_desc"
    RATING_HIGH = "rating_high"
    RATING_LOW = "rating_low"
    CHARACTER_ASC = "character_asc"


class LookupKind(str, Enum):
    TAG = "tag"
    ENTITY = "entity"


class CharacterFilter(Enum):
    ALL = "all"
    ASSIGNED = "assigned"
    SINGLE = "single"
    MULTIPLE = "multiple"
    UNASSIGNED = "unassigned"


class StaleFilter(ValueError):
    """A selected canonical catalog identity was deleted before Apply."""


class ViewChanged(ValueError):
    """A later operation no longer belongs to the published catalog view."""


class StaleTarget(ValueError):
    """A captured asset identity/revision is no longer in this view."""


def _optional_text(value: str | None, label: str, cap: int) -> None:
    if value is None:
        return
    if type(value) is not str or len(value) > cap:
        raise ValueError(f"{label} must be text of at most {cap} code points")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError(f"{label} contains a control character")


@dataclass(frozen=True)
class GalleryQuery:
    state: str | None = None
    source_id: str | None = None
    media_type: str | None = None
    tag_id: str | None = None
    entity_id: str | None = None
    rating: RatingFilter = RatingFilter()
    favorite: FavoriteFilter = FavoriteFilter.ALL
    path_text: str = ""
    duplicate_digest: str | None = None
    collection_id: str | None = None
    order: GalleryOrder = GalleryOrder.LIBRARY
    character: CharacterFilter = CharacterFilter.ALL
    second_entity_id: str | None = None
    metadata_text: str = ""

    def __post_init__(self) -> None:
        if self.state is not None and (type(self.state) is not str or self.state not in REVIEW_STATES):
            raise ValueError("Unknown review state")
        if self.media_type is not None and (type(self.media_type) is not str
                                            or self.media_type not in MEDIA_TYPES):
            raise ValueError("Unknown gallery media type")
        for name in ("source_id", "tag_id", "entity_id", "second_entity_id", "collection_id"):
            _optional_text(getattr(self, name), name, 256)
            if getattr(self, name) == "":
                raise ValueError(f"{name} cannot be empty")
        if self.second_entity_id is not None:
            if self.entity_id is None:
                raise ValueError("Choose the first entity before adding a second")
            if self.second_entity_id == self.entity_id:
                raise ValueError("Choose two different entities")
        _optional_text(self.duplicate_digest, "duplicate digest", 256)
        if self.duplicate_digest == "":
            raise ValueError("Duplicate digest cannot be empty")
        if type(self.rating) is not RatingFilter or type(self.favorite) is not FavoriteFilter:
            raise ValueError("Curation facets require typed filter values")
        if type(self.character) is not CharacterFilter:
            raise ValueError("Unknown character assignment filter")
        _optional_text(self.path_text, "literal path", 512)
        if type(self.path_text) is not str:
            raise ValueError("Literal path must be text")
        object.__setattr__(self, "path_text", self.path_text.strip())
        _optional_text(self.metadata_text, "Metadata text", 512)
        if type(self.metadata_text) is not str or any(
                unicodedata.category(char) == "Cs" for char in self.metadata_text):
            raise ValueError("Metadata search requires valid Unicode text")
        object.__setattr__(self, "metadata_text", self.metadata_text.strip())
        if type(self.order) is not GalleryOrder:
            raise ValueError("Unknown gallery order")
        if ((self.collection_id is not None) !=
                (self.order is GalleryOrder.MANUAL_COLLECTION)):
            raise ValueError("Gallery order must match its collection base view")

    def clear_filters(self) -> GalleryQuery:
        """Clear every facet and digest, retaining the manual collection base."""
        return GalleryQuery(collection_id=self.collection_id, order=self.order)

    def with_facets(self, **changes: Any) -> GalleryQuery:
        """Apply selected facet changes; an untouched duplicate digest persists."""
        allowed = {"state", "source_id", "media_type", "tag_id", "entity_id", "rating",
                   "second_entity_id", "favorite", "character", "path_text", "metadata_text",
                   "duplicate_digest"}
        if not set(changes) <= allowed:
            raise ValueError("Unknown or base-view gallery facet")
        return replace(self, **changes)


@dataclass(frozen=True)
class CompiledQuery:
    from_sql: str
    where_sql: str
    params: tuple[Any, ...]
    order_sql: str
    sort_sql: str
    descending: bool = False


@dataclass(frozen=True)
class ViewToken:
    reader_incarnation: str
    file_identity: tuple[int, int]
    data_version: int
    generation: int
    query: GalleryQuery
    count: int


@dataclass(frozen=True)
class GalleryPage:
    token: ViewToken
    page: int
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class GalleryFirstPage:
    token: ViewToken
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class GalleryRank:
    token: ViewToken
    asset_id: str
    row: int | None


@dataclass(frozen=True)
class GalleryDetail:
    token: ViewToken
    asset_id: str
    revision: int
    value: dict[str, Any]
    incomplete: bool
    reason: str = ""


@dataclass(frozen=True)
class CharacterAssignmentEffect:
    target: CapturedTarget
    path: str
    credits: tuple[tuple[str, str, str], ...]  # entity ID, type, display name
    already_assigned: bool


@dataclass(frozen=True)
class CharacterAssignmentPreview:
    character_id: str
    character_name: str
    effects: tuple[CharacterAssignmentEffect, ...]
    query: GalleryQuery
    library_id: str
    file_identity: tuple[int, int]

    @property
    def changed_count(self) -> int:
        return sum(not effect.already_assigned for effect in self.effects)


@dataclass(frozen=True)
class LookupPage:
    kind: str
    rows: tuple[dict[str, Any], ...]
    next_cursor: tuple[str, ...] | None
    incomplete: bool = False


def _literal_like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def compile_query(query: GalleryQuery) -> CompiledQuery:
    if type(query) is not GalleryQuery:
        raise TypeError("Expected a frozen GalleryQuery")
    clauses: list[str] = []
    params: list[Any] = []
    if query.collection_id is not None:
        from_sql = "assets JOIN collection_members AS members ON members.asset_id=assets.asset_id"
        clauses.append("members.collection_id=?")
        params.append(query.collection_id)
        sort_sql = "members.position"
    else:
        from_sql = "assets"
        sort_sql = "assets.discovered_at"
    descending = query.order in (GalleryOrder.NEWEST, GalleryOrder.PATH_DESC,
                                GalleryOrder.FILENAME_DESC)
    if query.order in (GalleryOrder.PATH_ASC, GalleryOrder.PATH_DESC):
        sort_sql = "assets.current_path COLLATE BINARY"
    elif query.order in (GalleryOrder.FILENAME_ASC, GalleryOrder.FILENAME_DESC):
        # Catalog-only basename extraction, independent of the host OS. Work
        # stays in the gateway's deadline/cancellation-bounded read snapshot.
        sort_sql = ("(WITH RECURSIVE parts(rest) AS ("
                    "SELECT replace(assets.current_path,char(92),'/') UNION ALL "
                    "SELECT substr(rest,instr(rest,'/')+1) FROM parts WHERE instr(rest,'/')>0) "
                    "SELECT rest FROM parts WHERE instr(rest,'/')=0) COLLATE BINARY")
    elif query.order is GalleryOrder.RATING_HIGH:
        # Both rating modes put unrated last. Negation keeps rank comparisons
        # and paging on a non-null ascending key with UUID ties.
        sort_sql = "COALESCE(-assets.rating,1)"
    elif query.order is GalleryOrder.RATING_LOW:
        sort_sql = "COALESCE(assets.rating,6)"
    elif query.order is GalleryOrder.CHARACTER_ASC:
        # Start with this asset's assignments, even when the catalog has many
        # characters. A prefix puts unassigned assets last with a non-null key
        # shared by page ordering and rank comparisons.
        sort_sql = ("COALESCE('0' || (SELECT MIN(e.normalized_name) "
                    "FROM asset_entities AS ae CROSS JOIN entities AS e ON e.entity_id=ae.entity_id "
                    "WHERE ae.asset_id=assets.asset_id AND e.entity_type='Character'), '1') COLLATE BINARY")
    for field, value in (("workflow_state", query.state), ("source_id", query.source_id),
                         ("media_type", query.media_type)):
        if value is not None:
            clauses.append(f"assets.{field}=?")
            params.append(value)
    if query.rating.mode is RatingMode.UNRATED:
        clauses.append("assets.rating IS NULL")
    elif query.rating.mode in (RatingMode.EXACT, RatingMode.AT_LEAST):
        clauses.append("assets.rating" + ("=?" if query.rating.mode is RatingMode.EXACT else ">=?"))
        params.append(query.rating.stars)
    if query.favorite is not FavoriteFilter.ALL:
        clauses.append("assets.favorite=?")
        params.append(int(query.favorite is FavoriteFilter.FAVORITES))
    if query.duplicate_digest is not None:
        clauses.append("assets.sha256=?")
        params.append(query.duplicate_digest)
    if query.path_text:
        clauses.append("assets.current_path LIKE ? ESCAPE '\\'")
        params.append(_literal_like(query.path_text))
    if query.metadata_text:
        # Search only direct assignments. Multiple matching names or aliases
        # must not multiply gallery rows or affect the selected sort order.
        needle = _normalize_taxonomy_text(query.metadata_text)
        clauses.append(
            "(EXISTS (SELECT 1 FROM asset_tags at CROSS JOIN tags t ON t.tag_id=at.tag_id "
            "WHERE at.asset_id=assets.asset_id AND (instr(t.normalized_name,?) OR EXISTS "
            "(SELECT 1 FROM tag_aliases ta WHERE ta.tag_id=t.tag_id AND instr(ta.normalized_alias,?)))) "
            "OR EXISTS (SELECT 1 FROM asset_entities ae CROSS JOIN entities e ON e.entity_id=ae.entity_id "
            "WHERE ae.asset_id=assets.asset_id AND (instr(e.normalized_name,?) OR EXISTS "
            "(SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=e.entity_id "
            "AND ea.entity_type=e.entity_type AND instr(ea.normalized_alias,?)))))")
        params.extend((needle,) * 4)
    if query.tag_id is not None:
        clauses.append("EXISTS (SELECT 1 FROM asset_tags AS at WHERE at.asset_id=assets.asset_id AND at.tag_id=?)")
        params.append(query.tag_id)
    for entity_id in (query.entity_id, query.second_entity_id):
        if entity_id is not None:
            clauses.append("EXISTS (SELECT 1 FROM asset_entities AS ae "
                           "WHERE ae.asset_id=assets.asset_id AND ae.entity_id=?)")
            params.append(entity_id)
    if query.character is not CharacterFilter.ALL:
        # Start with this asset's assignments, independent of the entity picker.
        characters = ("SELECT 1 FROM asset_entities AS ae "
                      "CROSS JOIN entities AS e ON e.entity_id=ae.entity_id "
                      "WHERE ae.asset_id=assets.asset_id AND e.entity_type='Character'")
        if query.character in (CharacterFilter.SINGLE, CharacterFilter.MULTIPLE):
            # Each (asset_id, entity_id) pair is unique. The second Character
            # distinguishes group artwork without counting every assignment.
            clauses.append(f"(SELECT COUNT(*) FROM ({characters} LIMIT 2))=?")
            params.append(1 if query.character is CharacterFilter.SINGLE else 2)
        else:
            assigned = f"EXISTS ({characters})"
            clauses.append(assigned if query.character is CharacterFilter.ASSIGNED else "NOT " + assigned)
    return CompiledQuery(from_sql, " WHERE " + " AND ".join(clauses) if clauses else "",
                         tuple(params), sort_sql + (" DESC" if descending else " ASC") +
                         ",assets.asset_id ASC", sort_sql, descending)


def _require_snapshot(db: sqlite3.Connection, context: Any) -> None:
    require_current_catalog(db)
    if not db.in_transaction:
        raise RuntimeError("Gallery query requires an established read transaction")
    if (type(context.data_version) is not int or
            type(context.file_identity) is not tuple or len(context.file_identity) != 2):
        raise TypeError("Gallery query requires gateway snapshot identity")
    context.check()


def _validate_selected(db: sqlite3.Connection, query: GalleryQuery) -> None:
    for table, column, value, label in (
        ("sources", "source_id", query.source_id, "source"),
        ("tags", "tag_id", query.tag_id, "tag"),
        ("entities", "entity_id", query.entity_id, "entity"),
        ("entities", "entity_id", query.second_entity_id, "second entity"),
        ("collections", "collection_id", query.collection_id, "collection"),
    ):
        if value is not None and db.execute(
            f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (value,),
        ).fetchone() is None:
            raise StaleFilter(f"Selected {label} no longer exists; choose it again")


_TEXT_FIELDS = (
    ("asset_id", "assets.asset_id", 256, 1_024),
    ("current_path", "assets.current_path", 1_024, 4_096),
    ("media_type", "assets.media_type", 256, 1_024),
    ("sha256", "assets.sha256", 256, 1_024),
    ("workflow_state", "assets.workflow_state", 256, 1_024),
    ("discovered_at", "assets.discovered_at", 256, 1_024),
    ("source_id", "assets.source_id", 256, 1_024),
    ("entry_disposition", "source_entries.disposition", 256, 1_024),
    ("entry_path", "source_entries.current_path", 1_024, 4_096),
    ("entry_source_id", "source_entries.source_id", 256, 1_024),
    ("source_health", "sources.health", 256, 1_024),
)


def _overflow_condition() -> str:
    total = "+".join(f"COALESCE(length(CAST({expression} AS BLOB)),0)"
                     for _, expression, _, _ in _TEXT_FIELDS)
    fields = [_field_overflow(expression, points, size)
              for _, expression, points, size in _TEXT_FIELDS]
    return f"(({total})>{MAX_ROW_TEXT_BYTES} OR " + " OR ".join(fields) + ")"


def _field_overflow(expression: str, points: int, size: int) -> str:
    return (f"(COALESCE(length({expression}),0)>{points} OR "
            f"COALESCE(length(CAST({expression} AS BLOB)),0)>{size} OR "
            f"COALESCE(instr({expression},char(0)),0)>0)")


def _guarded(expression: str, *, points: int, size: int) -> str:
    return (f"CASE WHEN {expression} IS NULL THEN NULL WHEN NOT "
            f"{_field_overflow(expression, points, size)} THEN {expression} "
            f"ELSE '{OVERFLOW_TEXT}' END")


def _page_sql(compiled: CompiledQuery, *, extra: str = "") -> str:
    overflow = _overflow_condition()
    columns = [f"CASE WHEN {expression} IS NULL THEN NULL WHEN {overflow} "
               f"THEN '{OVERFLOW_TEXT}' ELSE {expression} END AS {name}"
               for name, expression, _, _ in _TEXT_FIELDS]
    columns.extend((
        "assets.byte_size", "assets.rating", "assets.favorite", "assets.revision",
        "(SELECT COUNT(*) FROM source_entries e WHERE e.asset_id=assets.asset_id) AS linked_entry_count",
        "(SELECT COUNT(*) FROM source_entries e WHERE e.asset_id=assets.asset_id "
        "AND e.source_id=assets.source_id AND e.current_path=assets.current_path "
        "AND e.disposition='indexed') AS source_relation_count",
        f"CASE WHEN {overflow} THEN 1 ELSE 0 END AS overflow",
    ))
    return ("SELECT " + ",".join(columns) + " FROM " + compiled.from_sql + " "
            "LEFT JOIN source_entries ON source_entries.asset_id=assets.asset_id "
            "AND source_entries.current_path=assets.current_path "
            "AND source_entries.source_id=assets.source_id "
            "LEFT JOIN sources ON sources.source_id=assets.source_id" +
            compiled.where_sql + extra)


def _page_rows(db: sqlite3.Connection, compiled: CompiledQuery, page: int) -> tuple[dict[str, Any], ...]:
    if type(page) is not int or page < 0:
        raise ValueError("Gallery page must be a nonnegative integer")
    sql = _page_sql(compiled, extra=f" ORDER BY {compiled.order_sql} LIMIT ? OFFSET ?")
    rows = []
    for row in db.execute(sql, (*compiled.params, PAGE_SIZE, page * PAGE_SIZE)):
        item = dict(row)
        item["targetable"] = not bool(item["overflow"])
        rows.append(item)
    return tuple(rows)


def _token(context: Any, query: GalleryQuery, generation: int,
           reader_incarnation: str, count: int) -> ViewToken:
    if type(generation) is not int or generation < 0 or type(reader_incarnation) is not str or not reader_incarnation:
        raise ValueError("Gallery token needs a generation and reader incarnation")
    return ViewToken(reader_incarnation, context.file_identity, context.data_version,
                     generation, query, count)


def count_first_page(db: sqlite3.Connection, context: Any, query: GalleryQuery,
                     generation: int, reader_incarnation: str) -> GalleryFirstPage:
    """Validate selected identities and publish count plus page zero together."""
    _require_snapshot(db, context)
    compiled = compile_query(query)
    _validate_selected(db, query)
    count = db.execute("SELECT COUNT(*) FROM " + compiled.from_sql + compiled.where_sql,
                       compiled.params).fetchone()[0]
    context.check()
    rows = _page_rows(db, compiled, 0) if count else ()
    context.check()
    return GalleryFirstPage(_token(context, query, generation, reader_incarnation, count), rows)


def _current_view(db: sqlite3.Connection, context: Any, query: GalleryQuery,
                  token: ViewToken, reader_incarnation: str,
                  generation: int) -> CompiledQuery:
    _require_snapshot(db, context)
    if (type(token) is not ViewToken or token.reader_incarnation != reader_incarnation
            or token.file_identity != context.file_identity
            or token.data_version != context.data_version or token.query != query
            or token.generation != generation):
        raise ViewChanged("Gallery view changed; reload count and first page")
    return compile_query(query)


def later_page(db: sqlite3.Connection, context: Any, query: GalleryQuery,
               token: ViewToken, reader_incarnation: str, generation: int,
               page: int) -> GalleryPage:
    compiled = _current_view(db, context, query, token, reader_incarnation, generation)
    if type(page) is not int or page < 1 or page * PAGE_SIZE >= token.count:
        raise ValueError("Gallery later page is outside the published view")
    rows = _page_rows(db, compiled, page)
    context.check()
    return GalleryPage(token, page, rows)


def rank_for_asset(db: sqlite3.Connection, context: Any, query: GalleryQuery,
                   token: ViewToken, reader_incarnation: str, generation: int,
                   asset_id: str) -> GalleryRank:
    compiled = _current_view(db, context, query, token, reader_incarnation, generation)
    _optional_text(asset_id, "asset ID", 256)
    if not asset_id:
        raise ValueError("Asset ID is required")
    where = compiled.where_sql + (" AND " if compiled.where_sql else " WHERE ")
    target = (f"SELECT {compiled.sort_sql} AS sort_key,assets.asset_id AS target_id FROM "
              + compiled.from_sql + where + "assets.asset_id=?")
    comparison = ">" if compiled.descending else "<"
    preceding = ("SELECT COUNT(*) FROM " + compiled.from_sql + where +
                 f"({compiled.sort_sql} {comparison} target.sort_key OR "
                 f"({compiled.sort_sql}=target.sort_key AND assets.asset_id<target.target_id))")
    row = db.execute(f"SELECT ({preceding}) FROM ({target}) AS target",
                     (*compiled.params, *compiled.params, asset_id)).fetchone()
    context.check()
    return GalleryRank(token, asset_id, row[0] if row is not None else None)


def _limited_rows(db: sqlite3.Connection, sql: str, params: tuple[Any, ...],
                  text_fields: tuple[tuple[str, str, int, int], ...]) -> tuple[tuple[dict[str, Any], ...], bool]:
    projections = [f"{_guarded(expr, points=points, size=size)} AS {name}"
                   for name, expr, points, size in text_fields]
    condition = " OR ".join(_field_overflow(expr, points, size)
                            for _, expr, points, size in text_fields)
    projections.append(f"CASE WHEN {condition} THEN 1 ELSE 0 END AS _overflow")
    rows = [dict(row) for row in db.execute(sql.format(columns=",".join(projections)),
                                            (*params, DETAIL_LIST_SIZE + 1))]
    too_many = len(rows) > DETAIL_LIST_SIZE
    rows = rows[:DETAIL_LIST_SIZE]
    overflow = False
    for row in rows:
        overflow = bool(row.pop("_overflow")) or overflow
    return tuple(rows), too_many or overflow


def detail_for_asset(db: sqlite3.Connection, context: Any, query: GalleryQuery,
                     token: ViewToken, reader_incarnation: str, generation: int,
                     asset_id: str, revision: int) -> GalleryDetail:
    compiled = _current_view(db, context, query, token, reader_incarnation, generation)
    _optional_text(asset_id, "asset ID", 256)
    if not asset_id or type(revision) is not int or revision < 0:
        raise ValueError("Detail requires a captured asset ID and revision")
    where = compiled.where_sql + (" AND " if compiled.where_sql else " WHERE ")
    sql = _page_sql(compiled, extra=where[len(compiled.where_sql):] +
                    "assets.asset_id=? AND assets.revision=? LIMIT 1")
    selected = db.execute(sql, (*compiled.params, asset_id, revision)).fetchone()
    if selected is None:
        raise StaleTarget("Captured gallery target changed or left this view")
    asset = dict(selected)
    asset["targetable"] = not bool(asset["overflow"])
    if not asset["targetable"]:
        return GalleryDetail(token, asset_id, revision,
                             {"asset": asset, "source": None, "provenance": (),
                              "metadata": {"tags": (), "entities": ()}},
                             True, "Catalog detail contains oversized text")
    source = None
    if asset["source_id"] is not None:
        source_row = db.execute(
            "SELECT " + ",".join((
                f"{_guarded('name', points=256, size=1024)} AS name",
                f"{_guarded('root_path', points=1024, size=4096)} AS root_path",
                f"{_guarded('existing_file_policy', points=256, size=1024)} AS existing_file_policy",
                f"{_guarded('health', points=256, size=1024)} AS health",
                f"{_guarded('health_detail', points=1024, size=4096)} AS health_detail",
                "CASE WHEN " + " OR ".join((
                    _field_overflow("name", 256, 1024),
                    _field_overflow("root_path", 1024, 4096),
                    _field_overflow("existing_file_policy", 256, 1024),
                    _field_overflow("health", 256, 1024),
                    _field_overflow("health_detail", 1024, 4096),
                )) + " THEN 1 ELSE 0 END AS _overflow",
            )) + " FROM sources WHERE source_id=?", (asset["source_id"],)
        ).fetchone()
        source = dict(source_row) if source_row else None
        if (source is not None and is_restored_root_review_detail(
                source["health_detail"], asset["source_id"], source["root_path"])):
            source["health_detail"] = "Restored root requires explicit review before enable"
    source_incomplete = bool(source.pop("_overflow")) if source is not None else False
    provenance, prov_incomplete = _limited_rows(
        db, "SELECT {columns} FROM provenance WHERE asset_id=? ORDER BY recorded_at LIMIT ?",
        (asset_id,), (("source_kind", "source_kind", 256, 1_024),
                      ("details_json", "details_json", 1_024, 4_096),
                      ("recorded_at", "recorded_at", 256, 1_024)))
    tags, tags_incomplete = _limited_rows(
        db, "SELECT {columns} FROM asset_tags at JOIN tags t ON t.tag_id=at.tag_id "
        "WHERE at.asset_id=? ORDER BY t.normalized_name,t.tag_id LIMIT ?",
        (asset_id,), (("tag_id", "t.tag_id", 256, 1_024),
                      ("name", "t.name", 256, 1_024),
                      ("parent_id", "t.parent_id", 256, 1_024)))
    entities, entities_incomplete = _limited_rows(
        db, "SELECT {columns} FROM asset_entities ae JOIN entities e ON e.entity_id=ae.entity_id "
        "WHERE ae.asset_id=? ORDER BY e.normalized_name,e.entity_type,e.entity_id LIMIT ?",
        (asset_id,), (("entity_id", "e.entity_id", 256, 1_024),
                      ("entity_type", "e.entity_type", 256, 1_024),
                      ("name", "e.name", 256, 1_024)))
    tag_aliases, ta_incomplete = _limited_rows(
        db, "SELECT {columns} FROM asset_tags at JOIN tag_aliases ta ON ta.tag_id=at.tag_id "
        "WHERE at.asset_id=? ORDER BY ta.normalized_alias,ta.tag_id LIMIT ?",
        (asset_id,), (("tag_id", "ta.tag_id", 256, 1_024),
                      ("alias", "ta.alias", 256, 1_024)))
    entity_aliases, ea_incomplete = _limited_rows(
        db, "SELECT {columns} FROM asset_entities ae JOIN entity_aliases ea ON ea.entity_id=ae.entity_id "
        "WHERE ae.asset_id=? ORDER BY ea.normalized_alias,ea.entity_id LIMIT ?",
        (asset_id,), (("entity_id", "ea.entity_id", 256, 1_024),
                      ("alias", "ea.alias", 256, 1_024)))
    aliases_by_tag: dict[str, list[str]] = {}
    for item in tag_aliases:
        aliases_by_tag.setdefault(item["tag_id"], []).append(item["alias"])
    aliases_by_entity: dict[str, list[str]] = {}
    for item in entity_aliases:
        aliases_by_entity.setdefault(item["entity_id"], []).append(item["alias"])
    for item in tags:
        item["aliases"] = aliases_by_tag.get(item["tag_id"], [])
    for item in entities:
        item["aliases"] = aliases_by_entity.get(item["entity_id"], [])
    incomplete = any((prov_incomplete, tags_incomplete, entities_incomplete,
                      ta_incomplete, ea_incomplete, source_incomplete))
    value = {"asset": asset, "source": source, "provenance": provenance,
             "metadata": {"asset_id": asset_id, "tags": tags, "entities": entities}}
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > MAX_DETAIL_BYTES:
        return GalleryDetail(token, asset_id, revision,
                             {"asset": asset, "source": None, "provenance": (),
                              "metadata": {"tags": (), "entities": ()}},
                             True, "Catalog detail exceeds 64 KiB")
    context.check()
    return GalleryDetail(token, asset_id, revision, value, incomplete,
                         "Catalog detail has unavailable or excess records" if incomplete else "")


def _preview_field(expression: str) -> str:
    # Refuse missing or oversized credits, even if the real name happens to
    # match the gallery's display placeholder.
    return f"CASE WHEN NOT {_field_overflow(expression, 256, 1_024)} THEN {expression} END"


def preview_character_assignment(
    db: sqlite3.Connection, context: Any, query: GalleryQuery, token: ViewToken,
    reader_incarnation: str, generation: int, targets: tuple[CapturedTarget, ...],
    character_id: str,
) -> CharacterAssignmentPreview:
    """Describe all captured targets in order, or refuse the entire read."""
    compiled = _current_view(db, context, query, token, reader_incarnation, generation)
    return _character_plan(db, compiled, targets, character_id, query, context.file_identity, context.check)


def recheck_character_assignment(
    db: sqlite3.Connection, plan: CharacterAssignmentPreview, file_identity: tuple[int, int],
) -> CharacterAssignmentPreview:
    """Rebuild only the fixed targets under the caller's write reservation."""
    if (type(plan) is not CharacterAssignmentPreview or type(plan.query) is not GalleryQuery
            or type(plan.effects) is not tuple or not 1 <= len(plan.effects) <= MAX_BATCH_TARGETS
            or type(plan.file_identity) is not tuple or plan.file_identity != file_identity
            or any(type(value) is not int for value in plan.file_identity)):
        raise ValueError("Apply requires a preview from this catalog")
    for effect in plan.effects:
        if (type(effect) is not CharacterAssignmentEffect or type(effect.already_assigned) is not bool
                or type(effect.credits) is not tuple or any(type(c) is not tuple for c in effect.credits)):
            raise ValueError("Invalid Character preview effect")
    targets = tuple(effect.target for effect in plan.effects)
    current = _character_plan(db, compile_query(plan.query), targets, plan.character_id,
                              plan.query, file_identity, lambda: None)
    if current != plan:
        raise StaleTarget("Character assignment preview no longer matches")
    return current


def _character_plan(
    db: sqlite3.Connection, compiled: CompiledQuery, targets: tuple[CapturedTarget, ...],
    character_id: str, query: GalleryQuery, file_identity: tuple[int, int], check: Callable[[], None],
) -> CharacterAssignmentPreview:
    """Shared exact read for the gallery snapshot and the reserved Apply transaction."""
    if type(targets) is not tuple or not 1 <= len(targets) <= MAX_BATCH_TARGETS:
        raise ValueError(f"Capture between 1 and {MAX_BATCH_TARGETS} targets as a tuple")
    for target in targets:
        if type(target) is not CapturedTarget:
            raise ValueError("Every target requires a captured asset ID and revision")
        _optional_text(target.asset_id, "Asset ID", 256)
    revisions = {target.asset_id: target.revision for target in targets}
    if len(revisions) != len(targets):
        raise ValueError("Duplicate captured asset IDs are not allowed")
    _optional_text(character_id, "Character ID", 256)
    if not character_id:
        raise ValueError("Character ID is required")
    candidate = db.execute(
        f"SELECT {_preview_field('name')} FROM entities WHERE entity_id=? AND entity_type='Character'",
        (character_id,),
    ).fetchone()
    if candidate is None:
        raise StaleFilter("Selected Character is unavailable; choose it again")
    if type(candidate[0]) is not str or not candidate[0]:
        raise ValueError("Character name is unavailable or oversized")
    character_name = candidate[0]
    text_bytes = len(character_id.encode()) + len(character_name.encode())
    check()

    # Reuse the exact gallery predicates and row targetability checks. Never
    # recapture from the current page, selection indices or a path.
    placeholders = ",".join("?" for _ in targets)
    where = " AND " if compiled.where_sql else " WHERE "
    sql = _page_sql(compiled, extra=where + f"assets.asset_id IN ({placeholders}) LIMIT ?")
    paths: dict[str, str] = {}
    for row in db.execute(sql, (*compiled.params, *revisions, len(targets) + 1)):
        check()
        asset_id, path = row["asset_id"], row["current_path"]
        if row["overflow"] or type(path) is not str or not path:
            raise ValueError("Captured gallery row is incomplete or oversized")
        if asset_id in paths or revisions.get(asset_id) != row["revision"]:
            raise StaleTarget("Captured gallery target changed or left this view")
        paths[asset_id] = path
        text_bytes += len(asset_id.encode()) + len(path.encode())
        if text_bytes > MAX_PREVIEW_TEXT_BYTES:
            raise ValueError("Character preview exceeds 512 KiB of text")
    if paths.keys() != revisions.keys():
        raise StaleTarget("Captured gallery target changed or left this view")

    # Limit before sorting. A left join makes a broken assignment visible as
    # incomplete instead of erroneously reporting an unassigned artwork.
    credits: dict[str, list[tuple[str, str, str]]] = {key: [] for key in revisions}
    columns = ",".join(_preview_field(field) for field in ("e.entity_id", "e.entity_type", "e.name"))
    rows = db.execute(
        f"SELECT ae.asset_id,{columns} FROM asset_entities ae "
        "LEFT JOIN entities e ON e.entity_id=ae.entity_id "
        f"WHERE ae.asset_id IN ({placeholders}) LIMIT ?",
        (*revisions, MAX_PREVIEW_CREDITS + 1),
    )
    for count, (asset_id, entity_id, kind, name) in enumerate(rows, 1):
        check()
        if count > MAX_PREVIEW_CREDITS or len(credits[asset_id]) >= DETAIL_LIST_SIZE:
            raise ValueError("Too many existing credits for a complete character preview")
        credit = (entity_id, kind, name)
        if kind not in ENTITY_TYPES or any(type(field) is not str or not field for field in credit):
            raise ValueError("Existing credit is incomplete or oversized")
        text_bytes += sum(len(field.encode()) for field in credit)
        if text_bytes > MAX_PREVIEW_TEXT_BYTES:
            raise ValueError("Character preview exceeds 512 KiB of text")
        credits[asset_id].append(credit)

    effects = []
    for target in targets:
        current = credits[target.asset_id]
        current.sort(key=lambda item: (unicodedata.normalize("NFC", item[2].casefold()), item[1], item[0]))
        effects.append(CharacterAssignmentEffect(
            target, paths[target.asset_id], tuple(current), any(item[0] == character_id for item in current),
        ))
    check()
    return CharacterAssignmentPreview(character_id, character_name, tuple(effects), query,
                                      library_identity(db), file_identity)


def normalize_lookup_text(value: str) -> str:
    if type(value) is not str or len(value) > 128:
        raise ValueError("Picker text must be at most 128 code points")
    if any(unicodedata.category(char) == "Cc" and not char.isspace() for char in value):
        raise ValueError("Picker text contains a control character")
    return _normalize_taxonomy_text(value)


def _normalize_taxonomy_text(value: str) -> str:
    display = " ".join(unicodedata.normalize("NFC", value).split())
    return unicodedata.normalize("NFC", display.casefold())


def _prefix_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def lookup_taxonomy(db: sqlite3.Connection, context: Any, kind: LookupKind,
                    prefix: str, cursor: tuple[str, ...] | None = None,
                    entity_type: str | None = None) -> LookupPage:
    _require_snapshot(db, context)
    if type(kind) is not LookupKind:
        raise ValueError("Unknown taxonomy picker kind")
    normalized = normalize_lookup_text(prefix)
    if entity_type is not None and (kind is not LookupKind.ENTITY or entity_type not in ENTITY_TYPES):
        raise ValueError("Unknown picker entity category")
    if kind is LookupKind.TAG:
        expected = 2
        table, alias, key = "tags", "t", "tag_id"
        order = "t.normalized_name,t.tag_id"
        match = ("(t.normalized_name LIKE ? ESCAPE '\\' OR EXISTS "
                 "(SELECT 1 FROM tag_aliases ta WHERE ta.tag_id=t.tag_id "
                 "AND ta.normalized_alias LIKE ? ESCAPE '\\'))")
        fields = (("id", "t.tag_id", 256, 1_024), ("name", "t.name", 256, 1_024),
                  ("normalized_name", "t.normalized_name", 256, 1_024))
    else:
        expected = 3
        table, alias, key = "entities", "e", "entity_id"
        order = "e.normalized_name,e.entity_type,e.entity_id"
        match = ("(e.normalized_name LIKE ? ESCAPE '\\' OR EXISTS "
                 "(SELECT 1 FROM entity_aliases ea WHERE ea.entity_id=e.entity_id "
                 "AND ea.entity_type=e.entity_type "
                 "AND ea.normalized_alias LIKE ? ESCAPE '\\'))")
        fields = (("id", "e.entity_id", 256, 1_024), ("name", "e.name", 256, 1_024),
                  ("normalized_name", "e.normalized_name", 256, 1_024),
                  ("entity_type", "e.entity_type", 256, 1_024))
    if cursor is not None and (type(cursor) is not tuple or len(cursor) != expected
                               or any(type(part) is not str or len(part) > 256 for part in cursor)):
        raise ValueError("Invalid taxonomy cursor")
    pattern = _prefix_like(normalized)
    clauses = [match]
    params: list[Any] = [pattern, pattern]
    if entity_type is not None:
        clauses.append("e.entity_type=?")
        params.append(entity_type)
    if cursor is not None:
        clauses.append(f"({order}) > (" + ",".join("?" for _ in cursor) + ")")
        params.extend(cursor)
    projections = [f"{_guarded(expr, points=points, size=size)} AS {name}"
                   for name, expr, points, size in fields]
    projections.append("CASE WHEN " + " OR ".join(
        _field_overflow(expr, points, size) for _, expr, points, size in fields
    ) + " THEN 1 ELSE 0 END AS _overflow")
    sql = ("SELECT " + ",".join(projections) + f" FROM {table} {alias} WHERE " +
           " AND ".join(clauses) + f" ORDER BY {order} LIMIT ?")
    found = [dict(row) for row in db.execute(sql, (*params, LOOKUP_SIZE + 1))]
    context.check()
    page = found[:LOOKUP_SIZE]
    incomplete = False
    for item in page:
        unavailable = bool(item.pop("_overflow"))
        incomplete = unavailable or incomplete
        item["selectable"] = not unavailable
    last = page[-1] if page else None
    if kind is LookupKind.TAG:
        next_cursor = ((last["normalized_name"], last["id"])
                       if len(found) > LOOKUP_SIZE and last is not None and last["selectable"] else None)
    else:
        next_cursor = ((last["normalized_name"], last["entity_type"], last["id"])
                       if len(found) > LOOKUP_SIZE and last is not None and last["selectable"] else None)
    return LookupPage(kind.value, tuple(page), next_cursor, incomplete)


def _source_location_hint(root: str, name: str, source_id: str) -> str:
    """Use stored text only, including when the root is offline or from another OS."""
    # The same trailing folders can occur on different volumes or lookup pages.
    short_id = source_id[-8:]
    if not isinstance(root, str) or root == OVERFLOW_TEXT or not root.isprintable():
        return short_id
    parts = root.replace("\\", "/").rstrip("/").rsplit("/", 2)
    # Default source names already show the final folder.
    location = "/".join(parts[-2:-1] if parts[-1] == name else parts[-2:]).strip("/")
    if len(location) > 48:
        location = "…" + location[-47:]
    return f"{location} · {short_id}" if location else short_id


def lookup_sources(db: sqlite3.Connection, context: Any, prefix: str = "",
                   cursor: tuple[str, str] | None = None) -> LookupPage:
    _require_snapshot(db, context)
    _optional_text(prefix, "source picker text", 128)
    if type(prefix) is not str:
        raise ValueError("Source picker text must be text")
    if cursor is not None and (type(cursor) is not tuple or len(cursor) != 2
                               or any(type(part) is not str or len(part) > 256 for part in cursor)):
        raise ValueError("Invalid source cursor")
    clauses = ["name LIKE ? ESCAPE '\\'"]
    params: list[Any] = [_prefix_like(prefix.strip())]
    if cursor is not None:
        clauses.append("(name,source_id) > (?,?)")
        params.extend(cursor)
    sql = ("SELECT " + ",".join((
        f"{_guarded('source_id', points=256, size=1024)} AS id",
        f"{_guarded('name', points=256, size=1024)} AS name",
        f"{_guarded('health', points=256, size=1024)} AS health",
        f"{_guarded('root_path', points=1024, size=4096)} AS _root",
        "CASE WHEN " + " OR ".join((
            _field_overflow("source_id", 256, 1024),
            _field_overflow("name", 256, 1024),
            _field_overflow("health", 256, 1024),
        )) + " THEN 1 ELSE 0 END AS _overflow",
    )) + " FROM sources WHERE " + " AND ".join(clauses) +
           " ORDER BY name,source_id LIMIT ?")
    found = [dict(row) for row in db.execute(sql, (*params, LOOKUP_SIZE + 1))]
    context.check()
    page = found[:LOOKUP_SIZE]
    incomplete = False
    # Equal names are adjacent in keyset order. Include both neighbours at
    # page boundaries without an extra query or changing the search cursor.
    previous = cursor[0] if cursor else None
    for index, item in enumerate(page):
        unavailable = bool(item.pop("_overflow"))
        identifier = item["id"]
        if not isinstance(identifier, str) or not identifier.strip() or not identifier.isprintable():
            item["id"] = None
            unavailable = True
        incomplete = unavailable or incomplete
        item["selectable"] = not unavailable
        root = item.pop("_root")
        following = found[index + 1]["name"] if index + 1 < len(found) else None
        if not unavailable and item["name"] in (previous, following):
            item["location_hint"] = _source_location_hint(root, item["name"], item["id"])
        previous = item["name"]
    last = page[-1] if page else None
    next_cursor = ((last["name"], last["id"])
                   if len(found) > LOOKUP_SIZE and last is not None and last["selectable"] else None)
    return LookupPage("source", tuple(page), next_cursor, incomplete)
