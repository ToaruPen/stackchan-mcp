mod config;
mod firmware;
mod gateway;
mod mcp;
mod process;
mod t3;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use serde_json::{json, Value};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, State, WindowEvent};

use config::StudioConfig;
use gateway::{GatewayManager, GatewayStatus, LogLine};

pub struct AppState {
    config: Mutex<StudioConfig>,
    config_path: PathBuf,
    gateway: GatewayManager,
    mcp: mcp::McpClient,
    flashing: AtomicBool,
}

impl AppState {
    fn config(&self) -> StudioConfig {
        self.config.lock().unwrap().clone()
    }
}

// --- Studio settings ----------------------------------------------------------

#[tauri::command]
fn get_config(state: State<'_, AppState>) -> StudioConfig {
    state.config()
}

#[tauri::command]
fn save_config(state: State<'_, AppState>, config: StudioConfig) -> Result<StudioConfig, String> {
    config.save(&state.config_path)?;
    *state.config.lock().unwrap() = config.clone();
    Ok(config)
}

#[tauri::command]
fn config_paths(state: State<'_, AppState>) -> Value {
    json!({
        "studio_config": state.config_path.display().to_string(),
        "user_defaults": config::user_defaults_path().map(|p| p.display().to_string()),
    })
}

/// How MCP clients reach the gateway, resolved the way the gateway resolves
/// its own settings (Studio > inherited environment > gateway/.env).
#[tauri::command]
fn gateway_connection(state: State<'_, AppState>) -> Value {
    let cfg = state.config();
    json!({
        "mcp_url": format!("{}/mcp", cfg.http_base_url()),
        "token": cfg.http_token(),
        "ws_host": cfg.env_value("HOST").unwrap_or_else(|| "0.0.0.0".into()),
    })
}

/// Which variables the gateway also gets from its own `.env` (names only).
#[tauri::command]
fn gateway_dotenv_info(state: State<'_, AppState>) -> Value {
    let cfg = state.config();
    json!({
        "path": cfg.gateway_dotenv_path().map(|p| p.display().to_string()),
        "keys": cfg.gateway_dotenv().keys().cloned().collect::<Vec<_>>(),
    })
}

/// Read a dotenv file (for importing an existing `gateway/.env`).
#[tauri::command]
fn read_dotenv(path: String) -> Result<Value, String> {
    let text = std::fs::read_to_string(&path).map_err(|e| format!("{path} を読めません: {e}"))?;
    Ok(json!(config::parse_dotenv(&text)))
}

#[tauri::command]
fn detect_tools() -> Value {
    let found = |name: &str| process::which(name).map(|p| p.display().to_string());
    json!({
        "uv": found("uv"),
        "stackchan_mcp": found("stackchan-mcp"),
    })
}

// --- Gateway process ------------------------------------------------------------

#[tauri::command]
fn gateway_status(state: State<'_, AppState>) -> GatewayStatus {
    state.gateway.status()
}

// async so it runs on the Tokio runtime: spawning a child process with piped
// stdio needs a reactor on Unix, and sync commands run on the main thread.
#[tauri::command]
async fn gateway_start(app: AppHandle, state: State<'_, AppState>) -> Result<GatewayStatus, String> {
    let cfg = state.config();
    state.gateway.start(&app, &cfg)
}

#[tauri::command]
async fn gateway_stop(app: AppHandle, state: State<'_, AppState>) -> Result<GatewayStatus, String> {
    state.gateway.stop(Some(&app)).await;
    Ok(state.gateway.status())
}

#[tauri::command]
fn gateway_logs(state: State<'_, AppState>) -> Vec<LogLine> {
    state.gateway.logs()
}

#[tauri::command]
fn gateway_clear_logs(state: State<'_, AppState>) {
    state.gateway.clear_logs();
}

#[tauri::command]
async fn gateway_preflight(state: State<'_, AppState>) -> Result<String, String> {
    let cfg = state.config();
    state.gateway.preflight(&cfg).await
}

// --- Talking to the running gateway -------------------------------------------------

#[tauri::command]
async fn gateway_http_status(state: State<'_, AppState>) -> Result<Value, String> {
    let cfg = state.config();
    state
        .mcp
        .get_json(&cfg.http_base_url(), cfg.http_token().as_deref(), "/status")
        .await
}

