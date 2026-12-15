import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorText, type T3Message, type T3ThreadDetail, type T3ThreadSummary } from "../api";
import { Badge, Button, Notice, PageHeader } from "../components/ui";
import { useAction, useStudio } from "../store";

/**
 * Development chat backed by T3 Code threads (`t3 thread ...`). The agent
 * runs inside T3 Code against the configured project; Studio only starts
 * threads, sends messages and shows the latest replies.
 */

const RESTING = new Set(["idle", "completed", "done", "error", "failed", "stopped", "archived"]);
/** The agent is waiting for an answer in T3 Code: not working, but not finished either. */
const WAITING = new Set(["waiting", "awaiting_input", "needs_input"]);
const isWorking = (status: string) => !RESTING.has(status) && !WAITING.has(status);

function statusTone(status: string): "ok" | "warn" | "off" | "error" {
  if (status === "error" || status === "failed") return "error";
  if (RESTING.has(status)) return "off";
  return "warn";
}

function statusLabel(status: string) {
  const map: Record<string, string> = { idle: "待機", running: "作業中", working: "作業中", waiting: "回答待ち", error: "エラー", failed: "失敗" };
  return map[status] ?? status;
}

function useDeviceContext() {
  const { gateway, http, deviceReady } = useStudio();
  return useCallback(
    async (withLogs: boolean) => {
      const lines = [
        "--- StackChan Studio からの状況 ---",
        `ゲートウェイ: ${gateway.running ? "Studio で稼働中" : http ? "外部で稼働中" : "停止"}`,
        `機体: ${deviceReady ? `接続中${http?.device_id ? `（${http.device_id}）` : ""}` : "未接続"}`,
      ];
      if (withLogs) {
        const logs = await api.gatewayLogs();
        const tail = logs.slice(-40).map((l) => l.text);
        if (tail.length) lines.push("ゲートウェイのログ（直近）:", "```", ...tail, "```");
      }
      return lines.join("\n");
    },
    [gateway.running, http, deviceReady],
  );
}

function MessageBubble({ m }: { m: T3Message }) {
  return (
    <div className={`msg msg-${m.role}`}>
      <div className="msg-role">{m.role === "assistant" ? "エージェント" : m.role === "user" ? "あなた" : "システム"}</div>
      <div className="msg-text">{m.text}</div>
    </div>
  );
}

