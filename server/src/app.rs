//! The graph server's HTTP API. Routes and shapes mirror web/server.py so the same web UI works,
//! plus the shared-graph rules from docs/adr: members and roles, versioned edits, bumps that
//! never conflict, revisions, 30-day delete hold, admin-only rules.
use crate::fm::{self, Meta};
use crate::search::{Doc, Search};
use axum::body::Bytes;
use axum::extract::{Query, State};
use axum::http::{header, HeaderMap, Method, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use chrono::{Duration, Local, NaiveDate, Utc};
use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};

pub const RETENTION_DAYS: i64 = 30;
const MAX_LAYOUT: usize = 20000;
static LAYOUT_KEY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\A(__hub__[^\x00-\x1f]{1,80}|[a-z0-9][a-z0-9-]*)\z").unwrap());
static USER_NAME: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[A-Za-z0-9._@-]{1,64}\z").unwrap());

pub struct App {
    pub db: Mutex<Connection>,
    pub search: Search,
    pub static_dir: PathBuf,
    pub secure_cookie: bool,
}

pub struct ApiErr(StatusCode, Value);
impl ApiErr {
    pub fn into_response_status(self) -> String {
        format!("{} {}", self.0, self.1)
    }
}
fn err(code: StatusCode, msg: impl Into<String>) -> ApiErr {
    ApiErr(code, json!({ "error": msg.into() }))
}
impl IntoResponse for ApiErr {
    fn into_response(self) -> Response {
        (self.0, [(header::CACHE_CONTROL, "no-store")], axum::Json(self.1)).into_response()
    }
}
impl From<rusqlite::Error> for ApiErr {
    fn from(e: rusqlite::Error) -> Self {
        err(StatusCode::INTERNAL_SERVER_ERROR, format!("database: {e}"))
    }
}
impl From<tantivy::TantivyError> for ApiErr {
    fn from(e: tantivy::TantivyError) -> Self {
        err(StatusCode::INTERNAL_SERVER_ERROR, format!("search index: {e}"))
    }
}
type R = Result<Response, ApiErr>;
use StatusCode as S;

fn ok(v: Value) -> R {
    Ok((S::OK, [(header::CACHE_CONTROL, "no-store")], axum::Json(v)).into_response())
}

#[derive(Clone, Copy, PartialEq, PartialOrd, Debug)]
pub enum Role {
    Reader = 1,
    Writer = 2,
    Admin = 3,
}
impl Role {
    fn parse(s: &str) -> Option<Role> {
        match s {
            "reader" => Some(Role::Reader),
            "writer" => Some(Role::Writer),
            "admin" => Some(Role::Admin),
            _ => None,
        }
    }
    fn name(self) -> &'static str {
        ["", "reader", "writer", "admin"][self as usize]
    }
}

pub struct User {
    id: i64,
    name: String,
}

// ---------------------------------------------------------------- storage
pub fn open_db(path: &Path) -> rusqlite::Result<Connection> {
    let c = Connection::open(path)?;
    c.busy_timeout(std::time::Duration::from_secs(5))?;
    c.execute_batch(
        "PRAGMA journal_mode=WAL;
         CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
             token_hash TEXT UNIQUE NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
         CREATE TABLE IF NOT EXISTS graphs(name TEXT PRIMARY KEY, created TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS members(graph TEXT NOT NULL, user_id INTEGER NOT NULL,
             role TEXT NOT NULL CHECK(role IN ('reader','writer','admin')), PRIMARY KEY(graph, user_id));
         CREATE TABLE IF NOT EXISTS nodes(graph TEXT NOT NULL, slug TEXT NOT NULL, raw TEXT NOT NULL,
             version INTEGER NOT NULL, author TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
             base_uses INTEGER NOT NULL DEFAULT 0, base_reinforced INTEGER NOT NULL DEFAULT 0,
             PRIMARY KEY(graph, slug));
         CREATE TABLE IF NOT EXISTS revisions(graph TEXT NOT NULL, slug TEXT NOT NULL, version INTEGER NOT NULL,
             raw TEXT NOT NULL, author TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(graph, slug, version));
         CREATE TABLE IF NOT EXISTS uses(graph TEXT NOT NULL, slug TEXT NOT NULL, user_id INTEGER NOT NULL,
             day TEXT NOT NULL, PRIMARY KEY(graph, slug, user_id, day));
         CREATE TABLE IF NOT EXISTS reinforcements(graph TEXT NOT NULL, slug TEXT NOT NULL, user_id INTEGER NOT NULL,
             note TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(graph, slug, user_id));
         CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY, graph TEXT NOT NULL, at TEXT NOT NULL,
             author TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS layout(graph TEXT NOT NULL, id TEXT NOT NULL, x REAL NOT NULL, y REAL NOT NULL,
             PRIMARY KEY(graph, id));",
    )?;
    Ok(c)
}

pub fn hash_token(t: &str) -> String {
    hex::encode(Sha256::digest(t.as_bytes()))
}

/// A new user with a fresh token; the token is returned once and only its hash is stored.
pub fn create_user(c: &Connection, name: &str) -> Result<String, String> {
    if !USER_NAME.is_match(name) {
        return Err("user name: 1-64 of A-Z a-z 0-9 . _ @ -".into());
    }
    let token = format!("ofa_{}", hex::encode(rand::random::<[u8; 32]>()));
    c.execute("INSERT INTO users(name, token_hash) VALUES (?, ?)", params![name, hash_token(&token)])
        .map_err(|e| if e.to_string().contains("UNIQUE") { format!("user '{name}' already exists") } else { e.to_string() })?;
    Ok(token)
}

pub fn revoke_user(c: &Connection, name: &str) -> rusqlite::Result<usize> {
    c.execute("UPDATE users SET revoked = 1 WHERE name = ?", [name])
}

fn now() -> String {
    Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}
fn today() -> NaiveDate {
    Local::now().date_naive()
}

fn journal(c: &Connection, graph: &str, who: &str, kind: &str, text: &str) -> rusqlite::Result<()> {
    c.execute("INSERT INTO journal(graph, at, author, kind, text) VALUES (?, ?, ?, ?, ?)",
              params![graph, now(), who, kind, text])?;
    Ok(())
}

struct NodeRow {
    slug: String,
    raw: String,
    version: i64,
    author: String,
    updated_at: String,
    deleted_at: Option<String>,
    base_uses: i64,
    base_reinforced: i64,
}

const NODE_COLS: &str = "slug, raw, version, author, updated_at, deleted_at, base_uses, base_reinforced";
fn node_row(r: &rusqlite::Row) -> rusqlite::Result<NodeRow> {
    Ok(NodeRow { slug: r.get(0)?, raw: r.get(1)?, version: r.get(2)?, author: r.get(3)?, updated_at: r.get(4)?,
                 deleted_at: r.get(5)?, base_uses: r.get(6)?, base_reinforced: r.get(7)? })
}

fn get_row(c: &Connection, graph: &str, slug: &str) -> rusqlite::Result<Option<NodeRow>> {
    c.query_row(&format!("SELECT {NODE_COLS} FROM nodes WHERE graph = ? AND slug = ?"), [graph, slug], node_row)
        .optional()
}

fn live_rows(c: &Connection, graph: &str) -> rusqlite::Result<Vec<NodeRow>> {
    let mut st = c.prepare(&format!(
        "SELECT {NODE_COLS} FROM nodes WHERE graph = ? AND deleted_at IS NULL ORDER BY slug"))?;
    let rows = st.query_map([graph], node_row)?.collect();
    rows
}

/// slug -> (distinct member-days of use, distinct members who reinforced)
fn counts(c: &Connection, graph: &str) -> rusqlite::Result<HashMap<String, (i64, i64)>> {
    let mut out: HashMap<String, (i64, i64)> = HashMap::new();
    let mut st = c.prepare("SELECT slug, COUNT(*) FROM uses WHERE graph = ? GROUP BY slug")?;
    for r in st.query_map([graph], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
        let (s, n) = r?;
        out.entry(s).or_default().0 = n;
    }
    let mut st = c.prepare("SELECT slug, COUNT(*) FROM reinforcements WHERE graph = ? GROUP BY slug")?;
    for r in st.query_map([graph], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))? {
        let (s, n) = r?;
        out.entry(s).or_default().1 = n;
    }
    Ok(out)
}

