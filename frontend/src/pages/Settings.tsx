import { useEffect, useState } from "react";
import { api } from "../services/api";
import { Card } from "../components/ui";

// Loaded from and saved to the backend (trader/config.json). Nothing is kept in the browser.
const FIELDS: Record<string, [string, string, string, string?][]> = {
  account: [
    ["capital_inr", "Capital (₹)", "number"],
    ["risk_per_trade_pct", "Max loss per trade (% of capital)", "number"],
    ["max_daily_loss_pct", "Daily loss limit (% of capital, realised)", "number"],
    ["max_trades_per_day", "Max trades per day (all strategies)", "number"],
    ["max_lots_per_trade", "Max lots per trade (1 or 2; never more than 2, empty = 2)", "number"],
    ["max_consecutive_losses", "Max losses in a row (today)", "number"],
    ["max_capital_per_trade_pct", "Max capital per trade (%)", "number"],
  ],
  session: [
    ["entry_start", "Entries from (IST)", "time"],
    ["entry_end", "Entry cutoff (IST): no new trades after", "time"],
    ["flat_by", "Flat by (IST)", "time"],
    ["expiry_day_flat_by", "Expiry-day flat by (IST)", "time"],
    ["expiry_day_last_entry", "Expiry day: buy the next expiry from (IST; 09:15 = never the expiring contract)", "time"],
  ],
  exit: [
    ["max_premium_loss_pct", "Premium stop (% below entry; in exit mode atr the emergency stop)", "number"],
    ["protect_enabled", "Profit protection (exit mode fixed only): raise the premium stop as a trade gains", "checkbox"],
    ["protect_reduce_at_r", "  at this gain (x the initial premium risk R; 0 = off) ...", "number"],
    ["protect_reduce_stop_r", "  ... move the stop to entry + this x R (-0.5 = half the risk)", "number"],
    ["protect_breakeven_at_r", "  at this gain (x R; 0 = off) move the stop to break-even (charges included)", "number"],
    ["protect_peak", "  gain measured on the 1-minute high or close (high / close)", "text"],
  ],
  // backend exits.py: label, input type, help
  exits: [
    ["mode", "Exit mode (every strategy, unless set per strategy below)", "text"],
    ["atr_len", "ATR length (candles)", "number"],
    ["init_stop_mult", "Initial SL: entry - this x ATR", "number"],
    ["max_risk_on", "Cap the initial SL", "checkbox"],
    ["max_risk_pct", "  ... at most this % below the entry", "number"],
    ["trail_mult", "ATR trail: highest high since entry - this x ATR", "number"],
    ["trend_exit_on", "Trend exit: leave when the strategy's own opposite signal holds", "checkbox"],
    ["min_hold", "  ... only after this many candles in the trade", "number"],
    ["confirm_bars", "  ... and on this many closed candles in a row", "number"],
    ["cooldown_bars", "Cooldown: candles after an exit before the same strategy trades that index again", "number"],
    ["breakeven_on", "Break-even: move the SL to entry + costs", "checkbox"],
    ["breakeven_at_r", "  ... once the high is this x the initial risk above the entry", "number"],
    ["cost_buffer_inr", "Cost buffer (₹ a lot; empty = auto: exact charges + spread)", "number",
      "What the ladder and break-even add on top of the entry, so a locked level pays the costs."],
    ["emergency_on", "Emergency stop inside the candle", "checkbox",
      "Exits at once on the live price when it falls the Premium stop % (Session & exits) below the entry, without waiting for the candle to close."],
  ],
};

// The fields of `now` that differ from `was`: Save sends only what was edited, so a strategy's untouched settings
// keep following its defaults (sending every shown value pinned each default into config.json, and a later
// default never reached that PC).
const edited = (now: any, was: any) =>
  Object.fromEntries(Object.entries(now || {}).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify((was || {})[k])));
