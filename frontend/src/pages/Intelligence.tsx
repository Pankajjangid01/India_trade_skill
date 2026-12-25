// Live intelligence of every index, pushed with the snapshot every 2 s (backend engine.intelligence).
import { useState } from "react";
import { useTraderStore } from "../store/useTraderStore";
import { AlertBanner, Card } from "../components/ui";
import { IntelPanel } from "../components/intel";
import { Hint, HowTo } from "../components/help";

export const IntelligencePage = () => {
  const snap = useTraderStore((s) => s.snap);
  const views = snap?.intel || {};
  const syms = Object.keys(views);
  const [sel, setSel] = useState<string | null>(null);
  const cur = sel && views[sel] ? sel : syms[0];
  return (
    <>
      <h1 className="text-2xl font-bold text-slate-900 mb-1">Smart Intelligence</h1>
      <p className="text-sm text-slate-500 mb-4">
        Pre-market bias from 09:00, then every closed 1-minute bar: 15m direction, 5m setup, 1m entry, futures order flow (live tick-rule
        delta, book imbalance), OI build-up and the option chain, scored 0–100 with every reason. Live evidence always overrides the
        pre-market bias. Paper trading only.
      </p>
      <HowTo title="How to read this page">
        <p><b>Pre-market</b> (09:00-09:15): yesterday's high/low/close, CPR, gap and India VIX give a starting bias. It is only a guess: the live market overrides it.</p>
        <p><b>Timeframes</b>: 15m = the direction, 5m = the setup, 1m = the moment to enter. "up"/"down" in green/red; trades go with them.</p>
        <p><b>Order flow</b><Hint k="order_flow" /> and <b>OI</b><Hint k="oi" />: who is pushing (buyers or sellers) and whether fresh positions are being built.</p>
        <p><b>Score</b><Hint k="score" />: each setup gets 0-100 from these layers. A trade needs the minimum score and no veto (red reasons). "Why not" tells you what is missing.</p>
        <p>Tick <b>Learning mode</b> for a plain explanation of every line.</p>
      </HowTo>
      {!syms.length && (
        <AlertBanner message="No intelligence yet: it runs from 09:00 IST on trading days while the engine is running (Angel One session + feed)." />
      )}
      <div className="flex gap-2 mb-4">
        {syms.map((s) => (
          <button
            key={s}
            onClick={() => setSel(s)}
            className={`px-3 py-1.5 rounded-lg text-sm font-medium border ${s === cur ? "bg-slate-900 text-white" : "bg-white text-slate-700 border-slate-200"}`}
          >
            {s}
          </button>
        ))}
      </div>
      {cur && (
        <Card title={`${cur} — what the bot sees now`}>
          <IntelPanel v={views[cur]} />
        </Card>
      )}
    </>
  );
};