/// A node as members see it: uses, reinforced and the confidence ladder come from the
/// server's counts, never from what a client wrote into the frontmatter.
struct Node {
    row: NodeRow,
    meta: Meta,
    body: String,
    raw: String,
    summary: String,
    priority: f64,
}

fn effective(row: NodeRow, cnt: (i64, i64), day: NaiveDate) -> Node {
    let (mut meta, _) = fm::parse(&row.raw);
    let uses = row.base_uses + cnt.0;
    let reinforced = row.base_reinforced + cnt.1;
    let ladder = if reinforced >= 2 { 3 } else if reinforced >= 1 { 2 } else { 0 };
    let conf = fm::conf_level(&meta).max(ladder);
    let mut upd = vec![("uses", uses.to_string()), ("reinforced", reinforced.to_string())];
    if conf != fm::conf_level(&meta) {
        upd.push(("confidence", fm::conf_name(conf).to_string()));
    }
    let raw = fm::update(&row.raw, &upd);
    meta.insert("uses".into(), uses.into());
    meta.insert("reinforced".into(), reinforced.into());
    meta.insert("confidence".into(), fm::conf_name(conf).into());
    let (_, body) = fm::parse(&raw);
    let summary = fm::summary(&body);
    let priority = fm::priority(&meta, day);
    Node { row, meta, body, raw, summary, priority }
}

fn load(c: &Connection, graph: &str) -> rusqlite::Result<Vec<Node>> {
    let cnt = counts(c, graph)?;
    let day = today();
    Ok(live_rows(c, graph)?.into_iter()
        .map(|r| { let k = cnt.get(&r.slug).copied().unwrap_or_default(); effective(r, k, day) }).collect())
}

fn load_one(c: &Connection, graph: &str, slug: &str) -> Result<Node, ApiErr> {
    match get_row(c, graph, slug)? {
        Some(r) if r.deleted_at.is_none() => {
            let k = counts(c, graph)?.get(slug).copied().unwrap_or_default();
            Ok(effective(r, k, today()))
        }
        _ => Err(err(S::NOT_FOUND, "not found")),
    }
}


fn tags_text(m: &Meta) -> String {
    let mut t = fm::as_list(m.get("tags"));
    t.extend(fm::as_list(m.get("vuln_class")));
    t.join(" ")
}

fn title_of(m: &Meta, slug: &str) -> String {
    m.get("title").map(|v| fm::as_str(Some(v))).unwrap_or_else(|| slug.to_string())
}

/// Re-index one node from its stored text (None when it is gone or deleted).
fn reindex_node(app: &App, c: &Connection, graph: &str, slug: &str) -> Result<(), ApiErr> {
    match get_row(c, graph, slug)? {
        Some(r) if r.deleted_at.is_none() => {
            let (m, body) = fm::parse(&r.raw);
            let (tags, title, summ) = (tags_text(&m), title_of(&m, slug), fm::summary(&body));
            app.search.put(graph, slug, Some(Doc { graph, slug, title: &title, tags: &tags, summary: &summ, body: &body }))?;
        }
        _ => app.search.put(graph, slug, None)?,
    }
    Ok(())
}

/// Fill the search index for one graph (or every graph) from SQLite.
pub fn reindex_graph(app: &App, c: &Connection, graph: Option<&str>) -> Result<usize, ApiErr> {
    let graphs: Vec<String> = match graph {
        Some(g) => vec![g.to_string()],
        None => c.prepare("SELECT name FROM graphs")?.query_map([], |r| r.get(0))?.collect::<Result<_, _>>()?,
    };
    let mut n = 0;
    for g in &graphs {
        let rows = live_rows(c, g)?;
        let parsed: Vec<(String, String, String, String, String)> = rows.iter().map(|r| {
            let (m, body) = fm::parse(&r.raw);
            (r.slug.clone(), tags_text(&m), title_of(&m, &r.slug), fm::summary(&body), body)
        }).collect();
        let docs = parsed.iter()
            .map(|(slug, tags, title, summary, body)| Doc { graph: g, slug, title, tags, summary, body })
            .collect::<Vec<_>>();
        n += docs.len();
        app.search.put_many(Some(g), docs)?;
    }
    Ok(n)
}