// edited() one level down (per strategy): only the keys with an edit
const editedEach = (now: any, was: any) =>
  Object.fromEntries(Object.keys(now || {}).map((k) => [k, edited(now[k], (was || {})[k])]).filter(([, c]) => Object.keys(c).length));

export const SettingsPage = () => {
  const [s, setS] = useState<any>(null);
  const [loaded, setLoaded] = useState<any>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const show = (x: any) => {
    setS(x);
    setLoaded(x);
  };

  useEffect(() => {
    api.settings().then(show).catch((e) => setMsg({ ok: false, text: e.message }));
  }, []);

  if (!s) return msg ? <p className="text-red-600">{msg.text}</p> : <p className="text-slate-500">Loading settings…</p>;

  const set = (sec: string, k: string, v: any, strat?: string) =>
    setS((o: any) =>
      strat
        ? { ...o, strategies: { ...o.strategies, [strat]: { ...o.strategies[strat], [k]: v } } }
        : { ...o, [sec]: { ...o[sec], [k]: v } },
    );
  const save = async () => {
    setSaving(true);
    setMsg(null);
    try {
      const body: Record<string, any> = {};
      for (const sec of ["account", "session", "exit", "paper"]) {
        const c = edited(s[sec], loaded[sec]);
        if (Object.keys(c).length) body[sec] = c;
      }
      const strategies = editedEach(s.strategies, loaded.strategies);
      if (Object.keys(strategies).length) body.strategies = strategies;
      if (s.exits) {
        // the ladder goes whole when edited; per_strategy and lot_size only their edited keys (null = remove the override)
        const { per_strategy, lot_size, ...rest } = s.exits;
        const x: Record<string, any> = edited(rest, loaded.exits);
        const ps = editedEach(per_strategy, loaded.exits.per_strategy);
        if (Object.keys(ps).length) x.per_strategy = ps;
        const ls = edited(lot_size, loaded.exits.lot_size);
        if (Object.keys(ls).length) x.lot_size = ls;
        if (Object.keys(x).length) body.exits = x;
      }
      if (!Object.keys(body).length) {
        setMsg({ ok: true, text: "Nothing changed." });
        return;
      }
      show(await api.saveSettings(body));
      setMsg({ ok: true, text: "Saved by the backend. The engine applies it from its next cycle." });
    } catch (e: any) {
      setMsg({ ok: false, text: e.message });
    } finally {
      setSaving(false);
    }
  };
  const input = "w-full px-3 py-2 border border-slate-300 rounded-md text-sm";
  const field = (sec: string, k: string, label: string, type: string, strat?: string, help?: string) => {
    const v = strat ? s.strategies[strat][k] : s[sec][k];
    return (
      <label key={k} className="block">
        <span className="text-sm text-slate-700">{label}</span>
        {sec === "exits" && k === "mode" ? (
          <select value={v} onChange={(e) => set(sec, k, e.target.value)} className={input}>
            <option value="atr">atr (ATR SL and trail + profit ladder on 5-minute option candles, no fixed target)</option>
            <option value="fixed">fixed (premium stop and target, index levels, profit protection)</option>
          </select>
        ) : k === "stop_method" ? (
          <select value={v} onChange={(e) => set(sec, k, e.target.value, strat)} className={input}>
            <option value="ema">ema (the EMA setup's swing over the pullback)</option>
            <option value="atr">atr (atr_mult x ATR14)</option>
            <option value="swing">swing (lowest low / highest high of swing_bars)</option>
          </select>
        ) : typeof v === "boolean" ? (
          <input type="checkbox" checked={v} onChange={(e) => set(sec, k, e.target.checked, strat)} className="ml-2" />
        ) : (
          <input
            type={type}
            step="any"
            value={v ?? ""}
            onChange={(e) => set(sec, k, type === "number" ? (e.target.value === "" ? null : Number(e.target.value)) : e.target.value, strat)}
            className={input}
          />
        )}
        {help && <span className="block text-xs text-slate-400">{help}</span>}
      </label>
    );
  };
  const box = "w-24 px-2 py-1 border border-slate-300 rounded-md text-sm";
  const numBox = (v: any, on: (v: number | null) => void, placeholder?: string) => (
    <input type="number" step="any" value={v ?? ""} placeholder={placeholder} className={box}
      onChange={(e) => on(e.target.value === "" ? null : Number(e.target.value))} />
  );
  const x = s.exits;

  return (
    <>
      <div className="flex justify-between items-center mb-5">
        <h1 className="text-2xl font-bold text-slate-900">Settings</h1>
        <button onClick={save} disabled={saving} className="bg-indian-green text-white px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50">
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
      {msg && <p className={`text-sm mb-4 ${msg.ok ? "text-green-700" : "text-red-600"}`}>{msg.text}</p>}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <Card title="Account & risk limits">
          <div className="space-y-3">{FIELDS.account.map(([k, l, t]) => field("account", k, l, t))}</div>
        </Card>
        <div>
          <Card title="Session (IST) & exits">
            <div className="space-y-3">
              {FIELDS.session.map(([k, l, t]) => field("session", k, l, t))}
              {FIELDS.exit.map(([k, l, t]) => field("exit", k, l, t))}
            </div>
          </Card>
          <Card title="Paper trading">
            <label className="block text-sm text-slate-700 mb-3">
              <input type="checkbox" checked={!!s.paper.auto_execute} onChange={(e) => set("paper", "auto_execute", e.target.checked)} className="mr-2" />
              Auto-execute executable signals as paper trades (real orders are never placed)
            </label>
            <label className="block text-sm text-slate-700 mb-3">
              <input type="checkbox" checked={!!s.paper.demo_mode} onChange={(e) => set("paper", "demo_mode", e.target.checked)} className="mr-2" />
              Demo mode: higher limits so the strategies trade more (30 trades a day, 6 per strategy, daily loss 10%, 10 losses in a row;
              never below your limits above, which stay as saved). Lot sizing is unchanged.
            </label>
            <div className="flex gap-4 text-sm">
              {["NIFTY", "SENSEX", "BANKNIFTY"].map((sym) => (
                <label key={sym}>
                  <input
                    type="checkbox"
                    className="mr-1"
                    checked={s.paper.symbols.includes(sym)}
                    onChange={(e) =>
                      set("paper", "symbols", e.target.checked ? [...s.paper.symbols, sym] : s.paper.symbols.filter((x: string) => x !== sym))
                    }
                  />
                  {sym}
                </label>
              ))}
            </div>
          </Card>
        </div>
        {x && (
          <div className="lg:col-span-2">
            <Card title="Exits (ATR + profit ladder)">
              <p className="text-sm text-slate-500 mb-4">
                Exit mode atr, on the closed 5-minute candles of the option bought: an initial SL, an ATR trail under the highest high and
                a ₹-a-lot profit ladder. The SL only rises; a candle closing under it exits. No fixed target. Exit mode fixed keeps the
                premium stop and target above.
              </p>
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <div className="space-y-3">{FIELDS.exits.map(([k, l, t, h]) => field("exits", k, l, t, undefined, h))}</div>
                <div className="space-y-3">
                  {field("exits", "ladder_on", "Profit ladder: lock ₹ a lot as the profit grows", "checkbox", undefined,
                    "Profit a lot = (highest high since entry - entry) x lot size. The lock applies from the next closed candle.")}
                  <table className="text-sm">
                    <thead>
                      <tr className="text-xs text-slate-500 text-left">
                        <th className="pb-1 pr-3">Profit reaches (₹/lot)</th>
                        <th className="pb-1 pr-3">Lock (₹/lot)</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {x.ladder.map((row: (number | null)[], i: number) => (
                        <tr key={i}>
                          {[0, 1].map((j) => (
                            <td key={j} className="pb-1 pr-3">
                              {numBox(row[j], (v) => set("exits", "ladder", x.ladder.map((r: any[], n: number) => (n === i ? r.map((c, m) => (m === j ? v : c)) : r))))}
                            </td>
                          ))}
                          <td className="pb-1">
                            <button onClick={() => set("exits", "ladder", x.ladder.filter((_: any, n: number) => n !== i))} className="text-xs text-red-600 hover:underline">
                              Remove
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <button
                    onClick={() => {
                      const last = x.ladder[x.ladder.length - 1];
                      set("exits", "ladder", [...x.ladder, last ? [last[0] + (x.ladder_every || 500), last[1] + (x.ladder_add || 0)] : [500, 0]]);
                    }}
                    className="text-xs text-indian-green hover:underline"
                  >
                    + Add row
                  </button>
                  <p className="text-xs text-slate-400">1 to 12 rows; profit levels rising, each lock below its level and never below the row before.</p>
                  <div className="flex flex-wrap items-center gap-2 text-sm text-slate-700">
                    Beyond the last row: every ₹ {numBox(x.ladder_every, (v) => set("exits", "ladder_every", v))} more locks ₹{" "}
                    {numBox(x.ladder_add, (v) => set("exits", "ladder_add", v))} more
                  </div>
                  <p className="text-sm text-slate-700 pt-3">Lot size per index (empty = Angel's contract lot size)</p>
                  <div className="flex flex-wrap gap-4 text-sm">
                    {["NIFTY", "SENSEX", "BANKNIFTY"].map((sym) => (
                      <label key={sym} className="flex items-center gap-2">
                        {sym} {numBox(x.lot_size?.[sym], (v) => set("exits", "lot_size", { ...x.lot_size, [sym]: v }))}
                      </label>
                    ))}
                  </div>
                  <p className="text-xs text-slate-400">
                    The ladder counts ₹ a lot with this size. A value that differs from Angel's lot size blocks new trades on that index, so
                    the ₹ ladder can never disagree with the real quantity.
                  </p>
                </div>
              </div>
              <h3 className="text-sm font-semibold text-slate-700 mt-6 mb-2">Per strategy (empty = the shared value, shown greyed; clearing a value removes the override)</h3>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-slate-200 text-xs text-slate-500 text-left">
                      {["Strategy", "Exit mode", "ATR trail (x ATR)", "Min hold (candles)", "Trend confirm (candles)"].map((h) => (
                        <th key={h} className="pb-2 pr-3">{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(s.strategies).map(([key, cfg]: any) => {
                      const o = x.per_strategy?.[key] || {};
                      const put = (k: string, v: any) => set("exits", "per_strategy", { ...x.per_strategy, [key]: { ...o, [k]: v } });
                      return (
                        <tr key={key} className="border-b border-slate-50">
                          <td className="py-2 pr-3">{cfg.name}</td>
                          <td className="py-2 pr-3">
                            <select value={o.mode ?? ""} onChange={(e) => put("mode", e.target.value || null)} className={box}>
                              <option value="">shared ({x.mode})</option>
                              <option value="atr">atr</option>
                              <option value="fixed">fixed</option>
                            </select>
                          </td>
                          {["trail_mult", "min_hold", "confirm_bars"].map((k) => (
                            <td key={k} className="py-2 pr-3">{numBox(o[k], (v) => put(k, v), String(x[k]))}</td>
                          ))}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        )}
        {Object.entries(s.strategies).map(([key, cfg]: any) => (
          <Card key={key} title={`${cfg.name} (${key})`}>
            <div className="grid grid-cols-2 gap-3">
              {Object.keys(cfg)
                .filter((k) => k !== "name")
                .map((k) => field("strategies", k, k.replace(/_/g, " "), typeof cfg[k] === "number" ? "number" : "text", key))}
            </div>
          </Card>
        ))}
      </div>
    </>
  );
};
