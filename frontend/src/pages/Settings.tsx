import { useEffect, useState } from "react";
import { api } from "../services/api";
import { Card } from "../components/ui";
import { Hint, HowTo } from "../components/help";

const STRAT_ABOUT: Record<string, string> = {
  SMART: "Multi-timeframe scalping with the intelligence score (15m direction, 5m setup, 1m entry).",
  ORB: "Opening Range Breakout: a 5-minute close outside the 09:15-09:30 range.",
  EMA_PULLBACK: "Pullback to the 9 EMA inside a 9/21 EMA trend. Off by default: lost money over a year with every setting tried.",
  EMA_ORB: "EMA trend + opening-range breakout. Off by default: lost money over a year.",
  OI_PCR: "Option-chain OI and put-call ratio. Cannot be replayed (no past option chains): judged live only.",
  LORENTZIAN: "Machine-learning classifier on 5-minute bars with a kernel trend line.",
  RUNNER: "Trend-day runner: on a day already up (down) move % from its open, buys the 5-minute close at a new day high (low) above (below) the day's average, stop stop % away, then trails trail % from the best and holds to the flat-by time. About half its trades win, but the winners are big. Off by default: turn it on to use it.",
};

// Loaded from and saved to the backend (trader/config.json). Nothing is kept in the browser.
const FIELDS: Record<string, [string, string, string, string?][]> = {
  account: [
    ["capital_inr", "Capital (₹)", "number"],
    ["risk_per_trade_pct", "Max loss per trade (% of capital)", "number"],
    ["max_daily_loss_pct", "Daily loss limit (% of capital, realised)", "number"],
    ["max_trades_per_day", "Max trades per day (all strategies)", "number"],
    ["max_lots_per_trade", "Max lots per trade (1 to 3; the bot decides how many up to this)", "number"],
    ["lot_mode", "Lot sizing", "text"],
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

// the per-strategy exit and filter settings (app/intel.py lock_stop / loss_stop / trend_veto); units: the index's
// minimum move (NIFTY 15, SENSEX 30, BANKNIFTY 35 points)
const STRAT_HELP: Record<string, string> = {
  enabled: "turn this strategy on or off",
  symbols: "which indices it trades (comma-separated: NIFTY,SENSEX,BANKNIFTY)",
  target_r: "the plan's target in R (risk multiples); with exit mode atr the trailing exits decide, not this target",
  max_trades_per_day: "most trades this strategy takes in a day",
  trail_trigger_r: "index trailing stop: start once the trade is this x the risk in profit (0 = off)",
  trail_r: "index trailing stop distance in R (0 = break-even)",
  entry_start: "no entries before this time",
  start_after: "no entries before this time",
  fast: "fast EMA length (5-minute bars)",
  slow: "slow EMA length (5-minute bars)",
  pullback_bars: "bars the pullback to the fast EMA may take",
  cooldown_bars: "bars to wait after a signal before the next one on the same side",
  min_risk_pct: "skip signals whose stop is closer than this % of the price",
  max_risk_pct: "skip signals whose stop is further than this % of the price",
  move_pct: "RUNNER: the day must already have moved this % from its open",
  stop_pct: "RUNNER: index stop this % from the entry",
  trail_pct: "RUNNER: once this % in profit, the stop follows the best price at this %",
  slope_bars: "RUNNER: the day's average must be rising (falling) over this many 5-minute bars",
  entry_end: "no new trades after this time (empty = the Session cutoff)",
  stop_rule: "ORB's stop: or-mid (middle of the opening range) or or-opposite (the other side of the range)",
  lock_on: "points lock on top of the trailing stop",
  lock_at_mult: "arm the lock once the index has moved this x the minimum move",
  lock_keep_mult: "then the index stop is at least entry + this x the minimum move",
  lock_trail_mult: "and trails the best price by this x the minimum move",
  max_loss_mult: "index stop this x the minimum move from the entry (0 = only the strategy's own stop)",
  trend_filter: "reject signals against the 5m / 15m trend",
};

// the intelligence's settings in plain words (config "intel", backend app/intel.py DEFAULTS)
const INTEL_HELP: Record<string, string> = {
  min_score: "a SMART setup trades only at this score (0-100) or more",
  confirm_min_score: "every other strategy's signal needs this intelligence score or it is rejected",
  confirm_strategies: "check every strategy's signal with the intelligence (score + vetoes)",
  conflict_gap: "if buy and sell score within this many points of each other: conflict, no trade",
  cooldown_min: "minutes between two SMART signals on the same index",
  max_signals_per_day: "most SMART signals a day per index",
  start: "SMART's first entry time", last_entry: "SMART's last entry time",
  chop_crosses: "the price crossed VWAP this often in 30 minutes = choppy, no trade",
  htf_veto: "no SMART trade against a strong 15-minute trend",
  of_veto: "no trade when futures order flow clearly goes the other way",
  of_veto_delta: "how strong the opposite order flow must be to veto (0-1)",
  of_divergence_veto: "no trade when price and order flow disagree (divergence)",
  of_min_score_1m: "a 1-minute entry needs at least this much order-flow support (0-1)",
  min_risk_mult: "the smallest stop, x the minimum move", room_veto_mult: "no trade if the next level is closer than this x the minimum move",
  lock_on: "points lock fallback for strategies without their own", lock_at_mult: "fallback: arm at this x the minimum move",
  lock_keep_mult: "fallback: keep this x the minimum move", lock_trail_mult: "fallback: trail by this x the minimum move",
  max_loss_mult: "fallback max loss, x the minimum move (0 = off)",
  OPENING_DRIVE: "setup: strong first 25 minutes with order flow", BREAK_RETEST: "setup: break of a level, then a retest (off: lost money in tests)",
  MOMENTUM_1M: "setup: 1-minute momentum burst (off: lost money in tests)", PULLBACK_5M: "setup: 5-minute pullback in trend (off: lost money over a year)",
  VWAP_RECLAIM: "setup: price takes back VWAP with the trend", TREND_15M: "setup: 15-minute trend continuation",
};
const helpFor = (k: string) =>
  INTEL_HELP[k] ?? (k.startsWith("w_") ? "weight of this layer in the 0-100 score" :
    k.startsWith("min_move_") ? "minimum move in index points: a milestone and room filter, not a fixed exit" :
      k.startsWith("max_risk_") ? "widest SMART stop in index points for this index" : undefined);

export const SettingsPage = () => {
  const [s, setS] = useState<any>(null);
  const [loaded, setLoaded] = useState<any>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const [bench, setBench] = useState<any>(null);
  const [acct, setAcct] = useState<any>(null);
  const show = (x: any) => {
    setS(x);
    setLoaded(x);
  };

  useEffect(() => {
    api.settings().then(show).catch((e) => setMsg({ ok: false, text: e.message }));
    api.labBenchmark().then(setBench).catch(() => {});
    api.account().then(setAcct).catch(() => {});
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
      for (const sec of ["account", "session", "exit", "paper", "intel"]) {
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
        ) : k === "lot_mode" ? (
          <select value={v || "auto"} onChange={(e) => set(sec, k, e.target.value)} className={input}>
            <option value="auto">auto: the bot decides 1 to max lots per trade (its stop vs your max loss on the balance, losses today, free cash)</option>
            <option value="fixed">fixed: always the max lots (the money limits still apply)</option>
          </select>
        ) : k === "trend_filter" ? (
          <select value={v} onChange={(e) => set(sec, k, e.target.value, strat)} className={input}>
            <option value="off">off (no trend filter)</option>
            <option value="5m">5m (no trade against the 5-minute trend)</option>
            <option value="15m">15m (no trade against the 15-minute trend)</option>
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
      <HowTo title="New here? How Settings work">
        <p>Change a value and press <b>Save</b> (top right). The engine uses it from its next cycle; nothing else needs a restart.</p>
        <p>The defaults are the best settings found on a one-year test (see Accuracy Lab). Start with the <b>Profit lock</b> and <b>Account</b> cards; leave the rest unless you have tested a change in Replay or the Accuracy Lab.</p>
        <p>All trades are paper trades: no real order is ever placed. See <b>Guide &amp; help</b> in the menu for every term.</p>
      </HowTo>
      <Card title="Profit lock (₹ per lot)">
        <div className="grid md:grid-cols-2 gap-4">
          {field("exit", "profit_lock_rs_per_lot", "Lock profit once a trade makes this much a lot (₹, after charges; 0 = off)", "number", undefined,
            "Default ₹200. With 2 lots the trade locks at ₹400 in total.")}
          {field("exit", "profit_lock_keep_pct", "Then keep at least this % of the best profit", "number", undefined,
            "Default 40% right at the lock: a trade at ₹200 a lot closes if it falls back to ₹80.")}
          {field("exit", "profit_lock_keep_max_pct", "Smart lock: a bigger profit keeps up to this %", "number", undefined,
            "Default 80%. The % kept rises step by step as the profit grows (set it equal to the % above for a flat lock).")}
          {field("exit", "profit_lock_ramp_x", "... reached when the profit is this many times the lock", "number", undefined,
            "Default 6: at ₹1,200 a lot (6 x ₹200) it keeps 80% = ₹960; at ₹700 it keeps 60% = ₹420.")}
        </div>
        <p className="text-xs text-slate-500 mt-3">
          Works together with the stop-loss, the ATR trailing stop and each strategy's points lock (Strategy cards below): whichever is
          tighter closes the trade. Stops only ever move in your favour.<Hint k="rupee_lock" />
        </p>
      </Card>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <Card title="Account & risk limits">
          {acct && (
            <div className="grid grid-cols-3 gap-2 mb-4 text-sm">
              <div className="rounded bg-slate-50 p-2"><span className="block text-xs text-slate-500">Balance</span>₹{Math.round(acct.balance).toLocaleString("en-IN")}</div>
              <div className="rounded bg-slate-50 p-2"><span className="block text-xs text-slate-500">In open trades</span>₹{Math.round(acct.open_cost).toLocaleString("en-IN")}</div>
              <div className="rounded bg-slate-50 p-2"><span className="block text-xs text-slate-500">Free cash</span>₹{Math.round(acct.free_cash).toLocaleString("en-IN")}</div>
              <p className="col-span-3 text-xs text-slate-500">
                Balance = capital + every closed paper trade's net P&amp;L. Lots are sized on the balance: the max loss % and capital cap %
                apply to it, and a trade never costs more than the free cash.<Hint k="lots_auto" />
              </p>
            </div>
          )}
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
        {s.intel && (
          <Card title="Smart Intelligence: decision, order flow, points lock (every strategy)">
            <p className="text-xs text-slate-500 mb-3">
              min score = the confluence score (0-100) a SMART setup needs; confirm min score = what every other strategy's signal
              needs (confirm strategies on). min move / max risk are index points per index: the minimum move is a milestone and a
              room filter, never a fixed exit. Points lock: once the index moves lock at x min move, the stop goes to entry + keep x
              min move, then trails by trail x min move. w_* = layer weights. Tune these with the Accuracy Lab's optimizer.
            </p>
            <div className="grid grid-cols-3 gap-3">
              {Object.keys(s.intel).map((k) =>
                field("intel", k, k.replace(/_/g, " "), typeof s.intel[k] === "number" ? "number" : "text", undefined, helpFor(k)))}
            </div>
          </Card>
        )}
        {Object.entries(s.strategies).map(([key, cfg]: any) => (
          <Card key={key} title={`${cfg.name} (${key})`}>
            <p className="text-sm text-slate-600 mb-1">{STRAT_ABOUT[key]}</p>
            {(() => {
              const m = bench?.by_lots?.["1"]?.[key] || bench?.off_by_default?.[key];
              return m ? (
                <p className="text-xs mb-3">
                  <span className="px-2 py-0.5 rounded bg-slate-100 text-slate-700">
                    1-year test ({bench.dates[0]} to {bench.dates[1]}): {m.trades} trades · win rate {m.win_rate}% · PF {m.profit_factor ?? "—"} · net ₹{Math.round(m.net_pnl).toLocaleString("en-IN")} a lot
                  </span>
                  <Hint k="pf" />
                </p>
              ) : <p className="text-xs text-slate-400 mb-3">No one-year test result for this strategy.</p>;
            })()}
            <div className="grid grid-cols-2 gap-3">
              {Object.keys(cfg)
                .filter((k) => k !== "name")
                .map((k) => field("strategies", k, k.replace(/_/g, " "), typeof cfg[k] === "number" ? "number" : "text", key, STRAT_HELP[k]))}
            </div>
          </Card>
        ))}
      </div>
    </>
  );
};