/// Purge nodes deleted more than RETENTION_DAYS ago, with their revisions and counts.
pub fn purge(c: &Connection) -> rusqlite::Result<usize> {
    let cutoff = (Utc::now() - Duration::days(RETENTION_DAYS)).to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
    let gone: Vec<(String, String)> = c.prepare("SELECT graph, slug FROM nodes WHERE deleted_at IS NOT NULL AND deleted_at < ?")?
        .query_map([&cutoff], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
    for (g, s) in &gone {
        for t in ["nodes", "revisions", "uses", "reinforcements", "layout"] {
            let col = if t == "layout" { "id" } else { "slug" };
            c.execute(&format!("DELETE FROM {t} WHERE graph = ? AND {col} = ?"), [g, s])?;
        }
    }
    Ok(gone.len())
}

// ---------------------------------------------------------------- auth
fn bearer(h: &HeaderMap) -> Option<String> {
    if let Some(v) = h.get(header::AUTHORIZATION).and_then(|v| v.to_str().ok()) {
        if let Some(t) = v.strip_prefix("Bearer ") {
            return Some(t.trim().to_string());
        }
    }
    let cookies = h.get(header::COOKIE).and_then(|v| v.to_str().ok())?;
    cookies.split(';').find_map(|kv| kv.trim().strip_prefix("ofa_token=").map(|t| t.to_string()))
}

fn user_for(c: &Connection, token: &str) -> rusqlite::Result<Option<User>> {
    c.query_row("SELECT id, name FROM users WHERE token_hash = ? AND revoked = 0", [hash_token(token)],
                |r| Ok(User { id: r.get(0)?, name: r.get(1)? })).optional()
}

fn role_in(c: &Connection, graph: &str, uid: i64) -> rusqlite::Result<Option<Role>> {
    Ok(c.query_row("SELECT role FROM members WHERE graph = ? AND user_id = ?", params![graph, uid],
                   |r| r.get::<_, String>(0)).optional()?.and_then(|s| Role::parse(&s)))
}

fn need(role: Role, min: Role) -> Result<(), ApiErr> {
    if role >= min {
        Ok(())
    } else {
        Err(err(S::FORBIDDEN, format!("needs the {} role on this graph (you are a {})", min.name(), role.name())))
    }
}

/// Browsers always send Origin on a cross-site write; CLI clients send none.
fn same_origin(h: &HeaderMap) -> bool {
    let Some(o) = h.get(header::ORIGIN).and_then(|v| v.to_str().ok()) else { return true };
    let host = h.get(header::HOST).and_then(|v| v.to_str().ok()).unwrap_or("");
    o.split_once("://").map(|(_, rest)| rest.trim_end_matches('/') == host).unwrap_or(false)
}

// ---------------------------------------------------------------- shapes
fn compact(n: &Node, graph: &str, extra: Value) -> Value {
    let m = &n.meta;
    let mut o = json!({
        "slug": n.row.slug, "graph": graph, "title": title_of(m, &n.row.slug),
        "type": m.get("type").cloned().unwrap_or(Value::Null),
        "tags": fm::as_list(m.get("tags")), "vuln_class": fm::as_list(m.get("vuln_class")),
        "confidence": m.get("confidence"), "reinforced": fm::int(m.get("reinforced")),
        "uses": fm::int(m.get("uses")), "pin": fm::truthy(m.get("pin")), "rule": fm::rule(m),
        "phase": fm::phases(m), "priority": n.priority, "summary": n.summary, "enabled": fm::enabled(m),
        "author": n.row.author, "version": n.row.version,
    });
    if let (Value::Object(o), Value::Object(e)) = (&mut o, extra) {
        o.extend(e);
    }
    o
}

fn graph_node(n: &Node) -> Value {
    let m = &n.meta;
    json!({
        "id": n.row.slug, "title": title_of(m, &n.row.slug),
        "type": m.get("type").map(|v| fm::as_str(Some(v))).unwrap_or_else(|| "technique".into()),
        "tags": fm::as_list(m.get("tags")), "vuln_class": fm::as_list(m.get("vuln_class")),
        "confidence": m.get("confidence"), "reinforced": fm::int(m.get("reinforced")),
        "related": fm::as_list(m.get("related")), "summary": n.summary, "phase": fm::phases(m),
        "rule": fm::as_str(m.get("rule")), "enabled": fm::enabled(m),
        "created": fm::as_str(m.get("created")), "updated": fm::as_str(m.get("updated")),
        "author": n.row.author, "version": n.row.version,
    })
}

fn body_json(b: &Bytes) -> Value {
    serde_json::from_slice(b).unwrap_or_else(|_| json!({}))
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(|x| x.as_str()).unwrap_or("")
}

fn str_list(v: Option<&Value>) -> Result<Vec<String>, ApiErr> {
    match v {
        None | Some(Value::Null) => Ok(vec![]),
        Some(Value::String(s)) => Ok(s.split(',').map(str::trim).filter(|x| !x.is_empty()).map(String::from).collect()),
        Some(Value::Array(a)) => Ok(a.iter().map(|x| fm::as_str(Some(x))).collect()),
        _ => Err(err(S::BAD_REQUEST, "tags and phase must be lists")),
    }
}

fn rule_changed(old: &Meta, new: &Meta) -> bool {
    fm::truthy(old.get("pin")) != fm::truthy(new.get("pin")) || fm::rule(old) != fm::rule(new)
}

const RULE_ADMIN_ONLY: &str = "only graph admins can set pin or rule: on a shared graph";

// ---------------------------------------------------------------- writes
/// Store a new revision of a node. Every content change goes through here.
fn save(c: &Connection, graph: &str, slug: &str, raw: &str, version: i64, who: &str) -> rusqlite::Result<()> {
    let at = now();
    c.execute("UPDATE nodes SET raw = ?, version = ?, author = ?, updated_at = ? WHERE graph = ? AND slug = ?",
              params![raw, version, who, at, graph, slug])?;
    c.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?)", params![graph, slug, version, raw, who, at])?;
    Ok(())
}

