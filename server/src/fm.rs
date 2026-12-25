//! Node markdown: a port of web/kb.py's frontmatter, summary and priority rules.
//! Keep in step with kb.py: both run tests/node_format.json.
use chrono::NaiveDate;
use regex::Regex;
use serde_json::{Map, Value};
use std::sync::LazyLock;

pub type Meta = Map<String, Value>;

static FM: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?s)\A---[\s\x1c-\x1f]*\n(.*?)\n---[\s\x1c-\x1f]*\n?(.*)\z").unwrap());
static FM_PARTS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)\A(---[\s\x1c-\x1f]*\n)(.*?\n)(---[\s\x1c-\x1f]*\n?)(.*)\z").unwrap());
static SUMMARY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)\*\*Summary:\*\*\s*(.+?)(?:\n\s*\n|\n#|\z)").unwrap());
static WS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+").unwrap());
static INT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A-?\d+\z").unwrap());
pub static SLUG: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[a-z0-9][a-z0-9-]*\z").unwrap());
pub static GRAPH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[a-z0-9][a-z0-9_-]*\z").unwrap());

pub const TYPES: [&str; 7] = ["technique", "tool", "reference", "lesson", "workflow", "reporting", "vuln-class"];
pub const PHASES: [&str; 7] = ["scope", "recon", "rank", "hunt", "validate", "report", "all"];

/// Python's strip(): it also drops the separators x1c-x1f, which trim() keeps. A pin one reader
/// sees and the other doesn't would get past the admin-only check (docs/adr/0003).
fn strip(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
}

fn strip_quotes(s: &str) -> &str {
    s.trim_matches(|c| c == '"' || c == '\'')
}

pub fn parse_value(v: &str) -> Value {
    let v = v.trim();
    if v.is_empty() {
        return Value::String(String::new());
    }
    if v.starts_with('[') && v.ends_with(']') {
        let inner = v[1..v.len() - 1].trim();
        return Value::Array(
            inner.split(',').map(str::trim).filter(|x| !x.is_empty())
                .map(|x| Value::String(strip_quotes(x).to_string())).collect(),
        );
    }
    match v.to_lowercase().as_str() {
        "true" => return Value::Bool(true),
        "false" => return Value::Bool(false),
        _ => {}
    }
    if INT.is_match(v) {
        if let Ok(n) = v.parse::<i64>() {
            return Value::from(n);
        }
    }
    Value::String(strip_quotes(v).to_string())
}

/// One frontmatter value as its key's type, so no reader has to guard against a hand edit.
fn typed(key: &str, v: &str) -> Value {
    let v = strip(v);
    let text = strip_quotes(v);
    let low = text.to_lowercase();
    match key {
        "tags" | "vuln_class" | "related" | "phase" => {
            let inner = v.strip_prefix('[').and_then(|x| x.strip_suffix(']'));
            let items: Vec<&str> = match inner { Some(x) => x.split(',').collect(), None => vec![v] };
            items.into_iter().map(|x| strip(strip_quotes(strip(x)))).filter(|x| !x.is_empty())
                .map(|x| Value::String(if key == "phase" { x.to_lowercase() } else { x.to_string() })).collect()
        }
        "reinforced" | "uses" => {
            let digits = (1..=18).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit());
            Value::from(if digits { text.parse::<i64>().unwrap_or(0) } else { 0 })
        }
        "pin" => Value::Bool(low == "true"),
        "enabled" => Value::Bool(low != "false"),
        "confidence" => Value::from(if ["seed", "medium", "high"].contains(&low.as_str()) { low } else { "low".into() }),
        "rule" if low == "false" || low == "[]" => Value::from(""),
        "id" | "title" | "type" | "rule" | "created" | "updated" | "source" => Value::from(text),
        _ => parse_value(v),
    }
}

pub fn parse(text: &str) -> (Meta, String) {
    let mut meta = Meta::new();
    let Some(c) = FM.captures(text) else { return (meta, text.to_string()) };
    for line in c[1].split('\n') {
        let raw = strip(line);
        if raw.starts_with('#') {
            continue;
        }
        let Some((k, v)) = raw.split_once(':') else { continue };
        let k = strip(k);
        meta.insert(k.to_string(), typed(k, v));
    }
    (meta, c[2].to_string())
}

pub fn summary(body: &str) -> String {
    if let Some(c) = SUMMARY.captures(body) {
        return WS.replace_all(c[1].trim(), " ").into_owned();
    }
    for line in body.split('\n') {
        let s = line.trim();
        if !s.is_empty() && !s.starts_with('#') && !s.starts_with("---") {
            return WS.replace_all(s, " ").into_owned();
        }
    }
    String::new()
}

