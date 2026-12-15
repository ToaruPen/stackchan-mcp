import { useState } from "react";
import { api, callChecked, resultError, type ToolResult } from "../api";
import { ResultView } from "../components/ResultView";
import { Button, Card, Field, JsonView, PageHeader, RequireDevice } from "../components/ui";
import { useAction } from "../store";

const FACES: { id: string; label: string }[] = [
  { id: "idle", label: "ふつう" },
  { id: "happy", label: "うれしい" },
  { id: "thinking", label: "考え中" },
  { id: "sad", label: "かなしい" },
  { id: "surprised", label: "びっくり" },
  { id: "embarrassed", label: "てれ" },
  { id: "off", label: "隠す" },
];

const VOICES = ["", "voicevox", "irodori", "edge-tts", "elevenlabs", "fish-audio"];

function hexToRgb(hex: string) {
  const n = parseInt(hex.slice(1), 16);
  return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
}

function HeadCard() {
  const { busy, run } = useAction();
  const [yaw, setYaw] = useState(0);
  const [pitch, setPitch] = useState(45);
  const [speed, setSpeed] = useState("mid");
  const move = (y: number, p: number) => run("move", () => callChecked("move_head", { yaw: y, pitch: p, speed }));
  return (
    <Card title="首">
      <Field label={`左右（yaw） ${yaw}°`}>
        <input type="range" min={-90} max={90} value={yaw} onChange={(e) => setYaw(Number(e.target.value))} />
      </Field>
      <Field label={`上下（pitch） ${pitch}°`} hint="5〜85°（M5Stack 推奨の範囲）">
        <input type="range" min={5} max={85} value={pitch} onChange={(e) => setPitch(Number(e.target.value))} />
      </Field>
      <div className="row">
        <select className="input input-auto" value={speed} onChange={(e) => setSpeed(e.target.value)}>
          <option value="low">ゆっくり</option>
          <option value="mid">ふつう</option>
          <option value="high">はやい</option>
        </select>
        <Button variant="primary" busy={busy === "move"} onClick={() => move(yaw, pitch)}>
          動かす
        </Button>
        <Button
          onClick={() => {
            setYaw(0);
            setPitch(45);
            move(0, 45);
          }}
        >
          正面に戻す
        </Button>
        <Button
          busy={busy === "read"}
          onClick={() =>
            run("read", async () => {
              const angles = (await callChecked("get_head_angles")) as Record<string, number> | null;
              // The firmware can report pitch up to 88; move_head accepts 5..85.
              const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, Math.round(v)));
              if (angles && typeof angles.yaw === "number") setYaw(clamp(angles.yaw, -90, 90));
              if (angles && typeof angles.pitch === "number") setPitch(clamp(angles.pitch, 5, 85));
            })
          }
        >
          今の角度を読む
        </Button>
      </div>
    </Card>
  );
}

function FaceCard() {
  const { busy, run } = useAction();
  return (
    <Card title="表情">
      <div className="chip-grid">
        {FACES.map((f) => (
          <Button key={f.id} busy={busy === f.id} onClick={() => run(f.id, () => callChecked("set_avatar", { face: f.id }))}>
            {f.label}
          </Button>
        ))}
      </div>
      <div className="row">
        <Button onClick={() => run("blink-on", () => callChecked("set_blink", { enabled: true }))}>瞬きオン</Button>
        <Button onClick={() => run("blink-off", () => callChecked("set_blink", { enabled: false }))}>瞬きオフ</Button>
      </div>
    </Card>
  );
}

function LedCard() {
  const { busy, run } = useAction();
  const [color, setColor] = useState("#ff8040");
  return (
    <Card title="LED（ベースの 12 個）">
      <div className="row">
        <input className="color" type="color" value={color} onChange={(e) => setColor(e.target.value)} aria-label="LED の色" />
        <Button variant="primary" busy={busy === "set"} onClick={() => run("set", () => callChecked("set_all_leds", hexToRgb(color)))}>
          全部この色に
        </Button>
        <Button busy={busy === "clear"} onClick={() => run("clear", () => callChecked("clear_leds"))}>
          消す
        </Button>
      </div>
    </Card>
  );
}

function SayCard() {
  const { busy, run } = useAction();
  const [text, setText] = useState("こんにちは、スタックチャンだよ。");
  const [voice, setVoice] = useState("");
  const [speaker, setSpeaker] = useState("");
  return (
    <Card title="しゃべる（say）">
      <Field label="セリフ" hint="対応する絵文字を入れると、その場で表情も変わります。">
        <textarea className="input" rows={2} value={text} onChange={(e) => setText(e.target.value)} />
      </Field>
      <div className="row">
        <select className="input input-auto" value={voice} onChange={(e) => setVoice(e.target.value)} aria-label="エンジン">
          {VOICES.map((v) => (
            <option key={v} value={v}>
              {v || "既定のエンジン"}
            </option>
          ))}
        </select>
        <input className="input input-num" placeholder="話者 ID" value={speaker} onChange={(e) => setSpeaker(e.target.value.replace(/\D/g, ""))} />
        <Button
          variant="primary"
          disabled={!text.trim()}
          busy={busy === "say"}
          onClick={() =>
            run("say", () =>
              callChecked(
                "say",
                {
                  text,
                  ...(voice ? { voice } : {}),
                  ...(speaker ? { speaker_id: Number(speaker) } : {}),
                },
                120,
              ),
            )
          }
        >
          しゃべらせる
        </Button>
      </div>
    </Card>
  );
}

function SenseCard() {
  const { busy, run } = useAction();
  const [photo, setPhoto] = useState<ToolResult | null>(null);
  const [touch, setTouch] = useState<unknown>(null);
  return (
    <Card title="カメラとタッチ">
      <div className="row">
        <Button
          variant="primary"
          busy={busy === "photo"}
          onClick={() =>
            run("photo", async () => {
              const result = await api.callTool("take_photo", { question: "Studio からのテスト撮影" }, 60);
              const err = resultError(result);
              if (err) throw new Error(err);
              setPhoto(result);
            })
          }
        >
          撮影する
        </Button>
        <Button busy={busy === "touch"} onClick={() => run("touch", async () => setTouch(await callChecked("get_touch_state")))}>
          タッチ状態を読む
        </Button>
      </div>
      {photo && <ResultView result={photo} />}
      {touch !== null && <JsonView value={touch} />}
    </Card>
  );
}

export function Playground() {
  return (
    <div className="page">
      <PageHeader title="動作テスト" lead="首・表情・LED・声・カメラをその場で試します。" />
      <RequireDevice>
        <div className="grid-2">
          <HeadCard />
          <FaceCard />
          <SayCard />
          <LedCard />
          <SenseCard />
        </div>
      </RequireDevice>
    </div>
  );
}
