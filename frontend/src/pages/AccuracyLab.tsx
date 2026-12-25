// The Accuracy Lab: every enabled strategy replayed over the last N trading days (Angel One data): accuracy per
// strategy at 1, 2 and 3 lots, train / test halves, random N-day windows, and the per-strategy optimizer (chosen on the
// first 60 % of the days, shown on the last 40 %). Backend: app/replay.py Lab; the shipped defaults' one-year run is
// app/benchmark.json.
import { useEffect, useState } from "react";
import { api } from "../services/api";
import { AlertBanner, Badge, Card, Empty, StrategyBadge, inr, pnlClass } from "../components/ui";
import { StrategyTable } from "./Replay";
import { Hint, HowTo, Th } from "../components/help";

const wrClass = (w?: number) => (w == null ? "" : w >= 75 ? "text-green-700 font-bold" : w >= 70 ? "text-green-700" : w >= 60 ? "text-slate-900" : "text-red-700");
const pfClass = (p?: number | null) => (p == null ? "" : p >= 1.2 ? "text-green-700 font-bold" : p >= 1 ? "text-slate-900" : "text-red-700");

// one row per strategy, one column group per lot count
const LotsTable = ({ byLots }: { byLots: Record<string, Record<string, any>> }) => {
  const lots = Object.keys(byLots || {});
  const names = Array.from(new Set(lots.flatMap((l) => Object.keys(byLots[l] || {}))));
  return (
    <table className="w-full text-sm">
      <thead>
        <tr className="text-left text-xs text-slate-500">
          <th className="py-1">Strategy</th><th>Trades</th><Th k="win_rate">Win rate</Th><Th k="pf">PF</Th>
          {lots.map((l, i) => <Th key={l} k={l === "auto" ? "lots_auto" : i === 0 ? "net" : undefined}>Net · {l === "auto" ? "auto lots" : `${l} lot${l === "1" ? "" : "s"}`}</Th>)}
          {lots.map((l, i) => <Th key={"d" + l} k={i === 0 ? "drawdown" : undefined}>Max DD · {l}</Th>)}
        </tr>
      </thead>
      <tbody>
        {names.map((k) => {
          const m = byLots[lots[0]][k] || {};
          return (
            <tr key={k} className="border-t border-slate-100">
              <td className="py-1.5"><StrategyBadge k={k} /></td>
              <td>{m.trades}</td>
              <td className={wrClass(m.win_rate)}>{m.win_rate}%</td>
              <td className={pfClass(m.profit_factor)}>{m.profit_factor ?? "—"}</td>
              {lots.map((l) => <td key={l} className={pnlClass(byLots[l][k]?.net_pnl)}>{inr(byLots[l][k]?.net_pnl, true)}</td>)}
              {lots.map((l) => <td key={"d" + l} className="text-slate-500">{inr(byLots[l][k]?.max_drawdown)}</td>)}
            </tr>
          );
        })}
      </tbody>
    </table>
  );
};

const SplitTable = ({ train, test }: { train: Record<string, any>; test: Record<string, any> }) => (
  <table className="w-full text-sm">
    <thead><tr className="text-left text-xs text-slate-500"><th className="py-1">Strategy</th><Th k="train">Train trades</Th><th>Train win</th><th>Train PF</th><Th k="test">Test trades</Th><th>Test win</th><th>Test PF</th><th>Test net</th></tr></thead>
    <tbody>
      {Array.from(new Set([...Object.keys(train || {}), ...Object.keys(test || {})])).map((k) => (
        <tr key={k} className="border-t border-slate-100">
          <td className="py-1.5"><StrategyBadge k={k} /></td>
          <td>{train?.[k]?.trades ?? 0}</td><td className={wrClass(train?.[k]?.win_rate)}>{train?.[k]?.win_rate ?? "—"}%</td><td className={pfClass(train?.[k]?.profit_factor)}>{train?.[k]?.profit_factor ?? "—"}</td>
          <td>{test?.[k]?.trades ?? 0}</td><td className={wrClass(test?.[k]?.win_rate)}>{test?.[k]?.win_rate ?? "—"}%</td><td className={pfClass(test?.[k]?.profit_factor)}>{test?.[k]?.profit_factor ?? "—"}</td>
          <td className={pnlClass(test?.[k]?.net_pnl)}>{inr(test?.[k]?.net_pnl, true)}</td>
        </tr>
      ))}
    </tbody>
  </table>
);