/// Set frontmatter keys in raw markdown, adding any that are missing.
pub fn update(raw: &str, updates: &[(&str, String)]) -> String {
    let Some(c) = FM_PARTS.captures(raw) else { return raw.to_string() };
    let mut lines: Vec<String> = c[2].trim_end_matches('\n').split('\n').map(String::from).collect();
    for (k, v) in updates {
        let pat = Regex::new(&format!(r"\A{}\s*:", regex::escape(k))).unwrap();
        match lines.iter().position(|l| pat.is_match(l)) {
            Some(i) => lines[i] = format!("{k}: {v}"),
            None => lines.push(format!("{k}: {v}")),
        }
    }
    format!("{}{}\n{}{}", &c[1], lines.join("\n"), &c[3], &c[4])
}

pub fn as_str(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Bool(b)) => if *b { "True".into() } else { "False".into() },
        Some(Value::Array(a)) => format!("{:?}", a.iter().map(|x| as_str(Some(x))).collect::<Vec<_>>()),
        Some(x) => x.to_string(),
    }
}

/// A frontmatter list; a bare scalar is one item, not its letters.
pub fn as_list(v: Option<&Value>) -> Vec<String> {
    match v {
        Some(Value::String(s)) if !s.is_empty() => vec![s.clone()],
        Some(Value::Array(a)) => a.iter().map(|x| as_str(Some(x))).filter(|x| !x.is_empty()).collect(),
        _ => vec![],
    }
}

pub fn int(v: Option<&Value>) -> i64 {
    match v {
        Some(Value::Number(n)) => n.as_i64().unwrap_or(0),
        Some(Value::Bool(b)) => *b as i64,
        Some(Value::String(s)) => s.trim().parse().unwrap_or(0),
        _ => 0,
    }
}

pub fn truthy(v: Option<&Value>) -> bool {
    as_str(v).trim().eq_ignore_ascii_case("true")
}

pub fn enabled(m: &Meta) -> bool {
    match m.get("enabled") {
        Some(Value::Bool(false)) => false,
        Some(Value::String(s)) => !s.trim().eq_ignore_ascii_case("false"),
        _ => true,
    }
}

pub fn conf_level(m: &Meta) -> i64 {
    match as_str(m.get("confidence")).trim().to_lowercase().as_str() {
        "seed" => 0,
        "medium" => 2,
        "high" => 3,
        _ => 1,
    }
}

pub fn conf_name(level: i64) -> &'static str {
    ["seed", "low", "medium", "high"][level.clamp(0, 3) as usize]
}

pub fn priority(m: &Meta, today: NaiveDate) -> f64 {
    let upd = as_str(m.get("updated"));
    let rec = upd.get(..10).and_then(|d| NaiveDate::parse_from_str(d, "%Y-%m-%d").ok())
        .map(|d| (-((today - d).num_days().max(0) as f64) / 180.0).exp())
        .unwrap_or(0.3);
    let p = 3.0 * conf_level(m) as f64
        + 2.0 * (1.0 + int(m.get("reinforced")).max(0) as f64).log2()
        + 1.5 * (1.0 + int(m.get("uses")).max(0) as f64).log2()
        + rec
        + if truthy(m.get("pin")) { 100.0 } else { 0.0 };
    (p * 1000.0).round() / 1000.0
}

pub fn phases(m: &Meta) -> Vec<String> {
    let p: Vec<String> = as_list(m.get("phase")).iter().map(|x| x.trim().to_lowercase())
        .filter(|x| !x.is_empty()).collect();
    if p.is_empty() { vec!["all".into()] } else { p }
}

pub fn rule(m: &Meta) -> String {
    as_str(m.get("rule")).trim().to_string()
}

/// Pinned, or carrying a rule: line. Only admins may set either (docs/adr/0003).
pub fn is_rule(m: &Meta) -> bool {
    truthy(m.get("pin")) || !rule(m).is_empty()
}

fn one_line(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn fm_list(items: &[String]) -> String {
    let v: Vec<String> = items.iter().map(|x| one_line(&x.replace(['[', ']', ','], " ")))
        .filter(|x| !x.is_empty()).collect();
    format!("[{}]", v.join(", "))
}

fn sections(t: &str) -> &'static [&'static str] {
    match t {
        "technique" => &["When to use", "Steps", "Gotchas", "Seen working"],
        "tool" => &["What it does", "Best for", "Key commands or config", "Pairs with"],
        "reference" => &["URL", "Why it's worth it", "Jump to for"],
        "lesson" => &["What happened", "Takeaway", "Apply next time"],
        "workflow" => &["Goal", "Steps", "Tools used", "Output"],
        "reporting" => &["Principle", "Template or phrasing", "Avoid"],
        _ => &["What it is", "Where it hides", "Techniques (links)", "Impact"],
    }
}

