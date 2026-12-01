import { useEffect, useState } from "react";
import { api, callChecked, findKey } from "../api";
import { GatewayLog } from "../components/LogView";
import { Badge, Button, Card, JsonView, Notice, PageHeader } from "../components/ui";
import { useAction, useStudio } from "../store";

function uptime(startedAt: number, now: number) {
  const s = Math.max(0, Math.floor((now - startedAt) / 1000));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h}時間${m}分` : m ? `${m}分${s % 60}秒` : `${s}秒`;
}

function DeviceSummary() {
  const { deviceReady } = useStudio();
  const { busy, run } = useAction();
  const [info, setInfo] = useState<unknown>(null);

  useEffect(() => {
    if (!deviceReady) setInfo(null);
  }, [deviceReady]);

  const battery = findKey(info, ["level", "battery_level"]);
  const charging = findKey(info, ["charging", "is_charging"]);
  const volume = findKey(info, ["volume"]);
  const brightness = findKey(info, ["brightness"]);

  return (
    <div className="device-summary">
      <div className="stat-row">
        <div className="stat">
          <span className="stat-label">バッテリー</span>
          <span className="stat-value">{battery !== undefined ? `${battery}%${charging ? "（充電中）" : ""}` : "—"}</span>
        </div>
        <div className="stat">
          <span className="stat-label">音量</span>
          <span className="stat-value">{volume !== undefined ? String(volume) : "—"}</span>
        </div>
        <div className="stat">
          <span className="stat-label">明るさ</span>
          <span className="stat-value">{brightness !== undefined ? String(brightness) : "—"}</span>
        </div>
      </div>
      <div className="row">
        <Button disabled={!deviceReady} busy={busy === "info"} onClick={() => run("info", async () => setInfo(await callChecked("get_device_info")))}>
          機体情報を読み込む
        </Button>
      </div>
      {info !== null && (
        <details className="details">
          <summary>すべての項目</summary>
          <JsonView value={info} />
        </details>
      )}
    </div>
  );
}

function ClientSnippet() {
  const { config, toast } = useStudio();
  if (!config) return null;
  const host = config.env.MCP_HTTP_HOST?.trim() || "127.0.0.1";
  const port = config.env.MCP_HTTP_PORT?.trim() || "8767";
  // Same rule as the backend's http_base_url: wildcard binds are reached via loopback.
  const reachable = ["0.0.0.0", "::", "[::]", "localhost"].includes(host)
    ? "127.0.0.1"
    : host.includes(":") && !host.startsWith("[")
      ? `[${host}]`
      : host;
  const url = `http://${reachable}:${port}/mcp`;
  const token = config.env.STACKCHAN_TOKEN?.trim() || config.env.BEARER_TOKEN?.trim();
  const cmd = `claude mcp add --transport http stackchan ${url}${token ? ` --header "Authorization: Bearer ${token}"` : ""}`;
  return (
    <div className="snippet">
      <p className="muted">
        Claude Code などの MCP クライアントは、このゲートウェイに HTTP でつなげます。別に stdio のゲートウェイを起動すると、ポートが重なって片方が動きません。
      </p>
      <div className="snippet-box">
        <code>{token ? cmd.replace(token, "••••••") : cmd}</code>
        <Button
          variant="ghost"
          onClick={async () => {
            await navigator.clipboard.writeText(cmd);
            toast("ok", "コピーしました");
          }}
        >
          コピー
        </Button>
      </div>
    </div>
  );
}

