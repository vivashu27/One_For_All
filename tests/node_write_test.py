"""In-process tests at the kb module seam: the Node write interface (create, reinforce, link)."""
import os, shutil, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="kbwrite-")
os.environ["HOME"] = HOME                       # sandbox: graph paths resolve at import
os.environ.pop("BBK_KB", None)
sys.path.insert(0, os.path.join(ROOT, "web"))
import kb
import datetime

ok = []
ck = lambda n, c: ok.append((n, bool(c)))
TODAY = datetime.date.today().isoformat()
DEF = kb.DEFAULT_KB
os.makedirs(os.path.join(DEF, "nodes"))

def meta(slug):
    return kb.parse_frontmatter(open(kb.node_path(DEF, slug)).read())

try:
    # ---- create: one schema owner, every field the skill's schema names
    p = kb.create_node(DEF, "jwt-none-alg", "JWT alg:none bypass", "technique",
                       tags=["jwt", "auth"], summary="Servers that accept alg none.",
                       phase=["hunt"], rule="Try alg:none on every JWT.")
    m, body = meta("jwt-none-alg")
    ck("create writes nodes/<slug>.md", p == os.path.join(DEF, "nodes", "jwt-none-alg.md"))
    ck("create sets id = slug", m["id"] == "jwt-none-alg")
    ck("create keeps a colon in the title", m["title"] == "JWT alg:none bypass")
    ck("create sets phase and rule", m["phase"] == ["hunt"] and m["rule"] == "Try alg:none on every JWT.")
    ck("create starts counters at zero, unpinned, enabled",
       m["reinforced"] == 0 and m["uses"] == 0 and m["pin"] is False and m["enabled"] is True)
    ck("create stamps dates and source",
       m["created"] == TODAY and m["updated"] == TODAY and m["source"] == "assessment")
    ck("create defaults confidence to low", m["confidence"] == "low")
    ck("create writes the summary the loader reads",
       kb.load_nodes(DEF)[0]["summary"] == "Servers that accept alg none.")
    ck("create scaffolds the technique sections", "## Steps" in body and "## Gotchas" in body)

    kb.create_node(DEF, "plain-tool", "Plain", "tool")
    m, body = meta("plain-tool")
    ck("create without phase tags every phase", m["phase"] == ["all"])
    ck("create without rule leaves rule empty", m.get("rule") == "")
    ck("tool scaffold gets tool sections", "## Key commands or config" in body)

    try:
        kb.create_node(DEF, "plain-tool", "Again", "tool")
        ck("create refuses an existing node", False)
    except FileExistsError:
        ck("create refuses an existing node", "Again" not in open(kb.node_path(DEF, "plain-tool")).read())
    for bad, args in [("bad type", ("ok-slug", "T", "nonsense")), ("bad slug", ("../x", "T", "tool")),
                      ("bad phase", ("ok-slug", "T", "tool"))]:
        try:
            kb.create_node(DEF, *args, **({"phase": ["lunch"]} if bad == "bad phase" else {}))
            ck(f"create rejects {bad}", False)
        except ValueError:
            ck(f"create rejects {bad}", not os.path.exists(os.path.join(DEF, "nodes", "ok-slug.md")))

    kb.create_node(DEF, "inject", "evil\nenabled: false", "tool", tags=["a, b]", "c"],
                   rule="line one\nconfidence: high")
    m, _ = meta("inject")
    ck("newlines in a value cannot add frontmatter keys",
       m["enabled"] is True and m["confidence"] == "low" and m["title"] == "evil enabled: false")
    ck("a tag cannot split into two", m["tags"] == ["a b", "c"])

    # ---- reinforce: counter, date and the confidence ladder in one call
    kb.set_meta(kb.node_path(DEF, "plain-tool"), {"updated": "2020-01-01"})
    r1 = kb.reinforce_node(DEF, "plain-tool")
    m, _ = meta("plain-tool")
    ck("reinforce bumps the count and dates the node", m["reinforced"] == 1 and m["updated"] == TODAY)
    ck("first reinforce lifts low to medium", m["confidence"] == "medium" and r1 == (1, "medium"))
    ck("second reinforce reaches high", kb.reinforce_node(DEF, "plain-tool") == (2, "high"))
    ck("reinforce never lowers high", kb.reinforce_node(DEF, "plain-tool") == (3, "high"))
    kb.create_node(DEF, "seeded", "S", "reference", confidence="seed")
    ck("reinforce lifts seed to medium", kb.reinforce_node(DEF, "seeded") == (1, "medium"))
    try:
        kb.reinforce_node(DEF, "no-such-node")
        ck("reinforce on a missing node raises", False)
    except FileNotFoundError:
        ck("reinforce on a missing node raises", True)

    # ---- link: reciprocal related edges, idempotent
    kb.set_meta(kb.node_path(DEF, "seeded"), {"updated": "2020-01-01"})
    added = kb.link_nodes(DEF, "jwt-none-alg", "seeded")
    ck("link adds the edge both ways",
       meta("jwt-none-alg")[0]["related"] == ["seeded"] and meta("seeded")[0]["related"] == ["jwt-none-alg"])
    ck("link dates both nodes", meta("seeded")[0]["updated"] == TODAY and added is True)
    ck("link again changes nothing",
       kb.link_nodes(DEF, "seeded", "jwt-none-alg") is False and meta("seeded")[0]["related"] == ["jwt-none-alg"])
    kb.link_nodes(DEF, "seeded", "plain-tool")
    ck("link appends to existing edges", meta("seeded")[0]["related"] == ["jwt-none-alg", "plain-tool"])
    ck("the graph view sees the edge", any(e == {"source": "jwt-none-alg", "target": "seeded"} or
       e == {"source": "seeded", "target": "jwt-none-alg"} for e in
       [{"source": n["slug"], "target": r} for n in kb.load_nodes(DEF) for r in kb.graph_node(n)["related"]]))
    for name, args, exc in [("a missing node", ("seeded", "ghost"), FileNotFoundError),
                            ("a node to itself", ("seeded", "seeded"), ValueError)]:
        try:
            kb.link_nodes(DEF, *args)
            ck(f"link refuses {name}", False)
        except exc:
            ck(f"link refuses {name}", "ghost" not in str(meta("seeded")[0]["related"]))
    try:
        kb.create_node(DEF, "bad-rel", "B", "tool", related=["not a slug"])
        ck("create rejects a related entry that is not a slug", False)
    except ValueError:
        ck("create rejects a related entry that is not a slug", not os.path.exists(os.path.join(DEF, "nodes", "bad-rel.md")))

    # ---- review fixes: hand-written lists, file safety, self-links
    p = kb.create_node(DEF, "hand-made", "H", "tool")
    kb.set_meta(p, {"related": "plain-tool"})          # bare scalar, as a hand edit leaves it
    kb.link_nodes(DEF, "hand-made", "seeded")
    ck("link keeps a bare related: value as one slug", meta("hand-made")[0]["related"] == ["plain-tool", "seeded"])
    kb.set_meta(p, {"related": "plain-tool"})
    ck("the graph view reads a bare related: value as one edge",
       [kb.graph_node(n)["related"] for n in kb.load_nodes(DEF) if n["slug"] == "hand-made"] == [["plain-tool"]])
    ck("a new node is owner-only, like every other node write",
       os.stat(kb.create_node(DEF, "perm-check", "P", "tool")).st_mode & 0o777 == 0o600)
    real_link = os.link
    def boom(*a):
        raise OSError("disk full")
    os.link = boom
    try:
        kb.create_node(DEF, "half-written", "H", "tool")
    except OSError:
        pass
    finally:
        os.link = real_link
    nd = os.path.join(DEF, "nodes")
    ck("a failed create leaves no node and no temp file",
       not os.path.exists(os.path.join(nd, "half-written.md")) and not [f for f in os.listdir(nd) if f.startswith(".tmp-")])
    ck("a failed create can be retried", os.path.exists(kb.create_node(DEF, "half-written", "H", "tool")))
    try:
        kb.create_node(DEF, "selfy", "S", "tool", related=["selfy"])
        ck("create rejects a node related to itself", False)
    except ValueError:
        ck("create rejects a node related to itself", not os.path.exists(os.path.join(nd, "selfy.md")))
    try:
        kb.create_node(DEF, "num-phase", "N", "tool", phase=[1])
        ck("create rejects a non-text phase with ValueError", False)
    except ValueError:
        ck("create rejects a non-text phase with ValueError", not os.path.exists(os.path.join(nd, "num-phase.md")))

    # ---- CLI: the interface BUILD-mode agents call; one graph, INDEX rebuilt
    KBPY = os.path.join(ROOT, "web", "kb.py")
    env = {**os.environ, "HOME": HOME}
    cli = lambda *a: subprocess.run([sys.executable, KBPY, *a], capture_output=True, text=True, env=env)
    r = cli("add", "cli-lesson", "--title", "Check CORS", "--type", "lesson", "--tags", "cors,api",
            "--phase", "hunt,report", "--rule", "Test credentialed CORS on every API.",
            "--summary", "Credentialed CORS reflection.", "--related", "seeded")
    m, _ = meta("cli-lesson")
    ck("cli add writes the node", r.returncode == 0 and m["phase"] == ["hunt", "report"]
       and m["tags"] == ["cors", "api"] and m["rule"] == "Test credentialed CORS on every API.")
    ck("cli add rebuilds INDEX", "[[cli-lesson]]" in open(os.path.join(DEF, "INDEX.md")).read())
    r = cli("add", "cli-lesson", "--title", "x")
    ck("cli add on an existing node fails cleanly", r.returncode == 1 and "already exists: cli-lesson" in r.stderr
       and "Traceback" not in r.stderr)
    ck("cli reinforce names the missing node", "not found: ghost-a" in cli("reinforce", "ghost-a").stderr)
    r = cli("add", "cli-x", "--phase", "lunch")
    ck("cli add rejects a bad phase cleanly", r.returncode == 1 and "Traceback" not in r.stderr
       and not os.path.exists(kb.node_path(DEF, "cli-x")))
    r = cli("add", "cli-self", "--related", "cli-self")
    ck("cli add --related <own slug> fails before writing", r.returncode == 1
       and not os.path.exists(kb.node_path(DEF, "cli-self")))
    r = cli("add", "cli-pinned", "--type", "workflow", "--pin", "--related", "typo-slug")
    ck("cli add --pin pins the node", meta("cli-pinned")[0]["pin"] is True)
    ck("cli add names a related slug that does not exist", "typo-slug" in r.stdout)
    r = cli("reinforce", "cli-lesson")
    ck("cli reinforce reports the ladder", r.returncode == 0 and "medium" in r.stdout
       and "(low · 0)" not in open(os.path.join(DEF, "INDEX.md")).read().split("[[cli-lesson]]")[1].split("\n")[0])
    r = cli("link", "cli-lesson", "plain-tool")
    ck("cli link writes both edges", r.returncode == 0 and "cli-lesson" in meta("plain-tool")[0]["related"])
    r = cli("reinforce", "ghost")
    ck("cli reinforce on a missing node fails cleanly", r.returncode == 1 and "Traceback" not in r.stderr)
    r = cli("--graph", "default,other", "add", "two-graphs", "--title", "x")
    ck("cli writes refuse more than one graph", r.returncode == 1 and "one" in r.stderr)
    r = cli("--graph", "nope", "add", "nope-node", "--title", "x")
    ck("cli writes refuse a graph that does not exist", r.returncode == 1
       and not os.path.exists(os.path.join(kb.GRAPHS_ROOT, "nope")))
finally:
    shutil.rmtree(HOME, ignore_errors=True)

for n, c in ok:
    print(("  [PASS] " if c else "  [FAIL] ") + n)
print("ALLPASS" if all(c for _, c in ok) else "SOME-FAILED")