export function DevChat() {
  const { config } = useStudio();
  const { busy, run } = useAction();
  const [info, setInfo] = useState<{ cli: string | null; project: string | null } | null>(null);
  const [threads, setThreads] = useState<T3ThreadSummary[]>([]);
  const [listError, setListError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<T3ThreadDetail | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [attachStatus, setAttachStatus] = useState(true);
  const [attachLogs, setAttachLogs] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  // The thread currently on screen; late responses for other threads are dropped.
  const selectedRef = useRef<string | null>(null);
  selectedRef.current = selected;
  const deviceContext = useDeviceContext();

  const loadThreads = useCallback(async () => {
    try {
      const list = await api.t3Threads();
      setThreads(list);
      setListError(null);
    } catch (e) {
      setListError(errorText(e));
    }
  }, []);

  const loadDetail = useCallback(async (id: string) => {
    try {
      const d = await api.t3Show(id, 60);
      if (selectedRef.current !== id) return;
      setDetail(d);
      setPending((p) => (p && d.messages.some((m) => m.role === "user" && m.text.startsWith(p.slice(0, 40))) ? null : p));
    } catch (e) {
      if (selectedRef.current !== id) return;
      setDetail(null);
      setListError(errorText(e));
    }
  }, []);

  const reloadInfo = useCallback(async () => {
    setInfo(await api.t3Info());
    await loadThreads();
  }, [loadThreads]);

  useEffect(() => {
    reloadInfo();
  }, [reloadInfo, config?.t3.project, config?.t3.cli_path, config?.launch.checkout_path]);

  useEffect(() => {
    if (selected) loadDetail(selected);
    else setDetail(null);
  }, [selected, loadDetail]);

  // Poll faster while the agent is working.
  const status = detail?.thread.status ?? "";
  useEffect(() => {
    if (!selected) return;
    const busyNow = isWorking(status) || pending !== null;
    const t = window.setInterval(() => loadDetail(selected), busyNow ? 3000 : 20000);
    return () => window.clearInterval(t);
  }, [selected, status, pending, loadDetail]);

  useEffect(() => {
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  }, [detail?.messages.length, pending]);

  const send = async () => {
    const text = draft.trim();
    if (!text) return;
    const context = attachStatus ? `\n\n${await deviceContext(attachLogs)}` : "";
    const message = `${text}${context}`;
    setPending(text);
    setDraft("");
    const ok = await run("send", async () => {
      if (selected) {
        await api.t3Send(selected, message);
        await loadDetail(selected);
      } else {
        const started = await api.t3Start(message);
        await loadThreads();
        setSelected(started.threadId);
      }
      return true;
    });
    if (!ok) {
      // Nothing reached T3 Code: give the text back so it can be resent.
      setPending(null);
      setDraft(text);
    } else if (!selected) {
      setPending(null);
    }
  };

  const projectMissing = listError?.includes("No T3 Code project matches");

  return (
    <div className="page page-wide page-fill">
      <PageHeader
        title="開発チャット"
        lead={
          <>
            T3 Code のエージェントに、このリポジトリの開発を頼みます。プロジェクト: <code>{info?.project ?? "未設定"}</code>
          </>
        }
        actions={
          <>
            <Button busy={busy === "open"} disabled={!info?.cli} onClick={() => run("open", () => api.t3OpenApp())}>
              T3 Code で開く
            </Button>
            <Button busy={busy === "reload"} onClick={() => run("reload", async () => { await reloadInfo(); if (selected) await loadDetail(selected); })}>
              更新
            </Button>
          </>
        }
      />

      {info && !info.cli && <Notice tone="warn">t3 コマンドが見つかりません。T3 Code を一度起動すると、~/.t3/bin に入ります。</Notice>}
      {projectMissing ? (
        <Notice tone="warn">
          このフォルダはまだ T3 Code のプロジェクトではありません。
          <Button variant="primary" busy={busy === "add"} onClick={() => run("add", async () => { await api.t3ProjectAdd(); await loadThreads(); }, "T3 Code にプロジェクトを追加しました")}>
            プロジェクトに追加
          </Button>
        </Notice>
      ) : (
        listError && <Notice tone="error">{listError}</Notice>
      )}

      <div className="chat">
        <aside className="chat-threads">
          <Button
            variant={selected === null ? "primary" : "secondary"}
            onClick={() => {
              setSelected(null);
              setPending(null);
            }}
          >
            ＋ 新しい会話
          </Button>
          <ul>
            {threads.map((t) => (
              <li key={t.threadId}>
                <button className={t.threadId === selected ? "active" : ""} onClick={() => { setSelected(t.threadId); setPending(null); }}>
                  <span className="thread-title">{t.title}</span>
                  <Badge tone={statusTone(t.status)}>{statusLabel(t.status)}</Badge>
                </button>
              </li>
            ))}
          </ul>
        </aside>

        <section className="chat-main">
          {detail && (
            <div className="chat-head">
              <strong>{detail.thread.title}</strong>
              <Badge tone={statusTone(detail.thread.status)}>{statusLabel(detail.thread.status)}</Badge>
              {detail.thread.model && <span className="muted">{`${detail.thread.providerInstanceId ?? ""}/${detail.thread.model}`}</span>}
              {detail.thread.branch && <code>{detail.thread.branch}</code>}
            </div>
          )}
          {detail?.thread.pendingRequestCount ? (
            <Notice tone="warn">エージェントが {detail.thread.pendingRequestCount} 件の確認を待っています。T3 Code の画面で答えてください。</Notice>
          ) : null}
          {detail?.error && <Notice tone="error">{detail.error}</Notice>}

          <div className="chat-log" ref={scroller}>
            {!selected && !pending && (
              <div className="chat-empty">
                <p>メッセージを送ると、T3 Code に新しいスレッドを作って作業を始めます。</p>
                <p className="muted">例: 「機体設定画面に LED の明るさを足して」「ゲートウェイのログに出ている WARNING を調べて」</p>
              </div>
            )}
            {detail?.messages.map((m, i) => <MessageBubble key={`${m.runId ?? "x"}-${i}`} m={m} />)}
            {pending && <MessageBubble m={{ role: "user", runId: null, text: pending }} />}
            {(pending || (detail && isWorking(detail.thread.status))) && <div className="typing">エージェントが作業中…</div>}
          </div>

          <div className="composer">
            <textarea
              className="input"
              rows={3}
              placeholder={selected ? "このスレッドに続けて送る（Ctrl+Enter）" : "新しい会話を始める（Ctrl+Enter）"}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  send();
                }
              }}
            />
            <div className="composer-bar">
              <label className="check">
                <input type="checkbox" checked={attachStatus} onChange={(e) => setAttachStatus(e.target.checked)} /> 機体とゲートウェイの状況を添える
              </label>
              <label className="check">
                <input type="checkbox" checked={attachLogs} disabled={!attachStatus} onChange={(e) => setAttachLogs(e.target.checked)} /> 直近のログも添える
              </label>
              <Button variant="primary" busy={busy === "send"} disabled={!draft.trim() || !info?.cli} onClick={send}>
                送信
              </Button>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
