//! Studio's own settings (`studio.json` in the app config dir) and the
//! gateway's `user-defaults.toml`.
//!
//! The gateway reads its environment from `.env` via python-dotenv, which
//! never overrides variables already present in the process environment.
//! Studio therefore keeps the gateway environment in its own config and
//! injects it when it starts the gateway, so the values shown in the UI are
//! the values the gateway actually runs with.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum LaunchMode {
    /// `uv run --directory <checkout>/gateway stackchan-mcp ...`
    Checkout,
    /// `stackchan-mcp ...` from PATH (pipx / uv tool install).
    Installed,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LaunchConfig {
    pub mode: LaunchMode,
    /// Repository root of a stackchan-mcp checkout (contains `gateway/`).
    pub checkout_path: String,
    /// Optional dependency extras for checkout mode (`tts`, `stt-faster-whisper`, ...).
    pub extras: Vec<String>,
    pub no_mdns: bool,
    /// Override for the `uv` executable (empty = search PATH).
    pub uv_path: String,
    /// Override for the `stackchan-mcp` executable in installed mode.
    pub executable_path: String,
}

impl Default for LaunchConfig {
    fn default() -> Self {
        let checkout = detect_checkout();
        Self {
            mode: if checkout.is_some() { LaunchMode::Checkout } else { LaunchMode::Installed },
            checkout_path: checkout.map(|p| p.display().to_string()).unwrap_or_default(),
            extras: Vec::new(),
            no_mdns: false,
            uv_path: String::new(),
            executable_path: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct StudioConfig {
    pub launch: LaunchConfig,
    /// Environment passed to the gateway process. Empty values are skipped.
    pub env: BTreeMap<String, String>,
    /// Closing the window hides it to the tray instead of quitting.
    pub keep_in_tray: bool,
    /// Start the gateway when Studio launches.
    pub auto_start_gateway: bool,
    pub t3: T3Config,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct T3Config {
    /// Override for the `t3` CLI (empty = PATH, then ~/.t3/bin).
    pub cli_path: String,
    /// T3 Code project (id or a path inside it). Empty = the gateway checkout.
    pub project: String,
}

impl Default for StudioConfig {
    fn default() -> Self {
        Self {
            launch: LaunchConfig::default(),
            env: BTreeMap::new(),
            keep_in_tray: true,
            auto_start_gateway: false,
            t3: T3Config::default(),
        }
    }
}

impl StudioConfig {
    pub fn load(path: &Path) -> Self {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_default()
    }

    pub fn save(&self, path: &Path) -> Result<(), String> {
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir).map_err(|e| format!("設定フォルダを作れません: {e}"))?;
        }
        let text = serde_json::to_string_pretty(self).map_err(|e| e.to_string())?;
        std::fs::write(path, text).map_err(|e| format!("設定を保存できません: {e}"))
    }

    /// Non-empty gateway environment entries.
    pub fn effective_env(&self) -> Vec<(String, String)> {
        self.env
            .iter()
            .filter(|(k, v)| !k.trim().is_empty() && !v.is_empty())
            .map(|(k, v)| (k.trim().to_string(), v.clone()))
            .collect()
    }

    /// The `.env` file the gateway itself will load (checkout mode only).
    ///
    /// The gateway calls python-dotenv's `load_dotenv()` from
    /// `stackchan_mcp/cli.py`, which walks up from that file and stops at the
    /// first `.env` it finds. Values Studio passes win over it.
    pub fn gateway_dotenv_path(&self) -> Option<PathBuf> {
        if self.launch.mode != LaunchMode::Checkout || self.launch.checkout_path.trim().is_empty() {
            return None;
        }
        let root = PathBuf::from(self.launch.checkout_path.trim());
        [
            root.join("gateway").join("stackchan_mcp").join(".env"),
            root.join("gateway").join(".env"),
            root.join(".env"),
        ]
        .into_iter()
        .find(|p| p.is_file())
    }

    /// Variables from the gateway's own `.env` (checkout mode), empty values dropped.
    pub fn gateway_dotenv(&self) -> BTreeMap<String, String> {
        self.gateway_dotenv_path()
            .and_then(|p| std::fs::read_to_string(p).ok())
            .map(|text| parse_dotenv(&text))
            .unwrap_or_default()
            .into_iter()
            .filter(|(_, v)| !v.trim().is_empty())
            .collect()
    }

    /// Value the gateway will actually see, in the same order the child
    /// process resolves it: Studio's setting, then the environment Studio
    /// itself inherited (the child inherits it too), then the gateway's `.env`
    /// (python-dotenv never overrides variables that are already set).
    pub fn env_value(&self, key: &str) -> Option<String> {
        let non_empty = |v: String| {
            let v = v.trim().to_string();
            (!v.is_empty()).then_some(v)
        };
        self.env
            .get(key)
            .cloned()
            .and_then(non_empty)
            .or_else(|| std::env::var(key).ok().and_then(non_empty))
            .or_else(|| self.gateway_dotenv().get(key).cloned().and_then(non_empty))
    }

    /// Base URL of the gateway's Streamable HTTP server, as reachable from this machine.
    pub fn http_base_url(&self) -> String {
        let host = self.env_value("MCP_HTTP_HOST").unwrap_or_else(|| "127.0.0.1".into());
        let host = match host.as_str() {
            "0.0.0.0" | "::" | "[::]" | "localhost" => "127.0.0.1".to_string(),
            h if h.contains(':') && !h.starts_with('[') => format!("[{h}]"),
            h => h.to_string(),
        };
        let port = self.env_value("MCP_HTTP_PORT").unwrap_or_else(|| "8767".into());
        format!("http://{host}:{port}")
    }

    pub fn http_token(&self) -> Option<String> {
        // Mirrors the gateway: STACKCHAN_TOKEN wins over the legacy BEARER_TOKEN,
        // wherever each one comes from.
        self.env_value("STACKCHAN_TOKEN").or_else(|| self.env_value("BEARER_TOKEN"))
    }
}

/// When Studio runs from inside a checkout (dev builds), default to it.
fn detect_checkout() -> Option<PathBuf> {
    let manifest = Path::new(env!("CARGO_MANIFEST_DIR"));
    let root = manifest.join("..").join("..");
    let root = root.canonicalize().ok()?;
    root.join("gateway").join("pyproject.toml").is_file().then(|| strip_unc(root))
}

/// `canonicalize` on Windows yields `\\?\C:\...`, which `uv --directory` rejects.
pub fn strip_unc(path: PathBuf) -> PathBuf {
    let text = path.display().to_string();
    match text.strip_prefix(r"\\?\") {
        Some(rest) => PathBuf::from(rest),
        None => path,
    }
}

/// Parse a dotenv file into key/value pairs (comments and `export` prefixes allowed).
pub fn parse_dotenv(text: &str) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export ").unwrap_or(line);
        let Some((key, value)) = line.split_once('=') else { continue };
        let key = key.trim();
        if key.is_empty() {
            continue;
        }
        let value = value.trim();
        let first = value.chars().next();
        let value = match first {
            // Quoted: take up to the matching quote and ignore anything after it
            // (e.g. a trailing comment), like python-dotenv.
            Some(q @ ('"' | '\'')) => match value[1..].find(q) {
                Some(end) => value[1..1 + end].to_string(),
                None => value.to_string(),
            },
            _ => match value.find(" #") {
                Some(idx) => value[..idx].trim_end().to_string(),
                None => value.to_string(),
            },
        };
        out.insert(key.to_string(), value);
    }
    out
}