#[tauri::command]
async fn mcp_list_tools(state: State<'_, AppState>) -> Result<Value, String> {
    let cfg = state.config();
    let result = state
        .mcp
        .call(&cfg.http_base_url(), cfg.http_token().as_deref(), "tools/list", json!({}), Duration::from_secs(15))
        .await?;
    Ok(result.get("tools").cloned().unwrap_or_else(|| json!([])))
}

#[tauri::command]
async fn mcp_call_tool(
    state: State<'_, AppState>,
    name: String,
    arguments: Value,
    timeout_secs: Option<u64>,
) -> Result<Value, String> {
    let cfg = state.config();
    let timeout = Duration::from_secs(timeout_secs.unwrap_or(60).clamp(1, 900));
    let args = if arguments.is_null() { json!({}) } else { arguments };
    state
        .mcp
        .call(
            &cfg.http_base_url(),
            cfg.http_token().as_deref(),
            "tools/call",
            json!({"name": name, "arguments": args}),
            timeout,
        )
        .await
}

// --- user-defaults.toml ----------------------------------------------------------------

#[tauri::command]
fn user_defaults_load() -> Result<Value, String> {
    config::load_user_defaults()
}

#[tauri::command]
fn user_defaults_set(tool: String, key: String, value: Option<Value>) -> Result<Value, String> {
    config::set_user_default(&tool, &key, value)
}

#[tauri::command]
fn user_defaults_save_text(text: String) -> Result<Value, String> {
    config::write_user_defaults_text(&text)?;
    config::load_user_defaults()
}

// --- Firmware ------------------------------------------------------------------------

#[tauri::command]
fn serial_ports() -> Result<Vec<firmware::SerialPortInfo>, String> {
    firmware::list_ports()
}

#[tauri::command]
async fn firmware_flash_usb(app: AppHandle, state: State<'_, AppState>, request: firmware::FlashRequest) -> Result<(), String> {
    if state.flashing.swap(true, Ordering::SeqCst) {
        return Err("別の書き込みが実行中です".into());
    }
    let uv_override = state.config().launch.uv_path;
    let result = firmware::flash(&app, request, &uv_override).await;
    state.flashing.store(false, Ordering::SeqCst);
    result
}

// --- T3 Code ------------------------------------------------------------------------------

fn t3_project(cfg: &StudioConfig, project: Option<String>) -> Result<String, String> {
    let p = project
        .filter(|p| !p.trim().is_empty())
        .unwrap_or_else(|| cfg.t3.project.clone());
    let p = if p.trim().is_empty() { cfg.launch.checkout_path.clone() } else { p };
    if p.trim().is_empty() {
        return Err("T3 Code のプロジェクト（フォルダ）を設定してください".into());
    }
    Ok(p.trim().to_string())
}

#[tauri::command]
fn t3_info(state: State<'_, AppState>) -> Value {
    let cfg = state.config();
    json!({
        "cli": t3::find_t3(&cfg.t3.cli_path).map(|p| p.display().to_string()),
        "project": t3_project(&cfg, None).ok(),
    })
}

#[tauri::command]
async fn t3_threads(state: State<'_, AppState>, project: Option<String>) -> Result<Value, String> {
    let cfg = state.config();
    t3::list_threads(&cfg.t3.cli_path, &t3_project(&cfg, project)?).await
}

#[tauri::command]
async fn t3_thread_show(state: State<'_, AppState>, thread: String, messages: Option<u32>) -> Result<Value, String> {
    let cfg = state.config();
    t3::show_thread(&cfg.t3.cli_path, &thread, messages.unwrap_or(40).min(500)).await
}

#[tauri::command]
async fn t3_thread_start(state: State<'_, AppState>, message: String, title: Option<String>) -> Result<Value, String> {
    let cfg = state.config();
    if message.trim().is_empty() {
        return Err("メッセージが空です".into());
    }
    t3::start_thread(&cfg.t3.cli_path, &t3_project(&cfg, None)?, &message, title.as_deref()).await
}

