// Guide: what each page is for, how to start, what each strategy does, and every term in plain words.
import { Link } from "react-router-dom";
import { Card } from "../components/ui";
import { GLOSSARY } from "../components/help";

const PAGES: [string, string, string][] = [
  ["/", "Dashboard", "Today at a glance: index prices, the engine's state, open paper trades and today's P&L."],
  ["/intel", "Smart Intelligence", "What the bot thinks right now for each index: pre-market bias, 1m/5m/15m trend, order flow, OI, the score of every setup and why it trades or waits. Turn on Learning mode for beginner explanations."],
  ["/replay", "Replay", "Pick any past date and watch the bot trade it minute by minute, as it would have live, with paper trades. Good for learning and for checking a strategy on a day you remember."],
  ["/lab", "Accuracy Lab", "Test every strategy over many days at once (up to a year) at 1, 2 and 3 lots, with train/test and random windows, and optionally let the optimizer pick better settings."],
  ["/signals", "Signals", "Every signal the strategies produced today and whether it was taken, rejected (and why) or blocked by a risk rule."],
  ["/positions", "Trades", "Every paper trade: entry, exit, the reason it closed, charges and net P&L."],
  ["/lorentzian", "Lorentzian ML", "The machine-learning strategy's own view: its prediction, neighbours and kernel line."],
  ["/backtest", "Backtest", "The older research tools: per-strategy backtests on index bars."],
  ["/settings", "Settings", "Every limit and strategy setting. Start with the Profit lock (₹ per lot) and Account cards; each field has a short explanation."],
];

const STRATEGIES: [string, string, string][] = [
  ["Smart AI (SMART)", "on · NIFTY, SENSEX", "Multi-timeframe scalping: 15m gives the direction, 5m the setup, 1m the entry. Trades only when the confirmations (structure, order flow, OI, trend, volume, walls) score high enough and nothing vetoes it. Setups on: opening drive, VWAP reclaim, 15m trend."],
  ["ORB", "on · all indices", "Opening Range Breakout: the high and low of 09:15-09:30; a 5-minute close above the high buys a CE, below the low buys a PE. With the 5m trend filter."],
  ["Lorentzian ML", "on · all indices", "A machine-learning classifier (nearest neighbours in Lorentzian distance on RSI, WaveTrend, CCI, ADX) on 5-minute bars, with a kernel trend line. With the 5m trend filter."],
  ["Runner", "off (turn on in Settings)", "For trend days: once the index has moved 0.5% from the open, buys the 5-minute close at a new day high (or sells at a new day low), stop 0.4%, then trails 0.3% from the best and holds to 15:10. About 50% of trades win, but winners are several times the losers. One year (model premium): 378 trades, PF 1.47."],
  ["EMA Pullback", "off", "Buys a pullback to the 9 EMA in a 9/21 EMA trend. Off: over a year it won 71% of trades but lost money overall (PF 0.55) with every setting tried."],
  ["EMA + ORB", "off", "The EMA trend plus the opening-range breakout. Off: lost money overall over a year (PF 0.7)."],
  ["OI + PCR", "as set", "Option-chain open interest and put-call ratio. It cannot be replayed: Angel One keeps no past option chains, so it is only judged live."],
];

export const GuidePage = () => (
  <>
    <h1 className="text-2xl font-bold text-slate-900 mb-1">Guide</h1>
    <p className="text-sm text-slate-500 mb-4">What everything means and how to use it. Every (i) icon in the app shows the same explanations.</p>
    <Card title="Start in 5 steps">
      <ol className="list-decimal ml-5 space-y-2 text-sm text-slate-700">
        <li>Put your Angel One details in <code>backend/.env</code> (API key, client code, MPIN, TOTP secret) and run <code>./start.sh</code>. All market data comes from Angel One.</li>
        <li>Open <Link to="/settings" className="text-blue-700 underline">Settings</Link>: set your capital, max loss per trade and the <b>profit lock in ₹ per lot</b> (default ₹200, smart lock keeps 40% → 80% as the profit grows).</li>
        <li>Open <Link to="/replay" className="text-blue-700 underline">Replay</Link>, pick yesterday and press Start: see how the bot would have traded it and why.</li>
        <li>Open <Link to="/lab" className="text-blue-700 underline">Accuracy Lab</Link>: the card at the top shows the one-year test of the default settings. Run your own period if you like.</li>
        <li>During market hours watch <Link to="/intel" className="text-blue-700 underline">Smart Intelligence</Link> and <Link to="/" className="text-blue-700 underline">Dashboard</Link>. Trades are paper trades: no real order is ever placed.</li>
      </ol>
    </Card>
    <Card title="How a trade is managed">
      <ol className="list-decimal ml-5 space-y-1 text-sm text-slate-700">
        <li>A strategy gives a signal; the intelligence scores it and rejects weak ones, ones against the trend, or ones without room to move.</li>
        <li>Risk checks: trades per day, daily loss, losses in a row.</li>
        <li>Lots: the bot decides 1 up to your maximum from this trade's stop and your current balance (max loss % of the balance ÷ the loss per lot at the stop), never more than the capital cap or the free cash, and only 1 lot after 2 losses in a row.</li>
        <li>The option bought: the strike near delta 0.45 of the nearest expiry (the next expiry on an expiry day).</li>
        <li>While open, whichever comes first: the max-loss index stop, the ATR trailing stop-loss, the points lock (index points), the profit lock (₹ per lot), the strategy's own exit, or the flat-by time.</li>
      </ol>
    </Card>
    <Card title="The pages">
      <table className="w-full text-sm">
        <tbody>
          {PAGES.map(([to, name, what]) => (
            <tr key={to} className="border-t border-slate-100 align-top">
              <td className="py-2 pr-4 whitespace-nowrap"><Link to={to} className="font-medium text-blue-700">{name}</Link></td>
              <td className="py-2 text-slate-700">{what}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
    <Card title="The strategies">
      <table className="w-full text-sm">
        <tbody>
          {STRATEGIES.map(([name, state, what]) => (
            <tr key={name} className="border-t border-slate-100 align-top">
              <td className="py-2 pr-4 whitespace-nowrap font-medium">{name}<span className="block text-xs text-slate-500 font-normal">{state}</span></td>
              <td className="py-2 text-slate-700">{what}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
    <Card title="Words used in the app">
      <dl className="grid md:grid-cols-2 gap-x-8 gap-y-3 text-sm">
        {Object.values(GLOSSARY).map(([term, text]) => (
          <div key={term}>
            <dt className="font-semibold text-slate-900">{term}</dt>
            <dd className="text-slate-600">{text}</dd>
          </div>
        ))}
      </dl>
    </Card>
  </>
);
