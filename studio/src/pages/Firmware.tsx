import { useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { open } from "@tauri-apps/plugin-dialog";
import { api, resultError, resultPayload, type SerialPortInfo } from "../api";
import { Button, Card, Field, JsonView, Notice, PageHeader, Toggle } from "../components/ui";
import { useAction, useStudio } from "../store";

async function pickBin(title: string) {
  const path = await open({ title, multiple: false, directory: false, filters: [{ name: "ファームウェア", extensions: ["bin"] }] });
  return typeof path === "string" ? path : null;
}

function OtaCard() {
  const { deviceReady } = useStudio();
  const { busy, run } = useAction();
  const [path, setPath] = useState("");
  const [result, setResult] = useState<unknown>(null);
  return (
    <Card title="Wi-Fi で更新（OTA）">
      <p className="muted">
        ゲートウェイ経由で <code>xiaozhi.bin</code> を送ります。ゲートウェイが中身（ESP32-S3 用か、このボード向けか、SHA-256、サイズ）を確かめてから送るので、合わないファイルは機体に届く前に断られます。1分ほどかかります。
      </p>
      <Field label="アプリイメージ（xiaozhi.bin）" hint="Release の xiaozhi.bin か firmware/build/xiaozhi.bin。merged-binary.bin は使えません。">
        <div className="input-group">
          <input className="input mono" value={path} onChange={(e) => setPath(e.target.value)} />
          <Button onClick={async () => setPath((await pickBin("xiaozhi.bin を選ぶ")) ?? path)}>選ぶ</Button>
        </div>
      </Field>
      <div className="row">
        <Button
          variant="primary"
          disabled={!deviceReady || !path}
          busy={busy === "ota"}
          onClick={() =>
            run(
              "ota",
              async () => {
                setResult(null);
                const res = await api.callTool("upgrade_firmware", { firmware_path: path }, 660);
                setResult(resultPayload(res));
                const err = resultError(res);
                if (err) throw new Error(err);
              },
              "更新が終わりました",
            )
          }
        >
          更新する
        </Button>
        {!deviceReady && <span className="muted">機体がつながっているときに使えます。</span>}
      </div>
      {result !== null && <JsonView value={result} />}
    </Card>
  );
}

function UsbCard() {
  const { busy, run } = useAction();
  const [ports, setPorts] = useState<SerialPortInfo[]>([]);
  const [port, setPort] = useState("");
  const [path, setPath] = useState("");
  const [mode, setMode] = useState<"app" | "full">("app");
  const [eraseOta, setEraseOta] = useState(true);
  const [log, setLog] = useState<string[]>([]);
  const box = useRef<HTMLDivElement>(null);

  const refresh = () =>
    run("ports", async () => {
      const list = await api.serialPorts();
      setPorts(list);
      if (!list.some((p) => p.name === port)) setPort(list[0]?.name ?? "");
    });

  useEffect(() => {
    refresh();
    const unlisten = listen<{ text: string }>("firmware-log", (e) => setLog((l) => [...l.slice(-800), e.payload.text]));
    return () => {
      unlisten.then((fn) => fn());
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [log]);

  const flash = () => {
    const warning =
      mode === "full"
        ? "全体を書き込むと、機体の Wi-Fi 設定などの保存内容が消えます。続けますか？"
        : "アプリ領域に書き込みます。保存されている設定は残ります。続けますか？";
    if (!window.confirm(warning)) return;
    setLog([]);
    run("flash", () => api.flashUsb({ port, image_path: path, mode, erase_otadata: mode === "app" && eraseOta }), "書き込みが終わりました");
  };

  return (
    <Card title="USB で書き込む">
      <p className="muted">esptool を uv 経由で動かします（初回だけダウンロードが入ります）。USB ケーブルで機体をつないでください。</p>
      <div className="form-grid">
        <Field label="シリアルポート">
          <div className="input-group">
            <select className="input" value={port} onChange={(e) => setPort(e.target.value)}>
              {ports.length === 0 && <option value="">見つかりません</option>}
              {ports.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.name}
                  {p.likely_esp32 ? "（ESP32）" : ""} {p.description}
                </option>
              ))}
            </select>
            <Button busy={busy === "ports"} onClick={refresh}>
              再検索
            </Button>
          </div>
        </Field>
        <Field label="書き込み方">
          <div className="segmented">
            <label className={mode === "app" ? "active" : ""}>
              <input type="radio" checked={mode === "app"} onChange={() => setMode("app")} />
              アプリだけ更新（xiaozhi.bin・設定は残る）
            </label>
            <label className={mode === "full" ? "active" : ""}>
              <input type="radio" checked={mode === "full"} onChange={() => setMode("full")} />
              全体を書き込む（merged-binary.bin・初期化）
            </label>
          </div>
        </Field>
      </div>
      <Field label="イメージ">
        <div className="input-group">
          <input className="input mono" value={path} onChange={(e) => setPath(e.target.value)} />
          <Button onClick={async () => setPath((await pickBin("書き込むイメージを選ぶ")) ?? path)}>選ぶ</Button>
        </div>
      </Field>
      {mode === "app" && (
        <Toggle
          checked={eraseOta}
          onChange={setEraseOta}
          label="先に OTA data を消す（Wi-Fi 更新の後でも USB で書いたアプリから起動させる）"
        />
      )}
      <div className="row">
        <Button variant="primary" disabled={!port || !path} busy={busy === "flash"} onClick={flash}>
          書き込む
        </Button>
      </div>
      {log.length > 0 && (
        <div className="log-body small" ref={box}>
          {log.map((l, i) => (
            <div className="log-line" key={i}>
              <span className="log-text">{l}</span>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

export function Firmware() {
  return (
    <div className="page">
      <PageHeader title="ファームウェア" lead="機体のファームウェアを更新します。" />
      <Notice>
        ビルド済みのファイルは GitHub の Releases（firmware-v*）から入手できます。自分でビルドする手順は firmware/AGENTS.md を参照してください。
      </Notice>
      <OtaCard />
      <UsbCard />
    </div>
  );
}