fn insert_node(c: &Connection, graph: &str, slug: &str, raw: &str, who: &str) -> rusqlite::Result<()> {
    let (m, _) = fm::parse(raw);
    let at = now();
    c.execute(&format!("INSERT INTO nodes(graph, {NODE_COLS}) VALUES (?, ?, ?, 1, ?, ?, NULL, ?, ?)"),
              params![graph, slug, raw, who, at, fm::int(m.get("uses")).max(0), fm::int(m.get("reinforced")).max(0)])?;
    c.execute("INSERT INTO revisions VALUES (?, ?, 1, ?, ?, ?)", params![graph, slug, raw, who, at])?;
    Ok(())
}

fn valid_raw(slug: &str, raw: &str) -> Result<Meta, ApiErr> {
    if !raw.trim_start().starts_with("---") {
        return Err(err(S::BAD_REQUEST, "content must start with a --- frontmatter block"));
    }
    let (m, _) = fm::parse(raw);
    let id = fm::as_str(m.get("id"));
    if !id.is_empty() && id != slug {
        return Err(err(S::BAD_REQUEST, format!("frontmatter id '{id}' must equal slug '{slug}'")));
    }
    Ok(m)
}

fn with_newline(raw: &str) -> String {
    if raw.ends_with('\n') { raw.to_string() } else { format!("{raw}\n") }
}

/// Apply an edit that was based on base_version. A stale one is rejected with the current node.
fn edit(app: &App, c: &Connection, graph: &str, role: Role, who: &str, slug: &str, raw: &str,
        base: Option<i64>, kind: &str) -> R {
    let cur = load_one(c, graph, slug)?;
    let Some(base) = base else {
        return Err(err(S::PRECONDITION_REQUIRED, "send the 'version' of the node you edited"));
    };
    if base != cur.row.version {
        journal(c, graph, who, "conflict", &format!("{slug}: stale edit on v{base} rejected (now v{})", cur.row.version))?;
        return Err(ApiErr(S::CONFLICT, json!({
            "error": format!("{slug} changed since you loaded it (you edited v{base}, it is now v{} by {}); reload, merge and retry",
                             cur.row.version, cur.row.author),
            "version": cur.row.version, "author": cur.row.author, "raw": cur.raw })));
    }
    let meta = valid_raw(slug, raw)?;
    let ruled = rule_changed(&cur.meta, &meta);
    if ruled && role < Role::Admin {
        return Err(err(S::FORBIDDEN, RULE_ADMIN_ONLY));
    }
    let raw = with_newline(&fm::update(raw, &[("updated", today().to_string())]));
    let v = cur.row.version + 1;
    c.execute_batch("BEGIN IMMEDIATE")?;
    let r = (|| -> rusqlite::Result<()> {
        save(c, graph, slug, &raw, v, who)?;
        journal(c, graph, who, kind, &format!("{slug} v{v}"))?;
        if ruled {
            journal(c, graph, who, "rule", &format!("{slug}: pin={} rule={:?}", fm::truthy(meta.get("pin")), fm::rule(&meta)))?;
        }
        Ok(())
    })();
    finish(c, r)?;
    reindex_node(app, c, graph, slug)?;
    ok(json!({ "ok": true, "slug": slug, "version": v }))
}

fn finish(c: &Connection, r: rusqlite::Result<()>) -> rusqlite::Result<()> {
    match r {
        Ok(()) => c.execute_batch("COMMIT"),
        Err(e) => {
            let _ = c.execute_batch("ROLLBACK");
            Err(e)
        }
    }
}

// ---------------------------------------------------------------- HTTP
pub async fn handle(State(app): State<Arc<App>>, method: Method, uri: Uri, headers: HeaderMap, body: Bytes) -> Response {
    let path = uri.path().to_string();
    if !path.starts_with("/api/") {
        return static_file(&app.static_dir, &path);
    }
    let q: HashMap<String, String> = Query::try_from_uri(&uri).map(|x| x.0).unwrap_or_default();
    tokio::task::spawn_blocking(move || api(&app, &method, &path, &q, &headers, &body).unwrap_or_else(|e| e.into_response()))
        .await
        .unwrap_or_else(|_| err(S::INTERNAL_SERVER_ERROR, "internal error").into_response())
}

fn static_file(dir: &Path, path: &str) -> Response {
    let rel = match path.trim_start_matches('/') {
        "" | "index.html" => "index.html",
        p => p.strip_prefix("static/").unwrap_or(p),
    };
    if rel.split('/').any(|seg| seg == ".." || seg.is_empty()) {
        return err(S::NOT_FOUND, "not found").into_response();
    }
    let ctype = match Path::new(rel).extension().and_then(|e| e.to_str()) {
        Some("html") => "text/html; charset=utf-8",
        Some("js") => "text/javascript; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("svg") => "image/svg+xml",
        _ => "application/octet-stream",
    };
    match std::fs::read(dir.join(rel)) {
        Ok(b) => ([(header::CONTENT_TYPE, ctype)], b).into_response(),
        Err(_) => err(S::NOT_FOUND, "not found").into_response(),
    }
}

fn cookie(app: &App, token: &str, max_age: i64) -> String {
    format!("ofa_token={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}{}",
            if app.secure_cookie { "; Secure" } else { "" })
}

