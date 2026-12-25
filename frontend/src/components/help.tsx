// Plain-language help: one glossary for the whole UI, a small (i) hint that shows a term's meaning on hover or click,
// and a "How to read this" box for the pages with many numbers.
import { Info } from "lucide-react";
import { useState, type ReactNode } from "react";

export const GLOSSARY: Record<string, [string, string]> = {
  win_rate: ["Win rate", "Out of 100 trades, how many ended with a profit after all charges (brokerage, STT, GST, exchange fees). 75% = 75 of 100 trades made money."],
  pf: ["Profit factor (PF)", "Total rupees won ÷ total rupees lost. Above 1 = the strategy makes money overall; 1.5 = it wins ₹1.50 for every ₹1 it loses. A high win rate with PF under 1 still loses money (small wins, big losses)."],
  net: ["Net P&L", "Profit or loss in rupees after all charges, added over every trade."],
  drawdown: ["Max drawdown (Max DD)", "The biggest fall from a profit high to a later low along the way. It shows how much you must be ready to see go against you before it recovers."],
  train: ["Train period", "The first 60% of the days. Settings are chosen by looking at these days only."],
  test: ["Test period", "The last 40% of the days, which the settings never saw. If a strategy still wins here, the result is not just luck from tuning. Trust the test numbers more."],
  windows: ["Random windows", "Many random stretches of N trading days (for example 20 days starting on a random date). 'median' is the typical win rate, 'worst' the unluckiest stretch, '% of windows ≥ 70' how often a stretch reached 70%. Short stretches swing more."],
  lots: ["Lots", "How many lots a trade buys (1 to 3). The win rate stays the same at every lot size; rupees and drawdown grow with the lots."],
  lots_auto: ["Lots: the bot decides", "You set the maximum (1 to 3); the bot decides each trade. It risks at most your 'max loss per trade' % of the current balance, so a trade with a wide stop or an expensive premium gets fewer lots, and never spends more than the capital cap or the free cash. After 2 losses in a row, or once half the daily loss limit is used, it drops to 1 lot; while the balance is under 95% of the capital it takes one lot fewer. Balance = capital + all closed paper P&L, so profits raise the budget and losses shrink it."],
  min_move: ["Minimum move", "Index points a scalp should be able to give: NIFTY 15, SENSEX 30, BANKNIFTY 35. A milestone and a filter (no trade if there is no room for it), not a fixed target."],
  points_lock: ["Points lock", "Once the index has moved 'lock at' × the minimum move in your favour, the stop jumps to entry + 'keep' × the minimum move and then follows the best price at 'trail' × the minimum move. It only ever moves the stop in your favour."],
  rupee_lock: ["Profit lock (₹ per lot)", "Once a trade has made this much net profit per lot (default ₹200), it keeps part of the best profit and closes if the profit falls back to that level. The part kept grows with the profit (smart lock): 40% at ₹200, 60% at ₹700, 80% from ₹1,200 a lot. 0 turns it off."],
  max_loss: ["Max loss (× minimum move)", "An index stop this many minimum moves away from the entry (2.5 × 15 = 37.5 NIFTY points). It cuts a strategy's own wider stop. 0 = only the strategy's own stop."],
  trend_filter: ["Trend filter", "Skip a signal that goes against the 5-minute (or 15-minute) trend. 'off' takes every signal."],
  trailing: ["Trailing stop-loss", "The ATR trailing stop on the option premium (Exits card): it follows the price up and never moves down."],
  score: ["Score (0-100)", "How many confirmations agree: price structure, order flow, OI, trend, volume, option walls, ML. 80+ strong, under 70 no trade."],
  order_flow: ["Order flow", "Who is more aggressive, buyers or sellers, measured on the index futures: live from every tick (a trade on an uptick = buyer), in Replay from the candles (marked 'proxy')."],
  oi: ["OI build-up", "Futures open interest vs price: long build-up (price up, OI up), short covering (price up, OI down), short build-up (price down, OI up), long unwinding (price down, OI down)."],
  dte: ["DTE", "Days to expiry of the option bought. Fewer days = faster time decay (theta)."],
  premium_model: ["Modelled premium", "Angel One keeps no prices of expired options, so Replay prices the option with Black-Scholes on the real index: India VIX as volatility, the real days to expiry, the strike near delta 0.45. The index moves and the decisions are real; the rupees are an estimate."],
  expiry_contract: ["Expiry-day contract", "On an expiry day the bot buys the next expiry, because the expiring option loses its time value very fast by 15:30."],
  paper: ["Paper trading", "Simulated trades only. The bot never places a real order."],
};

export const Hint = ({ k, text }: { k?: string; text?: string }) => {
  const [open, setOpen] = useState(false);
  const g = k ? GLOSSARY[k] : null;
  const body = text || (g ? g[1] : "");
  if (!body) return null;
  return (
    <span className="relative inline-block align-middle" onMouseLeave={() => setOpen(false)}>
      <button type="button" aria-label={g ? `What is ${g[0]}?` : "Help"} title={body} onClick={(e) => { e.preventDefault(); setOpen(!open); }}
        className="ml-1 text-slate-400 hover:text-slate-700">
        <Info className="w-3.5 h-3.5" />
      </button>
      {open && (
        <span className="absolute z-20 left-0 top-5 w-72 p-3 rounded-lg bg-slate-900 text-white text-xs font-normal normal-case leading-relaxed shadow-lg">
          {g && <span className="block font-semibold mb-1">{g[0]}</span>}
          {body}
        </span>
      )}
    </span>
  );
};

// a column title with its hint
export const Th = ({ children, k }: { children: ReactNode; k?: string }) => (
  <th className="py-1 whitespace-nowrap">{children}{k && <Hint k={k} />}</th>
);

export const HowTo = ({ title = "How to read this", children }: { title?: string; children: ReactNode }) => {
  const [open, setOpen] = useState(false);
  return (
    <div className="mb-4 rounded-lg border border-blue-100 bg-blue-50 text-sm text-blue-900">
      <button type="button" onClick={() => setOpen(!open)} className="w-full text-left px-4 py-2 font-medium flex items-center gap-2">
        <Info className="w-4 h-4" /> {title} <span className="ml-auto text-xs">{open ? "hide" : "show"}</span>
      </button>
      {open && <div className="px-4 pb-3 space-y-1 leading-relaxed">{children}</div>}
    </div>
  );
};
