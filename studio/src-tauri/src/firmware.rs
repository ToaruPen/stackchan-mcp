//! USB flashing through esptool (run with `uvx`, so no global install is needed).
//!
//! Over-the-air updates do not live here: they go through the gateway's
//! `upgrade_firmware` MCP tool, which validates the image before it reaches
//! the device.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter};

use crate::process::{background_command, read_lines, which};

#[derive(Debug, Clone, Serialize)]
pub struct SerialPortInfo {
    pub name: String,
    pub description: String,
    /// Espressif's USB VID (0x303A) — the CoreS3 native USB port.
    pub likely_esp32: bool,
}

pub fn list_ports() -> Result<Vec<SerialPortInfo>, String> {
    let ports = serialport::available_ports().map_err(|e| format!("シリアルポートを列挙できません: {e}"))?;
    let mut out: Vec<SerialPortInfo> = ports
        .into_iter()
        // macOS lists both /dev/tty.* and /dev/cu.*; esptool wants cu.*.
        .filter(|p| !p.port_name.starts_with("/dev/tty."))
        .map(|p| {
            let (description, likely) = match &p.port_type {
                serialport::SerialPortType::UsbPort(usb) => {
                    let mut parts = Vec::new();
                    if let Some(m) = &usb.manufacturer {
                        parts.push(m.clone());
                    }
                    if let Some(prod) = &usb.product {
                        parts.push(prod.clone());
                    }
                    parts.push(format!("{:04X}:{:04X}", usb.vid, usb.pid));
                    (parts.join(" / "), usb.vid == 0x303A)
                }
                serialport::SerialPortType::BluetoothPort => ("Bluetooth".into(), false),
                serialport::SerialPortType::PciPort => ("PCI".into(), false),
                serialport::SerialPortType::Unknown => (String::new(), false),
            };
            SerialPortInfo { name: p.port_name, description, likely_esp32: likely }
        })
        .collect();
    out.sort_by(|a, b| b.likely_esp32.cmp(&a.likely_esp32).then(a.name.cmp(&b.name)));
    Ok(out)
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FlashMode {
    /// `xiaozhi.bin` at 0x20000 — keeps NVS (Wi-Fi settings).
    App,
    /// `merged-binary.bin` at 0x0 — fresh install, erases settings.
    Full,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FlashRequest {
    pub port: String,
    pub image_path: String,
    pub mode: FlashMode,
    /// Erase otadata first so an app flashed to 0x20000 boots even if the
    /// device last ran from ota_1 after a Wi-Fi update.
    pub erase_otadata: bool,
    pub baud: Option<u32>,
}

#[derive(Debug, Clone, Serialize)]
struct FlashLog {
    text: String,
}

fn emit(app: &AppHandle, text: impl Into<String>) {
    let _ = app.emit("firmware-log", FlashLog { text: text.into() });
}

fn validate(req: &FlashRequest) -> Result<PathBuf, String> {
    let path = PathBuf::from(req.image_path.trim());
    if !path.is_file() {
        return Err("ファームウェアのファイルが見つかりません".into());
    }
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("").to_lowercase();
    if !name.ends_with(".bin") {
        return Err(".bin ファイルを選んでください".into());
    }
    match req.mode {
        FlashMode::App if name.contains("merged") => {
            Err("merged-binary.bin はアプリ領域に書けません。「全体を書き込む」を選ぶか xiaozhi.bin を選んでください".into())
        }
        FlashMode::Full if !name.contains("merged") => Err(
            "全体の書き込みには merged-binary.bin を選んでください（アプリだけなら xiaozhi.bin で「アプリだけ更新」）".into(),
        ),
        _ => Ok(path),
    }
}

async fn run_esptool(app: &AppHandle, uv: &Path, args: &[String]) -> Result<(), String> {
    let mut full = vec!["tool".to_string(), "run".into(), "--from".into(), "esptool>=5,<6".into(), "esptool".into()];
    full.extend(args.iter().cloned());
    emit(app, format!("$ uv {}", full.join(" ")));
    let mut cmd = background_command(uv);
    cmd.args(&full)
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    let mut child = cmd.spawn().map_err(|e| format!("esptool を起動できません: {e}"))?;
    let out = child.stdout.take();
    let err = child.stderr.take();
    let a1 = app.clone();
    let t1 = tauri::async_runtime::spawn(async move {
        if let Some(out) = out {
            read_lines(out, |l| emit(&a1, l)).await;
        }
    });
    let a2 = app.clone();
    let t2 = tauri::async_runtime::spawn(async move {
        if let Some(err) = err {
            read_lines(err, |l| emit(&a2, l)).await;
        }
    });
    let status = child.wait().await.map_err(|e| e.to_string())?;
    let _ = t1.await;
    let _ = t2.await;
    if status.success() {
        Ok(())
    } else {
        Err(format!("esptool が失敗しました（{status}）"))
    }
}

pub async fn flash(app: &AppHandle, req: FlashRequest, uv_override: &str) -> Result<(), String> {
    let image = validate(&req)?;
    let uv_name = if uv_override.trim().is_empty() { "uv" } else { uv_override.trim() };
    let uv = which(uv_name).ok_or("uv が見つかりません。esptool の実行に uv を使います（ゲートウェイ設定で場所を指定できます）")?;
    let base = vec![
        "--chip".to_string(),
        "esp32s3".into(),
        "--port".into(),
        req.port.clone(),
        "-b".into(),
        req.baud.unwrap_or(460_800).to_string(),
    ];
    if matches!(req.mode, FlashMode::App) && req.erase_otadata {
        let mut args = base.clone();
        args.push("--after".into());
        args.push("no-reset".into());
        args.extend(["erase-region".into(), "0xd000".into(), "0x2000".into()]);
        run_esptool(app, &uv, &args).await?;
    }
    let offset = match req.mode {
        FlashMode::App => "0x20000",
        FlashMode::Full => "0x0",
    };
    let mut args = base;
    args.extend(["write-flash".into(), offset.into(), image.display().to_string()]);
    run_esptool(app, &uv, &args).await?;
    emit(app, "完了しました。機体が再起動します。");
    Ok(())
}
