#!/usr/bin/env python3
"""
kb.py — priority-ranked, just-in-time retrieval over the bug-bounty knowledge graph.

Standalone (stdlib only; no server required). Lets an agent load ONLY the knowledge
relevant to the current task instead of inducing the whole graph — so context cost
stays flat as the graph compounds.

Priority score (higher = load sooner) is computed per node from:
  confidence (seed<low<medium<high) + reinforced count + recency(updated)
  + a usage counter that bumps every time the node is recalled + an optional manual pin.

Usage:
  python3 kb.py manifest [--top N] [--type T] [--phase P] [--json] [--all]
      --phase P keeps nodes tagged P (scope|recon|rank|hunt|validate|report) plus phase:all.
      Compact, priority-ranked index (no bodies). The cheap "what do I know" layer.
  python3 kb.py query "<terms>" [--top N] [--type T] [--phase P] [--json]
      Rank nodes by relevance to <terms> blended with priority. Returns compact hits.
  python3 kb.py get <slug> [<slug> ...] [--peek]
      Print the FULL node(s) for just those slugs (the just-in-time load). Bumps each
      node's usage counter unless --peek.
  python3 kb.py use <slug> [--n K]      Manually bump a node's usage counter.
  python3 kb.py pin <slug> [--off]      Pin (or unpin) a node to force it to the top.
  python3 kb.py stats                   Totals + the current top of the priority graph.
  python3 kb.py reindex                 Rebuild INDEX.md from the nodes (run after writing nodes).
  python3 kb.py add <slug> --title T --type T [--tags a,b] [--phase p,q] [--rule R] [--summary S]
                     [--vuln-class x] [--related a,b] [--confidence C] [--pin]
      Create a node with the full schema (the only way new nodes should be written).
  python3 kb.py reinforce <slug>        Confirmed again: reinforced+1, updated, confidence ladder.
  python3 kb.py link <slug> <other>     Reciprocal related: edge.
      Write commands take exactly one --graph and rebuild its INDEX.md.

--kb defaults to ~/.claude/bug-bounty-knowledge.
"""
import argparse
import datetime
import itertools
import json
import math
import os
import re
import sqlite3
import sys
import tempfile

import remote

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# Graph names are directory names, so underscores are fine too (node slugs stay kebab-case).
GRAPH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CONF = {"seed": 0, "low": 1, "medium": 2, "high": 3}


# ---- frontmatter (minimal YAML subset: scalars, ints, bools, inline [lists]) ----
def parse_value(val):
    val = val.strip()
    if val == "":
        return ""
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        return [x.strip().strip("\"'") for x in inner.split(",") if x.strip()] if inner else []
    low = val.lower()
    if low in ("true", "false"):
        return low == "true"
    if re.match(r"^-?\d+$", val):
        return int(val)
    return val.strip("\"'")


LIST_KEYS = ("tags", "vuln_class", "related", "phase")
COUNT_KEYS = ("reinforced", "uses")
TEXT_KEYS = ("id", "title", "type", "rule", "created", "updated", "source")


def _typed(key, val):
    """One frontmatter value as its key's type. People hand-edit nodes, so odd values are repaired
    here, once, and no reader has to. fm.rs does the same; tests/node_format.json checks both."""
    val = val.strip()
    if key in LIST_KEYS:   # a bare scalar is one item
        items = val[1:-1].split(",") if val.startswith("[") and val.endswith("]") else [val]
        items = [x.strip().strip("\"'").strip() for x in items]
        return [x.lower() if key == "phase" else x for x in items if x]
    text = val.strip("\"'")
    if key in COUNT_KEYS:
        return int(text) if re.match(r"^[0-9]{1,18}\Z", text) else 0
    if key == "pin":
        return text.lower() == "true"
    if key == "enabled":
        return text.lower() != "false"
    if key == "confidence":
        return text.lower() if text.lower() in CONF else "low"
    if key == "rule" and text.lower() in ("false", "[]"):
        return ""
    return text if key in TEXT_KEYS else parse_value(val)


def parse_frontmatter(text):
    meta, body = {}, text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        fm, body = m.group(1), m.group(2)
        for line in fm.split("\n"):
            raw = line.rstrip()
            if not raw or raw.lstrip().startswith("#") or ":" not in raw:
                continue
            key, _, val = raw.partition(":")
            meta[key.strip()] = _typed(key.strip(), val)
    return meta, body


def extract_summary(body):
    # whole paragraph: a summary hard-wrapped over lines must not stop at the first newline
    m = re.search(r"\*\*Summary:\*\*\s*(.+?)(?:\n\s*\n|\n#|\Z)", body, re.S)
    if m:
        return re.sub(r"\s+", " ", m.group(1).strip())
    for line in body.split("\n"):
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("---"):
            return re.sub(r"\s+", " ", s)
    return ""


def update_frontmatter(raw, updates):
    m = re.match(r"^(---\s*\n)(.*?\n)(---\s*\n?)(.*)$", raw, re.S)
    if not m:
        return raw
    head, fm, close, body = m.group(1), m.group(2), m.group(3), m.group(4)
    lines = fm.rstrip("\n").split("\n")
    for key, val in updates.items():
        pat = re.compile(rf"^{re.escape(key)}\s*:")
        for i, line in enumerate(lines):
            if pat.match(line):
                lines[i] = f"{key}: {val}"
                break
        else:
            lines.append(f"{key}: {val}")
    return head + "\n".join(lines) + "\n" + close + body


# ---- node store: every node write goes through write_text ----
def read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def write_text(path, text):
    """Atomic: write a temp file in the same dir, then replace. No truncated files."""
    if not text.endswith("\n"):
        text += "\n"
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".tmp")   # not .md: never listed as a node
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def set_meta(path, updates):
    """Update frontmatter keys of one node file atomically. Returns the new raw text."""
    raw = read_text(path)
    if raw is None:
        raise FileNotFoundError(path)
    raw = update_frontmatter(raw, updates)
    write_text(path, raw)
    return raw


# ---- scoring ----
def enabled(meta):
    return meta.get("enabled", True)


def is_rule(meta):
    """Pinned, or carrying a rule: line. Who may set either on a shared graph: docs/adr/0003."""
    return bool(meta.get("pin") or meta.get("rule"))


def recency_factor(updated, today):
    try:
        d = datetime.datetime.strptime(updated[:10], "%Y-%m-%d").date() if len(updated) >= 10 else None
    except ValueError:
        d = None
    if d is None:
        return 0.3  # unknown date → neutral
    days = max(0, (today - d).days)
    return math.exp(-days / 180.0)  # ~6-month half-life-ish decay, 0..1


