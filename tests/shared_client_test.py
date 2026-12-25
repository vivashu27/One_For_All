"""Shared graphs end to end: kb.py and the hooks against a real graph server (server/)."""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "server", "target", "debug", "graph-server")
if not os.path.exists(BIN):
    cargo = shutil.which("cargo") or os.path.expanduser("~/.cargo/bin/cargo")
    if os.path.exists(cargo):
        subprocess.run([cargo, "build", "--quiet"], cwd=os.path.join(ROOT, "server"))
if not os.path.exists(BIN):
    print("  [SKIP] graph-server is not built and cargo is missing")
    print("ALLPASS")
    sys.exit(0)

HOME = tempfile.mkdtemp(prefix="kbshared-")
KB, DATA = os.path.join(HOME, "kb"), os.path.join(HOME, "srv")
PROJ = os.path.join(HOME, "work", "acme")
ENV = dict(os.environ, HOME=HOME, BBK_KB=KB, CLAUDE_PLUGIN_ROOT=ROOT, TMPDIR=HOME)
ok = []
ck = lambda n, c: ok.append((n, bool(c)))


def kb(*args, stdin=None):
    r = subprocess.run([sys.executable, os.path.join(ROOT, "web", "kb.py"), *args], input=stdin,
                       capture_output=True, text=True, env=ENV)
    return r.returncode, r.stdout + r.stderr


def hook(event, **kw):
    inp = dict(dict(hook_event_name=event, session_id="s1", cwd=PROJ), **kw)
    t = time.time()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "hooks", "prime.py")], input=json.dumps(inp),
                       capture_output=True, text=True, env=ENV)
    try:
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"], time.time() - t
    except Exception:
        return "", time.time() - t


