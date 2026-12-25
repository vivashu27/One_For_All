"""Client for shared graphs on a graph server, named <server>/<graph> (docs/adr/0001).
Stdlib only. Servers are listed once per machine in ~/.claude/one-for-all-servers.json:

    {"team": {"url": "https://graphs.example:8788"}}

and each token sits in ~/.claude/one-for-all-tokens/<server> (or "token_file"), readable
only by you. A bare graph name is always a personal graph, so nothing reaches a team by accident.
"""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SERVERS = "~/.claude/one-for-all-servers.json"
TOKENS = "~/.claude/one-for-all-tokens"
CACHE = "~/.claude/one-for-all-cache"
HOOK_TIMEOUT = 1.5     # a hook must never hold up a prompt for long
CLI_TIMEOUT = 15
CACHE_MAX = 7 * 86400  # rules older than this may come from someone who has since lost access
NO_ACCESS = (400, 401, 403, 404)   # revoked, removed from the graph (400: it doesn't exist for you), or gone
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*$")


class RemoteError(Exception):
    def __init__(self, msg, status=None, data=None, offline=False):
        super().__init__(msg)
        self.status, self.data, self.offline = status, data or {}, offline


def is_shared(name):
    return "/" in (name or "")


def split(name):
    if not NAME_RE.match(name or ""):
        raise RemoteError(f"invalid shared graph name '{name}' (want <server>/<graph>, lowercase)")
    return name.split("/", 1)


