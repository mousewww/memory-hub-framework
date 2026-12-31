//! Shared configuration and path resolution for the Rust Memory Hub tools.
//!
//! Mirrors `memory_hub.hub_config`: all machine-specific values come from the
//! environment or `.env` at the repository root; nothing is user-specific.

use std::collections::HashMap;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct Config {
    pub base_dir: PathBuf,
    pub data_dir: PathBuf,
    pub db_path: PathBuf,
    pub backup_daily_dir: PathBuf,
    pub profiles_dir: PathBuf,
    pub alert_log: PathBuf,
    pub port: String,
    pub token: String,
    pub alert_webhook: String,
    pub model_family: Vec<String>,
    pub systemd_units: Vec<String>,
    dotenv: HashMap<String, String>,
}

fn parse_dotenv(path: &Path) -> HashMap<String, String> {
    let mut out = HashMap::new();
    let Ok(text) = fs::read_to_string(path) else {
        return out;
    };
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            let key = k.trim();
            if !key.is_empty() {
                out.insert(
                    key.to_string(),
                    v.trim().trim_matches('"').trim_matches('\'').to_string(),
                );
            }
        }
    }
    out
}

fn find_base_dir() -> PathBuf {
    if let Ok(v) = env::var("MEMORY_HUB_BASE") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    let starts: Vec<PathBuf> = [
        env::current_dir().ok(),
        env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(Path::to_path_buf)),
    ]
    .into_iter()
    .flatten()
    .collect();
    for start in starts {
        let mut cur: &Path = &start;
        for _ in 0..6 {
            if cur.join("mh.py").is_file() || cur.join("src").join("memory_hub").is_dir() {
                return cur.to_path_buf();
            }
            match cur.parent() {
                Some(p) => cur = p,
                None => break,
            }
        }
    }
    env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

impl Config {
    pub fn load() -> Self {
        let base_dir = find_base_dir();
        let env_file = match env::var("MEMORY_HUB_ENV") {
            Ok(v) if !v.is_empty() => PathBuf::from(v),
            _ => base_dir.join(".env"),
        };
        let dotenv = parse_dotenv(&env_file);
        let get = |key: &str| -> Option<String> {
            match env::var(key) {
                Ok(v) if !v.is_empty() => Some(v),
                _ => dotenv.get(key).cloned(),
            }
        };
        let get_or = |key: &str, default: &str| -> String {
            get(key).unwrap_or_else(|| default.to_string())
        };
        let list = |key: &str| -> Vec<String> {
            get(key)
                .unwrap_or_default()
                .split(',')
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        };
        let data_dir = PathBuf::from(get_or(
            "MEMORY_HUB_DATA",
            &base_dir.join("data").to_string_lossy(),
        ));
        let db_path = get("MEMORY_HUB_DB")
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("hot-memory.db"));
        let backups = get("MEMORY_HUB_BACKUPS")
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("backups"));
        let profiles_dir = PathBuf::from(get_or(
            "MEMORY_HUB_PROFILES",
            &data_dir.join("profiles").to_string_lossy(),
        ));
        let alert_log = PathBuf::from(get_or(
            "MEMORY_HUB_ALERT_LOG",
            &data_dir.join("alerts.log").to_string_lossy(),
        ));
        Config {
            base_dir,
            data_dir,
            db_path,
            backup_daily_dir: backups.join("daily"),
            profiles_dir,
            alert_log,
            port: get_or("MEMORY_HUB_PORT", "8765"),
            token: get_or("MEMORY_HUB_TOKEN", ""),
            alert_webhook: get_or("MEMORY_HUB_ALERT_WEBHOOK", ""),
            model_family: list("MEMORY_HUB_MODEL_FAMILY"),
            systemd_units: list("MEMORY_HUB_UNITS"),
            dotenv,
        }
    }

    /// Environment variable first, then `.env` value (matches hub_config.env).
    pub fn get(&self, key: &str) -> String {
        match env::var(key) {
            Ok(v) if !v.is_empty() => v,
            _ => self.dotenv.get(key).cloned().unwrap_or_default(),
        }
    }
}
