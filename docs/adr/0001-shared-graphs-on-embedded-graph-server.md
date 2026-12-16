# Shared graphs run on a Rust graph server with SQLite and Tantivy

Shared graphs (several members' agents and web UIs writing at once) are hosted by one graph server that stores nodes, members, revisions and the JOURNAL in SQLite and searches with the embedded Tantivy library. Measured on 20,000 nodes, recall spent 8.0 s of 8.5 s loading files, which any persistent index fixes (SQLite full-text search: 5 ms), so a separate search service was not needed: it would add a second process to run, back up and upgrade, 1-2 GB of RAM, and writes that become searchable only after a refresh delay. The engine sits behind the graph server's API, so it can be swapped later without changing any client.

## Consequences

- On the graph server SQLite is the source of truth; the Tantivy index can always be rebuilt from it. Backup = the SQLite file plus a markdown export.
- Personal graphs stay plain markdown with a disposable local SQLite index; see [0002](0002-rust-only-for-the-graph-server.md).
