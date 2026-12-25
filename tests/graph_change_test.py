"""A change to a personal graph is one operation, whoever makes it: the web server and kb.py
processes write the same graph at once here, as people and agents do."""
import json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request, urllib.error
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = tempfile.mkdtemp(prefix="kbchange-")
KB = os.path.join(HOME, "kb")
ENV = dict(os.environ, HOME=HOME, BBK_KB=KB)
os.makedirs(os.path.join(KB, "nodes"))
with open(os.path.join(KB, "JOURNAL.md"), "w") as fh:
    fh.write("# Journal\n\nNewest entries on top.\n\n---\n\n## 2026-01-02 — Acme retro\n- Told as a story by an agent.\n")
PORT = 8837
BASE = f"http://127.0.0.1:{PORT}"
srv = subprocess.Popen([sys.executable, os.path.join(ROOT, "web/server.py"), "--port", str(PORT)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=ENV)
ok = []
ck = lambda n, c: ok.append((n, bool(c)))


def start(*args):
    return subprocess.Popen([sys.executable, os.path.join(ROOT, "web/kb.py"), *args],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)


def cli(*args):
    p = start(*args)
    out = p.communicate()[0]
    return p.returncode, out


def req(method, path, body=None):
    r = urllib.request.Request(BASE + path, method=method, data=None if body is None else json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def read(*p):
    with open(os.path.join(KB, *p), encoding="utf-8") as fh:
        return fh.read()


try:
    for _ in range(60):
        try:
            urllib.request.urlopen(BASE + "/api/ping", timeout=1); break
        except Exception:
            time.sleep(0.1)
    for s in ("idor", "ssrf", "gone"):
        cli("add", s, "--title", s.upper(), "--summary", "first text")

    # ---- a web edit keeps the bumps agents made while the page was open
    page = req("GET", "/api/node/idor")[1]
    cli("get", "idor"); cli("get", "idor"); cli("reinforce", "idor")
    st, r = req("PUT", "/api/node/idor", {"raw": page["raw"].replace("first text", "better text"), "version": page["version"]})
    now = req("GET", "/api/node/idor")[1]
    ck("a bump does not make an open editor stale", st == 200)
    ck("the edit is saved", "better text" in now["raw"])
    ck("the bumps survive it", (now["meta"]["uses"], now["meta"]["reinforced"], now["meta"]["confidence"]) == (2, 1, "medium"))
    st, _ = req("PUT", "/api/node/idor", {"raw": now["raw"].replace("confidence: medium", "confidence: low"), "version": now["version"]})
    ck("confidence can still be edited by hand", req("GET", "/api/node/idor")[1]["meta"]["confidence"] == "low")

    # ---- an edit made on text that has since changed is refused, not merged over
    page = req("GET", "/api/node/idor")[1]
    cli("link", "idor", "ssrf")
    st, r = req("PUT", "/api/node/idor", {"raw": page["raw"].replace("better", "stale"), "version": page["version"]})
    ck("a stale edit is refused", st == 409 and "related: [ssrf]" in read("nodes", "idor.md") and "stale" not in read("nodes", "idor.md"))
    ck("the refusal carries the current text and version", "related: [ssrf]" in r.get("raw", "")
       and req("PUT", "/api/node/idor", {"raw": r.get("raw", ""), "version": r.get("version")})[0] == 200)
    page = req("GET", "/api/node/gone")[1]
    st, _ = req("DELETE", "/api/node/gone")
    st, _ = req("PUT", "/api/node/gone", {"raw": page["raw"], "version": page["version"]})
    ck("saving a deleted node does not bring it back", st == 404 and not os.path.exists(os.path.join(KB, "nodes", "gone.md")))
    st, _ = req("PUT", "/api/node/ssrf", {"raw": read("nodes", "ssrf.md").replace("first", "scripted")})
    ck("a script that sends no version can still save", st == 200 and "scripted" in read("nodes", "ssrf.md"))

    # ---- separate processes don't lose each other's changes
    ps = [start("use", "ssrf") for _ in range(12)] + [start("add", f"par-{i}", "--title", f"P{i}") for i in range(6)]
    for i in range(6):
        req("POST", "/api/node", {"slug": f"web-{i}", "title": f"W{i}", "type": "tool"})
    for p in ps:
        p.communicate()
    ck("12 parallel uses count 12", "uses: 12" in read("nodes", "ssrf.md"))
    ck("INDEX lists every node after parallel adds", all(f"[[{k}-{i}]]" in read("INDEX.md") for k in ("par", "web") for i in range(6)))
    ck("the JOURNAL has every parallel add", all(f"create {k}-{i} " in read("JOURNAL.md") for k in ("par", "web") for i in range(6)))

    # ---- import checks a node the way an edit does
    st, r = req("POST", "/api/import", {"nodes": [
        {"slug": "imp", "raw": "---\nid: imp\n---\n\nx\n"}, {"slug": "wrong", "raw": "---\nid: other\n---\n\nx\n"},
        {"slug": "num", "raw": 5}]})
    ck("import skips a node whose id is not its slug, and one that is not text",
       st == 200 and r["written"] == ["imp"] and r["skipped"] == ["wrong", "num"])

    req("POST", "/api/import", {"nodes": [{"slug": "num", "raw": 5}]})
    ck("an import that writes nothing is not a change", "import 0 written" not in read("JOURNAL.md"))

    # ---- every change is in the JOURNAL with who made it; bumps from recall are not
    cli("pin", "ssrf")
    req("POST", "/api/node/ssrf/enabled", {"enabled": False})
    j = read("JOURNAL.md")
    for want in ("create idor (kb.py)", "edit idor (web)", "reinforce idor (kb.py)", "link idor ssrf (kb.py)", "delete gone (web)",
                 "import 1 written, 2 skipped (web)", "pin ssrf (kb.py)", "disable ssrf (web)"):
        ck(f"JOURNAL records: {want}", want in j)
    ck("recall is not journaled", not re.search(r"\buse ssrf", j))
    ck("agents' own entries are kept", "## 2026-01-02 — Acme retro\n- Told as a story by an agent.\n" in j)
    ck("today's changes sit above older entries, under one heading",
       j.count("— Changes") == 1 and j.index("— Changes") < j.index("Acme retro") and j.startswith("# Journal\n"))
finally:
    srv.terminate()
    shutil.rmtree(HOME, ignore_errors=True)

for n, c in ok:
    print(("  [PASS] " if c else "  [FAIL] ") + n)
print("ALLPASS" if all(c for _, c in ok) else "SOME-FAILED")
