# Changelog

Release notes for One_For_All. The version lives in `.claude-plugin/plugin.json`; each release is
tagged `vX.Y.Z` on `main` after its PR merges, and its GitHub release uses the entry below.

## [1.5.0] - 2026-12-25

Fixes who can put a rule in your session, and stops the web UI and agents overwriting each other.

### Security
- A project's `"pin"` no longer turns a shared graph's node into a standing rule. Any writer could own
  that slug; only a graph's admins can make a rule there (ADR 0003).
- Cached shared rules are used only when the server can't answer, and for at most 7 days. When the server
  says you no longer have access, the cached copy is deleted. Before, a revoked member kept them for good.
- The Python and Rust readers now agree on control characters around `pin:`, so a writer can't store a pin
  that only shows up after `kb.py export`.

### Fixed
- **Web edits keep agents' bumps.** Saving in the web UI used to reset uses, confirmations and confidence
  to what they were when you opened the node. If the text itself changed meanwhile, the save is refused
  and shows the current text. Saving a deleted node no longer brings it back.
- **Parallel agents don't lose changes.** `kb.py` and the web server share one lock per graph.
- **One bad hand edit stays one bad node.** `tags: burp` crashed `query`, and `reinforced: -1` silently
  dropped every rule of the graph. A file that isn't UTF-8 is skipped with a warning.
- Hooks name nodes of a personal graph other than `default` as `graph:slug`, so the `get` they suggest works.
- Prompt recall holds shared graphs to the same match threshold as personal ones.
- A failed `publish` or `export` no longer leaves an empty graph that blocks the retry.
- A phase with few nodes gets its own pointers from a shared graph (needs the 1.5.0 graph server).

### What's new
- `kb.py` and the web UI record every change to a personal graph in `JOURNAL.md`, under
  `## <date> — Changes`. Agents' own entries are left alone.
- `get` and `use` with a bare slug look in every graph named, shared ones included.

### Upgrading
- Nothing to do for personal graphs. If a project's `"pin"` named a shared graph's node, ask one of its
  admins to pin it. Rebuild the graph server to get the per-phase pointers and the pin check.
- Import now skips a node whose `id:` differs from its slug, as saving it already did.

### Known limitations
- Editing a node file directly bypasses the lock and the JOURNAL; run `kb.py reindex` afterwards.
- The lock has been tested on Linux only.

**Full changelog:** https://github.com/vivashu27/One_For_All/compare/v1.4.0...v1.5.0

## [1.4.0] - 2026-12-16

Teams can now share a graph. A **shared graph** lives on a **graph server** (one Rust binary in
`server/`: SQLite store, Tantivy search) that several members' agents and web UIs read and write at
once. Personal graphs stay plain markdown, and large ones now search much faster.

### What's new
- **Graph server** (`server/`). `graph-server serve | add-user | revoke`.
  - Members per graph with a **role**: reader (recall, browse), writer (create, edit, disable,
    reinforce, restore, layout), admin (rules, delete, members, rename).
  - Personal tokens, shown once and stored hashed; revoking one takes effect at once. The web UI keeps
    the token in an HttpOnly, SameSite=Strict cookie, never in a URL.
  - Refuses plain HTTP off localhost (give `--tls-cert/--tls-key`, or `--behind-https-proxy`).
  - **Edits** carry the version they were made on; a stale one is refused with the current node and
    logged in the JOURNAL. **Bumps** never conflict: one use per member per day, one reinforcement per
    member (with a note naming the assessment).
  - Every **revision** is kept and any writer can restore one. Deleting is admin-only, and a **deleted
    node** can be restored for 30 days.
  - Only admins can make a node a **rule** (`pin` / `rule:`), and each rule change is its own JOURNAL
    entry (ADR 0003).
  - Serves the existing web UI with the same `/api` routes.
- **Shared graphs in `kb.py`** (`web/remote.py`, stdlib only). Name them `<server>/<graph>`; a bare name
  is always personal. `manifest`, `query`, `get`, `use`, `add` and `reinforce --note` work on them, plus
  new `put` (version-checked edit), `publish` (personal → new shared graph, once) and `export`
  (shared → new personal graph, once). A recall across both kinds merges each graph's ranking by position.
- **Hooks** read a shared graph only when the project's `.claude/one-for-all.json` lists it. Injected shared
  rules name their graph and author. A hook waits at most 1.5 s for the server, then uses the last copy,
  marked `cached <age>`. Writes while the server is unreachable fail, and nothing is queued.
- **Web UI on a shared graph:** token sign-in, author and version on each node, History with Restore,
  controls hidden by role, a conflicting save shows the newer version and keeps your text, Tidy warns
  that it re-lays the graph for every member, and a reader's drags are not saved.
- **Personal graphs search faster.** A disposable SQLite index (`.search-index.sqlite`, beside `nodes/`)
  narrows which files `query` and the prompt hook read. Results are identical to a full scan, hand edits
  are seen, and deleting the file is always safe. At 20,000 nodes a search went from 8.5 s to 0.7–1.4 s.
- **Docs:** `docs/adr/0001-0003` (why an embedded SQLite + Tantivy engine, why only the server is Rust,
  why only admins make rules), README "Shared graphs".

### Upgrading
- Personal graphs need nothing. The first search on a large graph builds the index once (about 10 s at
  5,000 nodes, 30 s at 20,000).
- To share: build the server (`cd server && cargo build --release`), `add-user` yourself, list the
  server in `~/.claude/one-for-all-servers.json`, save your token in `~/.claude/one-for-all-tokens/<server>`
  with mode 600, then `kb.py publish default <server>/<graph>`.

### Known limitations
- The graph server doesn't write `INDEX.md`; `kb.py export` rebuilds it locally.
- `link`, `pin` and `reindex` work on personal graphs only; on a shared graph use `put` or the web UI.
- Any user with a token can create a new shared graph.
- On SQLite older than 3.34 the personal index is skipped and search falls back to the full scan.
- HTTPS mode and the shared web UI have not been tried in a real browser with a real certificate.

### Notes
- Tests: `./tests/run.sh`, 14 suites, adding `search_index_test.py`, `shared_client_test.py` and
  `shared_ui_harness.js`; `cd server && cargo test` runs 14 Rust tests (3 unit, 11 black-box HTTP).

**Full changelog:** https://github.com/vivashu27/One_For_All/compare/v1.3.0...v1.4.0

## [1.3.0] - 2026-12-05

- `kb.py` writes nodes as well as reading them: `add`, `reinforce` and `link`. The web UI's
  **+ New node** goes through the same `create_node`, so every node gets the full schema.

## [1.2.0] - 2026-11-27

- Phases and rules: nodes get `phase:` and an optional `rule:`; hooks inject standing rules per
  assessment phase in projects that opt in with `.claude/one-for-all.json`.

## [1.1.0] - 2026-11-27

- Static graph layout with saved, mergeable positions (`layout.json`); `kb.py` becomes the single
  node store with atomic writes and `kb.py reindex`.

## [1.0.0] - 2026-10-29

- First release: `/build-knowledge`, `/induce-knowledge`, `/recall-knowledge`, `/serve-knowledge`,
  multiple graphs, the SessionStart hook; Python stdlib and vanilla JS only.

[1.5.0]: https://github.com/vivashu27/One_For_All/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/vivashu27/One_For_All/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/vivashu27/One_For_All/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/vivashu27/One_For_All/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/vivashu27/One_For_All/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/vivashu27/One_For_All/releases/tag/v1.0.0
