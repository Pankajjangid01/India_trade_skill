// The intelligence's view of one index (backend app/intel.py view()): shared by the live page and the replay.
import { useState } from "react";
import { Badge, Direction, num } from "./ui";

const LAYER_LABEL: Record<string, string> = {
  structure: "Price action / structure",
  orderflow: "Order flow (futures)",
  oi: "OI + change in OI",
  trend: "1m / 5m / 15m trend + VWAP",
  volume: "Futures volume (RVOL)",
  walls: "PCR + option walls",
  ml: "ML (Lorentzian)",
};

export const ScoreBar = ({ score, min }: { score: number; min?: number }) => (
  <div className="relative h-3 bg-slate-100 rounded-full overflow-hidden" title={`${score} / 100`}>
    <div
      className={`h-full ${score >= 80 ? "bg-green-500" : score >= 70 ? "bg-lime-500" : score >= 60 ? "bg-amber-400" : "bg-red-400"}`}
      style={{ width: `${Math.max(0, Math.min(100, score))}%` }}
    />
    {min != null && <div className="absolute top-0 bottom-0 w-0.5 bg-slate-800" style={{ left: `${min}%` }} />}
  </div>
);

const trendTone = (l: string) => (l?.startsWith("up") ? "green" : l?.startsWith("down") ? "red" : "slate");

export const Layers = ({ layers }: { layers: Record<string, any> }) => (
  <table className="w-full text-xs">
    <tbody>
      {Object.entries(layers || {}).map(([k, v]: any) => (
        <tr key={k} className="border-t border-slate-100">
          <td className="py-1 pr-2 text-slate-600 whitespace-nowrap">{LAYER_LABEL[k] || k}</td>
          <td className="py-1 pr-2 w-24">
            {v.score == null ? <span className="text-slate-400">n/a</span> : <ScoreBar score={v.score * 100} />}
          </td>
          <td className="py-1 pr-2 text-slate-400">{v.weight != null ? `w${v.weight}` : ""}</td>
          <td className="py-1 text-slate-500">{v.note}</td>
        </tr>
      ))}
    </tbody>
  </table>
);

export const Candidate = ({ c, learn }: { c: any; learn: boolean }) => (
  <div className={`border rounded-lg p-3 ${c.vetoes?.length ? "border-red-200 bg-red-50/40" : "border-slate-200"}`}>
    <div className="flex items-center gap-2 mb-2 flex-wrap">
      <Badge tone="violet">{c.setup}</Badge>
      <Badge>{c.tf}</Badge>
      <Direction d={c.direction} />
      <span className="ml-auto font-bold text-slate-900">
        {num(c.score, 0)} <span className="text-xs text-slate-500">{c.grade}</span>
      </span>
    </div>
    <ScoreBar score={c.score} />
    <p className="text-xs text-slate-600 mt-2">{c.why}</p>
    <p className="text-xs text-slate-500">
      Entry {num(c.entry)} · stop {num(c.stop)} · invalid if {c.invalidation}
      {c.room ? ` · room ${c.room.points} pts to ${c.room.level}` : " · open air ahead"}
    </p>
    {c.vetoes?.length > 0 && <p className="text-xs text-red-700 mt-1">No trade: {c.vetoes.join("; ")}</p>}
    {c.reasons?.length > 0 && <p className="text-xs text-slate-500 mt-1">{c.reasons.join("; ")}</p>}
    <div className="mt-2">
      <Layers layers={c.layers} />
    </div>
    {learn && c.learn && (
      <ul className="mt-2 text-xs text-blue-800 bg-blue-50 rounded p-2 list-disc pl-5 space-y-1">
        {c.learn.map((x: string, i: number) => (
          <li key={i}>{x}</li>
        ))}
      </ul>
    )}
  </div>
);

