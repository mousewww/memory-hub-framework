//! `hub-rs` — Rust sidecar CLI for Memory Hub (P0: health, secret-scan).

mod health;
mod secret_scan;

use hub_common::Config;
use std::path::PathBuf;

fn usage() -> ! {
    eprintln!("usage: hub-rs <health|secret-scan> [--db PATH]");
    std::process::exit(2);
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.is_empty() || args[0] == "-h" || args[0] == "--help" {
        eprintln!("usage: hub-rs <health|secret-scan> [--db PATH]");
        std::process::exit(if args.is_empty() { 2 } else { 0 });
    }
    let cmd = args[0].clone();
    let mut db: Option<PathBuf> = None;
    let mut i = 1;
    while i < args.len() {
        if args[i] == "--db" && i + 1 < args.len() {
            db = Some(PathBuf::from(&args[i + 1]));
            i += 2;
        } else {
            eprintln!("unknown argument: {}", args[i]);
            usage();
        }
    }
    let cfg = Config::load();
    let code = match cmd.as_str() {
        "health" => health::run(&cfg, db.as_deref()),
        "secret-scan" => {
            let path = db.unwrap_or_else(|| cfg.db_path.clone());
            match secret_scan::run(&path) {
                Ok(value) => {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&value).unwrap_or_default()
                    );
                    0
                }
                Err(err) => {
                    eprintln!("error: {err}");
                    1
                }
            }
        }
        other => {
            eprintln!("unknown command: {other}");
            usage();
        }
    };
    std::process::exit(code);
}
