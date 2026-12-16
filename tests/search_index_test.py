"""The personal graph's disposable search index: a prefilter that must never change what recall returns."""
import os, shutil, sys, tempfile, argparse, io, contextlib
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="kbsearch-")
os.environ["HOME"] = HOME
os.environ["BBK_KB"] = os.path.join(HOME, "kb")
sys.path.insert(0, os.path.join(ROOT, "web"))
import kb

ok = []
ck = lambda n, c: ok.append((n, bool(c)))
DEF = kb.DEFAULT_KB
shutil.copytree(os.path.join(ROOT, "knowledge-seed"), DEF, dirs_exist_ok=True)
DB = os.path.join(DEF, kb.SEARCH_DB)


def scan(terms):
    return {n["slug"] for n in kb.load_nodes(DEF) if kb.relevance(n, terms) > 0}


def query_out(q):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        kb.cmd_query(argparse.Namespace(kb=None, graph=None, terms=q, top=0, type=None, phase=None, json=True))
    return buf.getvalue()


try:
    queries = ["ssrf cloud metadata", "oauth", "idor graphql", "burp", "access", "zzzqqq", "auth"]
    for q in queries:
        t = kb.tokenize(q)
        ck(f"index finds every node the scan matches: {q}", scan(t) <= (kb.search_candidates(DEF, t) or set()))
    ck("index file is beside nodes/", os.path.isfile(DB))

    # query output is identical with and without the index
    with_index = [query_out(q) for q in queries]
    os.remove(DB)
    real = kb.search_candidates
    kb.search_candidates = lambda *a: None
    try:
        without = [query_out(q) for q in queries]
    finally:
        kb.search_candidates = real
    ck("query output unchanged by the index", with_index == without)

    # a hand edit, a new node and a deletion are all picked up on the next search
    p = os.path.join(DEF, "nodes", "burp-autorize.md")
    open(p, "a").write("\nmentions xyzzyplugh here\n")
    ck("hand edit picked up", kb.search_candidates(DEF, ["xyzzyplugh"]) == {"burp-autorize"})
    shutil.copy(p, os.path.join(DEF, "nodes", "copy-node.md"))
    ck("new file picked up", kb.search_candidates(DEF, ["xyzzyplugh"]) == {"burp-autorize", "copy-node"})
    os.remove(os.path.join(DEF, "nodes", "copy-node.md"))
    ck("deleted file dropped", kb.search_candidates(DEF, ["xyzzyplugh"]) == {"burp-autorize"})

    # terms the trigram index can't answer fall back to a full scan
    ck("2-letter term -> no prefilter", kb.search_candidates(DEF, ["js"]) is None)
    ck("no terms -> no prefilter", kb.search_candidates(DEF, []) is None)

    # a corrupt index is never fatal: this call scans, the next one rebuilds
    open(DB, "wb").write(b"not a database at all" * 100)
    ck("corrupt index -> no prefilter", kb.search_candidates(DEF, ["oauth"]) is None)
    ck("corrupt index rebuilt next time", kb.search_candidates(DEF, ["oauth"]) == scan(["oauth"]))

    # a missing graph has no index and no crash
    ck("missing graph -> no prefilter", kb.search_candidates(os.path.join(HOME, "nope"), ["oauth"]) is None)

    # load_nodes(only=...) reads just the named nodes
    ck("load_nodes(only) limits the read", [n["slug"] for n in kb.load_nodes(DEF, only={"burp-autorize"})] == ["burp-autorize"])
finally:
    shutil.rmtree(HOME, ignore_errors=True)

for n, c in ok:
    print(("  [PASS] " if c else "  [FAIL] ") + n)
print("ALLPASS" if all(c for _, c in ok) else "SOME-FAILED")
