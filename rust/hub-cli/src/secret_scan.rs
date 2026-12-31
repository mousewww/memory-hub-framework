//! Read-only credential pattern scan, mirroring `pipeline/secret_scan.py`.

use regex::Regex;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use std::collections::BTreeSet;
use std::path::Path;

pub fn run(db_path: &Path) -> Result<Value, String> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(db_path, flags).map_err(|e| e.to_string())?;
    let _ = conn.pragma_update(None, "trusted_schema", "off");

    let patterns: Vec<(&str, Regex)> = vec![
        ("openssh_private_key", Regex::new(r"-----BEGIN OPENSSH PRIVATE KEY-----").unwrap()),
        ("pem_private_key", Regex::new(r"-----BEGIN (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----").unwrap()),
        ("openai_style_key", Regex::new(r"\bsk-[A-Za-z0-9_-]{20,}\b").unwrap()),
        ("aws_access_key", Regex::new(r"\bAKIA[0-9A-Z]{16}\b").unwrap()),
        ("bearer_token", Regex::new(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{24,}").unwrap()),
        (
            "api_key_assignment",
            Regex::new(r#"(?i)(?:api[_-]?key|access[_-]?token|secret[_-]?key)["'\s:=]{1,8}[A-Za-z0-9_\-]{20,}"#).unwrap(),
        ),
    ];

    let mut stmt = conn
        .prepare(
            "SELECT m.id, m.conversation_id, c.source, m.body \
             FROM messages m JOIN conversations c ON c.id = m.conversation_id ORDER BY m.id",
        )
        .map_err(|e| e.to_string())?;
    let rows = stmt
        .query_map([], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })
        .map_err(|e| e.to_string())?;

    let mut hits: Vec<Vec<(i64, String, String)>> = vec![Vec::new(); patterns.len()];
    for row in rows {
        let (id, conv, src, body) = row.map_err(|e| e.to_string())?;
        for (i, (_, re)) in patterns.iter().enumerate() {
            if re.is_match(&body) {
                hits[i].push((id, conv.clone(), src.clone()));
            }
        }
    }

    let mut result = Map::new();
    for (i, (name, _)) in patterns.iter().enumerate() {
        let found = &hits[i];
        let convs: BTreeSet<&str> = found.iter().map(|x| x.1.as_str()).collect();
        let mut by_source = Map::new();
        let mut sources: Vec<&str> = found.iter().map(|x| x.2.as_str()).collect();
        sources.sort_unstable();
        sources.dedup();
        for src in sources {
            let count = found.iter().filter(|x| x.2 == src).count();
            by_source.insert(src.to_string(), json!(count));
        }
        let row_ids: Vec<i64> = found.iter().take(50).map(|x| x.0).collect();
        result.insert(
            name.to_string(),
            json!({
                "messages": found.len(),
                "conversations": convs.len(),
                "by_source": Value::Object(by_source),
                "row_ids": row_ids,
            }),
        );
    }
    Ok(Value::Object(result))
}