#[tauri::command]
async fn t3_thread_send(state: State<'_, AppState>, thread: String, message: String) -> Result<Value, String> {
    let cfg = state.config();
    if message.trim().is_empty() {
        return Err("メッセージが空です".into());
    }
    t3::send_message(&cfg.t3.cli_path, &thread, &message).await
}

#[tauri::command]
async fn t3_project_add(state: State<'_, AppState>) -> Result<String, String> {
    let cfg = state.config();
    t3::add_project(&cfg.t3.cli_path, &t3_project(&cfg, None)?, "stackchan-mcp").await
}

#[tauri::command]
async fn t3_open_app(state: State<'_, AppState>) -> Result<String, String> {
    let cfg = state.config();
    t3::open_app(&cfg.t3.cli_path, &t3_project(&cfg, None)?).await
}

// --- App shell ---------------------------------------------------------------------------

fn show_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

fn quit(app: &AppHandle) {
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let state = app.state::<AppState>();
        state.gateway.stop(None).await;
        app.exit(0);
    });
}

fn build_tray(app: &tauri::App) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "ウィンドウを表示", true, None::<&str>)?;
    let start = MenuItem::with_id(app, "start", "ゲートウェイを起動", true, None::<&str>)?;
    let stop = MenuItem::with_id(app, "stop", "ゲートウェイを停止", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit_item = MenuItem::with_id(app, "quit", "終了", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &start, &stop, &sep, &quit_item])?;
    let mut builder = TrayIconBuilder::with_id("main")
        .tooltip("StackChan Studio")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main(app),
            "start" => {
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    let state = app.state::<AppState>();
                    let cfg = state.config();
                    state.gateway.start_logged(&app, &cfg);
                });
            }
            "stop" => {
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    let state = app.state::<AppState>();
                    state.gateway.stop(Some(&app)).await;
                });
            }
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let config_path = app
                .path()
                .app_config_dir()
                .map(|d| d.join("studio.json"))
                .unwrap_or_else(|_| PathBuf::from("studio.json"));
            let cfg = StudioConfig::load(&config_path);
            let auto_start = cfg.auto_start_gateway;
            app.manage(AppState {
                config: Mutex::new(cfg),
                config_path,
                gateway: GatewayManager::default(),
                mcp: mcp::McpClient::default(),
                flashing: AtomicBool::new(false),
            });
            build_tray(app)?;
            // The window starts hidden; show it unless launched with --hidden
            // (login item: stay in the tray and just run the gateway).
            if !std::env::args().any(|a| a == "--hidden") {
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.show();
                    let _ = w.set_focus();
                }
            }
            if auto_start {
                let handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    let state = handle.state::<AppState>();
                    let cfg = state.config();
                    state.gateway.start_logged(&handle, &cfg);
                });
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let app = window.app_handle();
                if app.state::<AppState>().config().keep_in_tray {
                    api.prevent_close();
                    let _ = window.hide();
                } else {
                    api.prevent_close();
                    quit(app);
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            get_config,
            save_config,
            config_paths,
            gateway_dotenv_info,
            gateway_connection,
            read_dotenv,
            detect_tools,
            gateway_status,
            gateway_start,
            gateway_stop,
            gateway_logs,
            gateway_clear_logs,
            gateway_preflight,
            gateway_http_status,
            mcp_list_tools,
            mcp_call_tool,
            user_defaults_load,
            user_defaults_set,
            user_defaults_save_text,
            serial_ports,
            firmware_flash_usb,
            t3_info,
            t3_threads,
            t3_thread_show,
            t3_thread_start,
            t3_thread_send,
            t3_project_add,
            t3_open_app,
        ])
        .build(tauri::generate_context!())
        .expect("error while building StackChan Studio")
        .run(|app, event| {
            // macOS: clicking the Dock icon brings back a window hidden to the tray.
            #[cfg(target_os = "macos")]
            if let tauri::RunEvent::Reopen { .. } = event {
                show_main(app);
                return;
            }
            if let tauri::RunEvent::ExitRequested { .. } = event {
                let state = app.state::<AppState>();
                if state.gateway.is_running() {
                    tauri::async_runtime::block_on(state.gateway.stop(None));
                }
            }
        });
}
