# Changelog

## 0.8.2

The vector store and the graph repair themselves after a crash.

- **A vector table that no longer opens is rolled back on connect** to its
  newest version that reads. A crash or power cut can leave the last files
  Lance wrote empty or cut short, and one such file made the whole table
  unreadable: every search failed until someone repaired it by hand. The torn
  files are moved into `_torn-<time>/` inside the table's folder; a table with
  no readable version is moved to `<table>.torn-<time>` and built again. A
  table that fails for any other reason is left as it is.
- **A torn vector index is dropped**; searches scan the table until
  maintenance builds a new one.
- **Missing vectors are filled in.** After connecting, a background thread
  embeds every object that has text and no vector, and every object written
  since the version a table was rolled back to. An object saved while the
  embedding model failed used to stay without a vector. The thread rests as
  long as each text took, stops when the database closes, and carries on at the
  next start. `GRIZABELLA_LANCEDB_MAINTENANCE_INTERVAL_S=0` turns it off with
  the background compaction.
- **The graph is brought back in step with SQLite** by the same thread, before
  the vectors: it writes the nodes and edges the graph lacks and drops those
  SQLite no longer has. A graph write is allowed to fail, and a write-ahead log
  that cannot be replayed is moved aside, with everything since the last
  checkpoint in it; without bulk imports or clean closes that can be weeks. One
  knowledge base lacked 6,578 of 19,951 nodes and 1,916 of 5,256 edges. After
  such a loss, objects written since the checkpoint are written again too, so
  updates come back as well. For a log lost under an earlier version, run
  `grizabella-maintain rebuild-graph` once: nodes that exist but are out of date
  cannot be told apart.
- Graph writes from several threads queue instead of failing with "Only one
  write transaction at a time".
- An embedding model loads once, and never while another thread embeds.
- `ConnectionPoolManager.get_connection` creates a connection at once while the
  pool is below its limit. It waited the whole timeout (30 s) first. LanceDB
  connections are reused instead of being taken for dead.
- The per-write `PINPOINT` lines are logged at debug level, not as warnings.
- The tests start the MCP server with the Python they run on, not with
  `poetry` or whichever `python` is on the path.

## 0.8.1

The vector store is maintained instead of growing one fragment per write.

- **Upserts replace the object's row in one commit** (`merge_insert` on
  `object_instance_id`). Every write used to delete the row and append a new
  one: two commits, a one-row fragment, and a manifest listing every fragment.
  Bulk upserts also replace rather than duplicate, and keep one row per object
  when a batch names it twice.
- **Tables are compacted** after 64 writes, or by a background pass once writes
  have been quiet for five minutes, and versions older than ten minutes are
  removed. One knowledge base had reached 5,973 one-row fragments and 8,936
  manifests (3.2 GB, for 25 MB of vectors); a search took 184 ms and about one
  upsert in ten stalled for 30 s in Lance's own auto-cleanup. Compacted: 1
  fragment and 26 MB; LanceDB's part of a search 7 ms, of an upsert 8 ms.
- **A vector index is built at 50,000 rows** (`IVF_FLAT`, squared L2, so
  distances stay exact and in the unit unindexed searches have always used),
  probing half its partitions; it is rebuilt when the table wants twice the
  partitions or the index has piled up delta segments. The old code would have
  built an `IVF_PQ` cosine index at 999,999 rows, changing the distance metric
  under its callers. At 6,000 rows a flat scan takes 3 ms and is exact, while
  IVF_FLAT missed 3% of the top 52 and HNSW 21%.
- Settings: `GRIZABELLA_LANCEDB_COMPACT_AFTER_WRITES`,
  `_MAINTENANCE_INTERVAL_S` (0 disables the background pass),
  `_MAINTENANCE_IDLE_S`, `_CLEANUP_OLDER_THAN_S`, `_INDEX_MIN_ROWS`, or the same
  names (lower case) in the adapter's `config`.
- **`grizabella-maintain`**: `stats`, `compact` (the one-off for a database
  written by an earlier version) and `rebuild-graph` (recreates the graph tier
  from SQLite, moving the old files into `graph-backup-<time>/`; the way across
  a LadybugDB storage-format change).
- **`find_objects` takes `properties`**: return only the named properties of
  each object (id, weight and upsert date always come back). Seven short
  fields of 6,000 knowledge entries over MCP: 2 MB in 0.5 s, against 36 MB in
  55 s for whole rows on the same (busy) machine. Engines before 0.8.1 reject
  the argument ("Unexpected keyword argument").
- `find_similar` asks LanceDB for ids and distances only; the vectors it used to
  return and discard were 80% of the time of an 800-hit search.
- New client method and MCP tool `optimize_embeddings`.
- A failed re-embedding removes the object's old vector instead of leaving it
  to match the old text (the delete used to come first, unconditionally).
- Graph: a relation endpoint whose id exists in several node tables (a schema
  migrated to a new type keeps its ids) is resolved among the relation's own
  declared types, not by whichever table the id was written to last.

## 0.8.0

- LadybugDB 0.20.4 (storage format 47; databases written by 0.17.x need their
  graph tier recreated).
- The WAL self-heal leaves the WAL alone on a storage-format mismatch.
