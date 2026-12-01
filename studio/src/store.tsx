import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { listen } from "@tauri-apps/api/event";
import { api, errorText, type GatewayStatus, type HttpStatus, type StudioConfig } from "./api";

interface Toast {
  id: number;
  kind: "ok" | "error" | "info";
  text: string;
}

interface StudioContextValue {
  config: StudioConfig | null;
  saveConfig: (next: StudioConfig) => Promise<StudioConfig>;
  gateway: GatewayStatus;
  http: HttpStatus | null;
  httpError: string | null;
  /** True when the gateway answers and an ESP32 is attached. */
  deviceReady: boolean;
  refresh: () => Promise<void>;
  toast: (kind: Toast["kind"], text: string) => void;
  toasts: Toast[];
  dismissToast: (id: number) => void;
}

const StudioContext = createContext<StudioContextValue | null>(null);

const STOPPED: GatewayStatus = { running: false, info: null, last_exit: null };

export function StudioProvider({ children }: { children: ReactNode }) {
  const [config, setConfig] = useState<StudioConfig | null>(null);
  const [gateway, setGateway] = useState<GatewayStatus>(STOPPED);
  const [http, setHttp] = useState<HttpStatus | null>(null);
  const [httpError, setHttpError] = useState<string | null>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const nextToast = useRef(1);

  const toast = useCallback((kind: Toast["kind"], text: string) => {
    const id = nextToast.current++;
    setToasts((t) => [...t.slice(-3), { id, kind, text }]);
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === "error" ? 8000 : 3500);
  }, []);

  const dismissToast = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);

  const refresh = useCallback(async () => {
    try {
      setGateway(await api.gatewayStatus());
    } catch {
      /* backend not ready yet */
    }
    try {
      setHttp(await api.httpStatus());
      setHttpError(null);
    } catch (e) {
      setHttp(null);
      setHttpError(errorText(e));
    }
  }, []);

  useEffect(() => {
    api.getConfig().then(setConfig).catch((e) => toast("error", errorText(e)));
    refresh();
    const timer = window.setInterval(refresh, 2000);
    const unlisten = listen<GatewayStatus>("gateway-status", (event) => {
      setGateway(event.payload);
      refresh();
    });
    return () => {
      window.clearInterval(timer);
      unlisten.then((fn) => fn());
    };
  }, [refresh, toast]);

  const saveConfig = useCallback(
    async (next: StudioConfig) => {
      const saved = await api.saveConfig(next);
      setConfig(saved);
      return saved;
    },
    [],
  );

  const deviceReady = !!http?.esp32_connected;

  return (
    <StudioContext.Provider
      value={{ config, saveConfig, gateway, http, httpError, deviceReady, refresh, toast, toasts, dismissToast }}
    >
      {children}
    </StudioContext.Provider>
  );
}

export function useStudio(): StudioContextValue {
  const ctx = useContext(StudioContext);
  if (!ctx) throw new Error("useStudio outside StudioProvider");
  return ctx;
}

/** Wrap an async action with a busy flag and error toast. */
export function useAction() {
  const { toast } = useStudio();
  const [busy, setBusy] = useState<string | null>(null);
  const run = useCallback(
    async <T,>(label: string, fn: () => Promise<T>, success?: string): Promise<T | undefined> => {
      setBusy(label);
      try {
        const result = await fn();
        if (success) toast("ok", success);
        return result;
      } catch (e) {
        toast("error", errorText(e));
        return undefined;
      } finally {
        setBusy(null);
      }
    },
    [toast],
  );
  return { busy, run };
}
