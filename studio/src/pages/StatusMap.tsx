import { useCallback, useEffect, useMemo, useState } from "react";
import { api, errorText, resultPayload, type T3ThreadSummary, type ToolInfo } from "../api";
import { Badge, Button, JsonView, PageHeader } from "../components/ui";
import { useStudio } from "../store";
import { requestTool } from "./ToolConsole";

/**
 * 全体マップ: a tree built at runtime from what the system reports, not from a
 * fixed list of features.
 *
 * Sources (all live):
 * - Studio's gateway process state and settings (env keys, extras)
 * - the gateway's /status and its MCP tools/list
 * - list_devices, and per connected device get_status (the firmware's own
 *   dotted tool names, e.g. self.robot.set_head_angles) and get_device_info
 * - T3 Code (t3 CLI, project threads)
 *
 * Nothing about which features exist is hard-coded here: adding a tool to the
 * gateway or the firmware makes it appear in the map.
 */

type Status = "ok" | "warn" | "off" | "neutral";

interface MapNode {
  id: string;
  label: string;
  /** Short value shown under the label. */
  value?: string;
  status: Status;
  /** Shown in the side panel. */
  detail?: unknown;
  description?: string;
  /** Gateway MCP tool name, when the node is a callable tool. */
  tool?: string;
  children?: MapNode[];
}

interface Snapshot {
  tools: ToolInfo[] | null;
  toolsError: string | null;
  devices: DeviceSnap[];
  t3: { cli: string | null; project: string | null } | null;
  threads: T3ThreadSummary[] | null;
  threadsError: string | null;
  dotenvKeys: string[];
  fetchedAt: number;
}

interface DeviceSnap {
  id: string;
  isDefault: boolean;
  status: Record<string, unknown> | null;
  info: unknown;
}

const SECRET = /TOKEN|KEY|SECRET|PASSWORD/i;

function payload(result: Awaited<ReturnType<typeof api.callTool>>): unknown {
  return resultPayload(result);
}

async function collect(deviceReady: boolean, gatewayUp: boolean): Promise<Snapshot> {
  const snap: Snapshot = {
    tools: null,
    toolsError: null,
    devices: [],
    t3: null,
    threads: null,
    threadsError: null,
    dotenvKeys: [],
    fetchedAt: Date.now(),
  };
  const jobs: Promise<unknown>[] = [];

  if (gatewayUp) {
    jobs.push(
      api
        .listTools()
        .then((t) => (snap.tools = [...t].sort((a, b) => a.name.localeCompare(b.name))))
        .catch((e) => (snap.toolsError = errorText(e))),
    );
    jobs.push(
      (async () => {
        const list = payload(await api.callTool("list_devices", {})) as { devices?: { device_id: string; is_default?: boolean }[] } | null;
        const devices = list?.devices ?? [];
        snap.devices = await Promise.all(
          devices.map(async (d) => {
            const args = { device_id: d.device_id };
            // get_status takes no device_id and describes the default device.
            const [status, info] = await Promise.all([
              d.is_default ? api.callTool("get_status", {}).then(payload).catch(() => null) : Promise.resolve(null),
              deviceReady ? api.callTool("get_device_info", args).then(payload).catch(() => null) : Promise.resolve(null),
            ]);
            return {
              id: d.device_id,
              isDefault: !!d.is_default,
              status: status && typeof status === "object" ? (status as Record<string, unknown>) : null,
              info,
            };
          }),
        );
      })().catch(() => undefined),
    );
  }

  jobs.push(
    (async () => {
      snap.t3 = await api.t3Info().catch(() => null);
      if (snap.t3?.cli) {
        await api
          .t3Threads()
          .then((t) => (snap.threads = t))
          .catch((e) => (snap.threadsError = errorText(e)));
      }
    })(),
  );
  jobs.push(
    api
      .gatewayDotenvInfo()
      .then((d) => (snap.dotenvKeys = d.keys))
      .catch(() => undefined),
  );
  await Promise.all(jobs);
  return snap;
}