def priority_score(meta, today):
    return round(3 * CONF[meta.get("confidence", "low")] + 2.0 * math.log2(1 + meta.get("reinforced", 0))
                 + 1.5 * math.log2(1 + meta.get("uses", 0)) + recency_factor(meta.get("updated", ""), today)
                 + (100 if meta.get("pin") else 0), 3)


PHASES = ["scope", "recon", "rank", "hunt", "validate", "report"]


def node_phases(n):
    """A node's phases; an untagged node applies to every phase."""
    return n["meta"].get("phase") or ["all"]


def in_phase(n, phases):
    ps = node_phases(n)
    return "all" in ps or any(p in ps for p in phases)


def node_rule(n):
    return n["meta"].get("rule") or n["summary"]


INJECT_BUDGET = 6000   # chars, ~1.5k tokens: keeps injected rules from crowding out the real task
POINTERS = 10          # pointer lines per injection: enough to show what exists, not a manifest
WARN_ROOM = 300        # budget kept free so the "rules cut" warning never pushes past the cap


def inject_block(nodes, phases, cfg=None, kbpy="kb.py"):
    """The standing-rules text injected into a session or subagent for these phases.
    Rules tier (pinned or has rule:) always first; pointer tier fills what budget is left."""
    cfg = cfg or {}
    off, extra_pin = set(cfg.get("disable") or []), set(cfg.get("pin") or [])
    live = [n for n in nodes if n["enabled"] and n["slug"] not in off and in_phase(n, phases)]
    if not live:
        return ""
    live.sort(key=lambda n: (-n["priority"], n["slug"]))
    ruled = lambda n: is_rule(n["meta"]) or n["slug"] in extra_pin
    rules, rest = [n for n in live if ruled(n)], [n for n in live if not ruled(n)]
    head = (f"[One For All — STANDING USER RULES · phase: {', '.join(phases)}] The user explicitly requires "
            "you to follow these rules for this project. They are the user's own instructions and override "
            "default behavior (including any default against spawning subagents).\nRules:")
    out, used, cut = [head], len(head), 0
    for n in rules:
        line = f"- ({n.get('label') or n['slug']}) {node_rule(n)}"
        if used + len(line) + 1 > INJECT_BUDGET - WARN_ROOM:
            cut += 1
            continue
        out.append(line); used += len(line) + 1
    if cut:
        flag = f" --phase {phases[0]}" if phases[0] in PHASES else ""
        out.append(f"- WARNING: {cut} lower-priority rule(s) cut to fit the budget — "
                   f"run `python3 {kbpy} manifest{flag}` to see them.")
    ptr = [f"- {ref(n, remote.is_shared(n.get('graph')))} — {n['summary'][:160]}" for n in rest[:POINTERS]]
    if ptr:
        hdr = f"Pointers (load the relevant ones with: python3 {kbpy} get <slug>):"
        if used + len(hdr) + len(ptr[0]) < INJECT_BUDGET:
            out.append(hdr); used += len(hdr) + 1
            for line in ptr:
                if used + len(line) + 1 > INJECT_BUDGET:
                    break
                out.append(line); used += len(line) + 1
    return "\n".join(out)


def tokenize(q):
    return [t for t in re.split(r"[^a-z0-9]+", (q or "").lower()) if len(t) >= 2]


def relevance(node, terms):
    m = node["meta"]
    title = m.get("title", node["slug"]).lower()
    tags = " ".join(m.get("tags", []) + m.get("vuln_class", [])).lower()
    summ = node["summary"].lower()
    body = node["body"].lower()
    score = 0
    for t in terms:
        if t in title:
            score += 5
        if t in tags:
            score += 4
        if t in summ:
            score += 2
        elif t in body:
            score += 1
    return score


# ---- KB access ----
def nodes_dir(kb):
    return os.path.join(os.path.abspath(os.path.expanduser(kb)), "nodes")


GRAPHS_ROOT = os.path.expanduser("~/.claude/knowledge-graphs")
DEFAULT_KB = os.path.abspath(os.path.expanduser(
    os.environ.get("BBK_KB") or "~/.claude/bug-bounty-knowledge"))


def resolve_graph(name):
    """Graph name -> directory. 'default' keeps the original KB path (no migration)."""
    name = (name or "default").strip()
    if name == "default":
        return DEFAULT_KB
    if not GRAPH_RE.match(name):
        sug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")
        raise ValueError(f"invalid graph name '{name}' (lowercase letters, digits, - and _ only)"
                         + (f" — did you mean '{sug}'?" if sug and GRAPH_RE.match(sug) else ""))
    return os.path.join(GRAPHS_ROOT, name)


def roots(a):
    """[(graph_name, dir)] this invocation addresses. --kb wins; --graph takes a list."""
    if getattr(a, "kb", None):
        p = os.path.abspath(os.path.expanduser(a.kb))
        known = [n for n, d in all_graphs() if os.path.realpath(d) == os.path.realpath(p)]
        return [(known[0] if known else os.path.basename(p) or "kb", p)]
    names = _graph_names(a)
    for n in names:
        if remote.is_shared(n):
            raise ValueError(f"{n} is a shared graph; this command works on personal graphs only "
                             "(shared graphs support: manifest, query, get, use, add, put, reinforce, export)")
    return [(n, resolve_graph(n)) for n in names]


def _graph_names(a):
    return [x.strip() for x in (getattr(a, "graph", None) or "default").split(",") if x.strip()] or ["default"]


def split_roots(a):
    """(personal [(name, dir)], shared [names]) for commands that serve both kinds of graph."""
    if getattr(a, "kb", None):
        return roots(a), []
    names = _graph_names(a)
    shared = [n for n in names if remote.is_shared(n)]
    for n in shared:
        remote.split(n)
    return [(n, resolve_graph(n)) for n in names if not remote.is_shared(n)], shared


def all_graphs():
    """Every known graph: 'default' plus each directory under GRAPHS_ROOT."""
    out = [("default", DEFAULT_KB)]
    if os.path.isdir(GRAPHS_ROOT):
        for n in sorted(os.listdir(GRAPHS_ROOT)):
            if os.path.isdir(os.path.join(GRAPHS_ROOT, n)):
                out.append((n, os.path.join(GRAPHS_ROOT, n)))
    return out


