// Replay any past trading day minute by minute through the same engine code, with simulated paper trades
// (Angel One data only; kept apart from the live record). Backend: app/replay.py.
import { useEffect, useState } from "react";
import { Pause, Play, SkipForward, Square } from "lucide-react";
import { api } from "../services/api";
import { AlertBanner, Badge, Card, Direction, Empty, StatCard, StrategyBadge, inr, num, pnlClass } from "../components/ui";
import { Th, HowTo } from "../components/help";
import { IntelPanel } from "../components/intel";

const SPEEDS = [1, 2, 5, 10, 30, 60, 0];
const STRATS = ["SMART", "ORB", "LORENTZIAN", "RUNNER", "EMA_PULLBACK", "EMA_ORB", "OI_PCR"];

const Chart = ({ s }: { s: any }) => {
  const bars: any[] = s.bars || [];
  if (bars.length < 2) return <Empty>Waiting for the first bars…</Empty>;
  const W = 1100, H = 320, P = 40;
  const lo = Math.min(...bars.map((b) => b[3])), hi = Math.max(...bars.map((b) => b[2]));
  const span = hi - lo || 1;
  const n = 375;
  const x = (i: number) => P + (i / n) * (W - 2 * P);
  const y = (v: number) => H - P - ((v - lo) / span) * (H - 2 * P);
  const idx = (hm: string) => {
    const m = parseInt(hm.slice(0, 2)) * 60 + parseInt(hm.slice(3, 5)) - 555;
    return Math.max(0, Math.min(n, m));
  };
  const cw = Math.max(1, (W - 2 * P) / n - 0.6);
  const vw: number[] = s.vwap || [];
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-80" role="img" aria-label="Replay chart">
      {[0, 0.25, 0.5, 0.75, 1].map((f) => (
        <g key={f}>
          <line x1={P} x2={W - P} y1={y(lo + f * span)} y2={y(lo + f * span)} stroke="#f1f5f9" />
          <text x={2} y={y(lo + f * span) + 4} fontSize="10" fill="#94a3b8">{(lo + f * span).toFixed(0)}</text>
        </g>
      ))}
      {bars.map((b, i) => {
        const k = idx(b[0]);
        const up = b[4] >= b[1];
        return (
          <g key={i}>
            <line x1={x(k) + cw / 2} x2={x(k) + cw / 2} y1={y(b[2])} y2={y(b[3])} stroke={up ? "#16a34a" : "#dc2626"} strokeWidth="0.6" />
            <rect x={x(k)} width={cw} y={y(Math.max(b[1], b[4]))} height={Math.max(0.6, Math.abs(y(b[1]) - y(b[4])))} fill={up ? "#16a34a" : "#dc2626"} />
          </g>
        );
      })}
      {vw.length > 1 && (
        <path
          d={vw.map((v, i) => `${i ? "L" : "M"}${(x(idx(bars[Math.min(i, bars.length - 1)][0])) + cw / 2).toFixed(1)},${y(v).toFixed(1)}`).join(" ")}
          fill="none"
          stroke="#7c3aed"
          strokeWidth="1.2"
        />
      )}
      {(s.trades || []).map((t: any) => (
        <g key={t.id}>
          <circle cx={x(idx(t.entry_time))} cy={y(t.entry_underlying)} r="5" fill={t.direction === "bullish" ? "#16a34a" : "#dc2626"} stroke="#fff" />
          {t.exit_time && (
            <>
              <line x1={x(idx(t.entry_time))} y1={y(t.entry_underlying)} x2={x(idx(t.exit_time))} y2={y(t.exit_underlying)}
                stroke={t.net_pnl > 0 ? "#16a34a" : "#dc2626"} strokeDasharray="3 3" />
              <rect x={x(idx(t.exit_time)) - 4} y={y(t.exit_underlying) - 4} width="8" height="8" fill={t.net_pnl > 0 ? "#16a34a" : "#dc2626"} />
            </>
          )}
          <title>{`${t.strategy} ${t.direction} ${t.entry_time} → ${t.exit_time || "open"} ${t.exit_reason || ""}`}</title>
        </g>
      ))}
      {["09:15", "10:30", "12:00", "13:30", "15:00"].map((h) => (
        <text key={h} x={x(idx(h))} y={H - 10} fontSize="10" fill="#64748b">{h}</text>
      ))}
    </svg>
  );
};