fn api(app: &App, method: &Method, path: &str, q: &HashMap<String, String>, h: &HeaderMap, body: &Bytes) -> R {
    if method != Method::GET && !same_origin(h) {
        return Err(err(S::FORBIDDEN, "cross-site request blocked"));
    }
    let c = app.db.lock().unwrap_or_else(|p| p.into_inner());
    let c = &*c;
    if path == "/api/session" {
        if method == Method::DELETE {
            return Ok(([(header::SET_COOKIE, cookie(app, "", 0))], axum::Json(json!({"ok": true}))).into_response());
        }
        let token = s(&body_json(body), "token").to_string();
        let u = user_for(c, &token)?.ok_or_else(|| err(S::UNAUTHORIZED, "unknown or revoked token"))?;
        return Ok(([(header::SET_COOKIE, cookie(app, &token, 30 * 86400))],
                   axum::Json(json!({"ok": true, "user": u.name}))).into_response());
    }
    let u = bearer(h).map(|t| user_for(c, &t)).transpose()?.flatten()
        .ok_or_else(|| err(S::UNAUTHORIZED, "unauthorized"))?;
    let m = method.as_str();
    let qv = |k: &str| q.get(k).map(|s| s.trim().to_string()).unwrap_or_default();

    // ---- routes without a graph
    match (m, path) {
        ("GET", "/api/ping") => return ok(json!({"ok": true, "shared": true, "user": u.name})),
        ("GET", "/api/graphs") => {
            let rows: Vec<(String, String)> = c.prepare("SELECT graph, role FROM members WHERE user_id = ? ORDER BY graph")?
                .query_map([u.id], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
            let cur = q.get("graph").cloned().or_else(|| rows.first().map(|r| r.0.clone())).unwrap_or_default();
            let mut out = vec![];
            for (g, role) in rows {
                let n: i64 = c.query_row("SELECT COUNT(*) FROM nodes WHERE graph = ? AND deleted_at IS NULL", [&g], |r| r.get(0))?;
                out.push(json!({"name": g, "nodes": n, "role": role, "current": g == cur, "deletable": role == "admin"}));
            }
            return ok(json!({"graphs": out, "current": cur, "user": u.name}));
        }
        ("POST", "/api/graph/new") => {
            let name = qv("to");
            if !fm::GRAPH.is_match(&name) {
                return Err(err(S::BAD_REQUEST, "graph name: lowercase letters, digits, - and _ only"));
            }
            let made = c.execute("INSERT OR IGNORE INTO graphs VALUES (?, ?)", params![name, now()])?;
            if made == 0 {
                return Err(err(S::BAD_REQUEST, format!("graph '{name}' already exists")));
            }
            c.execute("INSERT INTO members VALUES (?, ?, 'admin')", params![name, u.id])?;
            journal(c, &name, &u.name, "graph", &format!("created by {}", u.name))?;
            return ok(json!({"ok": true, "created": name, "message": format!("created shared graph '{name}'; you are its admin")}));
        }
        _ => {}
    }

    // ---- graph-scoped routes: a graph you are not a member of does not exist for you
    let graph = match q.get("graph").map(|g| g.trim()).filter(|g| !g.is_empty()) {
        Some(g) => g.to_string(),
        None => c.query_row("SELECT graph FROM members WHERE user_id = ? ORDER BY graph LIMIT 1", [u.id], |r| r.get(0))
            .optional()?.ok_or_else(|| err(S::NOT_FOUND, "you are not a member of any graph"))?,
    };
    let role = role_in(c, &graph, u.id)?.ok_or_else(|| err(S::BAD_REQUEST, format!("unknown graph: {graph}")))?;
    let g = graph.as_str();
    let who = u.name.as_str();
    let segs: Vec<&str> = path.trim_start_matches("/api/").split('/').collect();
    let slug_ok = |s: &str| -> Result<String, ApiErr> {
        if fm::SLUG.is_match(s) { Ok(s.to_string()) } else { Err(err(S::BAD_REQUEST, "invalid slug")) }
    };
    let d = body_json(body);

    match (m, segs.as_slice()) {
        ("GET", ["graph"]) => {
            let nodes = load(c, g)?;
            let ids: std::collections::HashSet<&str> = nodes.iter().map(|n| n.row.slug.as_str()).collect();
            let mut seen = std::collections::HashSet::new();
            let mut edges = vec![];
            for n in &nodes {
                for t in fm::as_list(n.meta.get("related")) {
                    if ids.contains(t.as_str()) && t != n.row.slug {
                        let k = if n.row.slug < t { (n.row.slug.clone(), t.clone()) } else { (t.clone(), n.row.slug.clone()) };
                        if seen.insert(k) {
                            edges.push(json!({"source": n.row.slug, "target": t}));
                        }
                    }
                }
            }
            ok(json!({"nodes": nodes.iter().map(graph_node).collect::<Vec<_>>(), "edges": edges,
                      "count": nodes.len(), "role": role.name()}))
        }
        ("GET", ["manifest"]) => {
            let mut nodes = load(c, g)?;
            nodes.retain(|n| (qv("all") == "1" || fm::enabled(&n.meta))
                && (qv("type").is_empty() || fm::as_str(n.meta.get("type")) == qv("type"))
                && (qv("phase").is_empty() || { let p = fm::phases(&n.meta); p.contains(&"all".into()) || p.contains(&qv("phase")) }));
            nodes.sort_by(|a, b| b.priority.total_cmp(&a.priority).then(a.row.slug.cmp(&b.row.slug)));
            let total = nodes.len();
            let top = qv("top").parse::<usize>().unwrap_or(0);
            if qv("rules") == "1" {
                // hooks: every rule, plus the top N others of each phase as pointers. The hook filters by
                // phase afterwards, so one overall top N could leave a phase with none.
                let mut seen: HashMap<String, usize> = HashMap::new();
                nodes.retain(|n| {
                    let mut keep = top == 0 || fm::is_rule(&n.meta);
                    if !keep {
                        for p in fm::phases(&n.meta) {
                            let c = seen.entry(p).or_default();
                            *c += 1;
                            keep |= *c <= top;
                        }
                    }
                    keep
                });
            } else if top > 0 {
                nodes.truncate(top);
            }
            ok(json!({"graph": g, "total": total, "nodes": nodes.iter().map(|n| compact(n, g, json!({}))).collect::<Vec<_>>()}))
        }
        ("GET", ["query"]) => {
            let top = qv("top").parse::<usize>().unwrap_or(8).max(1);
            let hits = app.search.query(g, &qv("q"), (top * 5).max(50))?;
            let cnt = counts(c, g)?;
            let day = today();
            let mut out = vec![];
            for (slug, score) in hits {
                let Some(r) = get_row(c, g, &slug)?.filter(|r| r.deleted_at.is_none()) else { continue };
                let n = effective(r, cnt.get(&slug).copied().unwrap_or_default(), day);
                if !fm::enabled(&n.meta)
                    || (!qv("type").is_empty() && fm::as_str(n.meta.get("type")) != qv("type"))
                    || (!qv("phase").is_empty() && { let p = fm::phases(&n.meta); !p.contains(&"all".into()) && !p.contains(&qv("phase")) }) {
                    continue;
                }
                let rank = ((score as f64 + 0.3 * n.priority) * 1000.0).round() / 1000.0;
                out.push((rank, compact(&n, g, json!({"match": (score as f64 * 1000.0).round() / 1000.0, "rank": rank}))));
            }
            out.sort_by(|a, b| b.0.total_cmp(&a.0));
            out.truncate(top);
            ok(json!({"graph": g, "nodes": out.into_iter().map(|x| x.1).collect::<Vec<_>>()}))
        }
        ("GET", ["layout"]) => {
            let mut pos = serde_json::Map::new();
            let mut st = c.prepare("SELECT id, x, y FROM layout WHERE graph = ?")?;
            for r in st.query_map([g], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?, r.get::<_, f64>(2)?)))? {
                let (id, x, y) = r?;
                pos.insert(id, json!([x, y]));
            }
            ok(json!({"positions": pos}))
        }
        ("PUT", ["layout"]) => {
            need(role, Role::Writer)?;
            let pos = clean_layout(d.get("positions"))?;
            for (id, (x, y)) in &pos {
                let live = id.starts_with("__hub__")
                    || get_row(c, g, id)?.map(|r| r.deleted_at.is_none()).unwrap_or(false);
                if live {
                    c.execute("INSERT OR REPLACE INTO layout VALUES (?, ?, ?, ?)", params![g, id, x, y])?;
                }
            }
            if !pos.is_empty() {
                journal(c, g, who, "layout", &format!("moved {} position(s)", pos.len()))?;
            }
            let n: i64 = c.query_row("SELECT COUNT(*) FROM layout WHERE graph = ?", [g], |r| r.get(0))?;
            ok(json!({"ok": true, "saved": n}))
        }
        ("GET", ["journal"]) => {
            let mut text = format!("# Journal: {g}\n");
            let mut st = c.prepare("SELECT at, author, kind, text FROM journal WHERE graph = ? ORDER BY id")?;
            for r in st.query_map([g], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?, r.get::<_, String>(3)?)))? {
                let (at, a, k, t) = r?;
                text.push_str(&format!("\n- {at} · {a} · {k}: {t}"));
            }
            ok(json!({"text": text + "\n"}))
        }
        ("GET", ["export"]) => export(c, g, &qv("format")),
        ("GET", ["members"]) => {
            need(role, Role::Admin)?;
            let rows: Vec<Value> = c.prepare("SELECT u.name, m.role, u.revoked FROM members m JOIN users u ON u.id = m.user_id WHERE m.graph = ? ORDER BY u.name")?
                .query_map([g], |r| Ok(json!({"user": r.get::<_, String>(0)?, "role": r.get::<_, String>(1)?, "revoked": r.get::<_, bool>(2)?})))?
                .collect::<Result<_, _>>()?;
            ok(json!({"members": rows}))
        }
        ("POST", ["members"]) => {
            need(role, Role::Admin)?;
            let name = s(&d, "user");
            let new_role = Role::parse(s(&d, "role")).ok_or_else(|| err(S::BAD_REQUEST, "role must be reader, writer or admin"))?;
            let existing: Option<i64> = c.query_row("SELECT id FROM users WHERE name = ?", [name], |r| r.get(0)).optional()?;
            let (uid, token) = match existing {
                Some(id) => (id, None),
                None => {
                    let t = create_user(c, name).map_err(|e| err(S::BAD_REQUEST, e))?;
                    (c.query_row("SELECT id FROM users WHERE name = ?", [name], |r| r.get(0))?, Some(t))
                }
            };
            if new_role < Role::Admin && role_in(c, g, uid)? == Some(Role::Admin) && admins(c, g)? <= 1 {
                return Err(err(S::BAD_REQUEST, "a graph needs at least one admin"));
            }
            c.execute("INSERT OR REPLACE INTO members VALUES (?, ?, ?)", params![g, uid, new_role.name()])?;
            journal(c, g, who, "member", &format!("{name} is now {}", new_role.name()))?;
            ok(json!({"ok": true, "user": name, "role": new_role.name(), "token": token,
                      "note": token.as_ref().map(|_| "new user: give them this token now, it is not shown again")}))
        }
        ("DELETE", ["members"]) => {
            need(role, Role::Admin)?;
            let name = qv("user");
            let uid: i64 = c.query_row("SELECT id FROM users WHERE name = ?", [&name], |r| r.get(0)).optional()?
                .ok_or_else(|| err(S::NOT_FOUND, "no such user"))?;
            if role_in(c, g, uid)? == Some(Role::Admin) && admins(c, g)? <= 1 {
                return Err(err(S::BAD_REQUEST, "a graph needs at least one admin"));
            }
            c.execute("DELETE FROM members WHERE graph = ? AND user_id = ?", params![g, uid])?;
            journal(c, g, who, "member", &format!("{name} removed"))?;
            ok(json!({"ok": true}))
        }
        ("POST", ["graph", "rename"]) => {
            need(role, Role::Admin)?;
            let to = qv("to");
            if !fm::GRAPH.is_match(&to) {
                return Err(err(S::BAD_REQUEST, "graph name: lowercase letters, digits, - and _ only"));
            }
            if c.query_row("SELECT 1 FROM graphs WHERE name = ?", [&to], |_| Ok(())).optional()?.is_some() {
                return Err(err(S::BAD_REQUEST, format!("graph '{to}' already exists")));
            }
            c.execute_batch("BEGIN IMMEDIATE")?;
            let r = (|| -> rusqlite::Result<()> {
                c.execute("UPDATE graphs SET name = ? WHERE name = ?", [&to, g])?;
                for t in ["members", "nodes", "revisions", "uses", "reinforcements", "journal", "layout"] {
                    c.execute(&format!("UPDATE {t} SET graph = ? WHERE graph = ?"), [&to, g])?;
                }
                journal(c, &to, who, "graph", &format!("renamed from {g}"))
            })();
            finish(c, r)?;
            app.search.put_many(Some(g), vec![])?;
            reindex_graph(app, c, Some(&to))?;
            ok(json!({"ok": true, "renamed": g, "to": to, "message": format!("renamed {g} → {to}")}))
        }
        ("DELETE", ["graph"]) => {
            need(role, Role::Admin)?;
            if qv("confirm") != g {
                return Err(err(S::BAD_REQUEST, "confirmation required: echo the graph name in ?confirm="));
            }
            let n: i64 = c.query_row("SELECT COUNT(*) FROM nodes WHERE graph = ?", [g], |r| r.get(0))?;
            for t in ["graphs", "members", "nodes", "revisions", "uses", "reinforcements", "journal", "layout"] {
                let col = if t == "graphs" { "name" } else { "graph" };
                c.execute(&format!("DELETE FROM {t} WHERE {col} = ?"), [g])?;
            }
            app.search.put_many(Some(g), vec![])?;
            ok(json!({"ok": true, "deleted": g, "nodes_removed": n}))
        }
        ("POST", ["reindex"]) => ok(json!({"ok": true, "indexed": reindex_graph(app, c, Some(g))?})),
        ("POST", ["node"]) => {
            need(role, Role::Writer)?;
            let slug = slug_ok(&s(&d, "slug").trim().to_lowercase())
                .map_err(|_| err(S::BAD_REQUEST, "slug must be lowercase kebab-case [a-z0-9-]"))?;
            let raw = match d.get("raw").and_then(|v| v.as_str()) {
                Some(raw) => { valid_raw(&slug, raw)?; with_newline(raw) }
                None => fm::render_new(&slug, s(&d, "title"), Some(s(&d, "type")).filter(|t| !t.is_empty()).unwrap_or("technique"),
                                       &str_list(d.get("tags"))?, s(&d, "summary"), &str_list(d.get("phase"))?,
                                       s(&d, "rule"), &today().to_string()).map_err(|e| err(S::BAD_REQUEST, e))?,
            };
            if fm::is_rule(&fm::parse(&raw).0) && role < Role::Admin {
                return Err(err(S::FORBIDDEN, RULE_ADMIN_ONLY));
            }
            if let Some(r) = get_row(c, g, &slug)? {
                return Err(err(S::CONFLICT, if r.deleted_at.is_some() {
                    "a deleted node has this slug; an admin can restore it within 30 days"
                } else { "node already exists" }));
            }
            insert_node(c, g, &slug, &raw, who)?;
            journal(c, g, who, "create", &slug)?;
            reindex_node(app, c, g, &slug)?;
            ok(json!({"ok": true, "slug": slug, "version": 1}))
        }
        ("POST", ["import"]) => {
            need(role, Role::Writer)?;
            let Some(items) = d.get("nodes").and_then(|v| v.as_array()) else {
                return Err(err(S::BAD_REQUEST, "'nodes' must be a list"));
            };
            let layout = match d.get("layout") { Some(l) => Some(clean_layout(Some(l))?), None => None };
            let (mut written, mut skipped) = (vec![], vec![]);
            for it in items {
                let slug = s(it, "slug").trim().to_lowercase();
                let raw = s(it, "raw");
                let fine = fm::SLUG.is_match(&slug) && valid_raw(&slug, raw).is_ok()
                    && (role == Role::Admin || !fm::is_rule(&fm::parse(raw).0))
                    && get_row(c, g, &slug)?.is_none();
                if fine {
                    insert_node(c, g, &slug, &with_newline(raw), who)?;
                    written.push(slug);
                } else {
                    skipped.push(if slug.is_empty() { "(blank)".to_string() } else { slug });
                }
            }
            if let Some(l) = layout {
                for (id, (x, y)) in l {
                    c.execute("INSERT OR REPLACE INTO layout VALUES (?, ?, ?, ?)", params![g, id, x, y])?;
                }
            }
            journal(c, g, who, "import", &format!("{} written, {} skipped", written.len(), skipped.len()))?;
            reindex_graph(app, c, Some(g))?;
            ok(json!({"ok": true, "written": written, "skipped": skipped}))
        }
        ("GET", ["node", slug]) => {
            let n = load_one(c, g, &slug_ok(slug)?)?;
            ok(json!({"slug": slug, "meta": n.meta, "body": n.body, "raw": n.raw, "version": n.row.version,
                      "author": n.row.author, "updated_at": n.row.updated_at, "role": role.name()}))
        }
        ("PUT", ["node", slug]) => {
            need(role, Role::Writer)?;
            let slug = slug_ok(slug)?;
            edit(app, c, g, role, who, &slug, s(&d, "raw"), d.get("version").and_then(|v| v.as_i64()), "edit")
        }
        ("POST", ["node", slug, "enabled"]) => {
            need(role, Role::Writer)?;
            let slug = slug_ok(slug)?;
            let cur = load_one(c, g, &slug)?;
            let on = d.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true);
            let raw = fm::update(&cur.row.raw, &[("enabled", on.to_string())]);
            edit(app, c, g, role, who, &slug, &raw, Some(cur.row.version), if on { "enable" } else { "disable" })?;
            ok(json!({"ok": true, "slug": slug, "enabled": on}))
        }
        ("GET", ["node", slug, "revisions"]) => {
            let slug = slug_ok(slug)?;
            let revs: Vec<Value> = c.prepare("SELECT version, author, at, raw FROM revisions WHERE graph = ? AND slug = ? ORDER BY version DESC")?
                .query_map([g, &slug], |r| Ok(json!({"version": r.get::<_, i64>(0)?, "author": r.get::<_, String>(1)?,
                                                      "at": r.get::<_, String>(2)?, "raw": r.get::<_, String>(3)?})))?
                .collect::<Result<_, _>>()?;
            if revs.is_empty() {
                return Err(err(S::NOT_FOUND, "not found"));
            }
            ok(json!({"slug": slug, "revisions": revs}))
        }
        ("POST", ["node", slug, "revert"]) => {
            need(role, Role::Writer)?;
            let slug = slug_ok(slug)?;
            let to = d.get("version").and_then(|v| v.as_i64()).ok_or_else(|| err(S::BAD_REQUEST, "send the 'version' to restore"))?;
            let raw: String = c.query_row("SELECT raw FROM revisions WHERE graph = ? AND slug = ? AND version = ?",
                                          params![g, slug, to], |r| r.get(0)).optional()?
                .ok_or_else(|| err(S::NOT_FOUND, "no such revision"))?;
            let cur = load_one(c, g, &slug)?;
            edit(app, c, g, role, who, &slug, &raw, Some(cur.row.version), &format!("revert to v{to}"))
        }
        ("POST", ["node", slug, "use"]) => {
            let slug = slug_ok(slug)?;
            load_one(c, g, &slug)?;
            c.execute("INSERT OR IGNORE INTO uses VALUES (?, ?, ?, ?)", params![g, slug, u.id, today().to_string()])?;
            let n = load_one(c, g, &slug)?;
            ok(json!({"ok": true, "slug": slug, "uses": fm::int(n.meta.get("uses"))}))
        }
        ("POST", ["node", slug, "reinforce"]) => {
            need(role, Role::Writer)?;
            let slug = slug_ok(slug)?;
            let note = s(&d, "note").trim();
            if note.is_empty() {
                return Err(err(S::BAD_REQUEST, "send a 'note' naming the assessment that confirmed it"));
            }
            load_one(c, g, &slug)?;
            let added = c.execute("INSERT OR IGNORE INTO reinforcements VALUES (?, ?, ?, ?, ?)", params![g, slug, u.id, note, now()])?;
            if added > 0 {
                journal(c, g, who, "reinforce", &format!("{slug}: {note}"))?;
            }
            let n = load_one(c, g, &slug)?;
            ok(json!({"ok": true, "slug": slug, "counted": added > 0, "reinforced": fm::int(n.meta.get("reinforced")),
                      "confidence": n.meta.get("confidence")}))
        }
        ("DELETE", ["node", slug]) => {
            need(role, Role::Admin)?;
            let slug = slug_ok(slug)?;
            load_one(c, g, &slug)?;
            c.execute("UPDATE nodes SET deleted_at = ? WHERE graph = ? AND slug = ?", params![now(), g, slug])?;
            journal(c, g, who, "delete", &format!("{slug} (restorable for {RETENTION_DAYS} days)"))?;
            purge(c)?;
            reindex_node(app, c, g, &slug)?;
            ok(json!({"ok": true, "restorable_days": RETENTION_DAYS}))
        }
        ("POST", ["node", slug, "restore"]) => {
            need(role, Role::Admin)?;
            let slug = slug_ok(slug)?;
            let n = c.execute("UPDATE nodes SET deleted_at = NULL WHERE graph = ? AND slug = ? AND deleted_at IS NOT NULL", params![g, slug])?;
            if n == 0 {
                return Err(err(S::NOT_FOUND, "no deleted node with that slug"));
            }
            journal(c, g, who, "restore", &slug)?;
            reindex_node(app, c, g, &slug)?;
            ok(json!({"ok": true, "slug": slug}))
        }
        _ => Err(err(S::NOT_FOUND, "unknown endpoint")),
    }
}