// --- user-defaults.toml -----------------------------------------------------

/// Same location as `platformdirs.user_config_path("stackchan-mcp", appauthor=False, roaming=True)`.
pub fn user_defaults_path() -> Option<PathBuf> {
    Some(dirs::config_dir()?.join("stackchan-mcp").join("user-defaults.toml"))
}

fn item_to_json(item: &toml_edit::Item) -> Value {
    match item {
        toml_edit::Item::Value(v) => value_to_json(v),
        toml_edit::Item::Table(t) => {
            let mut map = serde_json::Map::new();
            for (k, v) in t.iter() {
                map.insert(k.to_string(), item_to_json(v));
            }
            Value::Object(map)
        }
        _ => Value::Null,
    }
}

fn value_to_json(v: &toml_edit::Value) -> Value {
    match v {
        toml_edit::Value::String(s) => json!(s.value()),
        toml_edit::Value::Integer(i) => json!(i.value()),
        toml_edit::Value::Float(f) => json!(f.value()),
        toml_edit::Value::Boolean(b) => json!(b.value()),
        toml_edit::Value::Array(a) => Value::Array(a.iter().map(value_to_json).collect()),
        toml_edit::Value::InlineTable(t) => {
            let mut map = serde_json::Map::new();
            for (k, v) in t.iter() {
                map.insert(k.to_string(), value_to_json(v));
            }
            Value::Object(map)
        }
        toml_edit::Value::Datetime(d) => json!(d.value().to_string()),
    }
}

