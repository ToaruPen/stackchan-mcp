import { useEffect, useMemo, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { api, type LogLine } from "../api";
import { Button } from "./ui";

const MAX = 3000;

function time(ms: number) {
  const d = new Date(ms);
  return d.toLocaleTimeString("ja-JP", { hour12: false });
}

function lineTone(line: LogLine) {
  if (line.stream === "studio") return "log-studio";
  if (/\b(ERROR|CRITICAL|Traceback)\b|Error:/.test(line.text)) return "log-error";
  if (/\bWARNING\b/.test(line.text)) return "log-warn";
  return "";
}

export function GatewayLog({ height = 320 }: { height?: number }) {
  const [lines, setLines] = useState<LogLine[]>([]);
  const [filter, setFilter] = useState("");
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let alive = true;
    api.gatewayLogs().then((initial) => alive && setLines(initial));
    const unlisten = listen<LogLine>("gateway-log", (event) => {
      setLines((prev) => {
        const next = prev.length >= MAX ? prev.slice(prev.length - MAX + 1) : prev.slice();
        next.push(event.payload);
        return next;
      });
    });
    return () => {
      alive = false;
      unlisten.then((fn) => fn());
    };
  }, []);

  const shown = useMemo(() => {
    const q = filter.trim().toLowerCase();
    return q ? lines.filter((l) => l.text.toLowerCase().includes(q)) : lines;
  }, [lines, filter]);

  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [shown, follow]);

  return (
    <div className="log">
      <div className="log-toolbar">
        <input className="input input-sm" placeholder="ログを絞り込む" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <label className="check">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> 末尾を追う
        </label>
        <Button
          variant="ghost"
          onClick={() => navigator.clipboard.writeText(shown.map((l) => `${time(l.ts_ms)} ${l.text}`).join("\n"))}
        >
          コピー
        </Button>
        <Button
          variant="ghost"
          onClick={async () => {
            await api.gatewayClearLogs();
            setLines([]);
          }}
        >
          消去
        </Button>
      </div>
      <div className="log-body" ref={box} style={{ height }}>
        {shown.length === 0 && <div className="log-empty">ログはまだありません</div>}
        {shown.map((l) => (
          <div key={l.seq} className={`log-line ${lineTone(l)}`}>
            <span className="log-time">{time(l.ts_ms)}</span>
            <span className="log-text">{l.text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
