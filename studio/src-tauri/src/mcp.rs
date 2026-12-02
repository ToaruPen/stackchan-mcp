//! Minimal MCP client for the gateway's Streamable HTTP endpoint.
//!
//! Requests go from Rust rather than from the WebView so the gateway's
//! Host/Origin guard sees a plain loopback client and no CORS is involved.
//! The gateway runs the session manager with `json_response=True`, so
//! responses are plain JSON; an SSE body is still accepted as a fallback.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::Mutex;

const PROTOCOL_VERSION: &str = "2025-06-18";
const SESSION_HEADER: &str = "mcp-session-id";

#[derive(Default)]
struct Session {
    key: String,
    id: Option<String>,
}

pub struct McpClient {
    http: reqwest::Client,
    session: Mutex<Session>,
    next_id: AtomicU64,
}

impl Default for McpClient {
    fn default() -> Self {
        Self {
            http: reqwest::Client::builder()
                .connect_timeout(Duration::from_secs(3))
                .build()
                .expect("http client"),
            session: Mutex::new(Session::default()),
            next_id: AtomicU64::new(1),
        }
    }
}

fn describe_http_error(err: reqwest::Error) -> String {
    if err.is_connect() {
        "ゲートウェイに接続できません（起動していないか、ポートが違います）".into()
    } else if err.is_timeout() {
        "ゲートウェイの応答がタイムアウトしました".into()
    } else {
        format!("通信エラー: {err}")
    }
}

fn parse_body(content_type: &str, body: &str) -> Result<Value, String> {
    if content_type.contains("text/event-stream") {
        // Take the last JSON-RPC message carried in `data:` lines.
        let mut last = None;
        for line in body.lines() {
            if let Some(data) = line.strip_prefix("data:") {
                if let Ok(v) = serde_json::from_str::<Value>(data.trim()) {
                    last = Some(v);
                }
            }
        }
        return last.ok_or_else(|| "SSE 応答に JSON がありません".to_string());
    }
    serde_json::from_str(body).map_err(|e| format!("応答を読めません: {e}"))
}

impl McpClient {
    fn request(&self, base: &str, token: Option<&str>, session: Option<&str>, timeout: Duration) -> reqwest::RequestBuilder {
        let mut req = self
            .http
            .post(format!("{base}/mcp"))
            .timeout(timeout)
            .header("Accept", "application/json, text/event-stream")
            .header("Content-Type", "application/json")
            .header("MCP-Protocol-Version", PROTOCOL_VERSION);
        if let Some(t) = token {
            req = req.bearer_auth(t);
        }
        if let Some(s) = session {
            req = req.header(SESSION_HEADER, s);
        }
        req
    }

    async fn ensure_session(&self, base: &str, token: Option<&str>) -> Result<String, String> {
        let key = format!("{base}|{}", token.unwrap_or(""));
        let mut session = self.session.lock().await;
        if session.key == key {
            if let Some(id) = &session.id {
                return Ok(id.clone());
            }
        }
        let init = json!({
            "jsonrpc": "2.0",
            "id": self.next_id.fetch_add(1, Ordering::Relaxed),
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "stackchan-studio", "version": env!("CARGO_PKG_VERSION")}
            }
        });
        let resp = self
            .request(base, token, None, Duration::from_secs(10))
            .json(&init)
            .send()
            .await
            .map_err(describe_http_error)?;
        let status = resp.status();
        if status == reqwest::StatusCode::UNAUTHORIZED {
            return Err("トークンが一致しません（STACKCHAN_TOKEN を確認してください）".into());
        }
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(format!("初期化に失敗しました（HTTP {status}）: {body}"));
        }
        let id = resp
            .headers()
            .get(SESSION_HEADER)
            .and_then(|v| v.to_str().ok())
            .map(str::to_string)
            .ok_or("セッション ID が返りませんでした")?;
        let _ = resp.text().await;
        let note = json!({"jsonrpc": "2.0", "method": "notifications/initialized"});
        self.request(base, token, Some(&id), Duration::from_secs(10))
            .json(&note)
            .send()
            .await
            .map_err(describe_http_error)?;
        session.key = key;
        session.id = Some(id.clone());
        Ok(id)
    }

    async fn reset(&self) {
        self.session.lock().await.id = None;
    }

    pub async fn call(&self, base: &str, token: Option<&str>, method: &str, params: Value, timeout: Duration) -> Result<Value, String> {
        for attempt in 0..2 {
            let session = self.ensure_session(base, token).await?;
            let body = json!({
                "jsonrpc": "2.0",
                "id": self.next_id.fetch_add(1, Ordering::Relaxed),
                "method": method,
                "params": params,
            });
            let resp = self
                .request(base, token, Some(&session), timeout)
                .json(&body)
                .send()
                .await
                .map_err(describe_http_error)?;
            let status = resp.status();
            // The gateway was restarted and no longer knows our session.
            if (status == reqwest::StatusCode::NOT_FOUND || status == reqwest::StatusCode::BAD_REQUEST) && attempt == 0 {
                self.reset().await;
                continue;
            }
            let content_type = resp
                .headers()
                .get("content-type")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("")
                .to_string();
            let text = resp.text().await.map_err(describe_http_error)?;
            if !status.is_success() {
                return Err(format!("HTTP {status}: {text}"));
            }
            let msg = parse_body(&content_type, &text)?;
            if let Some(err) = msg.get("error") {
                let message = err.get("message").and_then(Value::as_str).unwrap_or("不明なエラー");
                return Err(format!("MCP エラー: {message}"));
            }
            return Ok(msg.get("result").cloned().unwrap_or(Value::Null));
        }
        Err("セッションを確立できませんでした".into())
    }

    /// GET a JSON endpoint (`/status`, `/healthz`).
    pub async fn get_json(&self, base: &str, token: Option<&str>, path: &str) -> Result<Value, String> {
        let mut req = self.http.get(format!("{base}{path}")).timeout(Duration::from_secs(3));
        if let Some(t) = token {
            req = req.bearer_auth(t);
        }
        let resp = req.send().await.map_err(describe_http_error)?;
        let status = resp.status();
        if status == reqwest::StatusCode::UNAUTHORIZED {
            return Err("トークンが一致しません（STACKCHAN_TOKEN を確認してください）".into());
        }
        if !status.is_success() {
            return Err(format!("HTTP {status}"));
        }
        resp.json().await.map_err(|e| format!("応答を読めません: {e}"))
    }
}

#[cfg(test)]
mod tests {
    use super::parse_body;

    #[test]
    fn parses_plain_json_and_sse() {
        let v = parse_body("application/json", r#"{"result":{"ok":true}}"#).unwrap();
        assert_eq!(v["result"]["ok"], true);
        let sse = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"result\":{\"n\":1}}\n\n";
        let v = parse_body("text/event-stream", sse).unwrap();
        assert_eq!(v["result"]["n"], 1);
    }
}