// random N-day windows: lowest / median win rate and the share of windows at 70 % or more
const WindowsTable = ({ w }: { w: Record<string, any[]> }) => {
  const sizes = Array.from(new Set(Object.values(w || {}).flatMap((v) => v.map((x) => x.days)))).sort((a, b) => a - b);
  return (
    <>
      <table className="w-full text-sm">
        <thead><tr className="text-left text-xs text-slate-500"><th className="py-1">Strategy</th>{sizes.map((n) => <th key={n}>{n} days</th>)}</tr></thead>
        <tbody>
          {Object.entries(w || {}).map(([k, v]) => (
            <tr key={k} className="border-t border-slate-100 align-top">
              <td className="py-1.5"><StrategyBadge k={k} /></td>
              {sizes.map((n) => {
                const x = v.find((y) => y.days === n);
                return (
                  <td key={n} className="text-xs">
                    {x ? (<><span className={wrClass(x.median)}>median {x.median}%</span><br /><span className="text-slate-500">worst {x.min}%</span><br /><span className={x.share_70 >= 80 ? "text-green-700" : "text-slate-500"}>{x.share_70}% of windows ≥ 70</span></>) : "—"}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-xs text-slate-400 mt-2">200 random start dates per window length (windows with 3+ trades). Short windows swing most: a few losses in 5 days move the rate a lot.</p>
    </>
  );
};

export const AccuracyLabPage = () => {
  const [days, setDays] = useState(60);
  const [syms, setSyms] = useState<string[]>(["NIFTY", "BANKNIFTY", "SENSEX"]);
  const [lots, setLots] = useState<number[]>([0, 1, 2, 3]);
  const [optimize, setOptimize] = useState(false);
  const [job, setJob] = useState<any>(null);
  const [bench, setBench] = useState<any>(null);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const running = job?.state === "running";
  useEffect(() => {
    api.lab().then(setJob).catch(() => {});
    api.labBenchmark().then(setBench).catch(() => {});
  }, []);
  useEffect(() => {
    if (!running) return;
    const t = setInterval(() => api.lab().then(setJob).catch(() => {}), 2000);
    return () => clearInterval(t);
  }, [running]);
  const start = async () => {
    setErr(null);
    setMsg(null);
    try {
      setJob(await api.labStart({ days, symbols: syms, optimize, lots }));
    } catch (e: any) {
      setErr(e.message);
    }
  };
  const apply = async () => {
    try {
      await api.labApply();
      setMsg("Saved to each strategy's settings (Settings → Strategies). The engine uses them from its next cycle.");
    } catch (e: any) {
      setErr(e.message);
    }
  };
  const r = job?.result;
  const opt = r?.optimizer;
  return (
    <>
      <h1 className="text-2xl font-bold text-slate-900 mb-1">Accuracy Lab</h1>
      <p className="text-sm text-slate-500 mb-4">
        Replays every enabled strategy over the last N trading days (up to 250, about a year) through the live engine's code, on Angel One
        data. Win rate = trades that netted more than ₹0 after charges. A setting counts as better only if it also makes money (profit
        factor ≥ 1.1) on days it was not tuned on.
      </p>
      {err && <AlertBanner type="error" message={err} />}
      {msg && <AlertBanner message={msg} />}
      <HowTo>
        <p><b>Win rate</b> = how many trades made money after charges. <b>PF</b> (profit factor) = rupees won ÷ rupees lost: above 1 makes money. Look at both: a high win rate with PF under 1 still loses (small wins, big losses).</p>
        <p><b>Train / Test</b>: settings are chosen on the first 60% of the days (train). The last 40% (test) were never used to choose them, so the test numbers show what to expect on new days.</p>
        <p><b>Random windows</b>: the same strategy over many random stretches (5, 10, 20 … 120 trading days). <i>median</i> = typical, <i>worst</i> = the unluckiest stretch. Short stretches swing more.</p>
        <p><b>Lots</b>: <b>auto</b> = the bot decides 1 to 3 per trade from its stop and the running balance (fewer after losses); 1, 2 or 3 = ask for that many, the same risk limits still apply. The win rate is the same at every lot size; rupees and drawdown grow with the lots.</p>
        <p><b>Optimize</b> tries 18 exit settings for each strategy, chooses on the train days and shows the test result of the choice. <b>Apply</b> saves the choices to Settings. Option prices are modelled<Hint k="premium_model" />; the index moves are real.</p>
      </HowTo>

      {bench && (
        <Card title={`Default settings · ${bench.title} · ${bench.dates[0]} to ${bench.dates[1]} · ${bench.days} days · ${bench.symbols.join(", ")}`}>
          <LotsTable byLots={bench.by_lots} />
          {bench.combined && (
            <>
              <p className="text-sm font-medium mt-4 mb-1">All strategies together, ₹{Math.round(bench.capital || 0).toLocaleString("en-IN")} account<Hint k="lots_auto" /></p>
              <table className="w-full text-sm">
                <thead><tr className="text-left text-xs text-slate-500"><th className="py-1">Lots</th><th>Trades</th><Th k="win_rate">Win rate</Th><Th k="pf">PF</Th><Th k="net">Net</Th><Th k="drawdown">Max DD</Th><th>Balance at the end</th><th>Trades at 1 / 2 / 3 lots</th></tr></thead>
                <tbody>
                  {Object.entries(bench.combined).map(([l, m]: any) => (
                    <tr key={l} className="border-t border-slate-100">
                      <td className="py-1 font-medium">{l === "auto" ? "auto (bot decides)" : `max ${l}`}</td><td>{m.trades}</td><td>{m.win_rate}%</td><td>{m.profit_factor}</td>
                      <td className={pnlClass(m.net_pnl)}>{inr(m.net_pnl, true)}</td><td className="text-slate-500">{inr(m.max_drawdown)}</td>
                      <td>{inr(m.balance_end)}</td><td className="text-slate-500">{m.lots_used["1"]} / {m.lots_used["2"]} / {m.lots_used["3"]}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
          <p className="text-sm font-medium mt-4 mb-1">Train ({bench.split.train[0]} … {bench.split.train[1]}) vs test (from {bench.split.test_from}, not tuned on)</p>
          <SplitTable train={bench.train_by} test={bench.test_by} />
          <p className="text-sm font-medium mt-4 mb-1">Random windows<Hint k="windows" /></p>
          <WindowsTable w={bench.windows} />
          {bench.off_by_default && Object.keys(bench.off_by_default).length > 0 && (
            <>
              <p className="text-sm font-medium mt-4 mb-1">Off by default (best settings found still lose money)</p>
              <StrategyTable by={bench.off_by_default} />
            </>
          )}
          <p className="text-xs text-slate-400 mt-2">{bench.model}.</p>
          <ul className="text-xs text-amber-700 mt-1 list-disc ml-5">{(bench.notes || []).map((n: string) => <li key={n}>{n}</li>)}</ul>
        </Card>
      )}

      <Card title="Run">
        <div className="flex flex-wrap items-end gap-4">
          <label className="text-sm">
            <span className="block text-slate-600">Trading days</span>
            <input type="number" min={3} max={250} value={days} onChange={(e) => setDays(+e.target.value)} className="w-24 px-3 py-2 border border-slate-300 rounded-md" />
          </label>
          <div className="text-sm">
            <span className="block text-slate-600">Index</span>
            {["NIFTY", "SENSEX", "BANKNIFTY"].map((k) => (
              <label key={k} className="mr-3">
                <input type="checkbox" checked={syms.includes(k)} onChange={() => setSyms(syms.includes(k) ? syms.filter((x) => x !== k) : [...syms, k])} /> {k}
              </label>
            ))}
          </div>
          <div className="text-sm">
            <span className="block text-slate-600">Lots</span>
            {[0, 1, 2, 3].map((k) => (
              <label key={k} className="mr-3">
                <input type="checkbox" checked={lots.includes(k)} onChange={() => setLots(lots.includes(k) ? lots.filter((x) => x !== k) : [...lots, k].sort())} /> {k === 0 ? "auto" : k}
              </label>
            ))}
            <Hint k="lots_auto" />
          </div>
          <label className="text-sm"><input type="checkbox" checked={optimize} onChange={(e) => setOptimize(e.target.checked)} /> Optimize each strategy (lock, trail, trend filter: 18 settings, slower)</label>
          <button onClick={start} disabled={running || !syms.length || !lots.length} className="bg-indian-green text-white px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50">
            {running ? "Running…" : "Run"}
          </button>
          {running && <Badge tone="blue">{job.phase === "data" ? "fetching Angel One data" : job.phase} · {job.progress} / {job.total}</Badge>}
        </div>
        <p className="text-xs text-slate-400 mt-2">The first run of a long period fetches its candles from Angel One (about 15 minutes for a year); later runs read the cache.</p>
        {job?.state === "error" && <AlertBanner type="error" message={job.error} />}
        {(job?.errors || []).length > 0 && <p className="text-xs text-amber-700 mt-2">Skipped: {job.errors.slice(0, 8).join("; ")}</p>}
      </Card>
      {!r ? (
        <Empty>No run yet.</Empty>
      ) : (
        <>
          <Card title={`Your run · ${r.dates[0]} to ${r.dates[1]} · ${r.days} days · ${r.symbols.join(", ")}`}>
            {r.by_lots ? <LotsTable byLots={Object.fromEntries(Object.entries(r.by_lots).map(([l, v]: any) => [l, v.by_strategy]))} /> : <StrategyTable by={r.by_strategy} />}
            {r.by_lots && (
              <div className="mt-3 text-xs text-slate-600 space-y-1">
                {Object.entries(r.by_lots).map(([l, v]: any) => (
                  <p key={l}>
                    <b>{l === "auto" ? "auto" : `${l} lot${l === "1" ? "" : "s"}`}</b>: balance ₹{Math.round(r.capital || 0).toLocaleString("en-IN")} → ₹{Math.round(v.balance_end ?? 0).toLocaleString("en-IN")}
                    {l === "auto" && v.lots_used && <> · trades at 1 lot {v.lots_used["1"]}, 2 lots {v.lots_used["2"]}, 3 lots {v.lots_used["3"]}</>}
                  </p>
                ))}
              </div>
            )}
            {(r.data_notes || []).length > 0 && <p className="text-xs text-amber-700 mt-2">Data: {r.data_notes.join("; ")}</p>}
          </Card>
          {r.split && (
            <Card title={`Train ${r.split.train[0]} … ${r.split.train[1]} vs test from ${r.split.test_from}`}>
              <SplitTable train={r.split.train_by} test={r.split.test_by} />
            </Card>
          )}
          {r.windows && <Card title="Random windows" right={<Hint k="windows" />}><WindowsTable w={r.windows} /></Card>}
          <Card title={`Exit reasons and P&L · ${r.lots?.[0] ?? 1} lot`}><StrategyTable by={r.by_strategy} /></Card>
          {Object.entries(r.by_symbol || {}).map(([k, by]: any) => (
            <Card key={k} title={k}><StrategyTable by={by} /></Card>
          ))}
          <Card title="SMART by setup">
            <StrategyTable by={r.by_setup} />
          </Card>
          <Card title="Expiry days vs other days">
            <p className="text-sm font-medium">Expiry days</p><StrategyTable by={r.expiry.expiry_day} />
            <p className="text-sm font-medium mt-3">Other days</p><StrategyTable by={r.expiry.other_days} />
          </Card>
          {opt && (
            <Card title={`Optimizer · train ${opt.split.train[0]}..${opt.split.train[1]}, test from ${opt.split.test_from}`}
              right={opt.chosen && <button onClick={apply} className="bg-slate-900 text-white px-3 py-1.5 rounded-lg text-xs">Apply chosen settings</button>}>
              <p className="text-xs text-slate-500 mb-2">{opt.rule}</p>
              {!opt.chosen && <AlertBanner type="warning" message="No setting both won often and made money on the train days: the defaults stay." />}
              {Object.entries(opt.by_strategy || {}).map(([k, rows]: any) => (
                <div key={k} className="mb-4">
                  <p className="text-sm font-medium mb-1"><StrategyBadge k={k} /> {opt.chosen?.[k] ? "" : <span className="text-xs text-amber-700">no setting qualified</span>}</p>
                  <table className="w-full text-xs">
                    <thead><tr className="text-left text-slate-500"><th>lock at</th><th>keep</th><th>trail</th><th>trend</th><th>train trades</th><th>train win</th><th>train PF</th><th>train net</th><th>TEST win</th><th>TEST PF</th><th>TEST net</th></tr></thead>
                    <tbody>
                      {rows.map((x: any, i: number) => (
                        <tr key={i} className={`border-t border-slate-100 ${x.chosen ? "bg-green-50 font-bold" : ""}`}>
                          <td>{x.settings.lock_at_mult}</td><td>{x.settings.lock_keep_mult}</td><td>{x.settings.lock_trail_mult}</td><td>{x.settings.trend_filter}</td>
                          <td>{x.train.trades}</td><td>{x.train.win_rate ?? "—"}%</td><td>{x.train.profit_factor ?? "—"}</td><td>{x.train.net_pnl ?? "—"}</td>
                          <td>{x.test ? `${x.test.win_rate ?? "—"}%` : ""}</td><td>{x.test?.profit_factor ?? ""}</td><td>{x.test?.net_pnl ?? ""}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ))}
            </Card>
          )}
        </>
      )}
    </>
  );
};
