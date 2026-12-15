import { useState, type ReactNode } from "react";
import { Toasts } from "./components/ui";
import { Dashboard } from "./pages/Dashboard";
import { DevChat } from "./pages/DevChat";
import { DeviceSettings } from "./pages/DeviceSettings";
import { Firmware } from "./pages/Firmware";
import { GatewaySettings } from "./pages/GatewaySettings";
import { Playground } from "./pages/Playground";
import { StatusMap } from "./pages/StatusMap";
import { ToolConsole } from "./pages/ToolConsole";
import { UserDefaults } from "./pages/UserDefaults";
import { StudioProvider, useStudio } from "./store";

type PageId = "home" | "map" | "chat" | "play" | "device" | "tools" | "firmware" | "gateway" | "defaults";

const NAV: { id: PageId; label: string; group: string }[] = [
  { id: "home", label: "ホーム", group: "" },
  { id: "map", label: "全体マップ", group: "" },
  { id: "chat", label: "開発チャット", group: "" },
  { id: "play", label: "動作テスト", group: "機体" },
  { id: "device", label: "機体設定", group: "機体" },
  { id: "tools", label: "ツール", group: "機体" },
  { id: "firmware", label: "ファームウェア", group: "機体" },
  { id: "gateway", label: "ゲートウェイ設定", group: "設定" },
  { id: "defaults", label: "ツールの既定値", group: "設定" },
];

function StatusDot() {
  const { gateway, http, deviceReady } = useStudio();
  const tone = deviceReady ? "ok" : http ? "warn" : gateway.running ? "warn" : "off";
  const label = deviceReady ? "機体と接続中" : http ? "機体を待っています" : gateway.running ? "ゲートウェイ起動中" : "ゲートウェイ停止";
  return (
    <div className={`status-dot status-${tone}`}>
      <span aria-hidden />
      {label}
    </div>
  );
}

function Shell() {
  const [page, setPageRaw] = useState<PageId>("home");
  // Keep visited pages mounted so chat threads, logs and forms survive navigation.
  const [visited, setVisited] = useState<Set<PageId>>(new Set(["home"]));
  const setPage = (p: PageId) => {
    setPageRaw(p);
    setVisited((v) => (v.has(p) ? v : new Set(v).add(p)));
  };
  const go = (p: string) => setPage(p as PageId);
  const pages: Record<PageId, ReactNode> = {
    home: <Dashboard go={go} />,
    map: <StatusMap go={go} />,
    chat: <DevChat />,
    play: <Playground />,
    device: <DeviceSettings />,
    tools: <ToolConsole />,
    firmware: <Firmware />,
    gateway: <GatewaySettings />,
    defaults: <UserDefaults />,
  };
  let lastGroup = "";
  return (
    <div className="app">
      <nav className="sidebar">
        <div className="brand">
          <div className="brand-face" aria-hidden>
            <span />
            <span />
          </div>
          <div>
            <div className="brand-name">StackChan Studio</div>
            <div className="brand-sub">stackchan-mcp</div>
          </div>
        </div>
        <ul>
          {NAV.map((item) => {
            const header = item.group !== lastGroup ? item.group : null;
            lastGroup = item.group;
            return (
              <li key={item.id}>
                {header && <div className="nav-group">{header}</div>}
                <button className={page === item.id ? "active" : ""} onClick={() => setPage(item.id)}>
                  {item.label}
                </button>
              </li>
            );
          })}
        </ul>
        <StatusDot />
      </nav>
      <main className="content">
        {NAV.filter((n) => visited.has(n.id)).map((n) => (
          <div key={n.id} className="page-slot" hidden={n.id !== page}>
            {pages[n.id]}
          </div>
        ))}
      </main>
      <Toasts />
    </div>
  );
}

export default function App() {
  return (
    <StudioProvider>
      <Shell />
    </StudioProvider>
  );
}