fn admins(c: &Connection, g: &str) -> rusqlite::Result<i64> {
    c.query_row("SELECT COUNT(*) FROM members WHERE graph = ? AND role = 'admin'", [g], |r| r.get(0))
}

fn clean_layout(v: Option<&Value>) -> Result<Vec<(String, (f64, f64))>, ApiErr> {
    let bad = || err(S::BAD_REQUEST, "'positions' must be an object of id -> [x, y]");
    let obj = v.and_then(|v| v.as_object()).ok_or_else(bad)?;
    if obj.len() > MAX_LAYOUT {
        return Err(bad());
    }
    let mut out = vec![];
    for (k, v) in obj {
        if !LAYOUT_KEY.is_match(k) {
            return Err(err(S::BAD_REQUEST, format!("invalid layout id: {}", k.chars().take(40).collect::<String>())));
        }
        let xy = v.as_array().filter(|a| a.len() == 2).map(|a| (a[0].as_f64(), a[1].as_f64()));
        match xy {
            Some((Some(x), Some(y))) if x.abs() < 1e7 && y.abs() < 1e7 => {
                out.push((k.clone(), ((x * 10.0).round() / 10.0, (y * 10.0).round() / 10.0)))
            }
            _ => return Err(err(S::BAD_REQUEST, format!("position for {k} must be [x, y] numbers"))),
        }
    }
    Ok(out)
}