/** Turn any JSON value into nodes, one per key (objects) or index (arrays). */
function jsonNodes(prefix: string, value: unknown): MapNode[] {
  if (value === null || typeof value !== "object") return [];
  const entries = Array.isArray(value) ? value.map((v, i) => [String(i), v] as const) : Object.entries(value as Record<string, unknown>);
  return entries.map(([key, v]) => {
    const id = `${prefix}.${key}`;
    if (v !== null && typeof v === "object") {
      return { id, label: key, status: "neutral" as Status, detail: v, children: jsonNodes(id, v) };
    }
    return { id, label: key, value: String(v), status: "neutral" as Status, detail: v };
  });
}

/** Build a tree from dotted names: self.robot.set_head_angles → self › robot › set_head_angles. */
function dottedTree(prefix: string, names: string[]): MapNode[] {
  interface Branch {
    children: Map<string, Branch>;
    leaf: boolean;
  }
  const root: Branch = { children: new Map(), leaf: false };
  for (const name of names) {
    let cur = root;
    for (const part of name.split(".")) {
      if (!cur.children.has(part)) cur.children.set(part, { children: new Map(), leaf: false });
      cur = cur.children.get(part)!;
    }
    cur.leaf = true;
  }
  const toNodes = (branch: Branch, path: string): MapNode[] =>
    [...branch.children.entries()]
      .sort(([a, ba], [b, bb]) => Number(ba.children.size === 0) - Number(bb.children.size === 0) || a.localeCompare(b))
      .map(([part, child]) => {
        const id = `${path}.${part}`;
        const kids = toNodes(child, id);
        return {
          id,
          label: part,
          value: kids.length ? `${countLeaves(kids)} 個` : undefined,
          status: "neutral" as Status,
          children: kids.length ? kids : undefined,
        };
      });
  return toNodes(root, prefix);
}

function countLeaves(nodes: MapNode[]): number {
  return nodes.reduce((n, c) => n + (c.children?.length ? countLeaves(c.children) : 1), 0);
}

const tokens = (text: string) =>
  text
    .toLowerCase()
    .split(/[._]/)
    .filter((w) => w.length > 0 && w !== "self")
    // leds ↔ led, angles ↔ angle
    .map((w) => (w.length > 3 && w.endsWith("s") && !w.endsWith("ss") ? w.slice(0, -1) : w));

/** Component a device tool belongs to: self.robot.set_head_angles → robot. */
function deviceComponent(deviceTool: string): string {
  const parts = deviceTool.split(".");
  return parts.length >= 3 ? parts[1] : parts[0];
}

/**
 * Group the gateway's tools by the robot part they drive. Each gateway tool is
 * matched to the device tool whose name shares the most words with it
 * (set_volume ↔ self.audio_speaker.set_volume), using the tool list the
 * connected robot itself reports. Tools with no counterpart are the gateway's
 * own features (speech, beat mode, ...). Without a robot, tools are grouped by
 * their leading word instead.
 */
function groupTools(tools: ToolInfo[], deviceTools: string[]): MapNode[] {
  const own = "ゲートウェイ独自";
  const other = "その他";
  const groups = new Map<string, { tool: ToolInfo; match?: string }[]>();
  const add = (key: string, tool: ToolInfo, match?: string) => {
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push({ tool, match });
  };

  if (deviceTools.length) {
    const candidates = deviceTools.map((name) => ({ name, words: new Set(tokens(name)) }));
    for (const t of tools) {
      const words = tokens(t.name);
      let best: { name: string; score: number; extra: number } | null = null;
      for (const c of candidates) {
        const hit = words.filter((w) => c.words.has(w)).length;
        const score = words.length ? hit / words.length : 0;
        const extra = c.words.size - hit;
        if (!best || score > best.score || (score === best.score && extra < best.extra)) best = { name: c.name, score, extra };
      }
      if (best && best.score >= 0.6) add(deviceComponent(best.name), t, best.name);
      else add(own, t);
    }
  } else {
    const first = (name: string) => tokens(name)[0] ?? name;
    const count = new Map<string, number>();
    for (const t of tools) count.set(first(t.name), (count.get(first(t.name)) ?? 0) + 1);
    for (const t of tools) add((count.get(first(t.name)) ?? 0) >= 2 ? first(t.name) : other, t);
  }

  const rank = (k: string) => (k === own ? 2 : k === other ? 3 : 1);
  return [...groups.entries()]
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([key, list]) => ({
      id: `gw.tools.${key}`,
      label: key,
      value: `${list.length} 個`,
      status: "neutral" as Status,
      description: key === own ? "ロボットの機能に対応しない、ゲートウェイ側で動く機能です（音声合成・ビート検出など）。" : undefined,
      children: list.map(({ tool, match }) => ({
        id: `gw.tool.${tool.name}`,
        label: tool.name,
        value: match ? `→ ${match}` : undefined,
        status: "neutral" as Status,
        description: tool.description,
        detail: tool.inputSchema,
        tool: tool.name,
      })),
    }));
}