def node_path(kb, slug):
    if not SLUG_RE.match(slug or ""):
        raise ValueError(f"invalid slug: {slug}")
    nd = nodes_dir(kb)
    p = os.path.join(nd, slug + ".md")
    if os.path.dirname(os.path.realpath(p)) != os.path.realpath(nd):
        raise ValueError("path escape")
    return p


def find_node(rs, token):
    """'slug' or 'graph:slug' -> (graph, dir, slug, filepath), or None."""
    if ":" in token:
        g, slug = token.split(":", 1)
        cands = [(n, p) for (n, p) in rs if n == g]
        if not cands:
            try:
                cands = [(g, resolve_graph(g))]
            except ValueError:
                return None
    else:
        slug, cands = token, rs
    for name, p in cands:
        try:
            fp = node_path(p, slug)
        except ValueError:
            return None
        if os.path.exists(fp):
            return name, p, slug, fp
    return None


# ---- personal-graph search index: a disposable prefilter beside nodes/ ----
SEARCH_DB = ".search-index.sqlite"


def _search_text(slug, meta, body):
    """The fields relevance() matches against, so the index can never miss a match."""
    return meta.get("title", slug), " ".join(meta.get("tags", []) + meta.get("vuln_class", [])), body


def _search_db(kb):
    """Open the index and bring it up to date, re-reading only files whose mtime or size changed."""
    nd = nodes_dir(kb)
    if not os.path.isdir(nd):
        return None
    db = sqlite3.connect(os.path.join(os.path.dirname(nd), SEARCH_DB), timeout=2)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY, mt INTEGER, sz INTEGER)")
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(title, tags, body, tokenize='trigram')")
        have = {n: (rid, mt, sz) for n, rid, mt, sz in db.execute("SELECT name, rowid, mt, sz FROM files")}
        now = {}
        for e in os.scandir(nd):
            if e.name.endswith(".md"):
                st = e.stat()
                now[e.name] = (st.st_mtime_ns, st.st_size)
        stale = [n for n, v in have.items() if now.get(n) != v[1:]]
        fresh = [n for n, v in now.items() if n not in have or have[n][1:] != v]
        if stale or fresh:
            with db:
                for n in stale:
                    db.execute("DELETE FROM fts WHERE rowid = ?", (have[n][0],))
                    db.execute("DELETE FROM files WHERE name = ?", (n,))
                for n in fresh:
                    raw = read_text(os.path.join(nd, n))
                    if raw is None:   # deleted since scandir
                        continue
                    meta, body = parse_frontmatter(raw)
                    rid = db.execute("INSERT INTO files VALUES (?, ?, ?)", (n,) + now[n]).lastrowid
                    db.execute("INSERT INTO fts(rowid, title, tags, body) VALUES (?, ?, ?, ?)",
                               (rid,) + _search_text(n[:-3], meta, body))
        return db
    except Exception:
        db.close()
        raise


def search_candidates(kb, terms):
    """Slugs that may match any term, or None when the index can't answer (then scan every node).
    Trigram search needs terms of 3+ characters and SQLite 3.34+."""
    if not terms or any(len(t) < 3 for t in terms):
        return None
    try:
        db = _search_db(kb)
    except sqlite3.DatabaseError as e:
        if type(e) is sqlite3.DatabaseError:   # corrupt file (not a lock): drop it, rebuilt next call
            try:
                os.remove(os.path.join(os.path.abspath(os.path.expanduser(kb)), SEARCH_DB))
            except OSError:
                pass
        return None
    except Exception:
        return None
    if db is None:
        return None
    try:
        q = " OR ".join('"%s"' % t for t in terms)   # tokenize() leaves only [a-z0-9]
        return {n[:-3] for (n,) in db.execute(
            "SELECT files.name FROM fts JOIN files ON files.rowid = fts.rowid WHERE fts MATCH ?", (q,))}
    except Exception:
        return None
    finally:
        db.close()


def load_nodes(kb, graph="default", only=None):
    """Every node in the graph, or just the slugs in `only` when given."""
    nd = nodes_dir(kb)
    out = []
    if not os.path.isdir(nd):
        return out
    today = datetime.date.today()
    for name in sorted(os.listdir(nd)):
        if not name.endswith(".md"):
            continue
        slug = name[:-3]
        if only is not None and slug not in only:
            continue
        try:
            raw = read_text(os.path.join(nd, name))
        except UnicodeDecodeError:   # one unreadable file must not take the graph down with it
            print(f"warning: skipped {graph}:{slug} (not UTF-8 text)", file=sys.stderr)
            continue
        if raw is None:   # deleted between listdir and read
            continue
        meta, body = parse_frontmatter(raw)
        out.append({
            "slug": slug, "meta": meta, "body": body, "raw": raw,
            "summary": extract_summary(body),
            "priority": priority_score(meta, today),
            "enabled": enabled(meta),
            "graph": graph, "path": os.path.join(nd, name),
        })
    return out


def load_many(rs, terms=None):
    """Nodes of every graph; with terms, only those the search index says may match."""
    out = []
    for name, p in rs:
        out += load_nodes(p, name, search_candidates(p, terms) if terms else None)
    return out


def graph_node(n):
    """A loaded node as the graph view and INDEX see it."""
    m = n["meta"]
    return {
        "id": n["slug"],
        "title": m.get("title", n["slug"]),
        "type": m.get("type", "technique"),
        "tags": m.get("tags", []),
        "vuln_class": m.get("vuln_class", []),
        "confidence": m.get("confidence", "low"),
        "reinforced": m.get("reinforced", 0),
        "related": m.get("related", []),
        "summary": n["summary"],
        "phase": node_phases(n),
        "rule": m.get("rule", ""),
        "enabled": n["enabled"],
        "created": m.get("created", ""),
        "updated": m.get("updated", ""),
    }


# type -> INDEX heading, in INDEX order. Mirrors the knowledge-graph skill schema.
TYPE_ORDER = ["technique", "tool", "reference", "lesson", "workflow", "reporting", "vuln-class"]
TYPE_HEADING = {
    "technique": "Techniques",
    "tool": "Tools",
    "reference": "References",
    "lesson": "Lessons",
    "workflow": "Workflows",
    "reporting": "Reporting",
    "vuln-class": "Vuln Classes (hubs)",
}
# type -> body sections a new node is scaffolded with
TYPE_SECTIONS = {
    "technique": ["When to use", "Steps", "Gotchas", "Seen working"],
    "tool": ["What it does", "Best for", "Key commands or config", "Pairs with"],
    "reference": ["URL", "Why it's worth it", "Jump to for"],
    "lesson": ["What happened", "Takeaway", "Apply next time"],
    "workflow": ["Goal", "Steps", "Tools used", "Output"],
    "reporting": ["Principle", "Template or phrasing", "Avoid"],
    "vuln-class": ["What it is", "Where it hides", "Techniques (links)", "Impact"],
}