const Stats = ({ m }: { m: any }) =>
  !m?.trades ? (
    <Empty>No closed trades yet.</Empty>
  ) : (
    <div className="grid grid-cols-2 md:grid-cols-6 gap-3">
      <StatCard title="Trades" value={m.trades} sub={`${m.wins} won / ${m.losses} lost`} />
      <StatCard title="Win rate (net > 0)" value={`${m.win_rate}%`} valueClass={m.win_rate >= 80 ? "text-green-600" : ""} />
      <StatCard title="Net P&L" value={inr(m.net_pnl, true)} valueClass={pnlClass(m.net_pnl)} />
      <StatCard title="Profit factor" value={m.profit_factor ?? "—"} />
      <StatCard title="Avg win / loss" value={`${inr(m.avg_win)} / ${inr(m.avg_loss)}`} />
      <StatCard title="Max drawdown" value={inr(m.max_drawdown)} sub={`avg ${num(m.avg_points)} index pts`} />
    </div>
  );

export const StrategyTable = ({ by }: { by: Record<string, any> }) => (
  <table className="w-full text-sm">
    <thead>
      <tr className="text-left text-xs text-slate-500">
        <th className="py-1">Strategy</th><th>Trades</th><th>Win rate</th><th>Net P&L</th><th>Avg</th><th>PF</th><th>Max DD</th><th>Exits</th>
      </tr>
    </thead>
    <tbody>
      {Object.entries(by || {}).map(([k, m]: any) => (
        <tr key={k} className="border-t border-slate-100">
          <td className="py-1.5"><StrategyBadge k={k} /></td>
          <td>{m.trades}</td>
          <td className={m.win_rate >= 80 ? "text-green-700 font-bold" : m.win_rate >= 60 ? "text-slate-900" : "text-red-700"}>{m.win_rate}%</td>
          <td className={pnlClass(m.net_pnl)}>{inr(m.net_pnl, true)}</td>
          <td className={pnlClass(m.avg_pnl)}>{inr(m.avg_pnl, true)}</td>
          <td>{m.profit_factor ?? "—"}</td>
          <td>{inr(m.max_drawdown)}</td>
          <td className="text-xs text-slate-500">{Object.entries(m.reasons || {}).map(([r, c]) => `${r} ${c}`).join(", ")}</td>
        </tr>
      ))}
    </tbody>
  </table>
);

const yesterday = () => {
  const d = new Date(Date.now() - 86400000);
  return d.toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
};

