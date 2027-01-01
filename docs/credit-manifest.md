# Private credit export

Use this Core CLI check to see which Character and Artist credits can be
reconstructed independently of media availability. Close the gallery first.
Use a trusted local pipe that preserves bytes. For example, in a POSIX shell
with the catalog filename in `CATALOG` run

```sh
python -m artarchivist export-credits "$CATALOG" | python -m artarchivist check-credits
```

Only the aggregate report should reach the terminal. The pipe contains **private
data**, including all Character and Artist names and aliases, even unused ones.
Labels are unredacted and can contain identifying text. Never log or publish the
stream. Do not redirect export to a file. The shell could truncate an existing
file before the command checks for a pipe. The application creates no export
file and does not manage downstream destinations. A local program can use
`subprocess.run` with `stdout=subprocess.PIPE` and check the return code before
passing the bytes to `artarchivist.credit_manifest.reconstruct`.

The producer takes a single admitted, read-only schema 8 snapshot without
migration. It checks database integrity and foreign keys, which can take time
on a large catalog. The checker takes no catalog argument. It verifies the full document,
rebuilds a separate in-memory map keyed by asset ID within the library and
reports counts of assets, entities, assignments, unresolved media and conflicts,
plus omissions. **All media are unresolved** because neither command looks up
originals. The first conflict or unsupported field stops reconstruction with a
nonzero exit and a category on stderr. Discard incomplete streams. A valid
digest checks accidental damage and provides no authentication.

## Version 1

The UTF-8 JSON envelope contains `payload` and `sha256`. Compute the lowercase
SHA-256 hex digest over the payload serialized with Python JSON settings
`sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False`,
encoded as ASCII. Object keys must be unique.

- The payload has `format` equal to `artarchivist.credits`, integer `version` 1,
  integer `catalog_schema` 8, canonical UUID4 `library_id`, and arrays
  `entities`, `assets` and `omissions`.
- Each entity has `entity_id`, `entity_type`, `name` and an array of `aliases`.
  Names and aliases share a normalized namespace within each type. The same
  name can refer to a Character and an Artist.
- Every asset has `asset_id` and an array of distinct `entity_ids`, possibly
  empty. Equal file contents and matching filename stems have no effect on
  these links. Asset and entity IDs are separate, case-sensitive namespaces.
  Supported IDs use 1–128 ASCII letters, digits, dots, underscores or hyphens.
  Unsupported legacy IDs cause refusal and are never replaced.
- Limits are 1,024 Unicode characters per label, 25,000 total assets, entities,
  aliases and assignments combined, and 4 MiB per stream. Export also caps
  SQLite values and the combined encoded source rows at 4 MiB. Exceeding a
  limit refuses the operation without sampling.
- The fixed omissions list records excluded media, paths, fingerprints,
  sources, relationships, provenance, tags, other entity types, curation state,
  collections and order, history, undo, rules, models and settings.

This is one part of the portable recovery design. Continue using verified
backups for recovery. Rebuilding a complete catalog requires separate support
for omitted records, isolated reconstruction, conflict resolution and media
mapping. This check provides no catalog import, sidecar or external editor
interchange.