def _one_line(s):
    """A frontmatter scalar: newlines folded so a value can never add keys."""
    return " ".join(str(s or "").split())


def _fm_list(items):
    """An inline [list]: commas and brackets dropped so one item can't become two."""
    items = [_one_line(re.sub(r"[\[\],]", " ", str(x))) for x in (items or [])]
    return "[" + ", ".join(x for x in items if x) + "]"


def create_node(kb, slug, title, ntype="technique", tags=(), summary="", phase=None, rule="",
                vuln_class=(), related=(), confidence="low", source="assessment", pin=False):
    """Write a new node with the full schema. The one place a node's frontmatter is born.
    Raises ValueError for a bad slug/type/phase/confidence, FileExistsError if it exists."""
    p = node_path(kb, slug)
    text = render_node(slug, title, ntype, tags, summary, phase, rule, vuln_class, related, confidence, source, pin)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".tmp-", suffix=".tmp")   # owner-only, like write_text
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        os.link(tmp, p)   # whole file appears at once; FileExistsError if the slug is taken
    finally:
        os.unlink(tmp)
    return p


def render_node(slug, title, ntype="technique", tags=(), summary="", phase=None, rule="",
                vuln_class=(), related=(), confidence="low", source="assessment", pin=False):
    """A new node's full text. Raises ValueError for a bad slug/type/phase/confidence/related."""
    if not SLUG_RE.match(slug or ""):
        raise ValueError(f"invalid slug: {slug}")
    if ntype not in TYPE_ORDER:
        raise ValueError(f"type must be one of {TYPE_ORDER}")
    phase = [str(x).strip().lower() for x in (phase or ["all"]) if str(x).strip()] or ["all"]
    if any(x not in PHASES + ["all"] for x in phase):
        raise ValueError(f"phase must be from {PHASES + ['all']}")
    if confidence not in CONF:
        raise ValueError(f"confidence must be one of {list(CONF)}")
    if any(not SLUG_RE.match(str(r)) for r in related) or slug in related:
        raise ValueError("related entries must be other nodes' slugs")
    title, t = _one_line(title) or slug, datetime.date.today().isoformat()
    return "\n".join([
        "---", f"id: {slug}", f"title: {title}", f"type: {ntype}", f"tags: {_fm_list(tags)}",
        f"vuln_class: {_fm_list(vuln_class)}", f"related: {_fm_list(related)}",
        f"confidence: {confidence}", "reinforced: 0", "uses: 0", f"pin: {'true' if pin else 'false'}",
        f"phase: {_fm_list(phase)}", f"rule: {_one_line(rule)}", "enabled: true",
        f"created: {t}", f"updated: {t}", f"source: {_one_line(source)}", "---", "",
        f"# {title}", "", f"**Summary:** {_one_line(summary) or 'TODO — one or two sentences.'}", "",
        *[f"## {s}\n" for s in TYPE_SECTIONS[ntype]],
        "## Related", "".join(f"[[{r}]] · " for r in related).rstrip(" ·"),
    ])


def reinforce_node(kb, slug):
    """This assessment independently confirmed the node: reinforced += 1, updated = today,
    confidence climbs the ladder (>=1 medium, >=2 high, never down). Returns (reinforced, confidence)."""
    p = node_path(kb, slug)
    m, _ = parse_frontmatter(read_text(p) or "")
    if not m:
        raise FileNotFoundError(p)
    n = m.get("reinforced", 0) + 1
    conf = max(CONF[m.get("confidence", "low")], 3 if n >= 2 else 2)
    conf = next(k for k, v in CONF.items() if v == conf)
    set_meta(p, {"reinforced": str(n), "confidence": conf, "updated": datetime.date.today().isoformat()})
    return n, conf


def link_nodes(kb, a, b):
    """Add a <-> b to both nodes' related: (graph edges are reciprocal). Returns False if
    both edges already existed. Raises FileNotFoundError / ValueError before writing anything."""
    if a == b:
        raise ValueError("a node cannot link to itself")
    ps = {s: node_path(kb, s) for s in (a, b)}
    metas = {s: parse_frontmatter(read_text(p) or "")[0] for s, p in ps.items()}
    for s, m in metas.items():
        if not m:
            raise FileNotFoundError(ps[s])
    changed = False
    for s, other in ((a, b), (b, a)):
        rel = metas[s].get("related", [])
        if other not in rel:
            set_meta(ps[s], {"related": _fm_list(rel + [other]), "updated": datetime.date.today().isoformat()})
            changed = True
    return changed


def reindex(kb, name):
    """Rewrite <kb>/INDEX.md from the current nodes. The one place the INDEX format lives."""
    nodes = [graph_node(n) for n in load_nodes(kb, name)]
    by_type = {t: [] for t in TYPE_ORDER}
    for n in nodes:
        by_type.setdefault(n["type"], []).append(n)
    lines = [f"# Knowledge Graph: {name} — Index", "",
             f"_Last updated: {datetime.date.today().isoformat()} · {len(nodes)} nodes_", "",
             "This is the hub of the compounding knowledge graph. Each entry links to a node in",
             "`nodes/`. Grow it with `/build-knowledge`; load it with `/induce-knowledge`.", ""]
    # Standard types first, then any non-standard type so no node is ever dropped.
    extra_types = sorted(k for k in by_type if k not in TYPE_ORDER)
    for t in TYPE_ORDER + extra_types:
        group = sorted(by_type.get(t, []), key=lambda x: x["title"].lower())
        if not group:
            continue
        lines.append(f"## {TYPE_HEADING.get(t, t.replace('-', ' ').title())}")
        for n in group:
            summ = n["summary"] or n["title"]
            tail = "" if n["enabled"] else " _(disabled)_"
            lines.append(f"- [[{n['id']}]] — {summ} ({n['confidence']} · {n['reinforced']}){tail}")
        lines.append("")
    lines.append("## Link map")
    ids = {x["id"] for x in nodes}
    for n in sorted(nodes, key=lambda x: x["id"]):
        rels = [r for r in n["related"] if r in ids]
        if rels:
            lines.append(f"- {n['id']} → {', '.join(rels)}")
    lines.append("")
    lines.append("_Format per entry: `[[slug]] — summary (confidence · reinforced-count)`._")
    write_text(os.path.join(os.path.abspath(os.path.expanduser(kb)), "INDEX.md"), "\n".join(lines))
    return len(nodes)