function buildTree(ctx: ReturnType<typeof useStudio>, snap: Snapshot | null): MapNode {
  const { gateway, http, deviceReady, config } = ctx;
  const gatewayUp = !!http;

  const envKeys = new Set<string>([
    ...Object.entries(config?.env ?? {})
      .filter(([, v]) => v.trim() !== "")
      .map(([k]) => k),
    ...(snap?.dotenvKeys ?? []),
  ]);
  const envNode: MapNode = {
    id: "gw.env",
    label: "環境変数",
    value: `${envKeys.size} 件`,
    status: "neutral",
    children: [...envKeys].sort().map((k) => {
      const v = config?.env[k]?.trim();
      return {
        id: `gw.env.${k}`,
        label: k,
        value: v ? (SECRET.test(k) ? "設定済み（非表示）" : v) : "gateway/.env",
        status: "neutral" as Status,
      };
    }),
  };

  const extras = config?.launch.extras ?? [];
  const gatewayChildren: MapNode[] = [
    {
      id: "gw.clients",
      label: "MCP クライアント",
      value: gatewayUp ? `${http?.connected_clients ?? 0} 件` : "—",
      status: gatewayUp ? "ok" : "off",
      detail: http ? { queue: `${http.queue_depth}/${http.queue_capacity}`, owner_id: http.owner_id } : undefined,
    },
    envNode,
    {
      id: "gw.extras",
      label: "extras",
      value: extras.length ? `${extras.length} 件` : "なし",
      status: "neutral",
      children: extras.map((e) => ({ id: `gw.extras.${e}`, label: e, status: "neutral" as Status })),
    },
  ];
  if (snap?.tools) {
    gatewayChildren.push({
      id: "gw.tools",
      label: "MCP ツール",
      value: `${snap.tools.length} 個`,
      status: "ok",
      children: groupTools(
        snap.tools,
        (snap.devices.find((d) => d.isDefault)?.status?.tools as unknown[] | undefined)?.filter((t): t is string => typeof t === "string") ?? [],
      ),
    });
  } else if (snap?.toolsError) {
    gatewayChildren.push({ id: "gw.tools", label: "MCP ツール", value: "取得できません", status: "warn", description: snap.toolsError });
  }

  const gatewayNode: MapNode = {
    id: "gw",
    label: "ゲートウェイ",
    value: gatewayUp ? (gateway.running ? "稼働中" : "外部で稼働中") : gateway.running ? "起動中…" : "停止",
    status: gatewayUp ? "ok" : gateway.running ? "warn" : "off",
    detail: gateway.info ?? gateway.last_exit ?? undefined,
    children: gatewayChildren,
  };

  const deviceNodes: MapNode[] = (snap?.devices ?? []).map((d) => {
    const toolNames = Array.isArray(d.status?.tools) ? (d.status!.tools as unknown[]).filter((t): t is string => typeof t === "string") : [];
    const ready = d.status?.initialized === true;
    const children: MapNode[] = [];
    if (d.info && typeof d.info === "object") {
      children.push({ id: `dev.${d.id}.info`, label: "状態", status: "neutral", detail: d.info, children: jsonNodes(`dev.${d.id}.info`, d.info) });
    }
    if (toolNames.length) {
      children.push({
        id: `dev.${d.id}.tools`,
        label: "デバイスツール",
        value: `${toolNames.length} 個`,
        status: "neutral",
        children: dottedTree(`dev.${d.id}.tools`, toolNames),
      });
    }
    return {
      id: `dev.${d.id}`,
      label: `機体 ${d.id}`,
      value: `${ready ? "接続中" : "初期化中"}${d.isDefault ? "・既定" : ""}`,
      status: ready ? "ok" : "warn",
      detail: d.status ? { ...d.status, tools: `${toolNames.length} 個` } : undefined,
      children,
    };
  });
  const devicesNode: MapNode = {
    id: "dev",
    label: "機体",
    value: deviceNodes.length ? `${deviceNodes.length} 台接続` : gatewayUp ? "接続待ち" : "—",
    status: deviceNodes.length ? "ok" : gatewayUp ? "warn" : "off",
    children: deviceNodes,
  };

  const t3 = snap?.t3;
  const t3Node: MapNode = {
    id: "t3",
    label: "開発チャット（T3 Code）",
    value: !t3?.cli ? "t3 なし" : snap?.threads ? `スレッド ${snap.threads.length} 件` : snap?.threadsError ? "プロジェクト未登録" : "確認中",
    status: !t3?.cli ? "off" : snap?.threads ? "ok" : "warn",
    detail: { cli: t3?.cli ?? null, project: t3?.project ?? null, error: snap?.threadsError ?? null },
    children: (snap?.threads ?? []).map((th) => ({
      id: `t3.${th.threadId}`,
      label: th.title,
      value: th.status,
      status: "neutral" as Status,
      detail: th,
    })),
  };

  const statuses = [gatewayNode.status, devicesNode.status];
  const overall: Status = statuses.every((s) => s === "ok") ? "ok" : statuses.every((s) => s === "off") ? "off" : "warn";
  return {
    id: "root",
    label: "StackChan",
    value: deviceReady ? "機体と接続中" : gatewayUp ? "機体待ち" : "ゲートウェイ停止",
    status: overall,
    children: [gatewayNode, devicesNode, t3Node],
  };
}

