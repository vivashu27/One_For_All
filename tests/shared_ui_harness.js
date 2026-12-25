"use strict";
/* The web UI against a graph server (shared graph): login, role-gated controls, versioned saves,
   reader drags not saved, revision restore. fetch is stubbed; DOM is a minimal fake. */
const fs = require("fs");
const P = require("path").resolve(__dirname, "..", "web/static/app.js");
let src = fs.readFileSync(P, "utf8").replace(/\n\s*init\(\);\s*$/, "\n");
src += "\n;return { state, refreshGraph, openNode, saveNode, saveLayout, restoreRevision, showHistory, api };";

function mkEl(tag) {
  const cls = new Set();
  const el = {
    tag, dataset: {}, hidden: false, textContent: "", value: "", className: "", innerHTML: "",
    clientWidth: 1000, clientHeight: 600, style: {}, appendChild(c) { return c; },
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {}, focus() {},
    querySelector() { return mkEl("c"); }, querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 1000, height: 600 }; },
    classList: { toggle: (c, on) => { on ? cls.add(c) : cls.delete(c); }, add: c => cls.add(c), remove: c => cls.delete(c), contains: c => cls.has(c) },
  };
  return el;
}
const cache = {};
const document = {
  createElementNS: (_n, t) => mkEl(t), createElement: t => mkEl(t),
  querySelector: s => (cache[s] = cache[s] || mkEl(s)), querySelectorAll: () => [],
};
const $ = s => document.querySelector(s);

let ROLE = "reader", loggedIn = false;
const calls = [], bodies = {};
function res(status, obj) {
  return { ok: status < 400, status, statusText: "x", headers: { get: () => "application/json" }, json: async () => obj, text: async () => "" };
}
const fetch = async (url, opts = {}) => {
  const m = opts.method || "GET", p = new URL(url, "http://x").pathname;
  calls.push(m + " " + p);
  if (opts.body) bodies[m + " " + p] = JSON.parse(opts.body);
  if (p === "/api/session") { loggedIn = bodies["POST /api/session"].token === "ofa_good"; return res(loggedIn ? 200 : 401, {}); }
  if (!loggedIn) return res(401, { error: "unauthorized" });
  if (p === "/api/graph") return res(200, { nodes: [{ id: "idor", title: "IDOR", type: "technique", tags: [], related: [], enabled: true }], edges: [], count: 1, role: ROLE });
  if (p === "/api/layout") return res(200, { positions: {} });
  if (p === "/api/node/idor" && m === "GET") return res(200, { slug: "idor", meta: { title: "IDOR", enabled: true }, body: "b", raw: "---\nid: idor\n---\nb\n", version: 4, author: "bob" });
  if (p === "/api/node/idor" && m === "PUT") return bodies["PUT /api/node/idor"].version === 4 ? res(200, { ok: true, version: 5 })
    : res(409, { error: "idor changed since you loaded it", version: 6, author: "carol", raw: "---\nid: idor\n---\ncarol's text\n" });
  if (p === "/api/node/mine" && m === "GET") return res(200, { slug: "mine", meta: { title: "M" }, body: "b", raw: "mine\n", version: "h1a" });
  if (p === "/api/node/mine" && m === "PUT") return res(409, { error: "mine changed since you loaded it", version: "h2b", raw: "agent's text\n" });
  if (p === "/api/node/idor/revisions") return res(200, { revisions: [{ version: 1, author: "bob", at: "t", raw: "r" }] });
  return res(200, { ok: true });
};
let promptReply = "ofa_good";
const app = new Function("document", "requestAnimationFrame", "setTimeout", "location", "URLSearchParams", "console",
  "fetch", "prompt", "confirm", "URL", "window", "matchMedia", src)
  (document, () => {}, setTimeout, { search: "" }, URLSearchParams, console, fetch, () => promptReply, () => true, URL,
   { addEventListener() {} }, undefined);

const out = [];
const ck = (n, c) => out.push([n, !!c]);
(async () => {
  app.state.graphName = "team";
  await app.refreshGraph();
  ck("401 asks for the token and logs in", calls.includes("POST /api/session") && loggedIn);
  ck("then retries the request", calls.filter(c => c === "GET /api/graph").length === 2);
  ck("token never goes in a URL", !calls.some(c => c.includes("ofa_good")));
  ck("reader: no edit/new/import/toggle/tidy", ["#btn-edit", "#btn-new", "#btn-import", "#btn-toggle", "#btn-tidy"].every(s => $(s).hidden));
  ck("reader: no delete", $("#btn-delete").hidden);
  ck("shared graph shows History", $("#btn-history").hidden === false);
  $("#node-detail").dataset.id = "idor";
  await app.showHistory();
  ck("readers get no Restore button", !$("#nd-rendered").innerHTML.includes("Restore"));
  app.state.pos = { idor: [1, 2] };
  await app.saveLayout(["idor"]);
  ck("reader drags are not saved", !calls.includes("PUT /api/layout"));

  ROLE = "writer"; await app.refreshGraph();
  ck("writer: can edit", $("#btn-edit").hidden === false && $("#btn-tidy").hidden === false);
  ck("writer: still no delete", $("#btn-delete").hidden);
  await app.saveLayout(["idor"]);
  ck("writer drags are saved", calls.includes("PUT /api/layout"));

  await app.openNode("idor");
  ck("viewer shows version and author", $("#nd-meta").innerHTML.includes("v4 · by bob"));
  $("#nd-raw").value = "---\nid: idor\n---\nnew\n";
  await app.saveNode();
  ck("save sends the version it read", bodies["PUT /api/node/idor"].version === 4);
  $("#node-detail").dataset.version = "3";
  $("#nd-raw").value = "---\nid: idor\n---\nmy new text\n";
  await app.saveNode();
  ck("a stale save shows the server's conflict", $("#status").textContent.includes("changed since you loaded it"));
  ck("conflict shows their version", $("#nd-rendered").innerHTML.includes("carol&#39;s text") && $("#nd-rendered").innerHTML.includes("v6 by carol"));
  ck("retry is based on their version", $("#node-detail").dataset.version === "6");
  ck("your text stays in the editor", $("#nd-raw").value.includes("my new text"));

  await app.openNode("mine");   // a personal graph: the version is a text mark and there is no author
  await app.saveNode();
  ck("personal: save sends the version it read", bodies["PUT /api/node/mine"].version === "h1a");
  ck("personal: conflict shows the current text", $("#nd-rendered").innerHTML.includes("agent&#39;s text")
    && !/undefined|h2b/.test($("#nd-rendered").innerHTML));
  ck("personal: retry is based on the current text", $("#node-detail").dataset.version === "h2b");

  await app.restoreRevision("idor", 2);
  ck("restore posts the chosen revision", bodies["POST /api/node/idor/revert"].version === 2);

  $("#node-detail").dataset.id = "idor";
  await app.showHistory();
  ck("writers get Restore", $("#nd-rendered").innerHTML.includes("Restore"));
  ROLE = "admin"; await app.refreshGraph();
  ck("admin: delete shown", $("#btn-delete").hidden === false);

  for (const [n, c] of out) console.log((c ? "  [PASS] " : "  [FAIL] ") + n);
  console.log(out.every(([, c]) => c) ? "ALLPASS" : "SOME-FAILED");
})().catch((e) => { console.log("  [FAIL] threw: " + e.stack); console.log("SOME-FAILED"); });