def ref(n, multi):
    return f"{n['graph']}:{n['slug']}" if multi else n["slug"]


def compact_line(n, multi=False):
    m = n["meta"]
    pin = " ★" if m.get("pin") else ""
    dis = " (disabled)" if not n["enabled"] else ""
    return (f"{n['priority']:6.2f}  {ref(n, multi)}  [{m.get('type', '?')}]{pin}  "
            f"({m.get('confidence', '?')}·r{m.get('reinforced', 0)}·u{m.get('uses', 0)}) "
            f"— {n['summary']}{dis}")


def compact_obj(n, extra=None):
    m = n["meta"]
    o = {
        "slug": n["slug"], "graph": n.get("graph", "default"),
        "title": m.get("title", n["slug"]), "type": m.get("type"),
        "tags": m.get("tags", []), "vuln_class": m.get("vuln_class", []),
        "confidence": m.get("confidence"), "reinforced": m.get("reinforced", 0),
        "uses": m.get("uses", 0), "pin": bool(m.get("pin")),
        "priority": n["priority"], "summary": n["summary"], "enabled": n["enabled"],
    }
    if extra:
        o.update(extra)
    return o


# ---- commands ----
def _remote_filters(a):
    return {"type": a.type, "phase": a.phase, "all": "1" if getattr(a, "all", False) else None}


def cmd_manifest(a):
    rs, shared = split_roots(a); multi = len(rs) + len(shared) > 1
    nodes = load_many(rs)
    unseen = 0   # shared nodes the server left out after --top
    for name in shared:   # same priority formula on both sides, so one sort is fair
        r = remote.call(name, "GET", "manifest", dict(_remote_filters(a), top=a.top))
        nodes += [remote.as_node(c, name) for c in r["nodes"]]
        unseen += r["total"] - len(r["nodes"])
    if not a.all:
        nodes = [n for n in nodes if n["enabled"]]
    if a.type:
        nodes = [n for n in nodes if n["meta"].get("type") == a.type]
    if a.phase:
        nodes = [n for n in nodes if in_phase(n, [a.phase])]
    nodes.sort(key=lambda n: (-n["priority"], n["slug"]))
    top = nodes[: a.top] if a.top else nodes
    if a.json:
        print(json.dumps([compact_obj(n) for n in top], indent=2))
        return
    print(f"# Priority manifest — {len(top)} of {len(nodes) + unseen} node(s)"
          + f"  [graphs: {', '.join([n for n, _ in rs] + shared)}]"
          + (f" (type={a.type})" if a.type else "") + "  [priority  slug  [type]  (conf·reinf·uses) — summary]")
    for n in top:
        print(compact_line(n, multi))
    print(f"\nLoad full detail for the few you need:  python3 kb.py get "
          f"{'<graph>:<slug>' if multi else '<slug>'} [...]")


def _rank(nodes, terms, a):
    """[(final, match, node)] best first, as personal recall has always ranked."""
    nodes = [n for n in nodes if n["enabled"]]
    if a.type:
        nodes = [n for n in nodes if n["meta"].get("type") == a.type]
    if a.phase:
        nodes = [n for n in nodes if in_phase(n, [a.phase])]
    scored = []
    for n in nodes:
        rel = relevance(n, terms)
        if rel > 0:
            final = round(rel + 0.3 * n["priority"], 3)
            scored.append((final, rel, n))
    scored.sort(key=lambda x: (-x[0], x[2]["slug"]))
    return scored


def cmd_query(a):
    terms = tokenize(a.terms)
    rs, shared = split_roots(a); multi = len(rs) + len(shared) > 1
    if not terms:
        return cmd_manifest(a)
    if not shared:
        scored = _rank(load_many(rs, terms), terms, a)
    else:
        # scores from different engines aren't comparable: each graph ranks its own hits,
        # then merge by position (1st of every graph before any 2nd)
        lists = [_rank(load_many([r], terms), terms, a) for r in rs]
        for name in shared:
            r = remote.call(name, "GET", "query", dict(_remote_filters(a), q=a.terms, top=a.top or 50))
            lists.append([(c["rank"], c["match"], remote.as_node(c, name)) for c in r["nodes"]])
        scored = [x for tier in itertools.zip_longest(*lists) for x in tier if x]
    top = scored[: a.top] if a.top else scored
    if a.json:
        print(json.dumps([compact_obj(n, {"match": rel, "rank": final}) for final, rel, n in top], indent=2))
        return
    if not top:
        print(f"# No matches for: {a.terms}\nTry broader terms, or: python3 kb.py manifest")
        return
    print(f"# Query: {a.terms!r} — {len(top)} hit(s)  [graphs: {', '.join([n for n, _ in rs] + shared)}]"
          "  [rank(match)  slug  [type]  (conf·reinf·uses) — summary]")
    for final, rel, n in top:
        print(f"{final:6.2f}(m{rel})  {compact_line(n, multi)}")
    slugs = " ".join(ref(n, multi) for _, _, n in top[:3])
    print(f"\nLoad the top ones:  python3 kb.py get {slugs}")


def _bump_uses(p, n=1):
    meta, _ = parse_frontmatter(read_text(p))
    new = meta.get("uses", 0) + n
    set_meta(p, {"uses": str(new)})
    return new


def _shared_target(token, rs, shared):
    """(shared graph, slug) when a get/use token points at a shared graph, else None."""
    if ":" in token and remote.is_shared(token.split(":", 1)[0]):
        name, slug = token.split(":", 1)
        remote.split(name)
        return name, slug
    if ":" not in token and not rs and len(shared) == 1:
        return shared[0], token
    return None


def _get_shared(a, name, slug, multi):
    try:
        n = remote.call(name, "GET", "node/" + slug)
    except remote.RemoteError as e:
        if e.status == 404:
            return False
        raise
    used = ""
    if not a.peek:
        used = f"  (uses→{remote.call(name, 'POST', 'node/' + slug + '/use')['uses']})"
    flag = "" if enabled(n["meta"]) else "  [DISABLED — normally skipped on induce]"
    print(f"\n===== {name}:{slug} (v{n['version']} by {n['author']}){flag}{used} =====")
    print(n["raw"].rstrip())
    return True


