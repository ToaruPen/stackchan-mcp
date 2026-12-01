import { useEffect, useState } from "react";
import { api, type UserDefaults as UD } from "../api";
import { Button, Card, Notice, PageHeader } from "../components/ui";
import { useAction, useStudio } from "../store";

interface Key {
  key: string;
  label: string;
  kind: "int" | "float" | "string" | "select";
  default: unknown;
  options?: string[];
}

const SECTIONS: { tool: string; title: string; lead: string; keys: Key[] }[] = [
  {
    tool: "stackchan_follow_pose_stream",
    title: "首の追従（pose stream）",
    lead: "外部の WebSocket から受けた yaw / pitch に首を合わせるときの既定値。",
    keys: [
      { key: "smoothing_window", label: "平滑化の窓", kind: "int", default: 5 },
      { key: "downsample_hz", label: "間引き後の周波数（Hz）", kind: "float", default: 20 },
      { key: "max_step_deg", label: "1 回の最大角度（°）", kind: "float", default: 12 },
      { key: "speed_dps", label: "速度（°/s）", kind: "int", default: 240 },
      { key: "flip_yaw", label: "yaw の向き（1 / -1）", kind: "int", default: 1 },
      { key: "flip_pitch", label: "pitch の向き（1 / -1）", kind: "int", default: 1 },
      { key: "pitch_center_deg", label: "pitch の中心（°）", kind: "int", default: 45 },
    ],
  },
  {
    tool: "stackchan_follow_led_stream",
    title: "LED の追従（LED stream）",
    lead: "外部の WebSocket から受けた色を LED に流すときの既定値。",
    keys: [
      { key: "target", label: "出力先", kind: "select", default: "", options: ["", "base_ring", "port_b", "port_c"] },
      { key: "led_count", label: "LED の数", kind: "int", default: 12 },
      { key: "max_fps", label: "最大 FPS", kind: "float", default: 30 },
      { key: "color_order", label: "色の順番", kind: "select", default: "grb", options: ["", "grb", "rgb"] },
      { key: "source_filter", label: "source の絞り込み", kind: "string", default: "" },
      { key: "frame_filter", label: "frame の絞り込み", kind: "string", default: "" },
    ],
  },
];

function parse(kind: Key["kind"], raw: string): unknown {
  if (raw.trim() === "") return null;
  if (kind === "int") {
    const n = Number(raw);
    if (!Number.isInteger(n)) throw new Error("整数を入れてください");
    return n;
  }
  if (kind === "float") {
    const n = Number(raw);
    if (!Number.isFinite(n)) throw new Error("数値を入れてください");
    return n;
  }
  return raw;
}

function KeyRow({ tool, k, current, onSaved }: { tool: string; k: Key; current: unknown; onSaved: (ud: UD) => void }) {
  const { busy, run } = useAction();
  const [value, setValue] = useState(current === undefined ? "" : String(current));
  useEffect(() => setValue(current === undefined ? "" : String(current)), [current]);
  const changed = value !== (current === undefined ? "" : String(current));
  return (
    <div className="setting-row">
      <div>
        <div className="setting-title">{k.label}</div>
        <div className="hint">
          <code>{k.key}</code>（既定 {JSON.stringify(k.default)}）
        </div>
      </div>
      <div className="setting-control input-group">
        {k.kind === "select" ? (
          <select className="input input-auto" value={value} onChange={(e) => setValue(e.target.value)}>
            {k.options!.map((o) => (
              <option key={o} value={o}>
                {o || "未指定"}
              </option>
            ))}
          </select>
        ) : (
          <input className="input input-num" value={value} placeholder="既定" onChange={(e) => setValue(e.target.value)} />
        )}
        <Button
          disabled={!changed}
          busy={busy === "save"}
          onClick={() => run("save", async () => onSaved(await api.userDefaultsSet(tool, k.key, parse(k.kind, value))))}
        >
          保存
        </Button>
      </div>
    </div>
  );
}

export function UserDefaults() {
  const { gateway } = useStudio();
  const { busy, run } = useAction();
  const [ud, setUd] = useState<UD | null>(null);
  const [text, setText] = useState("");

  const apply = (next: UD) => {
    setUd(next);
    setText(next.text);
  };

  useEffect(() => {
    run("load", async () => apply(await api.userDefaultsLoad()));
  }, [run]);

  if (!ud) return null;
  return (
    <div className="page">
      <PageHeader title="ツールの既定値" lead={<>MCP ツールの引数を省いたときに使う値です（<code>user-defaults.toml</code>）。</>} />
      <Notice>
        保存先: <code>{ud.path}</code>
        {gateway.running && " ・ ゲートウェイは起動時に読み込むので、変更の反映には再起動が必要です。"}
      </Notice>
      {ud.parse_error && <Notice tone="error">今のファイルを TOML として読めません: {ud.parse_error}</Notice>}
      {SECTIONS.map((s) => (
        <Card key={s.tool} title={s.title}>
          <p className="muted">{s.lead}</p>
          {s.keys.map((k) => (
            <KeyRow key={k.key} tool={s.tool} k={k} current={ud.tools[s.tool]?.[k.key]} onSaved={apply} />
          ))}
        </Card>
      ))}
      <Card title="ファイルを直接編集">
        <textarea className="input mono" rows={14} value={text} onChange={(e) => setText(e.target.value)} />
        <div className="row">
          <Button variant="primary" disabled={text === ud.text} busy={busy === "text"} onClick={() => run("text", async () => apply(await api.userDefaultsSaveText(text)), "保存しました")}>
            保存
          </Button>
          <Button disabled={text === ud.text} onClick={() => setText(ud.text)}>
            元に戻す
          </Button>
        </div>
      </Card>
    </div>
  );
}
