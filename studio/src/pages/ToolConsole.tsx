import { useEffect, useMemo, useState } from "react";
import { api, type ToolInfo, type ToolResult } from "../api";
import { ResultView } from "../components/ResultView";
import { buildArguments, SchemaForm, useSchemaForm } from "../components/SchemaForm";
import { Button, Card, JsonView, Notice, PageHeader } from "../components/ui";
import { useAction, useStudio } from "../store";

/** Long-running tools get a longer HTTP timeout. */
const SLOW_TOOLS: Record<string, number> = { upgrade_firmware: 660, say: 180, listen: 180, beat_clip_save: 120 };

export function ToolConsole() {
  const { http } = useStudio();
  const { busy, run } = useAction();
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [result, setResult] = useState<ToolResult | null>(null);
  const [lastArgs, setLastArgs] = useState<Record<string, unknown> | null>(null);

  const load = () =>
    run("list", async () => {
      const list = await api.listTools();
      list.sort((a, b) => a.name.localeCompare(b.name));
      setTools(list);
    });

  useEffect(() => {
    if (http && tools.length === 0) load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [http]);

  const tool = tools.find((t) => t.name === selected);
  const [state, setState] = useSchemaForm(tool?.inputSchema);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? tools.filter((t) => t.name.toLowerCase().includes(q) || (t.description ?? "").toLowerCase().includes(q)) : tools;
  }, [tools, query]);

  const call = () => {
    if (!tool) return;
    const { args, errors } = buildArguments(tool.inputSchema, state);
    setErrors(errors);
    if (Object.keys(errors).length > 0) return;
    setLastArgs(args);
    run("call", async () => setResult(await api.callTool(tool.name, args, SLOW_TOOLS[tool.name])));
  };

  return (
    <div className="page page-wide">
      <PageHeader
        title="ツール"
        lead="ゲートウェイが公開している MCP ツールを、入力フォームから直接呼びます。"
        actions={
          <Button busy={busy === "list"} disabled={!http} onClick={load}>
            一覧を更新
          </Button>
        }
      />
      {!http && <Notice tone="warn">ゲートウェイが動いていないので、ツールの一覧を取れません。</Notice>}
      <div className="split">
        <aside className="tool-list">
          <input className="input" placeholder={`${tools.length} 個のツールを検索`} value={query} onChange={(e) => setQuery(e.target.value)} />
          <ul>
            {filtered.map((t) => (
              <li key={t.name}>
                <button
                  className={t.name === selected ? "active" : ""}
                  onClick={() => {
                    setSelected(t.name);
                    setResult(null);
                    setErrors({});
                  }}
                >
                  {t.name}
                </button>
              </li>
            ))}
          </ul>
        </aside>
        <div className="tool-detail">
          {!tool ? (
            <p className="muted">左からツールを選んでください。</p>
          ) : (
            <>
              <Card title={<code>{tool.name}</code>}>
                {tool.description && <p className="tool-desc">{tool.description}</p>}
                <SchemaForm schema={tool.inputSchema} state={state} onChange={setState} errors={errors} />
                <div className="row">
                  <Button variant="primary" busy={busy === "call"} onClick={call}>
                    実行
                  </Button>
                </div>
              </Card>
              {result && (
                <Card title={result.isError ? "結果（エラー）" : "結果"}>
                  {lastArgs && (
                    <details className="details">
                      <summary>送った引数</summary>
                      <JsonView value={lastArgs} />
                    </details>
                  )}
                  <ResultView result={result} />
                </Card>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
