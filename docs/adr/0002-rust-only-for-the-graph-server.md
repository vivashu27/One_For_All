# Only the graph server is written in Rust; the plugin stays stdlib Python

The graph server (concurrent writes, auth, search) is Rust. The plugin side (`kb.py`, the hooks, `/serve-knowledge`) stays Python standard library on Python 3.8+. A Claude Code plugin is installed by cloning its repo and must work with no build step on every platform; a Rust client would need prebuilt binaries per OS and CPU, and a missing one would make every hook silently do nothing. The only cost is hook start-up (~30-50 ms for Python against ~2 ms for Rust), which can be revisited if it ever hurts.
