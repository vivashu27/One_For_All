//! Black-box tests at the graph server's HTTP seam: start the real binary, talk HTTP.
use serde_json::{json, Value};
use std::process::{Child, Command, Stdio};

const BIN: &str = env!("CARGO_BIN_EXE_graph-server");

struct Srv {
    child: Child,
    base: String,
    _dir: tempfile::TempDir,
    agent: ureq::Agent,
}
impl Drop for Srv {
    fn drop(&mut self) {
        let _ = self.child.kill();
    }
}

fn add_user(dir: &std::path::Path, name: &str) -> String {
    let out = Command::new(BIN).args(["add-user", "--data"]).arg(dir).arg(name).output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8(out.stdout).unwrap().lines().next().unwrap().to_string()
}

fn start() -> (Srv, String) {
    let dir = tempfile::tempdir().unwrap();
    let alice = add_user(dir.path(), "alice");
    let port = std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
    let child = Command::new(BIN).args(["serve", "--data"]).arg(dir.path())
        .args(["--bind", &format!("127.0.0.1:{port}")]).stdout(Stdio::null()).spawn().unwrap();
    let agent: ureq::Agent = ureq::Agent::config_builder().http_status_as_error(false).build().into();
    let base = format!("http://127.0.0.1:{port}");
    for _ in 0..100 {
        if std::net::TcpStream::connect(("127.0.0.1", port)).is_ok() { break; }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    (Srv { child, base, _dir: dir, agent }, alice)
}

impl Srv {
    fn req(&self, method: &str, path: &str, tok: &str, body: Option<Value>) -> (u16, Value) {
        let url = format!("{}{}", self.base, path);
        let auth = format!("Bearer {tok}");
        let mut r = match (method, body) {
            ("GET", _) => self.agent.get(&url).header("Authorization", &auth).call(),
            ("DELETE", _) => self.agent.delete(&url).header("Authorization", &auth).call(),
            ("POST", b) => self.agent.post(&url).header("Authorization", &auth).send_json(b.unwrap_or(json!({}))),
            ("PUT", b) => self.agent.put(&url).header("Authorization", &auth).send_json(b.unwrap_or(json!({}))),
            _ => unreachable!(),
        }.unwrap();
        let st = r.status().as_u16();
        (st, r.body_mut().read_json::<Value>().unwrap_or(Value::Null))
    }
}

/// alice (admin) creates graph "team" and invites bob (writer) and carol (reader).
fn team() -> (Srv, String, String, String) {
    let (s, alice) = start();
    assert_eq!(s.req("POST", "/api/graph/new?to=team", &alice, None).0, 200);
    let bob = s.req("POST", "/api/members?graph=team", &alice, Some(json!({"user": "bob", "role": "writer"}))).1["token"]
        .as_str().unwrap().to_string();
    let carol = s.req("POST", "/api/members?graph=team", &alice, Some(json!({"user": "carol", "role": "reader"}))).1["token"]
        .as_str().unwrap().to_string();
    (s, alice, bob, carol)
}

fn node(s: &Srv, tok: &str, slug: &str, summary: &str) -> (u16, Value) {
    s.req("POST", "/api/node?graph=team", tok, Some(json!({"slug": slug, "title": slug, "type": "technique", "summary": summary})))
}

#[test]
fn requests_need_a_live_token() {
    let (s, alice) = start();
    assert_eq!(s.req("GET", "/api/ping", "nope", None).0, 401);
    assert_eq!(s.req("GET", "/api/ping", &alice, None).0, 200);
    let dir = s._dir.path().to_path_buf();
    assert!(Command::new(BIN).args(["revoke", "--data"]).arg(&dir).arg("alice").status().unwrap().success());
    assert_eq!(s.req("GET", "/api/ping", &alice, None).0, 401, "revocation is immediate");
}

#[test]
fn a_graph_you_are_not_in_does_not_exist_for_you() {
    let (s, alice, _bob, _carol) = team();
    let (_, mallory) = {
        let dir = s._dir.path().to_path_buf();
        ((), add_user(&dir, "mallory"))
    };
    node(&s, &alice, "secret-node", "client notes");
    let (_, gs) = s.req("GET", "/api/graphs", &mallory, None);
    assert_eq!(gs["graphs"], json!([]));
    assert_eq!(s.req("GET", "/api/graph?graph=team", &mallory, None).0, 400);
    assert_eq!(s.req("GET", "/api/node/secret-node?graph=team", &mallory, None).0, 400);
}

#[test]
fn roles_limit_what_members_can_do() {
    let (s, alice, bob, carol) = team();
    assert_eq!(node(&s, &carol, "x-reader", "r").0, 403, "readers can't create");
    assert_eq!(node(&s, &bob, "x-writer", "w").0, 200, "writers can");
    assert_eq!(s.req("GET", "/api/node/x-writer?graph=team", &carol, None).0, 200, "readers can read");
    assert_eq!(s.req("DELETE", "/api/node/x-writer?graph=team", &bob, None).0, 403, "only admins delete");
    assert_eq!(s.req("POST", "/api/members?graph=team", &bob, Some(json!({"user": "eve", "role": "admin"}))).0, 403);
    assert_eq!(s.req("PUT", "/api/layout?graph=team", &carol, Some(json!({"positions": {"x-writer": [1, 2]}}))).0, 403);
    assert_eq!(s.req("PUT", "/api/layout?graph=team", &bob, Some(json!({"positions": {"x-writer": [1, 2]}}))).0, 200);
    assert_eq!(s.req("DELETE", "/api/members?graph=team&user=alice", &alice, None).0, 400, "last admin stays");
}

#[test]
fn only_admins_make_rules() {
    let (s, alice, bob, _carol) = team();
    let pinned = json!({"slug": "pinned", "title": "p", "type": "lesson", "summary": "s", "rule": "always do X"});
    assert_eq!(s.req("POST", "/api/node?graph=team", &bob, Some(pinned.clone())).0, 403);
    assert_eq!(s.req("POST", "/api/node?graph=team", &alice, Some(pinned)).0, 200);
    node(&s, &bob, "plain", "s");
    let (_, n) = s.req("GET", "/api/node/plain?graph=team", &bob, None);
    let raw = n["raw"].as_str().unwrap().replace("pin: false", "pin: true");
    let (st, _) = s.req("PUT", "/api/node/plain?graph=team", &bob, Some(json!({"raw": raw, "version": n["version"]})));
    assert_eq!(st, 403, "a writer can't pin by editing");
    let (st, _) = s.req("PUT", "/api/node/plain?graph=team", &alice, Some(json!({"raw": raw, "version": n["version"]})));
    assert_eq!(st, 200);
    let (_, j) = s.req("GET", "/api/journal?graph=team", &alice, None);
    assert!(j["text"].as_str().unwrap().contains("alice · rule: plain: pin=true"), "rule changes get their own journal entry");
}

#[test]
fn hook_pointers_cover_every_phase() {
    let (s, alice, _, _) = team();
    for i in 0..5 {
        let raw = format!("---\nid: recon-{i}\nconfidence: high\nphase: [recon]\n---\n\nx\n");
        s.req("POST", "/api/node?graph=team", &alice, Some(json!({"slug": format!("recon-{i}"), "raw": raw})));
    }
    let raw = "---\nid: hunt-1\nconfidence: seed\nphase: [hunt]\n---\n\nx\n";
    s.req("POST", "/api/node?graph=team", &alice, Some(json!({"slug": "hunt-1", "raw": raw})));
    let (_, r) = s.req("GET", "/api/manifest?graph=team&rules=1&top=2", &alice, None);
    let slugs: Vec<&str> = r["nodes"].as_array().unwrap().iter().map(|n| n["slug"].as_str().unwrap()).collect();
    assert_eq!(slugs, vec!["recon-0", "recon-1", "hunt-1"], "a busy phase can't crowd out another");
}

#[test]
fn stale_edits_are_rejected_not_lost() {
    let (s, alice, bob, _) = team();
    node(&s, &bob, "oauth-takeover", "first");
    let (_, n) = s.req("GET", "/api/node/oauth-takeover?graph=team", &bob, None);
    let v1 = n["version"].clone();
    let raw = n["raw"].as_str().unwrap();
    let (st, r) = s.req("PUT", "/api/node/oauth-takeover?graph=team", &bob, Some(json!({"raw": raw.replace("first", "bob's"), "version": v1})));
    assert_eq!((st, r["version"].clone()), (200, json!(2)));
    let (st, r) = s.req("PUT", "/api/node/oauth-takeover?graph=team", &alice, Some(json!({"raw": raw.replace("first", "alice's"), "version": v1})));
    assert_eq!(st, 409);
    assert!(r["raw"].as_str().unwrap().contains("bob's"), "the conflict returns the current node to merge with");
    assert_eq!(s.req("PUT", "/api/node/oauth-takeover?graph=team", &alice, Some(json!({"raw": raw}))).0, 428);
    let (_, j) = s.req("GET", "/api/journal?graph=team", &alice, None);
    assert!(j["text"].as_str().unwrap().contains("alice · conflict"));
}

#[test]
fn bumps_count_distinct_members_and_never_conflict() {
    let (s, alice, bob, carol) = team();
    node(&s, &bob, "idor", "ids");
    for _ in 0..5 {
        s.req("POST", "/api/node/idor/use?graph=team", &carol, None);
    }
    let (_, r) = s.req("POST", "/api/node/idor/use?graph=team", &bob, None);
    assert_eq!(r["uses"], json!(2), "one use per member per day");
    let (_, n) = s.req("GET", "/api/node/idor?graph=team", &bob, None);
    assert_eq!(n["version"], json!(1), "bumps don't change the version");
    assert_eq!(s.req("POST", "/api/node/idor/reinforce?graph=team", &bob, Some(json!({}))).0, 400, "note required");
    s.req("POST", "/api/node/idor/reinforce?graph=team", &bob, Some(json!({"note": "acme 2026-12"})));
    let (_, r) = s.req("POST", "/api/node/idor/reinforce?graph=team", &bob, Some(json!({"note": "acme again"})));
    assert_eq!((r["reinforced"].clone(), r["counted"].clone(), r["confidence"].clone()), (json!(1), json!(false), json!("medium")));
    let (_, r) = s.req("POST", "/api/node/idor/reinforce?graph=team", &alice, Some(json!({"note": "globex"})));
    assert_eq!((r["reinforced"].clone(), r["confidence"].clone()), (json!(2), json!("high")));
}

#[test]
fn revisions_can_be_restored() {
    let (s, _alice, bob, _) = team();
    node(&s, &bob, "ssrf", "original text");
    let (_, n) = s.req("GET", "/api/node/ssrf?graph=team", &bob, None);
    let stub = "---\nid: ssrf\ntitle: ssrf\ntype: technique\n---\n\nstub\n";
    s.req("PUT", "/api/node/ssrf?graph=team", &bob, Some(json!({"raw": stub, "version": n["version"]})));
    let (_, revs) = s.req("GET", "/api/node/ssrf/revisions?graph=team", &bob, None);
    assert_eq!(revs["revisions"].as_array().unwrap().len(), 2);
    let (st, r) = s.req("POST", "/api/node/ssrf/revert?graph=team", &bob, Some(json!({"version": 1})));
    assert_eq!((st, r["version"].clone()), (200, json!(3)), "a restore is itself a new revision");
    let (_, n) = s.req("GET", "/api/node/ssrf?graph=team", &bob, None);
    assert!(n["raw"].as_str().unwrap().contains("original text"));
}

#[test]
fn deleted_nodes_are_held_for_restore() {
    let (s, alice, bob, _) = team();
    node(&s, &bob, "gone-soon", "s");
    assert_eq!(s.req("DELETE", "/api/node/gone-soon?graph=team", &alice, None).1["restorable_days"], json!(30));
    assert_eq!(s.req("GET", "/api/node/gone-soon?graph=team", &bob, None).0, 404);
    assert_eq!(node(&s, &bob, "gone-soon", "again").0, 409, "slug held while restorable");
    assert_eq!(s.req("POST", "/api/node/gone-soon/restore?graph=team", &bob, None).0, 403);
    assert_eq!(s.req("POST", "/api/node/gone-soon/restore?graph=team", &alice, None).0, 200);
    assert_eq!(s.req("GET", "/api/node/gone-soon?graph=team", &bob, None).0, 200);
}

#[test]
fn search_stems_and_ranks_within_one_graph() {
    let (s, alice, bob, carol) = team();
    node(&s, &bob, "ssrf-cloud-metadata", "Server-side request forgery against cloud metadata endpoints");
    node(&s, &bob, "burp-autorize", "Authorization testing extension");
    s.req("POST", "/api/graph/new?to=other", &alice, None);
    s.req("POST", "/api/node?graph=other", &alice, Some(json!({"slug": "other-ssrf", "summary": "requests forged"})));
    let (st, r) = s.req("GET", "/api/query?graph=team&q=forged%20requests&top=3", &carol, None);
    assert_eq!(st, 200);
    let slugs: Vec<&str> = r["nodes"].as_array().unwrap().iter().map(|n| n["slug"].as_str().unwrap()).collect();
    assert_eq!(slugs, vec!["ssrf-cloud-metadata"], "'requests' stems to 'request'; the other graph's node stays out");
    let (_, r) = s.req("GET", "/api/manifest?graph=team&top=1", &carol, None);
    assert_eq!(r["total"], json!(2));
}

#[test]
fn import_and_export_round_trip() {
    let (s, alice, bob, _) = team();
    let raw = "---\nid: imported\ntitle: Imported\ntype: tool\nuses: 12\nreinforced: 1\n---\n\n**Summary:** came from a personal graph\n";
    let ruled = "---\nid: ruled\ntitle: R\ntype: lesson\npin: true\n---\n\nx\n";
    let (_, r) = s.req("POST", "/api/import?graph=team", &bob, Some(json!({"nodes": [{"slug": "imported", "raw": raw}, {"slug": "ruled", "raw": ruled}]})));
    assert_eq!((r["written"].clone(), r["skipped"].clone()), (json!(["imported"]), json!(["ruled"])), "writers can't import rules");
    let (_, n) = s.req("GET", "/api/node/imported?graph=team", &alice, None);
    assert_eq!((n["meta"]["uses"].clone(), n["meta"]["reinforced"].clone()), (json!(12), json!(1)), "published counts carry over");
    let url = format!("{}/api/export?graph=team&format=json", s.base);
    let mut resp = s.agent.get(&url).header("Authorization", &format!("Bearer {alice}")).call().unwrap();
    let ex: Value = resp.body_mut().read_json().unwrap();
    assert_eq!(ex["nodes"][0]["slug"], json!("imported"));
}

#[test]
fn refuses_plain_http_off_localhost() {
    let dir = tempfile::tempdir().unwrap();
    let out = Command::new(BIN).args(["serve", "--data"]).arg(dir.path()).args(["--bind", "0.0.0.0:0"]).output().unwrap();
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("plain HTTP"));
}