fn json_to_value(v: &Value) -> Result<toml_edit::Value, String> {
    Ok(match v {
        Value::String(s) => s.as_str().into(),
        Value::Bool(b) => (*b).into(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.into()
            } else {
                n.as_f64().ok_or("数値を変換できません")?.into()
            }
        }
        _ => return Err("文字列・数値・真偽値だけを保存できます".into()),
    })
}

pub fn load_user_defaults() -> Result<Value, String> {
    let path = user_defaults_path().ok_or("設定フォルダが見つかりません")?;
    let exists = path.is_file();
    let text = if exists {
        std::fs::read_to_string(&path).map_err(|e| e.to_string())?
    } else {
        String::new()
    };
    let (values, parse_error) = match text.parse::<toml_edit::DocumentMut>() {
        Ok(doc) => {
            let tools = doc.get("tool").map(item_to_json).unwrap_or_else(|| json!({}));
            (tools, Value::Null)
        }
        Err(e) => (json!({}), json!(e.to_string())),
    };
    Ok(json!({
        "path": path.display().to_string(),
        "exists": exists,
        "text": text,
        "tools": values,
        "parse_error": parse_error,
    }))
}

pub fn set_user_default(tool: &str, key: &str, value: Option<Value>) -> Result<Value, String> {
    let path = user_defaults_path().ok_or("設定フォルダが見つかりません")?;
    let text = std::fs::read_to_string(&path).unwrap_or_default();
    let mut doc = text
        .parse::<toml_edit::DocumentMut>()
        .map_err(|e| format!("既存の user-defaults.toml を読めません: {e}"))?;
    let tool_table = doc
        .entry("tool")
        .or_insert_with(|| {
            let mut t = toml_edit::Table::new();
            t.set_implicit(true);
            toml_edit::Item::Table(t)
        })
        .as_table_mut()
        .ok_or("[tool] がテーブルではありません")?;
    let section = tool_table
        .entry(tool)
        .or_insert_with(|| toml_edit::Item::Table(toml_edit::Table::new()))
        .as_table_mut()
        .ok_or("ツールの節がテーブルではありません")?;
    match value {
        Some(v) if !v.is_null() => {
            section.insert(key, toml_edit::Item::Value(json_to_value(&v)?));
        }
        _ => {
            section.remove(key);
        }
    }
    write_user_defaults_text(&doc.to_string())?;
    load_user_defaults()
}