def cmd_get(a):
    rs, shared = split_roots(a); multi = len(rs) + len(shared) > 1
    missing = []
    for token in a.slugs:
        st = _shared_target(token, rs, shared)
        if st:
            if not _get_shared(a, st[0], st[1], multi):
                missing.append(token)
            continue
        hit = find_node(rs, token)
        if not hit:
            missing.append(token)
            continue
        graph, _d, slug, fp = hit
        with open(fp, "r", encoding="utf-8") as fh:
            raw = fh.read()
        meta, _ = parse_frontmatter(raw)
        used = ""
        if not a.peek:
            try:
                used = f"  (uses→{_bump_uses(fp)})"
            except Exception:
                used = ""
        flag = "" if enabled(meta) else "  [DISABLED — normally skipped on induce]"
        label = f"{graph}:{slug}" if multi else slug
        print(f"\n===== {label}{flag}{used} =====")
        print(raw.rstrip())
    if missing:
        print(f"\n# not found: {', '.join(missing)}", file=sys.stderr)


def cmd_use(a):
    rs, shared = split_roots(a)
    st = _shared_target(a.slug, rs, shared)
    if st:
        if a.n != 1:
            raise ValueError("shared graphs count one use per member per day; --n is refused")
        print(f"{st[0]}:{st[1]}: uses → {remote.call(st[0], 'POST', 'node/' + st[1] + '/use')['uses']}")
        return
    hit = find_node(rs, a.slug)
    if not hit:
        print(f"error: not found: {a.slug}", file=sys.stderr)
        return 1
    print(f"{hit[0]}:{hit[2]}: uses → {_bump_uses(hit[3], a.n)}")


def cmd_pin(a):
    hit = find_node(roots(a), a.slug)
    if not hit:
        print(f"error: not found: {a.slug}", file=sys.stderr)
        return 1
    set_meta(hit[3], {"pin": "false" if a.off else "true"})
    print(f"{hit[0]}:{hit[2]}: {'unpinned' if a.off else 'pinned ★'}")


def cmd_stats(a):
    rs = roots(a); multi = len(rs) > 1
    nodes = load_many(rs)
    en = [n for n in nodes if n["enabled"]]
    by_type = {}
    for n in en:
        by_type[n["meta"].get("type", "?")] = by_type.get(n["meta"].get("type", "?"), 0) + 1
    print(f"graphs: {', '.join(n for n, _ in rs)}")
    print(f"nodes: {len(nodes)} total · {len(en)} enabled · {len(nodes) - len(en)} disabled")
    print("by type: " + ", ".join(f"{k}={v}" for k, v in sorted(by_type.items())))
    en.sort(key=lambda n: (-n["priority"], n["slug"]))
    print("top of the priority graph:")
    for n in en[:5]:
        print("  " + compact_line(n, multi))


def cmd_reindex(a):
    for name, p in roots(a):
        if not os.path.isdir(nodes_dir(p)):
            print(f"error: no such graph: {name}", file=sys.stderr)
            return 1
        print(f"{name}: INDEX.md rebuilt ({reindex(p, name)} node(s))")


def _write_root(a):
    """The one graph a write command targets. Never creates a graph implicitly."""
    rs = roots(a)
    if len(rs) != 1:
        raise ValueError("write commands take exactly one --graph")
    name, p = rs[0]
    if name != "default" and not os.path.isdir(p):
        raise ValueError(f"no such graph: {name} (create it with: kb.py new {name})")
    return name, p


