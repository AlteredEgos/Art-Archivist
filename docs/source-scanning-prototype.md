# Multiple-source scanning prototype

This Phase 1 prototype exercises the source decisions required before an
ongoing filesystem watcher is introduced. It is a one-shot scanner over normal
files. It reads media and updates catalog metadata, but never writes, moves, or
deletes original media.

## Existing-file policy

Every source requires one policy when it is registered:

| Policy | Files present on the first successful scan | Files discovered later |
| --- | --- | --- |
| `inbox` | Index after the quiet interval with state `new` | Index as `new` |
| `reviewed` | Index after the quiet interval with state `reviewed` | Index as `new` |
| `ignore_until_modified` | Record the size/mtime baseline without an asset | Reset the quiet interval after a modification, then index as `new` |

An ignored file keeps its baseline if it temporarily disappears and returns
unchanged. If an unindexed file moves into a different source, the destination
source treats it as a new discovery and applies its own policy.

The Qt client processes one source in 2,048-file pages, with progress and
cancellation checks between files. A canceled pass keeps completed observations
and skips missing-file reconciliation. Selecting Scan source again starts a
fresh enumeration and reuses completed catalog observations. A page cursor is
valid only with the original in-memory inventory for that pass; carrying it
into a later enumeration could skip a new or changed file that sorts before
the cursor. One inventory is shared across pages of a pass, and the source
root's filesystem identity is checked during enumeration, between pages, and
before missing-file reconciliation. The inventory is not streamed to disk;
very large trees can still use substantial memory. Scans remain explicit,
one-shot operations, not continuous watching.

The first scan records an observation. A later scan may index the file only when
its byte size and nanosecond modification time still match and the requested
quiet interval has elapsed. The catalog indexer then opens and hashes the file,
checks the open-file fingerprint before and after reading, and verifies that the
path still identifies the same fingerprint. A producer that pauses longer than
the quiet interval can still look complete; decoder validation and later watcher
event handling remain independent safeguards.

## Filtering one CLI pass

Use the source ID from `list-sources` to process selected files in an enabled
source whose health is `paused`. For example, to process PNG and JPEG files
except those named with a `draft-` prefix, run the following command twice,
allowing the quiet interval to elapse between runs.

```sh
python -m artarchivist scan-sources catalog.sqlite3 --source-id SOURCE_UUID \
  --include-name '*.png' --include-name '*.jpg' --exclude-name 'draft-*'
```

The scanner applies case-sensitive shell globs (`*`, `?`, `[abc]`) to the
filename at any depth within the registered scan scope. Quote patterns so
the shell passes them through. Any include match qualifies, or all names
qualify if no includes are supplied. Exclusions win. Each option accepts
up to 32 patterns of 1–255 characters each. Blank patterns, path separators
and NUL are rejected.

The options apply only to this invocation. They do not change registration,
Qt scans, gallery visibility or access permissions. The scanner still
enumerates the tree and reads file attributes to determine ownership and
possible renames. It skips content reads and observations for excluded files.
Filtering a nested source never gives an enclosing source its files.

- `filtered_out` counts owned files skipped by name. `deferred` counts matches
  left for a full scan, including ownership changes, standalone assets,
  returning missing entries and new paths the same size as an absent observation.
  Deferring even unrelated same-size files preserves possible rename matches.
- A finished partial pass reports `filtered: true`, `filter_complete: true`
  and `complete: false`. It keeps selected observations, skips all missing-file
  reconciliation and leaves the last full scan time and first-scan policy
  unchanged. Omitted files keep their last known state.
- Cancellation and source faults leave `filter_complete` false. Start a fresh
  pass after cancellation. Use an unfiltered scan to recover source health,
  reconcile deferred paths and complete the initial scan. Filtered scans do
  not support paging or resume cursors.

## Overlaps and filesystem changes

When enabled source roots overlap, the most specific root whose scan scope
includes the file owns it. Recursive sources include descendants; folder-only
sources include direct files but do not shadow deeper descendants of a recursive
parent. A disabled source does not participate. This rule is deterministic
regardless of scan order and prevents duplicate Inbox entries. Choose the scope
at registration in the Qt source options (or use the CLI's `--non-recursive`).
Existing source scope is not edited by this dialog.

Directory symlinks and file symlinks are skipped. Exact-hash duplicates at
different normal paths remain separate assets. An external rename within the
same source preserves the asset UUID only when the previous path is absent and
the old and new observations have one unique matching filesystem identity,
byte size, and modification time.
When a platform does not preserve that identity or timestamp across a rename,
the scanner requires one unique missing prior asset of the same byte size, one
unique new size candidate, and a full SHA-256 match read without a fingerprint
change. Ambiguous moves fall back to normal discovery instead of merging assets.
Moves between sources are not automatically reconciled: an inaccessible
original source and an identical copy elsewhere are indistinguishable without
an explicit user decision.

An in-place external write resets the quiet interval. Once stable, it updates the
same path's media fingerprint, moves the asset to `needs_review`, and records the
old and new hashes in provenance. A missing path changes the observation state
to `missing`; it does not delete the asset.

## Source health

Registration does not require a mounted or readable root. A scan records:

- `scanning` while enumeration is active;
- `offline` for a missing root or a path that is no longer a directory;
- `permission_denied` when enumeration or a required media read is denied;
- `error` for other source-level filesystem failures;
- `paused` after a successful one-shot scan or while disabled.

The schema reserves `watching` for the future long-running watcher. Temporary
Offline or Permission Denied states do not mark assets missing because the scan
did not complete. A disappearing child directory, changed source root, network
disconnect, timeout, stale handle, or I/O failure aborts the pass before missing
reconciliation. A later complete scan can reconcile actual removals. A single
file disappearing during indexing also defers reconciliation until the next
healthy pass; this favors preserving catalog records during uncertain source
availability.

## Validation boundary

The cross-platform CI suite creates files through external filesystem calls,
changes them between scan passes, renames an indexed file, checks nested source
ownership, and injects permission and network-style failures. A separate
generated 2,048-file soak measures paged observation, indexing, interruption,
fresh resume, and simulated Offline recovery on Linux, macOS, and Windows. See
[scan-resilience evidence](source-scan-resilience.md). These tests do not
substitute for real SMB/NFS disconnect tests, native watcher backend tests, or
rename tests across volumes.
