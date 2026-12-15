import { useEffect, useMemo, useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
import { api, type StudioConfig } from "../api";
import { Button, Card, Field, Notice, PageHeader, Toggle } from "../components/ui";
import { ENV_GROUPS, EXTRAS, KNOWN_KEYS, generateToken, isSecretName, type EnvVar } from "../envCatalog";
import { useAction, useStudio } from "../store";

function EnvInput({ v, value, onChange }: { v: EnvVar; value: string; onChange: (next: string) => void }) {
  const [reveal, setReveal] = useState(false);
  if (v.kind === "select") {
    return (
      <select className="input" id={v.key} value={value} onChange={(e) => onChange(e.target.value)}>
        {v.options?.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    );
  }
  if (v.kind === "secret") {
    return (
      <div className="input-group">
        <input
          className="input mono"
          id={v.key}
          type={reveal ? "text" : "password"}
          value={value}
          autoComplete="off"
          onChange={(e) => onChange(e.target.value)}
        />
        <Button variant="ghost" onClick={() => setReveal(!reveal)}>
          {reveal ? "隠す" : "表示"}
        </Button>
      </div>
    );
  }
  return (
    <input
      className="input"
      id={v.key}
      inputMode={v.kind === "number" ? "numeric" : undefined}
      value={value}
      placeholder={v.placeholder}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

export function GatewaySettings() {
  const { config, saveConfig, gateway, toast } = useStudio();
  const { busy, run } = useAction();
  const [draft, setDraft] = useState<StudioConfig | null>(null);
  const [tools, setTools] = useState<{ uv: string | null; stackchan_mcp: string | null } | null>(null);
  const [dotenv, setDotenv] = useState<{ path: string | null; keys: string[] }>({ path: null, keys: [] });
  const [newKey, setNewKey] = useState("");

  useEffect(() => {
    if (config && !draft) setDraft(structuredClone(config));
  }, [config, draft]);
  useEffect(() => {
    api.detectTools().then(setTools);
  }, []);
  useEffect(() => {
    api.gatewayDotenvInfo().then(setDotenv).catch(() => setDotenv({ path: null, keys: [] }));
  }, [config]);

  const dirty = useMemo(() => JSON.stringify(draft) !== JSON.stringify(config), [draft, config]);
  if (!draft) return null;

  const setEnv = (key: string, value: string) => setDraft({ ...draft, env: { ...draft.env, [key]: value } });
  const removeEnv = (key: string) => {
    const env = { ...draft.env };
    delete env[key];
    setDraft({ ...draft, env });
  };
  const setLaunch = (patch: Partial<StudioConfig["launch"]>) => setDraft({ ...draft, launch: { ...draft.launch, ...patch } });
  const customKeys = Object.keys(draft.env).filter((k) => !KNOWN_KEYS.has(k));

  const save = (restart: boolean) =>
    run(
      "save",
      async () => {
        const saved = await saveConfig(draft);
        // The backend returns env keys sorted; adopt it so the form is no longer "dirty".
        setDraft(structuredClone(saved));
        if (restart && gateway.running) {
          await api.gatewayStop();
          await api.gatewayStart();
        }
      },
      restart && gateway.running ? "保存してゲートウェイを再起動しました" : "保存しました",
    );

  const importDotenv = async () => {
    const path = await open({
      title: "取り込む .env を選ぶ",
      defaultPath: draft.launch.checkout_path ? `${draft.launch.checkout_path}/gateway` : undefined,
      multiple: false,
      directory: false,
    });
    if (typeof path !== "string") return;
    await run("import", async () => {
      const values = await api.readDotenv(path);
      const merged = { ...draft.env };
      let count = 0;
      for (const [k, v] of Object.entries(values)) {
        if (v !== "") {
          merged[k] = v;
          count++;
        }
      }
      setDraft({ ...draft, env: merged });
      toast("info", `${count} 件を取り込みました。保存すると反映されます`);
    });
  };

  return (
    <div className="page">
      <PageHeader
        title="ゲートウェイ設定"
        lead="ここで決めた値は、Studio がゲートウェイを起動するときに環境変数として渡します（gateway/.env より優先）。"
        actions={
          <>
            <Button onClick={importDotenv} busy={busy === "import"}>
              .env を取り込む
            </Button>
            <Button disabled={!dirty} onClick={() => setDraft(structuredClone(config!))}>
              元に戻す
            </Button>
            {gateway.running ? (
              <Button variant="primary" disabled={!dirty} busy={busy === "save"} onClick={() => save(true)}>
                保存して再起動
              </Button>
            ) : (
              <Button variant="primary" disabled={!dirty} busy={busy === "save"} onClick={() => save(false)}>
                保存
              </Button>
            )}
          </>
        }
      />

      {dotenv.path && dotenv.keys.length > 0 && (
        <Notice>
          ゲートウェイは <code>{dotenv.path}</code> も読み込みます。ここで空欄の項目には、そのファイルの値が使われます（
          {dotenv.keys.join(", ")}）。
        </Notice>
      )}

      <Card title="起動方法">
        <div className="segmented">
          <label className={draft.launch.mode === "checkout" ? "active" : ""}>
            <input type="radio" checked={draft.launch.mode === "checkout"} onChange={() => setLaunch({ mode: "checkout" })} />
            リポジトリから（uv run）
          </label>
          <label className={draft.launch.mode === "installed" ? "active" : ""}>
            <input type="radio" checked={draft.launch.mode === "installed"} onChange={() => setLaunch({ mode: "installed" })} />
            インストール済み（pipx など）
          </label>
        </div>

        {draft.launch.mode === "checkout" ? (
          <>
            <Field label="stackchan-mcp リポジトリのフォルダ" hint="gateway/ を含むフォルダ。開発中のコードがそのまま動きます。">
              <div className="input-group">
                <input className="input mono" value={draft.launch.checkout_path} onChange={(e) => setLaunch({ checkout_path: e.target.value })} />
                <Button
                  onClick={async () => {
                    const dir = await open({ directory: true, title: "リポジトリのフォルダを選ぶ" });
                    if (typeof dir === "string") setLaunch({ checkout_path: dir });
                  }}
                >
                  選ぶ
                </Button>
              </div>
            </Field>
            <Field label="追加パッケージ（extras）" hint="初回の起動時に uv が入れます。音声や顔追従を使うものだけ選んでください。">
              <div className="check-grid">
                {EXTRAS.map((x) => (
                  <label className="check" key={x.id}>
                    <input
                      type="checkbox"
                      checked={draft.launch.extras.includes(x.id)}
                      onChange={(e) =>
                        setLaunch({
                          extras: e.target.checked ? [...draft.launch.extras, x.id] : draft.launch.extras.filter((id) => id !== x.id),
                        })
                      }
                    />
                    {x.label}
                  </label>
                ))}
              </div>
            </Field>
            <Field label="uv の場所" hint={tools?.uv ? `見つかった場所: ${tools.uv}` : "見つかりません。インストールするか場所を指定してください。"}>
              <input className="input mono" placeholder="空欄なら PATH から探します" value={draft.launch.uv_path} onChange={(e) => setLaunch({ uv_path: e.target.value })} />
            </Field>
          </>
        ) : (
          <Field
            label="stackchan-mcp の場所"
            hint={tools?.stackchan_mcp ? `見つかった場所: ${tools.stackchan_mcp}` : "PATH に見つかりません。`pipx install stackchan-mcp` で入れるか場所を指定してください。"}
          >
            <input className="input mono" placeholder="空欄なら PATH から探します" value={draft.launch.executable_path} onChange={(e) => setLaunch({ executable_path: e.target.value })} />
          </Field>
        )}

        <div className="toggles">
          <Toggle checked={draft.launch.no_mdns} onChange={(v) => setLaunch({ no_mdns: v })} label="mDNS の広告をしない（--no-mdns）" />
          <Toggle checked={draft.auto_start_gateway} onChange={(v) => setDraft({ ...draft, auto_start_gateway: v })} label="Studio の起動時にゲートウェイも起動する" />
          <Toggle checked={draft.keep_in_tray} onChange={(v) => setDraft({ ...draft, keep_in_tray: v })} label="ウィンドウを閉じてもトレイに残す（ゲートウェイを動かし続ける）" />
        </div>
      </Card>

      {ENV_GROUPS.map((group) => (
        <Card key={group.id} title={group.title}>
          {group.lead && <p className="muted">{group.lead}</p>}
          <div className="form-grid">
            {group.vars.map((v) => (
              <Field key={v.key} htmlFor={v.key} label={<><span>{v.label}</span> <code className="env-key">{v.key}</code></>} hint={v.hint}>
                {v.key === "STACKCHAN_TOKEN" ? (
                  <div className="stack">
                    <EnvInput v={v} value={draft.env[v.key] ?? ""} onChange={(next) => setEnv(v.key, next)} />
                    <div className="row">
                      <Button variant="ghost" onClick={() => setEnv("STACKCHAN_TOKEN", generateToken())}>
                        ランダムに作る
                      </Button>
                    </div>
                  </div>
                ) : (
                  <EnvInput v={v} value={draft.env[v.key] ?? ""} onChange={(next) => setEnv(v.key, next)} />
                )}
              </Field>
            ))}
          </div>
          {group.id === "connection" && (
            <Notice>トークンを変えたら、機体側も「機体設定 → 接続先」で同じ値にしてください。機体が古いトークンのままだと接続できなくなります。</Notice>
          )}
        </Card>
      ))}

      <Card title="開発チャット（T3 Code）">
        <div className="form-grid">
          <Field label="T3 Code のプロジェクト" hint="フォルダのパスかプロジェクト ID。空欄ならリポジトリのフォルダを使います。">
            <input className="input mono" value={draft.t3.project} placeholder={draft.launch.checkout_path} onChange={(e) => setDraft({ ...draft, t3: { ...draft.t3, project: e.target.value } })} />
          </Field>
          <Field label="t3 コマンドの場所" hint="空欄なら PATH と ~/.t3/bin から探します。">
            <input className="input mono" value={draft.t3.cli_path} onChange={(e) => setDraft({ ...draft, t3: { ...draft.t3, cli_path: e.target.value } })} />
          </Field>
        </div>
      </Card>

      <Card title="その他の環境変数">
        {customKeys.length === 0 && <p className="muted">一覧にない変数を追加できます。</p>}
        <div className="stack">
          {customKeys.map((k) => (
            <div className="input-group" key={k}>
              <code className="env-key wide">{k}</code>
              <EnvInput v={{ key: k, label: k, kind: isSecretName(k) ? "secret" : "text" }} value={draft.env[k]} onChange={(next) => setEnv(k, next)} />
              <Button variant="ghost" onClick={() => removeEnv(k)}>
                削除
              </Button>
            </div>
          ))}
          <div className="input-group">
            <input className="input mono" placeholder="NAME" value={newKey} onChange={(e) => setNewKey(e.target.value.toUpperCase().replace(/[^A-Z0-9_]/g, ""))} />
            <Button
              disabled={!newKey || newKey in draft.env}
              onClick={() => {
                setEnv(newKey, "");
                setNewKey("");
              }}
            >
              追加
            </Button>
          </div>
        </div>
      </Card>
    </div>
  );
}