export const IntelPanel = ({ v, minScore }: { v: any; minScore?: number }) => {
  const [learn, setLearn] = useState(true);
  if (!v) return <p className="text-sm text-slate-500">No intelligence yet.</p>;
  const pre = v.premarket || {};
  const of = v.orderflow || {};
  const oi = v.oi || {};
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 flex-wrap text-sm">
        <span className="font-bold text-slate-900">{v.symbol}</span>
        <span className="text-slate-500">at {v.now}</span>
        {v.regime && <Badge tone={v.regime === "trending" ? "green" : v.regime === "choppy" ? "red" : "slate"}>{v.regime}</Badge>}
        {pre.bias && <Badge tone={pre.bias === "bullish" ? "green" : pre.bias === "bearish" ? "red" : "slate"}>pre-market {pre.bias}</Badge>}
        {v.adx != null && <span className="text-xs text-slate-500">ADX {v.adx}</span>}
        {v.vwap != null && (
          <span className="text-xs text-slate-500">
            {String(v.vwap_kind || "vwap").toUpperCase()} {num(v.vwap)}
          </span>
        )}
        <label className="ml-auto text-xs text-slate-600 flex items-center gap-1">
          <input type="checkbox" checked={learn} onChange={(e) => setLearn(e.target.checked)} /> Learning mode
        </label>
      </div>

      <div className={`rounded-lg p-3 text-sm ${v.decision ? "bg-green-50 border border-green-200" : "bg-slate-50 border border-slate-200"}`}>
        {v.decision ? (
          <>
            <p className="font-bold text-green-800">
              SIGNAL: BUY {v.symbol} {v.decision.direction === "bullish" ? "CE" : "PE"} · {v.decision.intel.setup} ({v.decision.intel.tf}) ·
              score {num(v.decision.intel.score, 0)} {v.decision.intel.grade}
            </p>
            <p className="text-xs text-green-900">
              Entry {num(v.decision.entry_underlying)} · stop {num(v.decision.stop_underlying)} · minimum move {v.decision.intel.min_move} pts
              (milestone, not a fixed exit: the trailing stop manages it)
            </p>
          </>
        ) : (
          <p className="text-slate-600">No trade now: {v.why_not || "waiting for a setup"}</p>
        )}
      </div>

      <div className="grid md:grid-cols-3 gap-3 text-xs">
        <div className="border border-slate-200 rounded-lg p-3">
          <p className="font-semibold text-slate-800 mb-1">Timeframes</p>
          {["15m", "5m", "1m"].map((k) => {
            const t = (v.tf || {})[k] || {};
            return (
              <div key={k} className="flex items-center gap-2 py-0.5">
                <span className="w-8 text-slate-500">{k}</span>
                <Badge tone={trendTone(t.label)}>{t.label || "n/a"}</Badge>
                <span className="text-slate-400">
                  EMA9 {num(t.ema9, 1)} / 21 {num(t.ema21, 1)} · RSI {num(t.rsi, 0)}
                </span>
              </div>
            );
          })}
        </div>
        <div className="border border-slate-200 rounded-lg p-3">
          <p className="font-semibold text-slate-800 mb-1">Order flow (futures)</p>
          {of.available ? (
            <>
              <p>
                Source: <b>{of.source}</b> {of.tick_rule_minutes ? `(${of.tick_rule_minutes} min of real tape)` : ""}
              </p>
              <p>
                Delta 5m <b className={of.delta5 > 0 ? "text-green-700" : "text-red-700"}>{num(of.delta5)}</b> · 15m {num(of.delta15)} · CVD{" "}
                {of.cvd}
              </p>
              <p>RVOL {num(of.rvol)} (3 min {num(of.rvol3)})</p>
              {of.book && <p>Book imbalance {num(of.book.imbalance)} (buy {of.book.buy_qty} / sell {of.book.sell_qty})</p>}
              {of.absorption && <p className="text-amber-700">Absorption at {of.absorption.minute}: {of.absorption.side}</p>}
              {of.divergence && <p className="text-amber-700">{of.divergence.text}</p>}
            </>
          ) : (
            <p className="text-slate-400">{of.note || "unavailable"}</p>
          )}
        </div>
        <div className="border border-slate-200 rounded-lg p-3">
          <p className="font-semibold text-slate-800 mb-1">OI / change in OI</p>
          {Object.entries(oi.futures || {}).map(([k, f]: any) => (
            <p key={k}>
              Futures {k}: <b>{f.kind}</b> (price {num(f.price_change, 1)}, OI {num(f.oi_change_pct, 2)}%)
            </p>
          ))}
          {oi.chain && (
            <p>
              PCR {num(oi.chain.pcr)} (was {num(oi.chain.pcr_prev)}) · call wall {oi.chain.call_wall} · put wall {oi.chain.put_wall}
            </p>
          )}
          {!oi.available && <p className="text-slate-400">no futures OI / chain records</p>}
        </div>
      </div>

      {pre.available && (
        <div className="border border-slate-200 rounded-lg p-3 text-xs">
          <p className="font-semibold text-slate-800 mb-1">
            Pre-market: {pre.bias} ({num(pre.score, 0)}){pre.gap_pct != null ? ` · gap ${num(pre.gap_pct)}%` : ""}
            {pre.vix_note ? ` · ${pre.vix_note}` : ""}
          </p>
          <ul className="list-disc pl-5 text-slate-600">
            {(pre.reasons || []).map((r: string, i: number) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
          {pre.levels && (
            <p className="text-slate-500 mt-1">
              PDH {num(pre.levels.PDH)} · PDL {num(pre.levels.PDL)} · PDC {num(pre.levels.PDC)} · Pivot {num(pre.levels.P)} · R1 {num(pre.levels.R1)} ·
              S1 {num(pre.levels.S1)} · CPR {num(pre.levels.CPR_BOTTOM)}–{num(pre.levels.CPR_TOP)}
            </p>
          )}
          {learn && (
            <ul className="list-disc pl-5 text-blue-800 mt-1">
              {(pre.scenarios || []).map((r: string, i: number) => (
                <li key={i}>{r}</li>
              ))}
              <li>{pre.note}</li>
            </ul>
          )}
        </div>
      )}

      {(v.candidates || []).length > 0 && (
        <div className="grid md:grid-cols-2 gap-3">
          {v.candidates.map((c: any, i: number) => (
            <Candidate key={i} c={c} learn={learn} />
          ))}
        </div>
      )}
      {minScore != null && <p className="text-xs text-slate-400">A SMART signal needs a score of {minScore} and no veto.</p>}
    </div>
  );
};
