# Current state and evidence

Art Archivist is a local-first gallery and catalog with Qt/PySide6 as the selected desktop client. It includes catalog schema 8, local sources and scans, metadata, manual collections, bulk Character assignment with whole-group undo, ratings, favorites, gallery sorting, bounded thumbnail caching, and metadata recovery. Linux foreground thumbnail batching is enabled. File-moving automation and automatic character recognition are not implemented.

The initial public snapshot has no imported commit history or historical CI evidence. Use the contributor commands in AGENTS.md and newly produced CI results to qualify this checkout. Test and native frozen-runtime results remain distinct. User media, local data and historical evidence must remain outside this repository.

See [design](sdd-v0.2.md) and [gallery guide](../prototypes/qt/README.md).

Head-pinned historical native-acceptance drivers are retained privately with their exact source. New native acceptance must be designed for this checkout; ordinary Core, Qt and Tauri tests remain in the repository.
