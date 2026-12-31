//! Health probe mirroring `pipeline/health_check.py` (api/backup/disk/units/backlog).

use chrono::Local;
use fs2::available_space;
use hub_common::Config;
use serde_json::{json, Value};
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::Path;
#[cfg(target_os = "linux")]
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_BACKUP_AGE_H: f64 = 26.0;
const MIN_FREE_GB: f64 = 2.0;
const ZERO_PROGRESS_ALERT_RUNS: i64 = 2;

pub fn run(cfg: &Config, db_override: Option<&Path>) -> i32 {
    let mut failures: Vec<String> = Vec::new();
    if let Err(e) = check_api(cfg) {
        failures.push(format!("api: {e}"));
    }
    if let Err(e) = check_backup(cfg) {
        failures.push(format!("backup: {e}"));
    }
    if let Err(e) = check_disk(cfg) {
        failures.push(format!("disk: {e}"));
    }
    if let Err(e) = check_units(cfg) {
        failures.push(format!("units: {e}"));
    }
    if let Err(e) = check_backlog(cfg, db_override) {
        failures.push(format!("backlog: {e}"));
    }
    if failures.is_empty() {
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        println!("{}", json!({"ok": true, "ts": ts}));
        return 0;
    }
    let msg = format!("Memory Hub 异常: {}", failures.join("; "));
    if let Some(parent) = cfg.alert_log.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(mut fh) = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&cfg.alert_log)
    {
        let _ = writeln!(fh, "{} {}", Local::now().format("%Y-%m-%d %H:%M:%S"), msg);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&cfg.alert_log, fs::Permissions::from_mode(0o600));
        }
    }
    eprintln!("{msg}");
    let notify = notify(cfg, &msg);
    println!(
        "{}",
        json!({"ok": false, "failures": failures, "notify": notify})
    );
    1
}

fn check_api(cfg: &Config) -> Result<(), String> {
    let headers: Vec<(&str, String)> = if cfg.token.is_empty() {
        Vec::new()
    } else {
        vec![("Authorization", format!("Bearer {}", cfg.token))]
    };
    let url = format!("http://127.0.0.1:{}/health", cfg.port);
    let (status, body) = http_request("GET", &url, &headers, None, 15)?;
    let value: Value = serde_json::from_slice(&body).map_err(|e| e.to_string())?;
    let ok = value.get("ok").map(is_truthy).unwrap_or(false);
    if status != 200 || !ok {
        return Err(format!("api unhealthy: {status}"));
    }
    Ok(())
}

fn check_backup(cfg: &Config) -> Result<(), String> {
    let dir = &cfg.backup_daily_dir;
    if !dir.is_dir() {
        return Err("backup directory missing".to_string());
    }
    let mut latest: Option<SystemTime> = None;
    if let Ok(entries) = fs::read_dir(dir) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|e| e.to_str()) != Some("db") {
                continue;
            }
            if let Ok(meta) = entry.metadata() {
                if let Ok(modified) = meta.modified() {
                    if latest.map(|t| modified > t).unwrap_or(true) {
                        latest = Some(modified);
                    }
                }
            }
        }
    }
    let Some(modified) = latest else {
        return Err("no daily backup found".to_string());
    };
    let age_h = SystemTime::now()
        .duration_since(modified)
        .map(|d| d.as_secs_f64() / 3600.0)
        .unwrap_or(0.0);
    if age_h > MAX_BACKUP_AGE_H {
        return Err(format!("latest backup is {age_h:.1}h old"));
    }
    Ok(())
}

