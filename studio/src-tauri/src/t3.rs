//! Bridge to T3 Code through its `t3` CLI (`t3 thread ...`).
//!
//! The CLI talks to the running T3 Code server, so Studio needs no knowledge
//! of T3's wire protocol or auth. Messages are passed on stdin (`-`) so any
//! text, including quotes and newlines, survives the Windows `.cmd` launcher.

use std::path::PathBuf;
use std::time::Duration;

use serde_json::Value;
use tokio::io::AsyncWriteExt;

use crate::process::{background_command, which};

pub fn find_t3(override_path: &str) -> Option<PathBuf> {
    if !override_path.trim().is_empty() {
        return which(override_path.trim());
    }
    if let Some(found) = which("t3") {
        return Some(found);
    }
    let home = dirs::home_dir()?.join(".t3").join("bin");
    ["t3.cmd", "t3"].iter().map(|n| home.join(n)).find(|p| p.is_file())
}

async fn run(t3_override: &str, args: &[String], stdin: Option<&str>, timeout: Duration) -> Result<String, String> {
    let t3 = find_t3(t3_override).ok_or(
        "t3 コマンドが見つかりません。T3 Code を一度起動するか、設定で t3 の場所を指定してください。",
    )?;
    let mut cmd = background_command(&t3);
    cmd.args(args)
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .stdin(if stdin.is_some() { std::process::Stdio::piped() } else { std::process::Stdio::null() })
        .kill_on_drop(true);
    let mut child = cmd.spawn().map_err(|e| format!("t3 を起動できません: {e}"))?;
    if let (Some(text), Some(mut pipe)) = (stdin, child.stdin.take()) {
        // If t3 exits early (bad arguments), the write fails with a broken
        // pipe; keep going so its own error message on stderr is reported.
        let _ = pipe.write_all(text.as_bytes()).await;
        drop(pipe);
    }
    let output = tokio::time::timeout(timeout, child.wait_with_output())
        .await
        .map_err(|_| "t3 の応答がタイムアウトしました".to_string())?
        .map_err(|e| e.to_string())?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if output.status.success() {
        Ok(stdout)
    } else {
        let detail = if stderr.is_empty() { stdout } else { stderr };
        Err(if detail.is_empty() { format!("t3 が失敗しました（{}）", output.status) } else { detail })
    }
}

fn parse_json(text: &str) -> Result<Value, String> {
    // Some commands print log lines before the JSON document.
    let start = text.find(['{', '[']).ok_or_else(|| format!("t3 の出力に JSON がありません: {text}"))?;
    serde_json::from_str(&text[start..]).map_err(|e| format!("t3 の出力を読めません: {e}"))
}

const SHORT: Duration = Duration::from_secs(60);

pub async fn list_threads(t3: &str, project: &str) -> Result<Value, String> {
    let args = vec!["thread".into(), "list".into(), "--project".into(), project.into(), "--json".into()];
    parse_json(&run(t3, &args, None, SHORT).await?)
}

pub async fn show_thread(t3: &str, thread: &str, messages: u32) -> Result<Value, String> {
    let args = vec![
        "thread".into(),
        "show".into(),
        thread.into(),
        "--messages".into(),
        messages.to_string(),
        "--json".into(),
    ];
    parse_json(&run(t3, &args, None, SHORT).await?)
}

pub async fn start_thread(t3: &str, project: &str, message: &str, title: Option<&str>) -> Result<Value, String> {
    let mut args = vec!["thread".to_string(), "start".into(), "--json".into()];
    match title.map(str::trim).filter(|t| !t.is_empty()) {
        Some(t) => {
            args.push("--title".into());
            args.push(t.into());
        }
        None => args.push("--generate-title".into()),
    }
    args.push(project.into());
    args.push("-".into());
    parse_json(&run(t3, &args, Some(message), SHORT).await?)
}

pub async fn send_message(t3: &str, thread: &str, message: &str) -> Result<Value, String> {
    let args = vec!["thread".into(), "send".into(), "--json".into(), thread.into(), "-".into()];
    parse_json(&run(t3, &args, Some(message), SHORT).await?)
}

pub async fn add_project(t3: &str, path: &str, title: &str) -> Result<String, String> {
    let args = vec!["project".into(), "add".into(), "--title".into(), title.into(), path.into()];
    run(t3, &args, None, SHORT).await
}

pub async fn open_app(t3: &str, path: &str) -> Result<String, String> {
    let args = vec!["app".into(), path.into()];
    run(t3, &args, None, SHORT).await
}