// --- layout -------------------------------------------------------------------

const NODE_W = 210;
const NODE_H = 46;
const COL_GAP = 56;
const ROW_GAP = 10;

interface Placed {
  node: MapNode;
  x: number;
  y: number;
  parent?: Placed;
  hasChildren: boolean;
  expanded: boolean;
}

function layout(root: MapNode, expanded: Set<string>): { placed: Placed[]; width: number; height: number } {
  const placed: Placed[] = [];
  let row = 0;
  const visit = (node: MapNode, depth: number, parent?: Placed): Placed => {
    const hasChildren = !!node.children?.length;
    const isOpen = hasChildren && expanded.has(node.id);
    const self: Placed = { node, x: depth * (NODE_W + COL_GAP), y: 0, parent, hasChildren, expanded: isOpen };
    placed.push(self);
    const kids = isOpen ? node.children!.map((c) => visit(c, depth + 1, self)) : [];
    if (kids.length === 0) {
      self.y = row * (NODE_H + ROW_GAP);
      row++;
    } else {
      self.y = (kids[0].y + kids[kids.length - 1].y) / 2;
    }
    return self;
  };
  visit(root, 0);
  return {
    placed,
    width: Math.max(...placed.map((p) => p.x)) + NODE_W,
    height: Math.max(...placed.map((p) => p.y)) + NODE_H,
  };
}

function findNode(node: MapNode, id: string): MapNode | null {
  if (node.id === id) return node;
  for (const c of node.children ?? []) {
    const f = findNode(c, id);
    if (f) return f;
  }
  return null;
}