pub fn write_user_defaults_text(text: &str) -> Result<(), String> {
    text.parse::<toml_edit::DocumentMut>()
        .map_err(|e| format!("TOML として読めません: {e}"))?;
    let path = user_defaults_path().ok_or("設定フォルダが見つかりません")?;
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    std::fs::write(&path, text).map_err(|e| format!("保存できません: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dotenv_parsing_handles_quotes_comments_and_export() {
        let parsed = parse_dotenv(
            "# comment\nSTACKCHAN_TOKEN=abc\nexport WS_PORT=8765\nVISION_URL=\"http://x/y\"\nEMPTY=\nTAIL=v # note\n",
        );
        assert_eq!(parsed["STACKCHAN_TOKEN"], "abc");
        assert_eq!(parsed["WS_PORT"], "8765");
        assert_eq!(parsed["VISION_URL"], "http://x/y");
        assert_eq!(parsed["EMPTY"], "");
        assert_eq!(parsed["TAIL"], "v");
    }

    #[test]
    fn dotenv_quoted_value_with_trailing_comment() {
        let parsed = parse_dotenv("A=\"abc\" # token\nB='x y' #c\n");
        assert_eq!(parsed["A"], "abc");
        assert_eq!(parsed["B"], "x y");
    }

    #[test]
    fn gateway_dotenv_fills_missing_keys_but_studio_wins() {
        let dir = std::env::temp_dir().join(format!("studio-test-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("gateway")).unwrap();
        std::fs::write(dir.join("gateway").join(".env"), "STACKCHAN_TOKEN=fromenv\nMCP_HTTP_PORT=9100\n").unwrap();
        let mut cfg = StudioConfig::default();
        cfg.launch.mode = LaunchMode::Checkout;
        cfg.launch.checkout_path = dir.display().to_string();
        assert_eq!(cfg.http_token().as_deref(), Some("fromenv"));
        assert_eq!(cfg.http_base_url(), "http://127.0.0.1:9100");
        cfg.env.insert("STACKCHAN_TOKEN".into(), "studio".into());
        assert_eq!(cfg.http_token().as_deref(), Some("studio"));
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn inherited_environment_sits_between_studio_and_dotenv() {
        // A key no other test (or the gateway) uses, so parallel tests are unaffected.
        const KEY: &str = "STACKCHAN_STUDIO_TEST_INHERITED";
        let dir = std::env::temp_dir().join(format!("studio-test-inherit-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("gateway")).unwrap();
        std::fs::write(dir.join("gateway").join(".env"), format!("{KEY}=fromdotenv\n")).unwrap();
        let mut cfg = StudioConfig::default();
        cfg.launch.mode = LaunchMode::Checkout;
        cfg.launch.checkout_path = dir.display().to_string();
        assert_eq!(cfg.env_value(KEY).as_deref(), Some("fromdotenv"));
        std::env::set_var(KEY, "inherited");
        assert_eq!(cfg.env_value(KEY).as_deref(), Some("inherited"));
        cfg.env.insert(KEY.into(), "studio".into());
        assert_eq!(cfg.env_value(KEY).as_deref(), Some("studio"));
        std::env::remove_var(KEY);
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn http_base_url_maps_wildcard_hosts_to_loopback() {
        let mut cfg = StudioConfig::default();
        assert_eq!(cfg.http_base_url(), "http://127.0.0.1:8767");
        cfg.env.insert("MCP_HTTP_HOST".into(), "0.0.0.0".into());
        cfg.env.insert("MCP_HTTP_PORT".into(), "9000".into());
        assert_eq!(cfg.http_base_url(), "http://127.0.0.1:9000");
    }

    #[test]
    fn token_falls_back_to_bearer_token() {
        let mut cfg = StudioConfig::default();
        assert_eq!(cfg.http_token(), None);
        cfg.env.insert("BEARER_TOKEN".into(), "legacy".into());
        assert_eq!(cfg.http_token().as_deref(), Some("legacy"));
        cfg.env.insert("STACKCHAN_TOKEN".into(), "main".into());
        assert_eq!(cfg.http_token().as_deref(), Some("main"));
    }
}