fn check_disk(cfg: &Config) -> Result<(), String> {
    let free = available_space(&cfg.base_dir).map_err(|e| e.to_string())?;
    let free_gb = free as f64 / 1024f64.powi(3);
    if free_gb < MIN_FREE_GB {
        return Err(format!("only {free_gb:.1} GB free"));
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn check_units(cfg: &Config) -> Result<(), String> {
    if cfg.systemd_units.is_empty() || !Path::new("/run/systemd/system").is_dir() {
        return Ok(());
    }
    for unit in &cfg.systemd_units {
        let out = Command::new("systemctl")
            .args(["is-failed", unit])
            .output()
            .map_err(|e| e.to_string())?;
        if String::from_utf8_lossy(&out.stdout).trim() == "failed" {
            return Err(format!("{unit} is failed"));
        }
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn check_units(_cfg: &Config) -> Result<(), String> {
    Ok(())
}

fn check_backlog(cfg: &Config, db_override: Option<&Path>) -> Result<(), String> {
    let path = cfg.profiles_dir.join("v21_auto_ops_state.json");
    if !path.is_file() {
        return Ok(());
    }
    let Ok(text) = fs::read_to_string(&path) else {
        return Ok(());
    };
    let Ok(data) = serde_json::from_str::<Value>(&text) else {
        return Ok(());
    };
    let Some(obj) = data.as_object() else {
        return Ok(());
    };
    if obj.get("maintenance_error").map(is_truthy).unwrap_or(false) {
        return Err("state or review maintenance failed, see local run summary".to_string());
    }
    let int_of = |key: &str| -> i64 {
        obj.get(key)
            .and_then(|v| {
                v.as_i64()
                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
            })
            .unwrap_or(0)
    };
    let pending = int_of("l2_pending_after") + int_of("event_pending_after");
    let explicit = [
        "backlog_remaining",
        "l2_pending_after",
        "event_pending_after",
        "status",
        "zero_progress",
    ]
    .iter()
    .any(|k| obj.contains_key(*k));
    let backlog = if explicit {
        obj.get("backlog_remaining").map(is_truthy).unwrap_or(false)
            || obj.get("status").and_then(|v| v.as_str()) == Some("no_progress")
            || obj.get("zero_progress") == Some(&Value::Bool(true))
            || pending > 0
    } else {
        db_has_backlog(cfg, db_override)
    };
    let mut streak = 0i64;
    for key in [
        "consecutive_zero_progress",
        "zero_progress_streak",
        "no_progress_streak",
    ] {
        streak = streak.max(int_of(key));
    }
    if obj.get("zero_progress") == Some(&Value::Bool(true)) && streak == 0 {
        streak = 1;
    }
    if backlog && streak >= ZERO_PROGRESS_ALERT_RUNS {
        let l2 = obj
            .get("l2_pending_after")
            .map(display_value)
            .unwrap_or_else(|| "None".to_string());
        let ev = obj
            .get("event_pending_after")
            .map(display_value)
            .unwrap_or_else(|| "None".to_string());
        return Err(format!(
            "backlog remains with {streak} consecutive zero-progress runs (l2={l2}, events={ev})"
        ));
    }
    Ok(())
}

fn display_value(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn db_has_backlog(cfg: &Config, db_override: Option<&Path>) -> bool {
    let path = db_override.unwrap_or(&cfg.db_path);
    if !path.is_file() {
        return false;
    }
    let flags =
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let Ok(conn) = rusqlite::Connection::open_with_flags(path, flags) else {
        return false;
    };
    let family = if cfg.model_family.is_empty() {
        "1=1".to_string()
    } else {
        let parts: Vec<String> = cfg
            .model_family
            .iter()
            .map(|t| format!("d.model like '%{}%'", t.replace('\'', "''")))
            .collect();
        format!("({})", parts.join(" or "))
    };
    let l2_sql = format!(
        "select count(*) from conversations c left join l2_digests d on d.conversation_id=c.id \
         where c.source<>'manual' and coalesce(d.model,'')<>'manual' and (\
         d.conversation_id is null or d.distill_mode='stale' or not (d.distill_mode='llm' and {family}) \
         or d.source_hash<>c.content_hash)"
    );
    if let Ok(n) = conn.query_row(&l2_sql, [], |r| r.get::<_, i64>(0)) {
        if n > 0 {
            return true;
        }
    }
    let event_sql =
        "select count(*) from conversations c left join event_conv_state s on s.cid=c.id \
                     where c.source<>'manual' and c.msg_count>0 \
                     and (s.cid is null or s.content_hash<>c.content_hash)";
    conn.query_row(event_sql, [], |r| r.get::<_, i64>(0))
        .map(|n| n > 0)
        .unwrap_or(false)
}

fn is_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|x| x != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn notify(cfg: &Config, msg: &str) -> String {
    let url = cfg.get("MEMORY_HUB_ALERT_WEBHOOK");
    if url.is_empty() {
        return "no_webhook".to_string();
    }
    if url.contains("api.day.app") {
        let target = format!("{}/{}", url.trim_end_matches('/'), percent_encode(msg));
        return match http_request("GET", &target, &[], None, 10) {
            Ok(_) => "sent".to_string(),
            Err(e) => format!("error:{e}"),
        };
    }
    let body = json!({"text": msg}).to_string();
    let headers = vec![("Content-Type", "application/json".to_string())];
    match http_request("POST", &url, &headers, Some(body.as_bytes()), 10) {
        Ok(_) => "sent".to_string(),
        Err(e) => format!("error:{e}"),
    }
}

fn percent_encode(text: &str) -> String {
    let mut out = String::new();
    for &b in text.as_bytes() {
        let keep = b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~');
        if keep {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn http_request(
    method: &str,
    url: &str,
    headers: &[(&str, String)],
    body: Option<&[u8]>,
    timeout_secs: u64,
) -> Result<(u16, Vec<u8>), String> {
    let rest = url
        .strip_prefix("http://")
        .ok_or_else(|| "unsupported scheme".to_string())?;
    let (hostport, path) = match rest.split_once('/') {
        Some((h, p)) => (h.to_string(), format!("/{p}")),
        None => (rest.to_string(), "/".to_string()),
    };
    let addr_str = if hostport.contains(':') {
        hostport.clone()
    } else {
        format!("{hostport}:80")
    };
    let sock = addr_str
        .to_socket_addrs()
        .map_err(|e| e.to_string())?
        .next()
        .ok_or_else(|| "bad address".to_string())?;
    let mut stream = TcpStream::connect_timeout(&sock, Duration::from_secs(timeout_secs))
        .map_err(|e| e.to_string())?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(timeout_secs)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(timeout_secs)));
    let mut req = format!("{method} {path} HTTP/1.1\r\nHost: {hostport}\r\nConnection: close\r\n");
    for (k, v) in headers {
        req.push_str(&format!("{k}: {v}\r\n"));
    }
    if let Some(b) = body {
        req.push_str(&format!("Content-Length: {}\r\n", b.len()));
    }
    req.push_str("\r\n");
    stream
        .write_all(req.as_bytes())
        .map_err(|e| e.to_string())?;
    if let Some(b) = body {
        stream.write_all(b).map_err(|e| e.to_string())?;
    }
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| e.to_string())?;
    let text = String::from_utf8_lossy(&raw);
    let (head, body_part) = text.split_once("\r\n\r\n").unwrap_or((text.as_ref(), ""));
    let status = head
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| "bad response".to_string())?;
    Ok((status, body_part.as_bytes().to_vec()))
}