export function Dashboard({ go }: { go: (page: string) => void }) {
  const { gateway, http, httpError, deviceReady, config, refresh } = useStudio();
  const { busy, run } = useAction();
  const [preflight, setPreflight] = useState<string | null>(null);
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);

  const external = !gateway.running && !!http;
  const [dotenvKeys, setDotenvKeys] = useState<string[]>([]);
  useEffect(() => {
    api.gatewayDotenvInfo().then((info) => setDotenvKeys(info.keys)).catch(() => setDotenvKeys([]));
  }, [config]);
  // The gateway also reads gateway/.env for anything Studio does not set.
  const hasValue = (key: string) => !!config?.env[key]?.trim() || dotenvKeys.includes(key);
  const tokenMissing = config && !hasValue("STACKCHAN_TOKEN") && !hasValue("BEARER_TOKEN");
  const wsHost = config?.env.HOST?.trim() || "0.0.0.0";
  const bindAll = !["127.0.0.1", "::1", "localhost"].includes(wsHost);

  return (
    <div className="page">
      <PageHeader
        title="ホーム"
        lead="ゲートウェイと機体の状態"
        actions={
          gateway.running ? (
            <>
              <Button
                busy={busy === "restart"}
                onClick={() =>
                  run("restart", async () => {
                    await api.gatewayStop();
                    await api.gatewayStart();
                    await refresh();
                  })
                }
              >
                再起動
              </Button>
              <Button variant="danger" busy={busy === "stop"} onClick={() => run("stop", async () => { await api.gatewayStop(); await refresh(); })}>
                停止
              </Button>
            </>
          ) : (
            <Button variant="primary" busy={busy === "start"} onClick={() => run("start", async () => { await api.gatewayStart(); await refresh(); })}>
              ゲートウェイを起動
            </Button>
          )
        }
      />

      {tokenMissing && bindAll && (
        <Notice tone="warn">
          STACKCHAN_TOKEN が未設定です。LAN に公開する設定（HOST=0.0.0.0）ではゲートウェイが起動を断ります。
          <Button variant="ghost" onClick={() => go("gateway")}>ゲートウェイ設定を開く</Button>
        </Notice>
      )}

      <div className="grid-2">
        <Card
          title="ゲートウェイ"
          aside={
            gateway.running ? (
              <Badge tone={http ? "ok" : "warn"}>{http ? "稼働中" : "起動中…"}</Badge>
            ) : external ? (
              <Badge tone="ok">外部で稼働中</Badge>
            ) : (
              <Badge tone="off">停止</Badge>
            )
          }
        >
          <dl className="kv">
            {gateway.info && (
              <>
                <dt>PID</dt>
                <dd>{gateway.info.pid}</dd>
                <dt>稼働時間</dt>
                <dd>{uptime(gateway.info.started_at_ms, now)}</dd>
              </>
            )}
            {http && (
              <>
                <dt>MCP クライアント</dt>
                <dd>{http.connected_clients} 件</dd>
                <dt>キュー</dt>
                <dd>
                  {http.queue_depth} / {http.queue_capacity}
                </dd>
              </>
            )}
            {!gateway.running && gateway.last_exit && (
              <>
                <dt>前回の終了</dt>
                <dd>{gateway.last_exit}</dd>
              </>
            )}
            {!http && gateway.running && httpError && (
              <>
                <dt>HTTP</dt>
                <dd className="muted">{httpError}</dd>
              </>
            )}
          </dl>
          {external && <p className="muted">Studio の外で起動したゲートウェイに接続しています。停止は起動したところから行ってください。</p>}
          <div className="row">
            <Button busy={busy === "preflight"} onClick={() => run("preflight", async () => setPreflight(await api.gatewayPreflight()))}>
              設定を診断
            </Button>
          </div>
          {preflight && (
            <details className="details" open>
              <summary>診断結果</summary>
              <JsonView value={preflight} />
            </details>
          )}
        </Card>

        <Card title="機体" aside={deviceReady ? <Badge tone="ok">接続中</Badge> : <Badge tone="off">未接続</Badge>}>
          {deviceReady ? (
            <>
              {http?.device_id && (
                <dl className="kv">
                  <dt>Device-Id</dt>
                  <dd className="mono">{http.device_id}</dd>
                  <dt>ツール数</dt>
                  <dd>{String(http.tools_count ?? "—")}</dd>
                </dl>
              )}
              <DeviceSummary />
            </>
          ) : (
            <p className="muted">
              {http
                ? "ゲートウェイは機体の接続を待っています。機体の Wi-Fi と接続先 URL、トークンが合っているか確認してください。"
                : "ゲートウェイが動いていると、ここに機体の状態が出ます。"}
            </p>
          )}
        </Card>
      </div>

      <Card title="MCP クライアントの接続">
        <ClientSnippet />
      </Card>

      <Card title="ゲートウェイのログ">
        <GatewayLog height={300} />
      </Card>
    </div>
  );
}