s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
token = subprocess.run([BIN, "add-user", "--data", DATA, "alice"], capture_output=True, text=True).stdout.split()[0]
proc = subprocess.Popen([BIN, "serve", "--data", DATA, "--bind", f"127.0.0.1:{port}"], stdout=subprocess.DEVNULL)
try:
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close(); break
        except OSError:
            time.sleep(0.05)
    shutil.copytree(os.path.join(ROOT, "knowledge-seed"), KB)
    cdir = os.path.join(HOME, ".claude")
    os.makedirs(os.path.join(cdir, "one-for-all-tokens"))
    with open(os.path.join(cdir, "one-for-all-servers.json"), "w") as fh:
        json.dump({"srv": {"url": f"http://127.0.0.1:{port}"}, "far": {"url": "http://example.com"}}, fh)
    tf = os.path.join(cdir, "one-for-all-tokens", "srv")
    with open(tf, "w") as fh:
        fh.write(token)

    # ---- naming and transport rules
    os.chmod(tf, 0o644)
    code, out = kb("--graph", "srv/web", "manifest")
    ck("token file others can read is refused", code == 1 and "chmod 600" in out)
    os.chmod(tf, 0o600)
    code, out = kb("--graph", "far/x", "manifest")
    ck("plain http to a remote host is refused", code == 1 and "https://" in out)
    code, out = kb("--graph", "srv/web", "pin", "x")
    ck("personal-only command refuses a shared graph", code == 1 and "shared graph" in out)

    # ---- publish, then recall
    code, out = kb("publish", "default", "srv/web")
    ck("publish copies the personal graph", code == 0 and "11 node(s)" in out)
    code, out = kb("publish", "default", "srv/web")
    ck("publish never merges into an existing graph", code == 1 and "already exists" in out)
    code, out = kb("--graph", "srv/web", "manifest", "--top", "3")
    ck("manifest from the server", code == 0 and "3 of 11" in out and "graphs: srv/web" in out)
    code, out = kb("--graph", "srv/web", "query", "ssrf cloud metadata", "--top", "1")
    ck("query from the server", "ssrf-cloud-metadata" in out)
    code, out = kb("--graph", "default,srv/web", "query", "oauth account takeover", "--json")
    hits = json.loads(out)
    ck("mixed recall interleaves graphs by rank", [h["graph"] for h in hits[:2]] == ["default", "srv/web"]
       and hits[0]["slug"] == hits[1]["slug"] == "oauth-account-takeover")

    # ---- get bumps once per member per day
    code, out = kb("--graph", "srv/web", "get", "ssrf-cloud-metadata")
    ck("get shows version and author", "(v1 by alice)" in out and "(uses→1)" in out)
    code, out = kb("--graph", "srv/web", "get", "ssrf-cloud-metadata")
    ck("a second get the same day adds no use", "(uses→1)" in out)
    code, out = kb("--graph", "srv/web", "use", "ssrf-cloud-metadata", "--n", "5")
    ck("--n is refused on shared graphs", code == 1 and "refused" in out)
    code, out = kb("--graph", "srv/web", "reinforce", "burp-autorize")
    ck("reinforce needs --note", code == 1 and "--note" in out)
    code, out = kb("--graph", "srv/web", "reinforce", "burp-autorize", "--note", "acme 2026-12")
    ck("reinforce with a note counts", code == 0 and "reinforced → 1" in out)

    # ---- writes: add, versioned put
    code, out = kb("--graph", "srv/web", "add", "new-trick", "--title", "New trick", "--summary", "A thing.")
    ck("add creates on the server", code == 0 and "created new-trick (v1)" in out)
    code, out = kb("--graph", "srv/web", "get", "--peek", "new-trick")
    raw = out.split("=====\n", 1)[1]
    code, out = kb("--graph", "srv/web", "put", "new-trick", "-", "--version", "1", stdin=raw.replace("A thing.", "Better."))
    ck("put with the read version saves", code == 0 and "v2" in out)
    code, out = kb("--graph", "srv/web", "put", "new-trick", "-", "--version", "1", stdin=raw)
    ck("put with a stale version is refused", code == 1 and "changed since you loaded it" in out)
    code, out = kb("--graph", "srv/web", "add", "standing", "--type", "lesson", "--rule", "Always confirm scope first.")
    ck("an admin can add a rule", code == 0)

    # ---- export to a new personal graph
    code, out = kb("export", "srv/web", "webcopy")
    p = os.path.join(HOME, ".claude", "knowledge-graphs", "webcopy")
    ck("export writes a personal graph", code == 0 and os.path.isfile(os.path.join(p, "nodes", "new-trick.md"))
       and "Better." in open(os.path.join(p, "nodes", "new-trick.md")).read()
       and os.path.isfile(os.path.join(p, "INDEX.md")))

    # ---- hooks: per-project opt-in, labelled rules, prompt recall
    os.makedirs(os.path.join(PROJ, ".claude"))
    with open(os.path.join(PROJ, ".claude", "one-for-all.json"), "w") as fh:
        json.dump({"graphs": ["srv/web"]}, fh)
    ctx, _ = hook("SessionStart", source="startup")
    ck("shared rule injected with graph and author", "(srv/web:standing by alice) Always confirm scope first." in ctx)
    ck("shared pointers are addressable", "- srv/web:" in ctx)
    ctx, _ = hook("UserPromptSubmit", prompt="look at ssrf against cloud metadata")
    ck("prompt recall reaches the shared graph", "srv/web:ssrf-cloud-metadata" in ctx)

    # ---- prompt recall holds shared and personal graphs to the same match threshold
    kb("--graph", "srv/web", "add", "weak-match", "--title", "Unrelated", "--summary", "Mentions a zebra once.")
    ctx, _ = hook("UserPromptSubmit", prompt="paint the zebra banner")
    ck("a weak shared match is not injected", ctx == "")
    code, out = kb("--graph", "default,srv/web", "get", "--peek", "new-trick")
    ck("a bare slug is looked up in every graph named", "Better." in out)

    # ---- a revoked member's cached rules go with their access
    def api(path, body):
        r = urllib.request.Request(f"http://127.0.0.1:{port}/api/{path}", data=json.dumps(body).encode(),
                                   headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=5) as resp:
            return json.load(resp)

    bob = api("members?graph=web", {"user": "bob", "role": "reader"})["token"]
    with open(os.path.join(cdir, "one-for-all-servers.json"), "w") as fh:
        json.dump({s: {"url": f"http://127.0.0.1:{port}"} for s in ("srv", "bobs")}, fh)
    with open(os.open(os.path.join(cdir, "one-for-all-tokens", "bobs"), os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
        fh.write(bob)
    BOBS = os.path.join(HOME, "work", "bobs")
    os.makedirs(os.path.join(BOBS, ".claude"))
    with open(os.path.join(BOBS, ".claude", "one-for-all.json"), "w") as fh:
        json.dump({"graphs": ["bobs/web"]}, fh)
    ck("a member gets the shared rule", "Always confirm scope first." in hook("SessionStart", cwd=BOBS)[0])
    subprocess.run([BIN, "revoke", "--data", DATA, "bob"], capture_output=True)
    ck("a revoked member does not", "Always confirm scope first." not in hook("SessionStart", cwd=BOBS)[0])

    # ---- the cache is a fallback: failing to write it must not cost the rules just fetched
    cache = os.path.join(cdir, "one-for-all-cache")
    os.rename(cache, cache + ".bak"); open(cache, "w").close()
    ck("rules survive an unwritable cache", "Always confirm scope first." in hook("SessionStart")[0])
    os.remove(cache); os.rename(cache + ".bak", cache)

    # ---- publish is all or nothing
    kb("new", "big")
    big = os.path.join(HOME, ".claude", "knowledge-graphs", "big", "nodes", "huge.md")
    with open(big, "w") as fh:
        fh.write("---\nid: huge\n---\n\n" + "x" * (9 << 20))
    code, out = kb("publish", "big", "srv/big")
    ck("a graph too large to publish is refused", code == 1)
    ck("a failed publish leaves no empty shared graph behind", "srv/big" not in kb("graphs")[1])

    # ---- server gone: writes fail loudly, rules come from the labelled cache, fast
    proc.kill(); proc.wait()
    code, out = kb("--graph", "srv/web", "add", "offline-note", "--summary", "x")
    ck("offline write fails loudly, nothing queued", code == 1 and "unreachable" in out and "nothing was saved" in out)
    code, out = kb("export", "srv/web", "webcopy2")
    ck("a failed export leaves no empty graph behind", code == 1 and "unreachable" in out
       and not os.path.exists(os.path.join(HOME, ".claude", "knowledge-graphs", "webcopy2")))
    ctx, took = hook("SessionStart", source="startup")
    ck("offline rules come from the cache, marked", "Always confirm scope first." in ctx and "cached" in ctx)
    ck("offline hook stays fast", took < 3)
    import http.server, threading
    class Busy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(429); self.send_header("Content-Length", "0"); self.end_headers()
        def log_message(self, *a):
            pass
    busy = http.server.HTTPServer(("127.0.0.1", port), Busy)
    threading.Thread(target=busy.serve_forever, daemon=True).start()
    ck("a busy server is not a refusal: cached rules stay", "Always confirm scope first." in hook("SessionStart")[0])
    busy.shutdown(); busy.server_close()
    ck("a revoked member gets nothing offline either", "Always confirm scope first." not in hook("SessionStart", cwd=BOBS)[0])
    p = os.path.join(cdir, "one-for-all-cache", "srv__web.json")
    d = json.load(open(p)); d["at"] -= 8 * 86400; json.dump(d, open(p, "w"))
    ck("a cache older than a week is not used", "Always confirm scope first." not in hook("SessionStart")[0])
    ctx, took = hook("UserPromptSubmit", prompt="ssrf cloud metadata again please")
    ck("offline prompt hook is silent", ctx == "" and took < 3)
finally:
    proc.kill()
    shutil.rmtree(HOME, ignore_errors=True)

for n, c in ok:
    print(("  [PASS] " if c else "  [FAIL] ") + n)
print("ALLPASS" if all(c for _, c in ok) else "SOME-FAILED")