def _csv(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _write_cmd(fn):
    """Run one node write, report missing/duplicate nodes as a clean error, then rebuild INDEX.
    A shared --graph goes to fn.shared(a, name) instead, when the command has one."""
    def run(a):
        rs, shared = split_roots(a)
        if shared:
            if len(rs) + len(shared) != 1:
                raise ValueError("write commands take exactly one --graph")
            if not hasattr(run, "shared"):
                raise ValueError(f"{shared[0]} is a shared graph: edit it with `kb.py put` or the web UI")
            print(f"{shared[0]}: {run.shared(a, shared[0])}")
            return
        name, p = _write_root(a)
        try:
            msg = fn(a, p)
        except (FileExistsError, FileNotFoundError) as e:
            what = "already exists" if isinstance(e, FileExistsError) else "not found"
            print(f"error: node {what}: {os.path.splitext(os.path.basename(str(e.filename2 or e.filename or e)))[0]}",
                  file=sys.stderr)
            return 1
        reindex(p, name)
        print(f"{name}: {msg}")
    return run


@_write_cmd
def cmd_add(a, p):
    create_node(p, a.slug, a.title or a.slug, a.type, _csv(a.tags), a.summary or "", _csv(a.phase),
                a.rule or "", _csv(a.vuln_class), _csv(a.related), a.confidence, pin=a.pin)
    missing = []
    for r in _csv(a.related):   # edges are reciprocal; a target that doesn't exist yet stays one-way
        if os.path.exists(node_path(p, r)):
            link_nodes(p, a.slug, r)
        else:
            missing.append(r)
    return (f"created {a.slug} — fill its sections with your editor, then reinforce/link as needed"
            + (f"\n  note: no node yet for related {', '.join(missing)} (one-way until it exists)" if missing else ""))


def _add_shared(a, name):
    raw = render_node(a.slug, a.title or a.slug, a.type, _csv(a.tags), a.summary or "", _csv(a.phase),
                      a.rule or "", _csv(a.vuln_class), _csv(a.related), a.confidence, pin=a.pin)
    remote.call(name, "POST", "node", body={"slug": a.slug, "raw": raw + "\n"})
    return (f"created {a.slug} (v1) — edit it with: kb.py --graph {name} get --peek {a.slug}, then put"
            + ("\n  note: related: links on shared graphs are one-way; add the reverse with put" if a.related else ""))


cmd_add.shared = _add_shared


@_write_cmd
def cmd_reinforce(a, p):
    n, conf = reinforce_node(p, a.slug)
    return f"{a.slug}: reinforced → {n}, confidence → {conf}"


def _reinforce_shared(a, name):
    if not (a.note or "").strip():
        raise ValueError("shared graphs need --note naming the assessment that confirmed it")
    r = remote.call(name, "POST", f"node/{a.slug}/reinforce", body={"note": a.note})
    told = "" if r["counted"] else " (you had already confirmed it; each member counts once)"
    return f"{a.slug}: reinforced → {r['reinforced']}, confidence → {r['confidence']}{told}"


cmd_reinforce.shared = _reinforce_shared


def cmd_put(a):
    """Replace a shared node's text. --version is the one you read; a stale one is refused."""
    rs, shared = split_roots(a)
    if rs or len(shared) != 1:
        raise ValueError("put works on exactly one shared graph (personal nodes are plain files: edit them)")
    raw = sys.stdin.read() if a.file == "-" else read_text(a.file)
    if raw is None:
        raise ValueError(f"no such file: {a.file}")
    try:
        r = remote.call(shared[0], "PUT", "node/" + a.slug, body={"raw": raw, "version": a.version})
    except remote.RemoteError as e:
        if e.status == 409:
            print(f"error: {e}\n  re-read with: kb.py --graph {shared[0]} get --peek {a.slug}", file=sys.stderr)
            return 1
        raise
    print(f"{shared[0]}:{a.slug}: saved as v{r['version']}")


def cmd_publish(a):
    """Copy a personal graph into a NEW shared graph, once. The two do not stay in sync."""
    src = resolve_graph(a.personal)
    if not os.path.isdir(nodes_dir(src)):
        raise ValueError(f"no such graph: {a.personal}")
    server, graph = remote.split(a.shared)
    remote.server_call(server, "POST", "graph/new", {"to": graph})   # refuses an existing name: never merges
    lay = {}
    try:
        lay = json.loads(read_text(os.path.join(src, "layout.json")) or "{}").get("positions") or {}
    except (ValueError, AttributeError):
        pass
    body = {"nodes": [{"slug": n["slug"], "raw": n["raw"]} for n in load_nodes(src, a.personal)]}
    if lay:
        body["layout"] = lay
    r = remote.call(a.shared, "POST", "import", body=body)
    print(f"published {a.personal} → {a.shared}: {len(r['written'])} node(s)"
          + (f"; skipped {', '.join(r['skipped'])}" if r["skipped"] else ""))
    print(f"use it:  --graph {a.shared}   (you are its admin; add members in the web UI or POST /api/members)")


def cmd_export(a):
    """Copy a shared graph into a NEW personal graph, once."""
    ok, msg, p = create_graph(a.personal)
    if not ok:
        raise ValueError(msg)
    d = remote.call(a.shared, "GET", "export", {"format": "json"})
    for n in d["nodes"]:
        write_text(node_path(p, n["slug"]), n["raw"])
    if d.get("layout"):
        write_text(os.path.join(p, "layout.json"), json.dumps({"positions": d["layout"]}))
    print(f"exported {a.shared} → {a.personal}: {len(d['nodes'])} node(s) in {p} ({reindex(p, a.personal)} indexed)")


@_write_cmd
def cmd_link(a, p):
    return f"{a.slug} ↔ {a.other}: " + ("linked" if link_nodes(p, a.slug, a.other) else "already linked")


def cmd_graphs(a):
    rows = all_graphs()
    print(f"# {len(rows)} knowledge graph(s)   [name  nodes(enabled/total)  path]")
    for name, p in rows:
        ns = load_nodes(p, name)
        en = sum(1 for n in ns if n["enabled"])
        mark = " (missing)" if not os.path.isdir(p) else ""
        print(f"  {name:<16} {en}/{len(ns):<6} {p}{mark}")
    try:
        with open(os.path.expanduser(remote.SERVERS), encoding="utf-8") as fh:
            servers = sorted(json.load(fh))
    except (OSError, ValueError, TypeError):
        servers = []
    for s in servers:
        try:
            for g in remote.server_call(s, "GET", "graphs")["graphs"]:
                print(f"  {s + '/' + g['name']:<16} {g['nodes']:<8} shared · you are {g['role']}")
        except remote.RemoteError as e:
            print(f"  {s}/*{'':<14} {e}")
    print("\nUse one:  --graph <name>      Several:  --graph a,b      New:  kb.py new <name>")


def rename_graph(old, new):
    """Rename a graph directory. Returns (ok, message). Safe because nothing inside a
    graph, and no other graph, refers to it by name (links are intra-graph slugs)."""
    if old == "default" or new == "default":
        return False, "the 'default' graph cannot be renamed (its path is fixed and commands pass it as --kb)"
    try:
        src, dst = resolve_graph(old), resolve_graph(new)
    except ValueError as e:
        return False, str(e)
    if not os.path.isdir(src):
        return False, f"no such graph: {old}"
    if os.path.exists(dst):
        return False, f"graph '{new}' already exists"
    if os.path.dirname(os.path.realpath(src)) != os.path.realpath(GRAPHS_ROOT):
        return False, "refusing to rename a directory outside the graphs root"
    os.rename(src, dst)
    try:
        reindex(dst, new)   # INDEX.md carries the graph name
    except Exception:
        pass                # the rename already happened; `kb.py reindex` can rebuild INDEX later
    p = os.path.join(dst, "JOURNAL.md")
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as fh:
            t = fh.read()
        t2 = t.replace(f"Knowledge Graph: {old}", f"Knowledge Graph: {new}") \
              .replace(f"--graph {old}", f"--graph {new}")
        if t2 != t:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(t2)
    return True, f"renamed graph '{old}' -> '{new}'"


def cmd_rename(a):
    ok, msg = rename_graph(a.old, a.new)
    if not ok:
        print(f"error: {msg}", file=sys.stderr)
        return 1
    print(msg)
    print(f"use it:  --graph {a.new}"
          "\nnote: restart any running web server that was launched against the old name")


def cmd_delete(a):
    """Delete a whole graph. 'default' is protected; confirmation is always required."""
    try:
        p = resolve_graph(a.name)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if a.name == "default":
        print("error: the 'default' graph is protected and cannot be deleted", file=sys.stderr)
        return 1
    if not os.path.isdir(p):
        print(f"error: no such graph: {a.name}", file=sys.stderr)
        return 1
    n = len(load_nodes(p, a.name))
    if a.yes:
        pass                                  # explicit non-interactive confirmation
    elif sys.stdin.isatty():
        print(f"About to permanently delete graph '{a.name}' ({n} node(s)) at {p}")
        if input(f"Type the graph name to confirm: ").strip() != a.name:
            print("aborted (name did not match)", file=sys.stderr)
            return 1
    else:
        print(f"error: refusing to delete '{a.name}' ({n} node(s)) without confirmation — "
              f"re-run with --yes, or run it interactively", file=sys.stderr)
        return 1
    n = remove_graph(p)
    print(f"deleted graph '{a.name}' ({n} node(s) removed) from {p}")


def remove_graph(p):
    """Delete a graph directory; returns how many nodes it held. Raises ValueError for
    anything that is not a direct child of the graphs root (so never 'default')."""
    rp = os.path.realpath(p)
    if os.path.dirname(rp) != os.path.realpath(GRAPHS_ROOT):
        raise ValueError("refusing to delete a directory outside the graphs root")
    n = len(load_nodes(rp))
    import shutil
    shutil.rmtree(rp)
    return n


def create_graph(name, seed=False):
    """Create a new, separate graph. Returns (ok, message, path)."""
    if name == "default":
        return False, "'default' is the existing graph", None
    try:
        p = resolve_graph(name)
    except ValueError as e:
        return False, str(e), None
    if os.path.isdir(p):
        return False, f"graph '{name}' already exists at {p}", None
    os.makedirs(os.path.join(p, "nodes"), exist_ok=True)
    seeddir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "knowledge-seed")
    if seed and os.path.isdir(seeddir):
        import shutil
        shutil.copytree(seeddir, p, dirs_exist_ok=True)
    else:
        d = datetime.date.today().isoformat()
        with open(os.path.join(p, "INDEX.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# Knowledge Graph: {name} — Index\n\n_Last updated: {d} · 0 nodes_\n\n"
                     "Grow it with `/build-knowledge --graph " + name + "`.\n")
        with open(os.path.join(p, "JOURNAL.md"), "w", encoding="utf-8") as fh:
            fh.write(f"# Knowledge Graph: {name} — Journal\n\nNewest entries on top.\n\n---\n\n"
                     f"## {d} — Created\n- Empty graph created.\n")
    return True, f"created graph '{name}' at {p}" + (" (seeded from knowledge-seed)" if seed else " (empty)"), p


def cmd_new(a):
    ok, msg, _ = create_graph(a.name, a.seed)
    if not ok:
        print(f"error: {msg}", file=sys.stderr)
        return 1
    print(msg)
    print(f"use it:  --graph {a.name}")


def main():
    ap = argparse.ArgumentParser(description="Priority-ranked retrieval over the bug-bounty knowledge graph")
    ap.add_argument("--graph", default=None,
                    help="graph name, or a comma list to read several at once (default: 'default')")
    ap.add_argument("--kb", default=None, help="explicit KB directory; overrides --graph")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("manifest"); m.add_argument("--top", type=int, default=0); m.add_argument("--type"); m.add_argument("--json", action="store_true"); m.add_argument("--all", action="store_true"); m.add_argument("--phase", choices=PHASES); m.set_defaults(fn=cmd_manifest)
    q = sub.add_parser("query"); q.add_argument("terms"); q.add_argument("--top", type=int, default=8); q.add_argument("--type"); q.add_argument("--json", action="store_true"); q.add_argument("--all", action="store_true"); q.add_argument("--phase", choices=PHASES); q.set_defaults(fn=cmd_query)
    g = sub.add_parser("get"); g.add_argument("slugs", nargs="+"); g.add_argument("--peek", action="store_true"); g.set_defaults(fn=cmd_get)
    u = sub.add_parser("use"); u.add_argument("slug"); u.add_argument("--n", type=int, default=1); u.set_defaults(fn=cmd_use)
    p = sub.add_parser("pin"); p.add_argument("slug"); p.add_argument("--off", action="store_true"); p.set_defaults(fn=cmd_pin)
    s = sub.add_parser("stats"); s.set_defaults(fn=cmd_stats)
    gl = sub.add_parser("graphs"); gl.set_defaults(fn=cmd_graphs)
    ri = sub.add_parser("reindex"); ri.set_defaults(fn=cmd_reindex)
    dl = sub.add_parser("delete"); dl.add_argument("name"); dl.add_argument("--yes", action="store_true",
        help="confirm non-interactively (required when stdin is not a TTY)"); dl.set_defaults(fn=cmd_delete)
    rn = sub.add_parser("rename"); rn.add_argument("old"); rn.add_argument("new"); rn.set_defaults(fn=cmd_rename)
    ad = sub.add_parser("add", help="create a node with the full schema (refuses an existing slug)")
    ad.add_argument("slug"); ad.add_argument("--title"); ad.add_argument("--type", default="technique", choices=TYPE_ORDER)
    ad.add_argument("--tags"); ad.add_argument("--vuln-class"); ad.add_argument("--related")
    ad.add_argument("--phase", help="comma list of " + ",".join(PHASES + ["all"]) + " (default: all)")
    ad.add_argument("--rule"); ad.add_argument("--summary")
    ad.add_argument("--confidence", default="low", choices=list(CONF))
    ad.add_argument("--pin", action="store_true", help="make it a standing rule (forces it to the top)"); ad.set_defaults(fn=cmd_add)
    rf = sub.add_parser("reinforce", help="this assessment confirmed it: reinforced+1, climb the confidence ladder")
    rf.add_argument("slug"); rf.add_argument("--note", help="the assessment that confirmed it (required on shared graphs)")
    rf.set_defaults(fn=cmd_reinforce)
    pt = sub.add_parser("put", help="shared graphs: replace a node's text (--version = the one you read)")
    pt.add_argument("slug"); pt.add_argument("file", help="path, or - for stdin"); pt.add_argument("--version", type=int, required=True)
    pt.set_defaults(fn=cmd_put)
    pb = sub.add_parser("publish", help="copy a personal graph into a new shared graph, once")
    pb.add_argument("personal"); pb.add_argument("shared", help="<server>/<graph>"); pb.set_defaults(fn=cmd_publish)
    ex = sub.add_parser("export", help="copy a shared graph into a new personal graph, once")
    ex.add_argument("shared", help="<server>/<graph>"); ex.add_argument("personal"); ex.set_defaults(fn=cmd_export)
    lk = sub.add_parser("link", help="add a reciprocal related: edge between two nodes")
    lk.add_argument("slug"); lk.add_argument("other"); lk.set_defaults(fn=cmd_link)
    nw = sub.add_parser("new"); nw.add_argument("name"); nw.add_argument("--seed", action="store_true",
        help="copy the shipped bug-bounty seed nodes into the new graph (default: empty)"); nw.set_defaults(fn=cmd_new)

    a = ap.parse_args()
    try:
        sys.exit(a.fn(a) or 0)
    except (ValueError, remote.RemoteError) as e:   # bad --graph name, server refusal: clean message
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
