"""The node format against tests/node_format.json. server/src/fm.rs runs the same file, so the
Python and Rust readers can't drift apart (docs/adr/0002)."""
import datetime, json, os, shutil, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="kbfmt-")
os.environ["HOME"] = HOME
os.environ["BBK_KB"] = KB = os.path.join(HOME, "kb")
sys.path.insert(0, os.path.join(ROOT, "web"))
import kb

ok = []
ck = lambda n, c: ok.append((n, bool(c)))
with open(os.path.join(ROOT, "tests", "node_format.json"), encoding="utf-8") as fh:
    fixture = json.load(fh)
today = datetime.date.fromisoformat(fixture["today"])


def cli(*args):
    r = subprocess.run([sys.executable, os.path.join(ROOT, "web", "kb.py"), *args], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


try:
    for c in fixture["cases"]:
        try:
            meta, body = kb.parse_frontmatter(c["raw"])
            got = {"meta": {k: meta.get(k) for k in c["meta"]}, "summary": kb.extract_summary(body),
                   "priority": kb.priority_score(meta, today), "enabled": kb.enabled(meta),
                   "phases": kb.node_phases({"meta": meta}), "is_rule": kb.is_rule(meta)}
            bad = {k: v for k, v in got.items() if v != c[k]}
            bad.update({k: meta[k] for k in c.get("absent", []) if k in meta})
        except Exception as e:
            bad = repr(e)
        ck(c["name"] + (f"  got {bad}" if bad else ""), not bad)

    # ---- one bad node stays one node: the rest of the graph is still recalled
    kb.create_node(KB, "good-node", "Good graphql node", "technique", summary="graphql")
    nd = os.path.join(KB, "nodes")
    with open(os.path.join(nd, "hand-edited.md"), "w") as fh:
        fh.write("---\nid: hand-edited\ntags: graphql\nreinforced: -1\n---\n\ngraphql\n")
    with open(os.path.join(nd, "not-utf8.md"), "wb") as fh:
        fh.write(b"---\nid: not-utf8\n---\n\ngraphql \xff\n")
    code, out = cli("query", "graphql")
    ck("query survives hand-edited and unreadable nodes", code == 0 and "good-node" in out and "hand-edited" in out)
    ck("an unreadable node is named, not hidden", "not-utf8" in out)
    code, out = cli("manifest")
    ck("manifest survives them too", code == 0 and "good-node" in out)
finally:
    shutil.rmtree(HOME, ignore_errors=True)

for n, c in ok:
    print(("  [PASS] " if c else "  [FAIL] ") + n)
print("ALLPASS" if all(c for _, c in ok) else "SOME-FAILED")
