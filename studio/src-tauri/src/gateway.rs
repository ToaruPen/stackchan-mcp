//! Starts, stops and watches the stackchan-mcp gateway daemon
//! (`stackchan-mcp serve --transport streamable-http`).

use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::Serialize;
use tauri::{AppHandle, Emitter};

use crate::config::{LaunchMode, StudioConfig};
use crate::process::{background_command, bind_to_app_lifetime, kill_tree, read_lines, which};

const MAX_LOG_LINES: usize = 3000;

#[derive(Debug, Clone, Serialize)]
pub struct LogLine {
    pub seq: u64,
    pub ts_ms: u64,
    pub stream: &'static str,
    pub text: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct RunningInfo {
    pub pid: u32,
    pub started_at_ms: u64,
    pub command_line: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct GatewayStatus {
    pub running: bool,
    pub info: Option<RunningInfo>,
    pub last_exit: Option<String>,
}

#[derive(Default)]
struct Inner {
    running: Mutex<Option<RunningInfo>>,
    last_exit: Mutex<Option<String>>,
    logs: Mutex<VecDeque<LogLine>>,
    seq: AtomicU64,
}

#[derive(Clone, Default)]
pub struct GatewayManager {
    inner: Arc<Inner>,
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or_default()
}

/// Program and arguments for a gateway invocation (`serve` or `--preflight`).
pub fn build_invocation(cfg: &StudioConfig, gateway_args: &[&str]) -> Result<(PathBuf, Vec<String>), String> {
    let launch = &cfg.launch;
    match launch.mode {
        LaunchMode::Checkout => {
            let uv_name = if launch.uv_path.trim().is_empty() { "uv" } else { launch.uv_path.trim() };
            let uv = which(uv_name).ok_or_else(|| {
                "uv が見つかりません。https://docs.astral.sh/uv/ からインストールするか、設定で uv の場所を指定してください。".to_string()
            })?;
            let root = PathBuf::from(launch.checkout_path.trim());
            let gateway_dir = root.join("gateway");
            if !gateway_dir.join("pyproject.toml").is_file() {
                return Err(format!(
                    "{} に gateway/pyproject.toml がありません。リポジトリのフォルダを指定してください。",
                    root.display()
                ));
            }
            let mut args = vec!["run".to_string(), "--directory".into(), gateway_dir.display().to_string()];
            for extra in launch.extras.iter().filter(|e| !e.trim().is_empty()) {
                args.push("--extra".into());
                args.push(extra.trim().into());
            }
            args.push("stackchan-mcp".into());
            args.extend(gateway_args.iter().map(|s| s.to_string()));
            Ok((uv, args))
        }
        LaunchMode::Installed => {
            let name = if launch.executable_path.trim().is_empty() {
                "stackchan-mcp"
            } else {
                launch.executable_path.trim()
            };
            let exe = which(name).ok_or_else(|| {
                "stackchan-mcp が見つかりません。`pipx install stackchan-mcp` などでインストールするか、リポジトリから起動する設定にしてください。".to_string()
            })?;
            Ok((exe, gateway_args.iter().map(|s| s.to_string()).collect()))
        }
    }
}

fn command_line(program: &std::path::Path, args: &[String]) -> String {
    let mut parts = vec![program.display().to_string()];
    parts.extend(args.iter().map(|a| if a.contains(' ') { format!("\"{a}\"") } else { a.clone() }));
    parts.join(" ")
}

fn apply_env(cmd: &mut tokio::process::Command, cfg: &StudioConfig) {
    for (k, v) in cfg.effective_env() {
        cmd.env(k, v);
    }
    cmd.env("PYTHONUNBUFFERED", "1");
    cmd.env("PYTHONIOENCODING", "utf-8");
    cmd.env("PYTHONUTF8", "1");
}

impl GatewayManager {
    pub fn status(&self) -> GatewayStatus {
        let info = self.inner.running.lock().unwrap().clone();
        GatewayStatus {
            running: info.is_some(),
            info,
            last_exit: self.inner.last_exit.lock().unwrap().clone(),
        }
    }

    pub fn is_running(&self) -> bool {
        self.inner.running.lock().unwrap().is_some()
    }

    pub fn logs(&self) -> Vec<LogLine> {
        self.inner.logs.lock().unwrap().iter().cloned().collect()
    }

    pub fn clear_logs(&self) {
        self.inner.logs.lock().unwrap().clear();
    }

    fn push_log(&self, app: &AppHandle, stream: &'static str, text: String) {
        let line = LogLine {
            seq: self.inner.seq.fetch_add(1, Ordering::Relaxed),
            ts_ms: now_ms(),
            stream,
            text,
        };
        {
            let mut logs = self.inner.logs.lock().unwrap();
            if logs.len() >= MAX_LOG_LINES {
                logs.pop_front();
            }
            logs.push_back(line.clone());
        }
        let _ = app.emit("gateway-log", line);
    }

    pub fn start(&self, app: &AppHandle, cfg: &StudioConfig) -> Result<GatewayStatus, String> {
        if self.is_running() {
            return Ok(self.status());
        }
        let mut gateway_args = vec!["serve", "--transport", "streamable-http"];
        if cfg.launch.no_mdns {
            gateway_args.push("--no-mdns");
        }
        let (program, args) = build_invocation(cfg, &gateway_args)?;
        let mut cmd = background_command(&program);
        cmd.args(&args)
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .kill_on_drop(false);
        if let LaunchMode::Checkout = cfg.launch.mode {
            cmd.current_dir(PathBuf::from(cfg.launch.checkout_path.trim()).join("gateway"));
        }
        apply_env(&mut cmd, cfg);

        let cmdline = command_line(&program, &args);
        let mut child = cmd.spawn().map_err(|e| format!("ゲートウェイを起動できません: {e}"))?;
        bind_to_app_lifetime(&child);
        let pid = child.id().unwrap_or_default();
        *self.inner.running.lock().unwrap() = Some(RunningInfo {
            pid,
            started_at_ms: now_ms(),
            command_line: cmdline.clone(),
        });
        *self.inner.last_exit.lock().unwrap() = None;
        self.push_log(app, "studio", format!("起動: {cmdline}"));

        if let Some(out) = child.stdout.take() {
            let (mgr, app) = (self.clone(), app.clone());
            tauri::async_runtime::spawn(async move {
                read_lines(out, |line| mgr.push_log(&app, "stdout", line)).await;
            });
        }
        if let Some(err) = child.stderr.take() {
            let (mgr, app) = (self.clone(), app.clone());
            tauri::async_runtime::spawn(async move {
                read_lines(err, |line| mgr.push_log(&app, "stderr", line)).await;
            });
        }
        let (mgr, app2) = (self.clone(), app.clone());
        tauri::async_runtime::spawn(async move {
            let result = child.wait().await;
            let summary = match result {
                Ok(status) => match status.code() {
                    Some(code) => format!("終了コード {code}"),
                    None => "シグナルで終了".to_string(),
                },
                Err(e) => format!("終了を確認できません: {e}"),
            };
            *mgr.inner.running.lock().unwrap() = None;
            *mgr.inner.last_exit.lock().unwrap() = Some(summary.clone());
            mgr.push_log(&app2, "studio", format!("ゲートウェイが停止しました（{summary}）"));
            let _ = app2.emit("gateway-status", mgr.status());
        });
        let status = self.status();
        let _ = app.emit("gateway-status", status.clone());
        Ok(status)
    }

    /// Start from a place that has no caller to show an error to (tray,
    /// auto-start): failures go to the log and the status event instead.
    /// Must run inside the async runtime (tokio needs a reactor to spawn
    /// child processes on Unix).
    pub fn start_logged(&self, app: &AppHandle, cfg: &StudioConfig) {
        if let Err(err) = self.start(app, cfg) {
            self.push_log(app, "studio", format!("起動できませんでした: {err}"));
            *self.inner.last_exit.lock().unwrap() = Some(err);
            let _ = app.emit("gateway-status", self.status());
        }
    }

    pub async fn stop(&self, app: Option<&AppHandle>) {
        let pid = match self.inner.running.lock().unwrap().as_ref() {
            Some(info) => info.pid,
            None => return,
        };
        if let Some(app) = app {
            self.push_log(app, "studio", "停止しています…".into());
        }
        let mgr = self.clone();
        kill_tree(pid, Duration::from_secs(5), move || mgr.is_running()).await;
        // Wait briefly for the wait() task to record the exit.
        for _ in 0..50 {
            if !self.is_running() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    pub async fn preflight(&self, cfg: &StudioConfig) -> Result<String, String> {
        let (program, args) = build_invocation(cfg, &["--preflight"])?;
        let mut cmd = background_command(&program);
        cmd.args(&args);
        if let LaunchMode::Checkout = cfg.launch.mode {
            cmd.current_dir(PathBuf::from(cfg.launch.checkout_path.trim()).join("gateway"));
        }
        apply_env(&mut cmd, cfg);
        let output = tokio::time::timeout(Duration::from_secs(300), cmd.output())
            .await
            .map_err(|_| "診断が 5 分以内に終わりませんでした".to_string())?
            .map_err(|e| format!("診断を実行できません: {e}"))?;
        let mut text = String::from_utf8_lossy(&output.stdout).into_owned();
        let err = String::from_utf8_lossy(&output.stderr);
        if !err.trim().is_empty() {
            text.push_str("\n--- stderr ---\n");
            text.push_str(&err);
        }
        let verdict = if output.status.success() { "準備完了" } else { "要対応" };
        Ok(format!("[{verdict}] {}\n\n{text}", command_line(&program, &args)))
    }
}
