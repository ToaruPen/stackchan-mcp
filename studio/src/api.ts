import { invoke } from "@tauri-apps/api/core";

export type LaunchMode = "checkout" | "installed";

export interface LaunchConfig {
  mode: LaunchMode;
  checkout_path: string;
  extras: string[];
  no_mdns: boolean;
  uv_path: string;
  executable_path: string;
}

export interface StudioConfig {
  launch: LaunchConfig;
  env: Record<string, string>;
  keep_in_tray: boolean;
  auto_start_gateway: boolean;
  t3: { cli_path: string; project: string };
}

export interface RunningInfo {
  pid: number;
  started_at_ms: number;
  command_line: string;
}

export interface GatewayStatus {
  running: boolean;
  info: RunningInfo | null;
  last_exit: string | null;
}

export interface LogLine {
  seq: number;
  ts_ms: number;
  stream: "stdout" | "stderr" | "studio";
  text: string;
}

export interface HttpStatus {
  connected?: boolean;
  device_id?: string | null;
  tools_count?: number;
  esp32_connected: boolean;
  queue_depth: number;
  queue_capacity: number;
  owner_id: string;
  connected_clients: number;
  [key: string]: unknown;
}

export interface JsonSchema {
  type?: string | string[];
  description?: string;
  enum?: unknown[];
  oneOf?: JsonSchema[];
  anyOf?: JsonSchema[];
  minimum?: number;
  maximum?: number;
  default?: unknown;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  items?: JsonSchema;
}

export interface ToolInfo {
  name: string;
  description?: string;
  inputSchema: JsonSchema;
}

export interface ContentBlock {
  type: string;
  text?: string;
  data?: string;
  mimeType?: string;
}

export interface ToolResult {
  content?: ContentBlock[];
  isError?: boolean;
  structuredContent?: unknown;
}

export interface SerialPortInfo {
  name: string;
  description: string;
  likely_esp32: boolean;
}

export interface UserDefaults {
  path: string;
  exists: boolean;
  text: string;
  tools: Record<string, Record<string, unknown>>;
  parse_error: string | null;
}

export interface FlashRequest {
  port: string;
  image_path: string;
  mode: "app" | "full";
  erase_otadata: boolean;
  baud?: number;
}

export const api = {
  getConfig: () => invoke<StudioConfig>("get_config"),
  saveConfig: (config: StudioConfig) => invoke<StudioConfig>("save_config", { config }),
  configPaths: () => invoke<{ studio_config: string; user_defaults: string | null }>("config_paths"),
  /** Names of variables the gateway also loads from its own .env (checkout mode). */
  gatewayDotenvInfo: () => invoke<{ path: string | null; keys: string[] }>("gateway_dotenv_info"),
  /** Effective MCP URL, token and WebSocket bind host, as the gateway will resolve them. */
  gatewayConnection: () => invoke<{ mcp_url: string; token: string | null; ws_host: string }>("gateway_connection"),
  readDotenv: (path: string) => invoke<Record<string, string>>("read_dotenv", { path }),
  detectTools: () => invoke<{ uv: string | null; stackchan_mcp: string | null }>("detect_tools"),

  gatewayStatus: () => invoke<GatewayStatus>("gateway_status"),
  gatewayStart: () => invoke<GatewayStatus>("gateway_start"),
  gatewayStop: () => invoke<GatewayStatus>("gateway_stop"),
  gatewayLogs: () => invoke<LogLine[]>("gateway_logs"),
  gatewayClearLogs: () => invoke<void>("gateway_clear_logs"),
  gatewayPreflight: () => invoke<string>("gateway_preflight"),
  httpStatus: () => invoke<HttpStatus>("gateway_http_status"),

  listTools: () => invoke<ToolInfo[]>("mcp_list_tools"),
  callTool: (name: string, args: Record<string, unknown> = {}, timeoutSecs?: number) =>
    invoke<ToolResult>("mcp_call_tool", { name, arguments: args, timeoutSecs }),

  userDefaultsLoad: () => invoke<UserDefaults>("user_defaults_load"),
  userDefaultsSet: (tool: string, key: string, value: unknown) =>
    invoke<UserDefaults>("user_defaults_set", { tool, key, value: value ?? null }),
  userDefaultsSaveText: (text: string) => invoke<UserDefaults>("user_defaults_save_text", { text }),

  serialPorts: () => invoke<SerialPortInfo[]>("serial_ports"),
  flashUsb: (request: FlashRequest) => invoke<void>("firmware_flash_usb", { request }),

  t3Info: () => invoke<{ cli: string | null; project: string | null }>("t3_info"),
  t3Threads: () => invoke<T3ThreadSummary[]>("t3_threads"),
  t3Show: (thread: string, messages = 40) => invoke<T3ThreadDetail>("t3_thread_show", { thread, messages }),
  t3Start: (message: string, title?: string) => invoke<{ threadId: string; runId: string | null }>("t3_thread_start", { message, title }),
  t3Send: (thread: string, message: string) => invoke<{ delivery?: string; runId?: string | null }>("t3_thread_send", { thread, message }),
  t3ProjectAdd: () => invoke<string>("t3_project_add"),
  t3OpenApp: () => invoke<string>("t3_open_app"),
};

export interface T3ThreadSummary {
  threadId: string;
  title: string;
  status: string;
  [key: string]: unknown;
}

export interface T3Message {
  role: "user" | "assistant" | "system";
  runId: string | null;
  text: string;
}

export interface T3ThreadDetail {
  thread: {
    threadId: string;
    title: string;
    status: string;
    providerInstanceId?: string;
    model?: string;
    worktreePath?: string | null;
    branch?: string | null;
    pendingRequestCount?: number;
    [key: string]: unknown;
  };
  messages: T3Message[];
  error: string | null;
}

/** Text of the first text block, parsed as JSON when possible. */
export function resultPayload(result: ToolResult): unknown {
  const text = result.content?.find((c) => c.type === "text")?.text;
  if (text === undefined) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** Gateway / firmware report problems inside a successful tool result. */
export function resultError(result: ToolResult): string | null {
  const payload = resultPayload(result);
  if (payload && typeof payload === "object" && !Array.isArray(payload)) {
    const p = payload as Record<string, unknown>;
    if (typeof p.error === "string") return p.error;
    if (p.ok === false && typeof p.message === "string") return p.message;
  }
  if (result.isError) {
    return typeof payload === "string" ? payload : "ツールがエラーを返しました";
  }
  return null;
}

/** Call a tool and throw when the result reports an error. */
export async function callChecked(name: string, args: Record<string, unknown> = {}, timeoutSecs?: number) {
  const result = await api.callTool(name, args, timeoutSecs);
  const err = resultError(result);
  if (err) throw new Error(err);
  return resultPayload(result);
}

/** Depth-first search for the first value stored under one of `keys`. */
export function findKey(value: unknown, keys: string[]): unknown {
  if (!value || typeof value !== "object") return undefined;
  const obj = value as Record<string, unknown>;
  for (const key of keys) {
    if (key in obj) return obj[key];
  }
  for (const child of Object.values(obj)) {
    const found = findKey(child, keys);
    if (found !== undefined) return found;
  }
  return undefined;
}

export function errorText(e: unknown): string {
  if (e instanceof Error) return e.message;
  if (typeof e === "string") return e;
  return JSON.stringify(e);
}
