# Shared graphs run on a Rust graph server with SQLite and Tantivy, not Elasticsearch

Shared graphs (several members' agents and web UIs writing at once) are hosted by one graph server that stores nodes, members, revisions and the JOURNAL in SQLite and searches with the embedded Tantivy library. Elasticsearch was the starting idea and was rejected: measured on 20,000 nodes, the slowness of today's recall is file loading (8.0 s of 8.5 s), which any persistent index fixes (SQLite full-text: 5 ms); Elasticsearch's extra gains (multi-node clustering, millions of documents) are not needed at team scale and cost a JVM (1-2 GB RAM), a second service to back up and upgrade, and near-real-time (~1 s) visibility of writes. The engine sits behind the graph server's API, so moving to Elasticsearch later changes no client.

## Consequences

- On the graph server SQLite is the source of truth; the Tantivy index can always be rebuilt from it. Backup = the SQLite file plus a markdown export.
- Personal graphs stay plain markdown with a disposable local SQLite index; see [0002](0002-rust-only-for-the-graph-server.md).
