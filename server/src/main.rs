//! graph-server: hosts One_For_All shared graphs. See docs/adr/0001-0003.
//!
//!   graph-server serve --data DIR [--bind 127.0.0.1:8788] [--static web/static]
//!                      [--tls-cert CERT.pem --tls-key KEY.pem | --behind-https-proxy]
//!   graph-server add-user --data DIR NAME     prints the new user's token once
//!   graph-server revoke   --data DIR NAME     the token stops working at once
mod app;
mod fm;
mod search;

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

fn usage() -> ! {
    eprintln!("usage:\n  graph-server serve --data DIR [--bind ADDR] [--static DIR] [--tls-cert F --tls-key F | --behind-https-proxy]\n  graph-server add-user --data DIR NAME\n  graph-server revoke --data DIR NAME");
    std::process::exit(2)
}

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("error: {msg}");
    std::process::exit(1)
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let Some(cmd) = args.first().cloned() else { usage() };
    let mut opt = std::collections::HashMap::new();
    let mut flags = std::collections::HashSet::new();
    let mut pos = vec![];
    let mut it = args[1..].iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--behind-https-proxy" => { flags.insert(a.clone()); }
            s if s.starts_with("--") => { opt.insert(s.to_string(), it.next().cloned().unwrap_or_else(|| usage())); }
            _ => pos.push(a.clone()),
        }
    }
    let data = PathBuf::from(opt.get("--data").cloned().unwrap_or_else(|| usage()));
    std::fs::create_dir_all(&data).unwrap_or_else(|e| die(e));
    let db = app::open_db(&data.join("graphs.sqlite")).unwrap_or_else(|e| die(e));
    match cmd.as_str() {
        "add-user" => {
            let name = pos.first().unwrap_or_else(|| usage());
            let t = app::create_user(&db, name).unwrap_or_else(|e| die(e));
            println!("{t}\n(shown once: store it in a file only {name} can read)");
        }
        "revoke" => {
            let name = pos.first().unwrap_or_else(|| usage());
            if app::revoke_user(&db, name).unwrap_or_else(|e| die(e)) == 0 {
                die(format!("no user '{name}'"));
            }
            println!("revoked {name}");
        }
        "serve" => serve(db, data, opt, flags).await,
        _ => usage(),
    }
}

async fn serve(db: rusqlite::Connection, data: PathBuf, opt: std::collections::HashMap<String, String>,
               flags: std::collections::HashSet<String>) {
    let bind: SocketAddr = opt.get("--bind").map(String::as_str).unwrap_or("127.0.0.1:8788").parse()
        .unwrap_or_else(|e| die(format!("--bind: {e}")));
    let tls = match (opt.get("--tls-cert"), opt.get("--tls-key")) {
        (Some(c), Some(k)) => Some((c.clone(), k.clone())),
        (None, None) => None,
        _ => die("--tls-cert and --tls-key go together"),
    };
    let proxied = flags.contains("--behind-https-proxy");
    if !bind.ip().is_loopback() && tls.is_none() && !proxied {
        die(format!("refusing to serve {bind} over plain HTTP: tokens would cross the network in clear. \
                     Give --tls-cert/--tls-key, or --behind-https-proxy if an HTTPS proxy fronts this server."));
    }
    let purged = app::purge(&db).unwrap_or_else(|e| die(e));
    let search = search::Search::open(&data.join("search")).unwrap_or_else(|e| die(e));
    let state = Arc::new(app::App {
        db: Mutex::new(db),
        search,
        static_dir: PathBuf::from(opt.get("--static").map(String::as_str).unwrap_or("web/static")),
        secure_cookie: tls.is_some() || proxied,
    });
    let indexed = {
        let c = state.db.lock().unwrap();
        app::reindex_graph(&state, &c, None).unwrap_or_else(|e| die(format!("{:?}", e.into_response_status())))
    };
    let router = axum::Router::new().fallback(app::handle).with_state(state)
        .layer(axum::extract::DefaultBodyLimit::max(8 * 1024 * 1024));
    let scheme = if tls.is_some() { "https" } else { "http" };
    println!("graph-server on {scheme}://{bind}/  ({indexed} node(s) indexed, {purged} purged)");
    match tls {
        Some((c, k)) => {
            let cfg = axum_server::tls_rustls::RustlsConfig::from_pem_file(c, k).await.unwrap_or_else(|e| die(e));
            axum_server::bind_rustls(bind, cfg).serve(router.into_make_service()).await.unwrap_or_else(|e| die(e));
        }
        None => {
            let l = tokio::net::TcpListener::bind(bind).await.unwrap_or_else(|e| die(e));
            axum::serve(l, router).await.unwrap_or_else(|e| die(e));
        }
    }
}