export const ReplayPage = () => {
  const [date, setDate] = useState(yesterday());
  const [syms, setSyms] = useState<string[]>(["NIFTY"]);
  const [strats, setStrats] = useState<string[]>(STRATS);
  const [speed, setSpeed] = useState(5);
  const [lots, setLots] = useState(0);
  const [st, setSt] = useState<any>(null);
  const [err, setErr] = useState<string | null>(null);
  const [view, setView] = useState<string | null>(null);

  const state = st?.status?.state;
  const live = state === "loading" || state === "playing" || state === "paused";
  useEffect(() => {
    api.replayState(true).then(setSt).catch(() => {});
  }, []);
  useEffect(() => {
    if (!live) return;
    const t = setInterval(() => api.replayState(true).then(setSt).catch((e) => setErr(e.message)), 1000);
    return () => clearInterval(t);
  }, [live]);

  const start = async () => {
    setErr(null);
    try {
      setSt(await api.replayStart({ date, symbols: syms, strategies: strats, speed, lots }));
    } catch (e: any) {
      setErr(e.message);
    }
  };
  const ctl = async (a: string, sp?: number) => {
    try {
      await api.replayControl(a, sp);
      setSt(await api.replayState(true));
    } catch (e: any) {
      setErr(e.message);
    }
  };
  const toggle = (list: string[], set: (v: string[]) => void, k: string) => set(list.includes(k) ? list.filter((x) => x !== k) : [...list, k]);
  const sessions = st?.sessions || {};
  const cur = view && sessions[view] ? view : Object.keys(sessions)[0];
  const s = cur ? sessions[cur] : null;

  return (
    <>
      <h1 className="text-2xl font-bold text-slate-900 mb-1">Replay</h1>
      <p className="text-sm text-slate-500 mb-4">
        Pick any past trading day: the bot runs it minute by minute exactly as it would have live (it never sees a later bar), takes
        simulated paper trades with the same gate and exits (trailing stop, points lock), and explains every decision. Data from Angel
        One only. Angel One keeps no candles of expired options, so the premium is priced by Black-Scholes on the real index: India
        VIX as the volatility, the contract's real days to expiry (theta grows into expiry), the strike nearest delta 0.45 and, on an
        expiry day, the next expiry. The index decisions are real.
      </p>
      {err && <AlertBanner type="error" message={err} />}
      {st?.status?.error && <AlertBanner type="error" message={st.status.error} />}
      <HowTo title="How to use Replay">
        <p>1. Pick a past trading date, the indices, the strategies and the lots, then press <b>Start replay</b>. Speed "max" finishes the day at once; 1x-60x lets you watch it minute by minute (Pause, +1 minute).</p>
        <p>2. The chart shows the index (green dots = entries, squares = exits, purple = VWAP). <b>Trades</b> lists every paper trade with the option bought (strike, expiry, days to expiry, lots), the index points made and why it closed.</p>
        <p>3. <b>What the bot sees</b> explains the trend, order flow, OI and the score at the current minute; <b>Signals and why</b> shows signals that were rejected and the reason.</p>
        <p>Exit reasons: POINTS_LOCK = profit locked in index points, PROFIT_LOCK = profit locked in ₹ per lot, SL_POINTS = the max-loss stop, SL_UNDERLYING = the setup's own stop, TREND_EXIT / SL_ATR_TRAIL = the trailing stop-loss, TIME_EXIT = flat-by time.</p>
      </HowTo>
      <Card title="Session">
        <div className="flex flex-wrap items-end gap-4">
          <label className="text-sm">
            <span className="block text-slate-600">Trading date</span>
            <input type="date" value={date} onChange={(e) => setDate(e.target.value)} className="px-3 py-2 border border-slate-300 rounded-md" />
          </label>
          <div className="text-sm">
            <span className="block text-slate-600">Index</span>
            {["NIFTY", "SENSEX", "BANKNIFTY"].map((k) => (
              <label key={k} className="mr-3"><input type="checkbox" checked={syms.includes(k)} onChange={() => toggle(syms, setSyms, k)} /> {k}</label>
            ))}
          </div>
          <div className="text-sm">
            <span className="block text-slate-600">Strategies</span>
            {STRATS.map((k) => (
              <label key={k} className="mr-3"><input type="checkbox" checked={strats.includes(k)} onChange={() => toggle(strats, setStrats, k)} /> {k}</label>
            ))}
          </div>
          <label className="text-sm">
            <span className="block text-slate-600">Lots</span>
            <select value={lots} onChange={(e) => setLots(+e.target.value)} className="px-3 py-2 border border-slate-300 rounded-md">
              <option value={0}>auto (the bot decides)</option>
              {[1, 2, 3].map((x) => <option key={x} value={x}>{x} fixed</option>)}
            </select>
          </label>
          <label className="text-sm">
            <span className="block text-slate-600">Speed (minutes / second)</span>
            <select value={speed} onChange={(e) => { setSpeed(+e.target.value); if (live) ctl("speed", +e.target.value); }} className="px-3 py-2 border border-slate-300 rounded-md">
              {SPEEDS.map((x) => <option key={x} value={x}>{x ? `${x}x` : "max"}</option>)}
            </select>
          </label>
          <button onClick={start} disabled={!syms.length} className="bg-indian-green text-white px-4 py-2 rounded-lg text-sm font-medium flex items-center gap-1 disabled:opacity-50">
            <Play className="w-4 h-4" /> Start replay
          </button>
          {live && (
            <div className="flex gap-2">
              {st?.paused ? (
                <button onClick={() => ctl("resume")} className="px-3 py-2 border rounded-lg text-sm flex items-center gap-1"><Play className="w-4 h-4" />Resume</button>
              ) : (
                <button onClick={() => ctl("pause")} className="px-3 py-2 border rounded-lg text-sm flex items-center gap-1"><Pause className="w-4 h-4" />Pause</button>
              )}
              <button onClick={() => ctl("step")} className="px-3 py-2 border rounded-lg text-sm flex items-center gap-1"><SkipForward className="w-4 h-4" />+1 min</button>
              <button onClick={() => ctl("stop")} className="px-3 py-2 border rounded-lg text-sm flex items-center gap-1"><Square className="w-4 h-4" />Stop</button>
            </div>
          )}
          {state && <Badge tone={state === "playing" ? "green" : state === "error" ? "red" : "slate"}>{state}{s ? ` · ${s.now}` : ""}</Badge>}
        </div>
      </Card>

      {Object.keys(sessions).length > 0 && (
        <>
          <Card title="All indices">
            <Stats m={st.combined} />
            <div className="mt-4"><StrategyTable by={st.by_strategy} /></div>
          </Card>
          <div className="flex gap-2 mb-3">
            {Object.keys(sessions).map((k) => (
              <button key={k} onClick={() => setView(k)} className={`px-3 py-1.5 rounded-lg text-sm font-medium border ${k === cur ? "bg-slate-900 text-white" : "bg-white"}`}>{k}</button>
            ))}
          </div>
          {s && (
            <>
              {(s.notes || []).map((n: string, i: number) => <AlertBanner key={i} type="warning" message={n} />)}
              <Card title={`${s.symbol} ${s.date}${s.expiry_day ? " (expiry day)" : ""} — ${s.now}`}
                right={<span className="text-xs text-slate-500">bars {s.data?.bars} · futures {s.data?.fut_bars} · chain {s.data?.chain_records}</span>}>
                <Chart s={s} />
                <p className="text-xs text-slate-400">Purple: {String(s.intel?.vwap_kind || "vwap").toUpperCase()}. Dots: entries, squares: exits.</p>
              </Card>
              <Card title="Trades"><Stats m={s.stats} />
                <table className="w-full text-sm mt-4">
                  <thead><tr className="text-left text-xs text-slate-500"><th>Strategy</th><th>Setup</th><th>Side</th><Th k="dte">Option</Th><th>Entry</th><th>Exit</th><Th k="min_move">Index pts</Th><Th k="premium_model">Premium</Th><th>Reason</th><Th k="net">Net</Th></tr></thead>
                  <tbody>
                    {s.trades.map((t: any) => (
                      <tr key={t.id} className="border-t border-slate-100">
                        <td className="py-1"><StrategyBadge k={t.strategy} /></td>
                        <td className="text-xs">{t.setup ? `${t.setup} ${t.tf}` : "—"}{t.score != null ? ` · ${Math.round(t.score)}` : ""}</td>
                        <td><Direction d={t.direction} /></td>
                        <td className="text-xs whitespace-nowrap">{t.strike ? `${t.strike} ${t.call ? "CE" : "PE"}` : "—"}{t.expiry ? <><span className="text-slate-400"> · {t.expiry.slice(5)} · {t.dte}d · </span><span title={(t.lots_why || []).join("\n")} className="text-slate-700 underline decoration-dotted cursor-help">×{(t.qtys || []).length} lot{(t.qtys || []).length === 1 ? "" : "s"}</span></> : null}</td>
                        <td>{t.entry_time} @ {num(t.entry_underlying)}</td>
                        <td>{t.exit_time ? `${t.exit_time} @ ${num(t.exit_underlying)}` : `open (lock ${t.lock ?? "—"})`}</td>
                        <td className={pnlClass(t.points)}>{t.points ?? "—"}</td>
                        <td className="text-xs whitespace-nowrap">{num(t.entry_price)} → {t.exit_price != null ? num(t.exit_price) : num(t.ltp)}</td>
                        <td className="text-xs">{t.exit_reason || "—"}</td>
                        <td className={pnlClass(t.net_pnl ?? t.unrealized)}>{inr(t.net_pnl ?? t.unrealized, true)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Card>
              <Card title="What the bot sees at this minute"><IntelPanel v={s.intel} /></Card>
              <Card title="Signals and why">
                <table className="w-full text-sm">
                  <tbody>
                    {[...s.signals].reverse().map((g: any) => (
                      <tr key={g.id} className="border-t border-slate-100 align-top">
                        <td className="py-1 pr-2 whitespace-nowrap">{g.seen_ist}</td>
                        <td className="pr-2"><StrategyBadge k={g.strategy} /></td>
                        <td className="pr-2"><Direction d={g.direction} /></td>
                        <td className="pr-2"><Badge tone={g.status === "EXECUTED" ? "green" : "red"}>{g.status}</Badge></td>
                        <td className="text-xs text-slate-600">{g.reason || g.note}{g.confirm ? ` (confirm score ${Math.round(g.confirm.score)})` : ""}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Card>
              <Card title="SMART decisions (last 40)">
                <ul className="text-xs space-y-1">
                  {[...(s.decisions || [])].reverse().map((d: any, i: number) => (
                    <li key={i} className={d.decision ? "text-green-700 font-medium" : "text-slate-600"}>
                      {d.time} {d.best ? `${d.best.setup} ${d.best.tf} ${d.best.direction} ${Math.round(d.best.score)}` : ""} — {d.decision ? "SIGNAL" : d.why_not}
                    </li>
                  ))}
                </ul>
              </Card>
            </>
          )}
        </>
      )}
    </>
  );
};
