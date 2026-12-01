import { useCallback, useEffect, useState } from "react";
import { callChecked, findKey } from "../api";
import { Button, Card, Field, Notice, PageHeader, RequireDevice, Toggle } from "../components/ui";
import { useAction, useStudio } from "../store";

/**
 * Persistent on-device settings (NVS). Each control reads the current value
 * from the robot first and writes it back through the matching set_* tool.
 */

function asBool(v: unknown): boolean | null {
  return typeof v === "boolean" ? v : null;
}

function asNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function SliderSetting({ title, tool, argName, initial, hint }: { title: string; tool: string; argName: string; initial: number | null; hint?: string }) {
  const { busy, run } = useAction();
  const [value, setValue] = useState<number>(initial ?? 50);
  useEffect(() => {
    if (initial !== null) setValue(initial);
  }, [initial]);
  return (
    <Field label={title} hint={hint}>
      <div className="range-row">
        <input type="range" min={0} max={100} value={value} onChange={(e) => setValue(Number(e.target.value))} />
        <span className="range-value">{value}</span>
        <Button busy={busy === "apply"} onClick={() => run("apply", () => callChecked(tool, { [argName]: value }), `${title}を ${value} にしました`)}>
          適用
        </Button>
      </div>
    </Field>
  );
}

function BoolSetting({ title, value, onSet, hint }: { title: string; value: boolean | null; onSet: (v: boolean) => Promise<unknown>; hint?: string }) {
  const { busy, run } = useAction();
  return (
    <div className="setting-row">
      <div>
        <div className="setting-title">{title}</div>
        {hint && <div className="hint">{hint}</div>}
      </div>
      <div className="setting-control">
        {value === null ? (
          <span className="muted">不明</span>
        ) : (
          <Toggle checked={value} disabled={!!busy} onChange={(v) => run("set", () => onSet(v), `${title}: ${v ? "オン" : "オフ"}`)} />
        )}
      </div>
    </div>
  );
}

interface Snapshot {
  volume: number | null;
  brightness: number | null;
  offTimeout: number | null;
  autoSleep: boolean | null;
  externalAutoOff: boolean | null;
  chargeProtection: boolean | null;
  touch: boolean | null;
  torqueRelease: boolean | null;
  torqueTimeout: number | null;
  gatewayUrl: string;
  fallbackUrl: string;
  tokenSet: boolean | null;
  connectedUrl: string | null;
  /** Keys pinned by the firmware build (CONFIG_FORCE_*); writes to them are ignored. */
  forcedKeys: string[];
}

const EMPTY: Snapshot = {
  volume: null,
  brightness: null,
  offTimeout: null,
  autoSleep: null,
  externalAutoOff: null,
  chargeProtection: null,
  touch: null,
  torqueRelease: null,
  torqueTimeout: null,
  gatewayUrl: "",
  fallbackUrl: "",
  tokenSet: null,
  connectedUrl: null,
  forcedKeys: [],
};

async function safe(name: string): Promise<unknown> {
  try {
    return await callChecked(name);
  } catch {
    return undefined;
  }
}

function ConnectionCard({ snap, reload }: { snap: Snapshot; reload: () => void }) {
  const { config } = useStudio();
  const { busy, run } = useAction();
  const [url, setUrl] = useState(snap.gatewayUrl);
  const [fallback, setFallback] = useState(snap.fallbackUrl);
  const [token, setToken] = useState("");
  useEffect(() => {
    setUrl(snap.gatewayUrl);
    setFallback(snap.fallbackUrl);
  }, [snap.gatewayUrl, snap.fallbackUrl]);
  const gatewayToken = config?.env.STACKCHAN_TOKEN?.trim() ?? "";

  const apply = () => {
    const args: Record<string, string> = {};
    if (url !== snap.gatewayUrl) args.url = url;
    if (fallback !== snap.fallbackUrl) args.fallback_url = fallback;
    if (token) args.token = token;
    if (Object.keys(args).length === 0) return;
    const ok = window.confirm("機体の接続先を書き換えます。値が間違っていると機体がこのゲートウェイにつながらなくなり、USB で直す必要があります。続けますか？");
    if (!ok) return;
    run("conn", async () => {
      await callChecked("gateway_config_set", args);
      setToken("");
      reload();
    }, "機体に保存しました。次の再接続から使われます");
  };

  return (
    <Card title="接続先（機体の NVS）">
      {snap.forcedKeys.length > 0 && (
        <Notice tone="warn">
          このファームウェアはビルド時の設定で {snap.forcedKeys.join(", ")} を固定しています。ここで書き換えても機体は使いません。
        </Notice>
      )}
      <dl className="kv">
        <dt>いま接続している URL</dt>
        <dd className="mono">{snap.connectedUrl ?? "—"}</dd>
        <dt>トークン</dt>
        <dd>{snap.tokenSet === null ? "—" : snap.tokenSet ? "設定済み" : "未設定"}</dd>
      </dl>
      <div className="form-grid">
        <Field label="ゲートウェイ URL" hint="空にすると mDNS で自動検出します（ファームウェアが対応している場合）。">
          <input className="input mono" value={url} placeholder="ws://192.168.1.10:8765" onChange={(e) => setUrl(e.target.value)} />
        </Field>
        <Field label="予備の URL" hint="LAN の外から使う中継などを入れます。">
          <input className="input mono" value={fallback} onChange={(e) => setFallback(e.target.value)} />
        </Field>
        <Field label="トークンを書き換える" hint="空欄なら変えません。機体からトークンを読み出すことはできません。">
          <div className="input-group">
            <input className="input mono" type="password" value={token} autoComplete="off" onChange={(e) => setToken(e.target.value)} />
            {gatewayToken && (
              <Button variant="ghost" onClick={() => setToken(gatewayToken)}>
                ゲートウェイと同じ値
              </Button>
            )}
          </div>
        </Field>
      </div>
      <div className="row">
        <Button variant="primary" busy={busy === "conn"} disabled={url === snap.gatewayUrl && fallback === snap.fallbackUrl && !token} onClick={apply}>
          機体に保存
        </Button>
      </div>
    </Card>
  );
}