def _server(server):
    try:
        with open(os.path.expanduser(SERVERS), encoding="utf-8") as fh:
            cfg = json.load(fh).get(server)
    except (OSError, ValueError, AttributeError):
        cfg = None
    if not isinstance(cfg, dict) or not cfg.get("url"):
        raise RemoteError(f"unknown graph server '{server}': add {{\"{server}\": {{\"url\": \"https://...\"}}}} "
                          f"to {SERVERS}")
    url = cfg["url"].rstrip("/")
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise RemoteError(f"graph server '{server}' must use https:// (tokens never cross a network in clear)")
    tf = os.path.expanduser(cfg.get("token_file") or os.path.join(TOKENS, server))
    try:
        st = os.stat(tf)
        if st.st_mode & 0o077:
            raise RemoteError(f"token file {tf} is readable by others: run  chmod 600 {tf}")
        with open(tf, encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        raise RemoteError(f"no token for graph server '{server}': save yours in {tf} (chmod 600)")
    return url, token


def call(name, method, path, params=None, body=None, timeout=CLI_TIMEOUT):
    """One API call against the graph a shared name points at. Raises RemoteError."""
    server, graph = split(name)
    return server_call(server, method, path, dict(params or {}, graph=graph), body, timeout, name)


def server_call(server, method, path, params=None, body=None, timeout=CLI_TIMEOUT, name=None):
    """One API call to a graph server; params may name the graph."""
    name = name or server
    url, token = _server(server)
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    req = urllib.request.Request(
        f"{url}/api/{path}?{urllib.parse.urlencode(q)}", method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if r.headers.get_content_type() == "application/json" else raw
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except ValueError:
            data = {}
        raise RemoteError(f"{name}: {data.get('error') or e.reason}", status=e.code, data=data)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RemoteError(f"graph server '{server}' unreachable ({getattr(e, 'reason', e)}); "
                          "nothing was saved or queued", offline=True)


def as_node(c, name):
    """A server compact node in kb.load_nodes() shape, so ranking and hooks treat it alike."""
    meta = {k: c.get(k) for k in ("title", "type", "tags", "vuln_class", "confidence", "reinforced", "uses",
                                  "pin", "rule", "phase", "enabled")}
    return {"slug": c["slug"], "meta": meta, "body": "", "raw": "", "summary": c.get("summary", ""),
            "priority": c.get("priority", 0), "enabled": c.get("enabled", True), "graph": name,
            "author": c.get("author", ""), "version": c.get("version")}


class SharedGraph:
    """A graph on a graph server. Fills the interface kb.PersonalGraph describes."""
    shared = True

    def __init__(self, name, timeout=CLI_TIMEOUT):
        split(name)
        self.name, self.timeout = name, timeout

    def _call(self, method, path, params=None, body=None):
        return call(self.name, method, path, params, body, self.timeout)

    def _node(self, method, slug, action=""):
        """A node route's reply, or None when there is no such node."""
        try:
            return self._call(method, "node/" + urllib.parse.quote(slug, safe="") + action)
        except RemoteError as e:
            if e.status == 404:
                return None
            raise

    def standing(self):
        return rules_and_pointers(self.name, self.timeout)

    def manifest(self, top=0, ntype=None, phase=None, disabled=False):
        r = self._call("GET", "manifest", {"top": top, "type": ntype, "phase": phase, "all": "1" if disabled else None})
        return [as_node(c, self.name) for c in r["nodes"]], r["total"]

    def search(self, text, top=0, ntype=None, phase=None):
        r = self._call("GET", "query", {"q": text, "top": top or 50, "type": ntype, "phase": phase})
        return [(c["rank"], c["match"], as_node(c, self.name)) for c in r["nodes"]]

    def get(self, slug, peek=False):
        n = self._node("GET", slug)
        return n and {"raw": n["raw"], "enabled": n["meta"].get("enabled", True),
                      "uses": None if peek else self.use(slug), "note": f" (v{n['version']} by {n['author']})"}

    def use(self, slug, n=1):
        if n != 1:
            raise ValueError("shared graphs count one use per member per day; --n is refused")
        r = self._node("POST", slug, "/use")
        return r and r["uses"]

    def add(self, slug, text, related=()):
        self._call("POST", "node", body={"slug": slug, "raw": text + "\n"})
        return (f"created {slug} (v1) — edit it with: kb.py --graph {self.name} get --peek {slug}, then put"
                + ("\n  note: related: links on shared graphs are one-way; add the reverse with put" if related else ""))

    def reinforce(self, slug, note=None):
        if not (note or "").strip():
            raise ValueError("shared graphs need --note naming the assessment that confirmed it")
        r = self._call("POST", f"node/{urllib.parse.quote(slug, safe='')}/reinforce", body={"note": note})
        return r["reinforced"], r["confidence"], \
            "" if r["counted"] else " (you had already confirmed it; each member counts once)"


def _cache_path(name):
    return os.path.join(os.path.expanduser(CACHE), name.replace("/", "__") + ".json")


def rules_and_pointers(name, timeout=HOOK_TIMEOUT, top=30):
    """A shared graph's rules plus its top pointers for each phase, for a hook. Only when the server can't
    answer does this fall back to the last copy fetched, each label saying how old it is."""
    p, age = _cache_path(name), None
    try:
        nodes = call(name, "GET", "manifest", {"rules": "1", "top": top}, timeout=timeout)["nodes"]
        _save_cache(p, nodes)
    except RemoteError as e:
        if e.status in NO_ACCESS:
            _delete_cache(p)
        if e.status in NO_ACCESS or not (e.offline or e.status):   # refused, or this machine isn't set up for it
            return []
        nodes, age = _load_cache(p)
    out = []
    for c in nodes:
        n = as_node(c, name)
        n["label"] = f"{name}:{n['slug']} by {n['author'] or '?'}" + (f", cached {_ago(age)}" if age is not None else "")
        out.append(n)
    return out


def _save_cache(p, nodes):
    """Best effort: rules just fetched are used whether or not they can be kept."""
    try:
        os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".tmp-")   # owner-only; unique, as hooks run in parallel
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"at": time.time(), "nodes": nodes}, fh)
        os.replace(tmp, p)
    except OSError:
        pass


def _load_cache(p):
    """(nodes, age in seconds); no nodes when there is no copy or it is older than CACHE_MAX."""
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        age = time.time() - d["at"]
        return (d["nodes"], age) if age < CACHE_MAX else ([], age)
    except (OSError, ValueError, KeyError):
        return [], None


def _delete_cache(p):
    try:
        os.remove(p)
    except OSError:
        pass


def _ago(sec):
    sec = max(0, int(sec))
    return f"{sec // 3600}h ago" if sec >= 3600 else f"{sec // 60}m ago"