function truncate(text: string, max: number) {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

const STATUS_LABEL: Record<Status, string> = { ok: "正常", warn: "要確認", off: "停止", neutral: "" };

export function StatusMap({ go }: { go: (page: string) => void }) {
  const ctx = useStudio();
  const { deviceReady, http } = ctx;
  const gatewayUp = !!http;
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(new Set(["root", "gw", "dev", "t3"]));
  const [selectedId, setSelectedId] = useState("root");

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      setSnap(await collect(deviceReady, gatewayUp));
    } finally {
      setLoading(false);
    }
  }, [deviceReady, gatewayUp]);

  // Rebuild whenever the gateway or device comes or goes, and every 15 s.
  useEffect(() => {
    refresh();
    const t = window.setInterval(refresh, 15000);
    return () => window.clearInterval(t);
  }, [refresh]);

  const tree = useMemo(() => buildTree(ctx, snap), [ctx, snap]);

  // Newly connected devices open one level so their parts are visible.
  useEffect(() => {
    const devs = tree.children?.find((c) => c.id === "dev")?.children ?? [];
    if (devs.some((d) => !expanded.has(d.id))) {
      setExpanded((e) => {
        const next = new Set(e);
        devs.forEach((d) => next.add(d.id));
        return next;
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tree]);

  const { placed, width, height } = useMemo(() => layout(tree, expanded), [tree, expanded]);
  const selected = findNode(tree, selectedId) ?? tree;

  const toggle = (id: string) =>
    setExpanded((e) => {
      const next = new Set(e);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const expandAll = (open: boolean) => {
    if (!open) {
      setExpanded(new Set(["root"]));
      return;
    }
    const all = new Set<string>();
    const walk = (n: MapNode) => {
      if (n.children?.length) {
        all.add(n.id);
        n.children.forEach(walk);
      }
    };
    walk(tree);
    setExpanded(all);
  };

  return (
    <div className="page page-wide">
      <PageHeader
        title="全体マップ"
        lead="ゲートウェイ・機体・開発チャットが今どうなっているかを、実際に返ってきた情報から組み立てて表示します。項目を押すと開閉し、右に詳細が出ます。"
        actions={
          <>
            <Button variant="ghost" onClick={() => expandAll(true)}>
              すべて開く
            </Button>
            <Button variant="ghost" onClick={() => expandAll(false)}>
              すべて閉じる
            </Button>
            <Button busy={loading} onClick={refresh}>
              更新
            </Button>
          </>
        }
      />

      <div className="map-layout">
        <div className="map-canvas">
          <svg viewBox={`-4 -4 ${width + 8} ${height + 8}`} width={width + 8} height={height + 8} role="tree" aria-label="全体マップ">
            {placed
              .filter((p) => p.parent)
              .map((p) => {
                const from = p.parent!;
                const x1 = from.x + NODE_W;
                const y1 = from.y + NODE_H / 2;
                const x2 = p.x;
                const y2 = p.y + NODE_H / 2;
                const mid = (x1 + x2) / 2;
                return <path key={`e-${p.node.id}`} d={`M${x1} ${y1} C${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`} className={`map-edge map-edge-${p.node.status}`} />;
              })}
            {placed.map((p) => (
              <g
                key={p.node.id}
                transform={`translate(${p.x} ${p.y})`}
                className={`map-node map-${p.node.status} ${p.node.id === selected.id ? "is-selected" : ""}`}
                role="treeitem"
                aria-expanded={p.hasChildren ? p.expanded : undefined}
                aria-selected={p.node.id === selected.id}
                tabIndex={0}
                onClick={() => {
                  setSelectedId(p.node.id);
                  if (p.hasChildren) toggle(p.node.id);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    setSelectedId(p.node.id);
                    if (p.hasChildren) toggle(p.node.id);
                  }
                }}
              >
                <title>{p.node.label}</title>
                <rect width={NODE_W} height={NODE_H} rx={9} className="map-box" />
                <rect width={5} height={NODE_H} rx={2.5} className="map-bar" />
                <text x={14} y={19} className="map-label">
                  {truncate(p.node.label, 24)}
                </text>
                {(p.node.value || STATUS_LABEL[p.node.status]) && (
                  <text x={14} y={36} className="map-value">
                    {truncate(p.node.value ?? STATUS_LABEL[p.node.status], 28)}
                  </text>
                )}
                {p.hasChildren && (
                  <text x={NODE_W - 16} y={28} className="map-caret" textAnchor="middle">
                    {p.expanded ? "−" : `+${p.node.children!.length}`}
                  </text>
                )}
              </g>
            ))}
          </svg>
        </div>

        <aside className="map-detail" aria-live="polite">
          <div className="map-detail-head">
            <h2>{selected.label}</h2>
            {selected.status !== "neutral" && (
              <Badge tone={selected.status === "ok" ? "ok" : selected.status === "warn" ? "warn" : "off"}>{STATUS_LABEL[selected.status]}</Badge>
            )}
          </div>
          {selected.value && <p className="map-detail-value">{selected.value}</p>}
          {selected.description && <p className="tool-desc">{selected.description}</p>}
          {selected.children?.length ? <p className="muted">{selected.children.length} 項目</p> : null}
          {selected.tool && (
            <Button
              variant="primary"
              onClick={() => {
                requestTool(selected.tool!);
                go("tools");
              }}
            >
              ツール画面で開く
            </Button>
          )}
          {selected.detail !== undefined && selected.detail !== null && <JsonView value={selected.detail} />}
          {snap && <p className="hint">取得: {new Date(snap.fetchedAt).toLocaleTimeString("ja-JP", { hour12: false })}</p>}
        </aside>
      </div>
    </div>
  );
}