/// A new node with the full schema, as kb.py create_node writes it.
pub fn render_new(slug: &str, title: &str, ntype: &str, tags: &[String], summary: &str,
                  phase: &[String], rule: &str, today: &str) -> Result<String, String> {
    if !TYPES.contains(&ntype) {
        return Err(format!("type must be one of {TYPES:?}"));
    }
    let mut ph: Vec<String> = phase.iter().map(|x| x.trim().to_lowercase()).filter(|x| !x.is_empty()).collect();
    if ph.is_empty() {
        ph.push("all".into());
    }
    if ph.iter().any(|x| !PHASES.contains(&x.as_str())) {
        return Err(format!("phase must be from {PHASES:?}"));
    }
    let title = Some(one_line(title)).filter(|t| !t.is_empty()).unwrap_or_else(|| slug.to_string());
    let summary = Some(one_line(summary)).filter(|t| !t.is_empty())
        .unwrap_or_else(|| "TODO — one or two sentences.".into());
    let mut out = vec![
        "---".to_string(), format!("id: {slug}"), format!("title: {title}"), format!("type: {ntype}"),
        format!("tags: {}", fm_list(tags)), "vuln_class: []".into(), "related: []".into(),
        "confidence: low".into(), "reinforced: 0".into(), "uses: 0".into(), "pin: false".into(),
        format!("phase: {}", fm_list(&ph)), format!("rule: {}", one_line(rule)), "enabled: true".into(),
        format!("created: {today}"), format!("updated: {today}"), "source: assessment".into(), "---".into(),
        String::new(), format!("# {title}"), String::new(), format!("**Summary:** {summary}"), String::new(),
    ];
    out.extend(sections(ntype).iter().map(|s| format!("## {s}\n")));
    out.push("## Related".into());
    out.push(String::new());
    Ok(out.join("\n") + "\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_like_kb_py() {
        let (m, body) = parse("---\nid: x\ntags: [a, \"b\"]\npin: True\nuses: 7\nrule:\n---\n\n# X\n\n**Summary:** one\ntwo\n\nrest\n");
        assert_eq!(m["tags"], serde_json::json!(["a", "b"]));
        assert_eq!(m["pin"], Value::Bool(true));
        assert_eq!(m["uses"], Value::from(7));
        assert_eq!(m["rule"], Value::String(String::new()));
        assert_eq!(summary(&body), "one two");
    }

    #[test]
    fn priority_matches_kb_py() {
        // kb.py priority_score gives 118.5 for the same meta and date
        let (m, _) = parse("---\nconfidence: high\nreinforced: 3\nuses: 7\npin: true\nupdated: 2026-01-01\n---\n");
        let d = NaiveDate::from_ymd_opt(2026, 1, 1).unwrap();
        assert_eq!(priority(&m, d), 9.0 + 4.0 + 4.5 + 1.0 + 100.0);
    }

    /// The same file tests/node_format_test.py runs, so the two readers can't drift apart.
    #[test]
    fn reads_nodes_exactly_like_kb_py() {
        let fx: Value = serde_json::from_str(include_str!("../../tests/node_format.json")).unwrap();
        let day = NaiveDate::parse_from_str(fx["today"].as_str().unwrap(), "%Y-%m-%d").unwrap();
        for c in fx["cases"].as_array().unwrap() {
            let name = &c["name"];
            let (m, body) = parse(c["raw"].as_str().unwrap());
            for (k, want) in c["meta"].as_object().unwrap() {
                assert_eq!(m.get(k), Some(want), "{name}: {k}");
            }
            for k in c["absent"].as_array().into_iter().flatten() {
                assert!(!m.contains_key(k.as_str().unwrap()), "{name}: {k} should be absent");
            }
            assert_eq!(Value::from(summary(&body)), c["summary"], "{name}: summary");
            assert_eq!(priority(&m, day), c["priority"].as_f64().unwrap(), "{name}: priority");
            assert_eq!(Value::from(enabled(&m)), c["enabled"], "{name}: enabled");
            assert_eq!(Value::from(phases(&m)), c["phases"], "{name}: phases");
            assert_eq!(Value::from(is_rule(&m)), c["is_rule"], "{name}: is_rule");
        }
    }

    #[test]
    fn update_sets_and_adds_keys() {
        let r = update("---\nid: x\nuses: 1\n---\nbody\n", &[("uses", "5".into()), ("updated", "2026-12-16".into())]);
        assert_eq!(r, "---\nid: x\nuses: 5\nupdated: 2026-12-16\n---\nbody\n");
    }
}