export function DeviceSettings() {
  const { deviceReady } = useStudio();
  const { busy, run } = useAction();
  const [snap, setSnap] = useState<Snapshot>(EMPTY);
  const [offTimeout, setOffTimeout] = useState("");
  const [chargeOn, setChargeOn] = useState("");
  const [chargeOff, setChargeOff] = useState("");
  const [torqueMs, setTorqueMs] = useState("");

  const load = useCallback(async () => {
    const [info, off, sleep, ext, charge, touch, torque, conn] = await Promise.all([
      safe("get_device_info"),
      safe("get_off_timeout"),
      safe("get_auto_sleep"),
      safe("get_external_power_auto_off"),
      safe("get_charge_protection"),
      safe("get_touch_sensor_enabled"),
      safe("get_auto_torque_release"),
      safe("gateway_config_get"),
    ]);
    const next: Snapshot = {
      volume: asNum(findKey(info, ["volume"])),
      brightness: asNum(findKey(info, ["brightness"])),
      offTimeout: asNum(findKey(off, ["seconds", "off_timeout_seconds", "timeout_seconds", "off_timeout"])),
      autoSleep: asBool(findKey(sleep, ["enabled"])),
      externalAutoOff: asBool(findKey(ext, ["external_power_auto_off", "enabled"])),
      chargeProtection: asBool(findKey(charge, ["charge_protection", "enabled"])),
      touch: asBool(findKey(touch, ["enabled"])),
      torqueRelease: asBool(findKey(torque, ["enabled"])),
      torqueTimeout: asNum(findKey(torque, ["timeout_ms"])),
      gatewayUrl: String(findKey(conn, ["url"]) ?? ""),
      fallbackUrl: String(findKey(conn, ["fallback_url"]) ?? ""),
      tokenSet: asBool(findKey(conn, ["token_set"])),
      connectedUrl: (findKey(conn, ["connected_url"]) as string | null | undefined) ?? null,
      forcedKeys: (() => {
        const v = findKey(conn, ["forced_keys"]);
        return Array.isArray(v) ? v.filter((k): k is string => typeof k === "string") : [];
      })(),
    };
    setSnap(next);
    setOffTimeout(next.offTimeout === null ? "" : String(next.offTimeout));
    setTorqueMs(next.torqueTimeout === null ? "" : String(next.torqueTimeout));
    const onBelow = findKey(charge, ["on_below", "charge_on_below"]);
    const offAbove = findKey(charge, ["off_above", "charge_off_above"]);
    if (typeof onBelow === "number") setChargeOn(String(onBelow));
    if (typeof offAbove === "number") setChargeOff(String(offAbove));
  }, []);

  useEffect(() => {
    if (deviceReady) run("load", load);
  }, [deviceReady, load, run]);

  const setAndReload = (tool: string, args: Record<string, unknown>) => async () => {
    await callChecked(tool, args);
    await load();
  };

  return (
    <div className="page">
      <PageHeader
        title="機体設定"
        lead="機体に保存される設定です。再起動しても残ります。"
        actions={
          <Button disabled={!deviceReady} busy={busy === "load"} onClick={() => run("load", load)}>
            読み直す
          </Button>
        }
      />
      <RequireDevice>
        <div className="grid-2">
          <Card title="画面と音">
            <SliderSetting title="音量" tool="set_volume" argName="volume" initial={snap.volume} />
            <SliderSetting title="明るさ" tool="set_brightness" argName="brightness" initial={snap.brightness} />
            <Field label="画面が消えるまでの時間（秒）" hint="0 で消えなくなります。最大 86400 秒（1日）。">
              <div className="input-group">
                <input className="input input-num" type="number" min={0} max={86400} value={offTimeout} onChange={(e) => setOffTimeout(e.target.value)} />
                <Button
                  busy={busy === "off"}
                  onClick={() => {
                    const n = Number(offTimeout);
                    if (!Number.isInteger(n) || n < 0 || n > 86400) return run("off", async () => { throw new Error("0〜86400 の整数を入れてください"); });
                    return run("off", setAndReload("set_off_timeout", { seconds: n }), "保存しました");
                  }}
                >
                  適用
                </Button>
              </div>
            </Field>
          </Card>

          <Card title="電源">
            <BoolSetting title="自動スリープ" value={snap.autoSleep} onSet={(v) => setAndReload("set_auto_sleep", { enabled: v })()} />
            <BoolSetting
              title="外部電源でも自動で切る"
              hint="オフなら USB 給電中は電源が入ったままです。"
              value={snap.externalAutoOff}
              onSet={(v) => setAndReload("set_external_power_auto_off", { enabled: v })()}
            />
            <BoolSetting
              title="充電保護"
              hint="下のしきい値の範囲で充電を止め、電池の劣化を抑えます。"
              value={snap.chargeProtection}
              onSet={(v) => setAndReload("set_charge_protection", { enabled: v })()}
            />
            <Field label="充電のしきい値（%）" hint="この値以下で充電を始め、この値以上で止めます。">
              <div className="input-group">
                <input className="input input-num" type="number" min={0} max={100} placeholder="開始" value={chargeOn} onChange={(e) => setChargeOn(e.target.value)} />
                <span className="muted">〜</span>
                <input className="input input-num" type="number" min={0} max={100} placeholder="停止" value={chargeOff} onChange={(e) => setChargeOff(e.target.value)} />
                <Button
                  busy={busy === "thr"}
                  onClick={() => {
                    const on = Number(chargeOn);
                    const off = Number(chargeOff);
                    const valid = chargeOn.trim() !== "" && chargeOff.trim() !== "" && Number.isInteger(on) && Number.isInteger(off) && on >= 0 && off <= 100 && on < off;
                    if (!valid) return run("thr", async () => { throw new Error("0〜100 の整数で、開始 < 停止 にしてください"); });
                    return run("thr", setAndReload("set_charge_thresholds", { on_below: on, off_above: off }), "しきい値を保存しました");
                  }}
                >
                  適用
                </Button>
              </div>
            </Field>
          </Card>

          <Card title="タッチとサーボ">
            <BoolSetting
              title="頭のタッチ検出"
              hint="オフにすると、なでる・タップへの反応と通知が止まります。"
              value={snap.touch}
              onSet={(v) => setAndReload("set_touch_sensor_enabled", { enabled: v })()}
            />
            <BoolSetting
              title="サーボの自動脱力"
              hint="しばらく動かないとトルクを切って、発熱と音を抑えます。"
              value={snap.torqueRelease}
              onSet={(v) => setAndReload("set_auto_torque_release", { enabled: v, timeout_ms: Number(torqueMs) || snap.torqueTimeout || 5000 })()}
            />
            <Field label="脱力までの時間（ミリ秒）" hint="500〜600000。範囲外は機体側で丸められます。">
              <div className="input-group">
                <input className="input input-num" type="number" min={500} max={600000} value={torqueMs} onChange={(e) => setTorqueMs(e.target.value)} />
                <Button
                  busy={busy === "torque"}
                  disabled={snap.torqueRelease === null}
                  onClick={() => {
                    const ms = Number(torqueMs);
                    if (torqueMs.trim() === "" || !Number.isInteger(ms) || ms < 500 || ms > 600000) {
                      return run("torque", async () => { throw new Error("500〜600000 の整数を入れてください"); });
                    }
                    return run("torque", setAndReload("set_auto_torque_release", { enabled: snap.torqueRelease ?? true, timeout_ms: ms }), "保存しました");
                  }}
                >
                  適用
                </Button>
              </div>
            </Field>
          </Card>

          <ConnectionCard snap={snap} reload={() => run("load", load)} />
        </div>
        <Notice>ここにない設定は「ツール」画面から、ゲートウェイが持つすべてのツールを直接呼べます。</Notice>
      </RequireDevice>
    </div>
  );
}