fn export(c: &Connection, g: &str, format: &str) -> R {
    let nodes = load(c, g)?;
    let mut pos = serde_json::Map::new();
    let mut st = c.prepare("SELECT id, x, y FROM layout WHERE graph = ?")?;
    for r in st.query_map([g], |r| Ok((r.get::<_, String>(0)?, r.get::<_, f64>(1)?, r.get::<_, f64>(2)?)))? {
        let (id, x, y) = r?;
        pos.insert(id, json!([x, y]));
    }
    let day = today();
    if format == "json" {
        let v = json!({"generated": Local::now().format("%Y-%m-%dT%H:%M:%S").to_string(), "graph": g,
                       "nodes": nodes.iter().map(|n| json!({"slug": n.row.slug, "raw": n.raw})).collect::<Vec<_>>(),
                       "layout": pos});
        return Ok(([(header::CONTENT_TYPE, "application/json".to_string()),
                    (header::CONTENT_DISPOSITION, format!("attachment; filename=\"{g}-{day}.json\""))],
                   serde_json::to_vec_pretty(&v).unwrap()).into_response());
    }
    let mut zw = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
    let opt = zip::write::SimpleFileOptions::default();
    let zerr = |e: zip::result::ZipError| err(S::INTERNAL_SERVER_ERROR, format!("zip: {e}"));
    let journal_text = {
        let mut t = format!("# Journal: {g}\n");
        let mut st = c.prepare("SELECT at, author, kind, text FROM journal WHERE graph = ? ORDER BY id")?;
        for r in st.query_map([g], |r| Ok(format!("\n- {} · {} · {}: {}", r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                                                     r.get::<_, String>(2)?, r.get::<_, String>(3)?)))? {
            t.push_str(&r?);
        }
        t + "\n"
    };
    let files = std::iter::once((format!("{g}/JOURNAL.md"), journal_text))
        .chain(std::iter::once((format!("{g}/layout.json"), json!({"positions": pos}).to_string())))
        .chain(nodes.iter().map(|n| (format!("{g}/nodes/{}.md", n.row.slug), n.raw.clone())));
    for (name, text) in files {
        zw.start_file(name, opt).map_err(zerr)?;
        zw.write_all(text.as_bytes()).map_err(|e| err(S::INTERNAL_SERVER_ERROR, e.to_string()))?;
    }
    let data = zw.finish().map_err(zerr)?.into_inner();
    Ok(([(header::CONTENT_TYPE, "application/zip".to_string()),
         (header::CONTENT_DISPOSITION, format!("attachment; filename=\"{g}-{day}.zip\""))], data).into_response())
}
