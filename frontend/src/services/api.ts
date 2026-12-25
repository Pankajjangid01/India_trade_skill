// REST calls to the backend. Errors carry the backend's own message.
// VITE_API_URL is the deployed backend (https://<service>.onrender.com); empty means same origin (the Vite proxy).
import { useTraderStore } from "../store/useTraderStore";

export const BACKEND = (import.meta.env.VITE_API_URL || "").replace(/\/+$/, "");

// The backend's APP_TOKEN, typed in once and kept in this browser only (never built into the app).
const KEY = "idt_access_token";
export const token = {
  get: () => localStorage.getItem(KEY) || "",
  set: (t: string) => localStorage.setItem(KEY, t.trim()),
  clear: () => localStorage.removeItem(KEY),
};

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (body) headers["Content-Type"] = "application/json";
  if (token.get()) headers.Authorization = `Bearer ${token.get()}`;
  let res: Response;
  try {
    res = await fetch(`${BACKEND}/api/v1${path}`, { method, headers, body: body ? JSON.stringify(body) : undefined });
  } catch {
    throw new Error("Backend unreachable: is it running?");
  }
  if (res.status === 401) {
    useTraderStore.getState().setLocked(true);
    throw new Error("Access token missing or wrong");
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const d = data?.detail;
    const msg = typeof d === "string" ? d : Array.isArray(d) ? d.map((x: any) => x.msg).join("; ") : res.statusText;
    throw new Error(msg || `HTTP ${res.status}`);
  }
  return data as T;
}

export const api = {
  state: () => call<any>("GET", "/state"),
  start: () => call<any>("POST", "/engine/start"),
  stop: () => call<any>("POST", "/engine/stop"),
  closeTrade: (id: string) => call<any>("POST", `/trades/${encodeURIComponent(id)}/close`),
  trades: (date: string) => call<any[]>("GET", `/trades?date=${date}`),
  signals: (date: string) => call<any[]>("GET", `/signals?date=${date}`),
  daily: (days = 30) => call<any[]>("GET", `/stats/daily?days=${days}`),
  settings: () => call<any>("GET", "/settings"),
  saveSettings: (s: unknown) => call<any>("POST", "/settings", s),
  skills: () => call<any>("GET", "/skills"),
  runSkill: (skill: string, command: string, args: Record<string, unknown>) =>
    call<any>("POST", `/skills/${encodeURIComponent(skill)}/${encodeURIComponent(command)}`, { args }),
  lastSkill: (skill: string, command: string) =>
    call<any>("GET", `/skills/${encodeURIComponent(skill)}/${encodeURIComponent(command)}`),
  backtest: (body: { symbol: string; strategy: string; days: number; overrides: Record<string, unknown> }) =>
    call<any>("POST", "/backtest", body),
  compare: (body: Record<string, unknown>) => call<any>("POST", "/backtest/compare", body),
  lorentzian: (symbol: string, build = false) => call<any>("GET", `/lorentzian/${symbol}${build ? "?build=true" : ""}`),
  lcBacktestStart: (symbol: string, days: number) => call<any>("POST", "/lorentzian/backtest", { symbol, days }),
  lcBacktest: () => call<any>("GET", "/lorentzian/backtest"),
  sweep: (body: Record<string, unknown>) => call<any>("POST", "/backtest/sweep", body),
  intel: () => call<any>("GET", "/intel"),
  replayStart: (body: { date: string; symbols: string[]; strategies?: string[] | null; speed: number; lots?: number }) =>
    call<any>("POST", "/replay/start", body),
  replayControl: (action: string, speed?: number) => call<any>("POST", "/replay/control", { action, speed }),
  replayState: (bars = true) => call<any>("GET", `/replay/state?bars=${bars}`),
  labStart: (body: { days: number; symbols: string[]; optimize: boolean; end?: string | null; lots?: number[] }) =>
    call<any>("POST", "/lab/start", body),
  lab: () => call<any>("GET", "/lab"),
  labApply: () => call<any>("POST", "/lab/apply"),
  labBenchmark: () => call<any>("GET", "/lab/benchmark"),
  account: () => call<any>("GET", "/account"),
};
