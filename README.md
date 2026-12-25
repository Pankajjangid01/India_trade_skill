# Indian Day Trader

An automated intraday system for NIFTY, SENSEX and BANKNIFTY index options on live
Angel One SmartAPI data. Two independent strategies (Opening Range Breakout and EMA
Trend Pullback) generate signals all session; valid signals become **paper trades**
automatically, with stops, targets, charges and P&L tracked per strategy.

> **Paper trading only. It never places a real order.** The skill pack has no order
> function at all, and `skillpack/tests/test_repo.py` fails the build if any file
> names an order endpoint. Not financial advice.

## Structure

```
backend/                FastAPI + Socket.IO, the engine
  app/main.py           REST API, Socket.IO state push every 2 s, settings validation
  app/engine.py         the engine thread: lifecycle, login, feed supervisor, scan, paper trades
  app/strategies.py     ORB and EMA_PULLBACK as pure functions over closed 5-minute bars
  app/paper.py          entry gate (14:00 cutoff, limits), premium plan, exits, P&L with charges
  app/store.py          SQLite: signals, trades, per-strategy daily stats (never deleted)
  app/sp.py             imports the skill pack in-process
  tests/test_logic.py   offline tests of the rules above + a simulated trading day
frontend/               React + Vite + Tailwind + Zustand; renders backend state only
skillpack/              the Indian Day Trader Skill Pack (stdlib only): SmartAPI client,
                        session, rate limiter, live feed, option chain/pick, sizing, charges
trader/                 runtime folder (git-ignored except config.json): session, tick store,
                        paper.sqlite, caches, logs
```

## Run it

1. Credentials: `cp backend/.env.example backend/.env` (git-ignored) and fill in
   `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET`. Every piece of market data (live, Replay,
   Accuracy Lab) comes from Angel One through these.
2. Once, in market hours (09:15–15:30 IST), confirm what the account can do:
   ```bash
   cd backend
   python ../skillpack/in-setup/firstrun.py probe --key-label main --trader ../trader
   ```
   It writes `trader/state/capabilities.json`; the feed and option pick refuse features it has not confirmed.
3. Start everything: `./start.sh` (Git Bash on Windows, macOS, Linux), or by hand:
   ```bash
   cd backend && python -m venv venv && venv/Scripts/pip install -r requirements.txt   # venv/bin on macOS/Linux
   venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   cd frontend && npm install && npx vite          # UI on http://localhost:5173
   ```

The engine starts with the backend (unless your last action was **Stop**; `AUTO_START=false`
disables it) and then runs every trading day by itself.

## Deploy (Render + Vercel)

The backend, engine and feed run as one Render web service with a disk for `trader/`
([render.yaml](render.yaml)); the UI is static on Vercel and talks to Render directly. Only someone
with the access token can use either: the backend refuses every call and live connection without it,
and on Render it refuses to start without one.

1. **Render**: New → Blueprint → this repo. Fill in `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`,
   `ANGEL_PIN`, `ANGEL_TOTP_SECRET`; leave `CORS_ORIGINS` for step 3. Render generates `APP_TOKEN`
   (Environment tab: that is the token you type into the UI). Starter plan + 1 GB disk, Singapore.
2. **Once, in market hours**, in the service's Shell tab, then restart the service:
   `python skillpack/in-setup/firstrun.py probe --key-label main --trader $TRADER_DIR`
3. **Vercel**: Add New → Project → this repo, root directory `frontend` (Vite). Set
   `VITE_API_URL=https://<service>.onrender.com` and deploy. Put the Vercel address
   (`https://<project>.vercel.app`) in Render's `CORS_ORIGINS` and redeploy Render.
4. Open the Vercel address and enter the token. **Lock** (top right) forgets it in that browser.

Deploys restart the engine and auto-deploy is off: deploy by hand, outside 09:00–15:45 IST. Anyone
who can open the Render dashboard can read the Angel keys and the token, so keep that account to
the people who should trade it.

## Lifecycle

| | what happens |
| --- | --- |
| **Start** | takes an OS file lock (one engine per `trader/` folder: a second backend cannot start a second engine), starts the engine thread, remembers "running" for the next restart |
| **Running** | every 3 s: 09:00–15:45 IST on trading days it logs in once per day (session reuse, token refresh, re-login), keeps the skill pack's live feed (`in-common/feed.py`, the only WebSocket) running and restarts it with backoff if it dies, subscribes the indices and each open trade's option, reads prices from the feed's tick store (REST quote fallback for a stale tick), manages open trades; 09:15–15:30 it runs both strategies on each newly closed 5-minute bar. Outside those hours it idles and resumes by itself |
| **Stop** | ends new signal processing, joins the thread (the API answers only after it has stopped), stops the feed. Open trades stay OPEN in the database |
| **Restart / crash** | trades and signals are in `trader/state/paper.sqlite`; open trades are managed again; a feed left running by a killed backend is adopted (not duplicated) and stopped on the next Stop; signal ids are deterministic, so re-detected signals are never recorded or traded twice; a trade left open from an earlier day is closed at its last price as `SESSION_END_UNMONITORED` |

Errors in one cycle are logged (`trader/state/engine.log`) and shown on the dashboard; the next
cycle runs normally. The skill pack client handles rate limits (a shared limiter at ~70% of the
documented caps, retries with backoff on 403/5xx, a circuit breaker) and expired sessions.

## Strategies

Both run on **closed** 5-minute index bars only: the bar in progress never reaches a strategy,
and malformed bars (non-positive prices, high below open/close, duplicates) are dropped.
Bars come from the live feed, or from `getCandleData` when the feed started after 09:15.

### ORB — Opening Range Breakout
- **Range:** high and low of the 09:15, 09:20 and 09:25 bars (`session.range_end` 09:30).
- **Entry:** the first bar after the range that **closes** above the high (bullish → buy CE) or
  below the low (bearish → buy PE). A close equal to an edge is not a breakout. One signal per
  direction per day.
- **Stop (index):** `or-mid`, the range midpoint (or `or-opposite`, the other edge).
- **Target (index):** entry ± `target_r` (2.0) × risk.

### EMA_PULLBACK — EMA Trend Pullback (complements ORB)
ORB fires once per direction around the open; this one finds continuation entries in an
established trend later in the day, where ORB is silent.
- **Trend:** EMA(9) above EMA(21) and EMA(21) rising over 3 bars (mirror for bearish). EMAs are
  seeded with the previous trading day's bars; if those cannot be fetched the strategy waits
  rather than signal on a different seed.
- **Pullback:** within the previous 3 bars a low touched EMA(9) while every close held above EMA(21).
- **Entry:** from 09:45, the bar that closes above the previous bar's high and above EMA(9)
  (mirror for bearish).
- **Stop (index):** the pullback swing low (high for bearish). Risk must be 0.05–0.6% of price.
- **Target (index):** entry ± 2 × risk. After a signal the same direction waits 6 bars.

### OI_PCR — Intraday OI Shift + PCR Confirmation (off by default, NIFTY only by default)
It waits for option writers to give up a level, instead of guessing direction from price alone.
- **Data:** after every closed bar the engine takes one option-chain record (in-chain's snapshot,
  ±20 strikes of the current expiry: OI per strike, PCR = put OI ÷ call OI of those strikes), kept
  in `trader/state/oi/<INDEX>_<date>.jsonl` so a restart keeps the day's battleground.
- **Battleground (09:15–09:30):** from the 09:30 record, the **call wall** = the strike with the
  most call OI (resistance) and the **put wall** = the most put OI (support).
- **Bullish:** a bar closes at or above the call wall (`near_pct` 0.1% below counts), call OI at the
  wall is **down** at least 1% since 09:30 (call writers covering), put OI at the wall or one strike
  below is **up** at least 5% (put writers stepping in), and PCR is above 1.10 and higher than at
  the previous bar. **Bearish** mirrored at the put wall: put OI unwinds, call OI surges, PCR under
  0.85 and falling.
- **No trade:** a wall reached while its writers keep adding OI (they defend it: the range-bound
  trap) — recorded as a rejected setup with the reason, shown on the dashboard.
- **Stop (index):** the swing low (high for bearish) of the last 3 bars; risk 0.05–0.6% of price.
  **Target:** entry ± 2 × risk. One signal per direction per day.
- **Expiry day:** no signal once the chain rolls to the next expiry
  (`session.expiry_day_last_entry`): its OI is not comparable with the 09:30 battleground.
- **Not backtestable:** Angel One keeps no per-strike OI history, so the time machine and the
  backtest cannot replay it (they say so; with `timemachine.required` false it does not block).
  Its live paper trades build its record. It buys one option (the in-chain pick, delta 0.35–0.55)
  like the others; the debit-spread variant is not modelled.

### LORENTZIAN — Machine Learning: Lorentzian Classification (off by default, own tab)
A standalone port of jdehorty's TradingView indicator (`backend/app/lorentzian.py`), on closed 5-minute
bars, with its five features (RSI 14,1 · WaveTrend 10,11 · CCI 20,1 · ADX 20,2 · RSI 9,1), Lorentzian
distance `Σ ln(1 + |xᵢ − yᵢ|)`, the approximate nearest-neighbor search (k = 8, 2000 bars back), the
volatility / regime (−0.1) / ADX / EMA 200 / SMA 200 filters, Nadaraya-Watson kernel confirmation
(8, 8, 25, lag 2) and the fixed 4-bar or dynamic kernel exits. The source's **expressions** are followed
where its comments differ: the training label is the past 4-bar move inverted (`src[4] < src[0]` → short),
neighbors are the first `max_bars_back` bars with `i % 4 != 0`, the buffers persist across bars, and the
"held < 4 bars" exit branch can never fire. Normalization uses the running min/max (no look-ahead); a test
checks the neighbor search against a line-by-line transcription of the Pine loop.
- **Data:** every trading day the model is built as if the chart were loaded at the open with exactly
  2000 closed bars of history (~27 days), then extended bar by bar. The backtest rebuilds it the same way
  for every day, so live and backtest signals are the same calculation. Source: hlc3.
- **Volume (added rules, outside the original logic):** index candles have no volume, so it is the
  near-month index futures' 5-minute volume. RVOL = volume ÷ SMA(volume, 20). The volume filter (on)
  confirms an entry when RVOL ≥ 1.2 on a futures candle in the trade's direction; an optional sixth ML
  feature (off) is the normalized RVOL. Rejections are shown with their reason.
- **Paper trade:** a confirmed entry goes through the same gate, in-chain pick, in-exit, in-budget and
  in-risk as the others. The indicator has no stop, so the index stop is the 4-bar swing (kept within
  0.05–0.6% of price) with a 3R target; its own exit (4 bars, or a flip, or the kernel with dynamic exits)
  closes the trade at that bar's close if the stops have not.
- **Tab (Lorentzian ML):** prediction score, neighbors, kernel, filtered signal, entry/exit, feature values,
  every filter's status, volume, a chart coloured by the prediction with the kernel line, and the
  four-configuration backtest (no volume filter / volume filter / RVOL feature / both) by
  train-validation-test period. A difference is only called with ≥ 30 trades in each out-of-sample period.
  The futures contract limits volume history to its listing (~2–3 months).
- **Speed:** numpy computes the distances (about 2 million bar pairs a day; a day's build takes ~0.6 s).

### Shared trade rules (all strategies)
- **Option:** `in-chain pick` — nearest expiry, |delta| 0.35–0.55, spread ≤ 3%, volume and OI
  minimums, one lot within the capital cap. Paper entry at the **ask** (realistic fill).
- **Premium stop / target:** 30% (`exit.max_premium_loss_pct`) under the entry; target `target_r` × that risk.
- **Exit:** whichever comes first of premium stop/target, index stop/target, or the flat-by time
  (15:10; 14:45 on the option's expiry day). Exit at the live option LTP.
- **Size:** `in-budget` — lots so that the loss at the premium stop plus round-trip charges stays
  within `risk_per_trade_pct` of capital, split at the exchange freeze limit.
- **P&L:** always (exit − entry) × qty for a bought option, minus brokerage, exchange, SEBI, STT,
  stamp duty and GST from `trader/charges.json` (checked against the broker's calculator by the probe).

## Smart Intelligence (SMART) — `backend/app/intel.py`

One deterministic decision engine, the same code live (every closed 1-minute bar) and in Replay / the Accuracy Lab.
All inputs are Angel One data; a layer whose data is missing says "unavailable" and its weight goes to the others.

- **Pre-market (09:00–09:15):** previous day's high / low / close, pivots and CPR, 20-day trend, the gap of the
  indicative price, India VIX → a bullish / bearish / neutral bias with scenarios. A bias only: the live tape overrides it.
- **No fixed wait:** the previous day's bars seed every timeframe, so a 15-minute trend exists at 09:16. Setups:
  `OPENING_DRIVE` (1m, 09:17–09:40), `BREAK_RETEST` (1m, of the opening range / PDH / PDL / pivots), `MOMENTUM_1M`,
  `PULLBACK_5M`, `VWAP_RECLAIM` (5m), `TREND_15M` (15m). 15m gives direction, 5m the setup, 1m the timing.
- **Order flow (near-month futures, SnapQuote):** live, the feed splits every tick's traded volume by the tick rule
  (uptick = aggressive buyer, downtick = seller) into `book_1m` with the order book's total buy / sell quantity;
  replayed days use a candle proxy (close location × volume) and say so. Delta 5 / 15 min, cumulative delta, delta /
  price divergence, absorption, RVOL, book imbalance. **Vetoes:** delta clearly against, absorption against, divergence
  against, and a 1-minute entry without order-flow support.
- **OI:** futures OI over 5 and 15 minutes (long build-up / short covering / short build-up / long unwinding; getOIData
  in Replay), the option chain's PCR and walls from OI_PCR's records.
- **Score 0–100** (structure 20, order flow 20, OI 20, trend 15, volume 10, walls 10, ML 5) with every reason, an
  invalidation and beginner explanations (Learning mode). Other vetoes: the 15m trend strongly against, no room for the
  minimum move to the next level, a choppy tape, a stop over max risk, both directions scoring alike (conflict).
- **Every strategy is confirmed:** ORB / EMA_PULLBACK / EMA_ORB / OI_PCR / LORENTZIAN signals get the same score and
  are rejected under `intel.confirm_min_score` (55) or on a veto (`intel.confirm_strategies`).
- **Minimum move, not a target:** NIFTY 15, SENSEX 30, BANKNIFTY 35 points (`intel.min_move_*`) is a room filter and a
  milestone. Exits stay the existing trailing machinery (ATR trail, break-even, trend exit). On top, for every strategy,
  the **points lock**: once the index has moved `lock_at_mult` × the minimum move, the index stop goes to entry +
  `lock_keep_mult` × it and then trails by `lock_trail_mult` × it (it only ever raises the stop). SMART also keeps its
  index structure stop.
- Settings: Settings → Smart Intelligence (config `intel`), SMART's paper-trade settings under strategies.

## Replay — `backend/app/replay.py`, page Replay

Any past trading day, minute by minute, at 1x–60x or max speed (pause, +1 minute, stop): Angel One 1-minute index bars
of the day and the day before, daily candles, VIX, the near-month futures' 1-minute volume and getOIData OI (Angel keeps
history of listed contracts only: older days have no futures data and say so), and the option chain records if the live
engine kept that day. The bot never sees a later bar. Signals go through `paper.gate`, trades through the same exits,
1 to 3 lots. Angel One keeps no candles of expired options, so the premium is priced by Black-Scholes on the real index:
IV = the previous day's India VIX (x 1.15 for BANKNIFTY), the contract's real time to expiry (15:30 of its expiry day,
so theta and gamma grow into expiry), the strike nearest the middle of `options.delta_min..delta_max` (the live pick's
rule), and on an expiry day the next expiry (`options.expiry_day_contract` "next", the default, also used live; "same"
keeps the day's own contract until `session.expiry_day_last_entry`). Expiry dates are holiday-adjusted from Angel One's
own daily candles. 0.4 % spread, real charges. Replay trades are kept apart from the live paper record.

## Accuracy Lab — page Accuracy Lab

Every enabled strategy replayed over the last N trading days (up to 250): at 1, 2 and 3 lots; train (first 60 % of the
days) vs test; random N-day windows (5 to 120 days, random starts: worst / median win rate, share of windows at 70 %+);
per index, per SMART setup, expiry vs other days; win rate = net > ₹0 after charges. **Optimize** tries 18 settings per
strategy (points lock arm / keep, trail, trend filter), each strategy choosing its own on the train days (the highest
win rate that still nets money with PF ≥ 1.1 and 10+ trades), shown on the test days; **Apply** saves them to the
strategies' settings. The page also shows the one-year run the defaults were chosen on (`backend/app/benchmark.json`).

### Per-strategy exits and filters (defaults from a one-year Angel One replay)

Every strategy has `lock_on`, `lock_at_mult`, `lock_keep_mult`, `lock_trail_mult` (the points lock), `max_loss_mult`
(an index stop that many minimum moves from the entry; 0 = only the strategy's own stop) and `trend_filter`
(off / 5m / 15m: no trade against that trend). One year, 2026-01-09..2026-12-24, NIFTY + BANKNIFTY + SENSEX
(705 sessions), the shipped defaults:

| Strategy | Trades | Win rate | PF | Net 1 lot | 2 lots | 3 lots | Train / test win rate |
|---|---|---|---|---|---|---|---|
| SMART (NIFTY, SENSEX) | 39 | 84.6 % | 1.36 | +₹1,591 | +₹3,182 | +₹4,772 | 88 % / 79 % |
| ORB | 137 | 78.1 % | 1.61 | +₹13,728 | +₹27,457 | +₹41,185 | 74 % / 85 % |
| LORENTZIAN | 96 | 75.0 % | 1.09 | +₹1,565 | +₹3,129 | +₹4,694 | 66 % / 86 % |

Off by default: EMA_PULLBACK (478 trades, 70.7 % winners but PF 0.55 with the best settings found) and EMA_ORB
(23 trades, PF 0.74). OI_PCR cannot be replayed: Angel One serves no past option chains. Futures volume / OI (the order
flow and OI layers) exist for about the last three months only. Short windows vary: e.g. ORB's median 20-day win rate is
79 % but its worst 50 %. The premium is a model; past results do not promise future ones.

### Lots, the account balance and the rupee profit lock

- **Lots — the bot decides** (`backend/app/lots.py`). Settings › Account › *Max lots per trade* (1–3; the hard cap is 3)
  is a ceiling, not a target. Each trade risks at most *max loss per trade* % of the **current balance**
  (capital + every closed paper trade's net P&L), divided by that trade's real loss per lot at its stop (premium + charges);
  the capital cap % and the free cash (balance − premium in open trades) can only lower it. After 2 losses in a row, or once
  half the daily loss limit is used, it drops to 1 lot; under 95 % of the capital it takes one lot fewer. *Lot sizing: fixed*
  asks for the maximum every time (the same money limits apply). Every trade's reasons are in its signal meta / the Replay tooltip.
- One year (2026-01-09..12-24, ₹5,00,000, all three strategies together): max 1 lot +₹18,355 (max DD ₹8,262), max 2
  +₹38,716 (DD ₹15,420), auto with max 3 +₹52,408 (DD ₹20,953; 52 trades at 1 lot, 100 at 2, 119 at 3). Win rate 78.2 % at every
  size. Sizing up on the 15-minute trend / ADX was tested and gave less net for the same drawdown, so it is not used.
- **Profit lock (₹ per lot)** — Settings › Profit lock: once a trade's net (after charges, at the bid) reaches
  `exit.profit_lock_rs_per_lot` (default ₹200, 0 = off) per lot, it closes if it falls back to the kept share of its best:
  `profit_lock_keep_pct` (40 %) at the lock, rising to `profit_lock_keep_max_pct` (80 %) once the best is
  `profit_lock_ramp_x` (6) times the lock (smart lock). Exit reason `PROFIT_LOCK`. One year, auto lots: 80.4 % winners,
  PF 1.69, +₹60,265 (₹500 / 50 % flat: 79.3 %, PF 1.73, +₹64,092). Works alongside the stop-loss, ATR trail and points lock.
- **Help in the UI**: every (i) icon explains a term; *Guide & help* in the menu lists the pages, the strategies and a glossary.

### RUNNER — trend-day runner (off by default)

Once the index has moved `move_pct` (0.5 %) from the day's open, a 5-minute close at a new day high (low), beyond the
day's average typical price with that average rising (falling) over `slope_bars` (6) bars, from `start_after` (10:15),
one a day. Index stop `stop_pct` (0.4 %), then the stop follows the best price at `trail_pct` (0.3 %) once that far in
profit; held to the flat-by time. No intelligence confirm, no ATR / points / rupee locks; lots sized on its index stop.
One year (model premium, 1 lot): 378 trades, 49.5 % winners, PF 1.44, +₹1,71,605, max drawdown ₹36,426 (train PF 1.33,
test PF 1.64). With the three scalpers: 627 trades, 63 % winners, PF 1.59. The premium is modelled over hours (IV held
at the previous day's VIX), so judge it live before relying on it.

### Price action at support / resistance (every strategy)

`intel.price_action`: on the last closed 1-minute bar and the 5-minute bar so far, a level (PDH/PDL/PDC, CPR, pivots,
opening range, day high/low) that was touched and held with a wick of 55 %+ of the bar adds to the structure score
(`pa_bonus`, on); a level ahead that rejected price can veto (`pa_veto`, off: the room veto already keeps trades off
levels ahead, and the veto only dropped one winner in a year).

## Signals and the 14:00 entry cutoff

Signals are generated and recorded all session. The **backend** decides each one's status:

| status | meaning |
| --- | --- |
| Executed | passed every check; a paper trade was opened |
| Executable | valid, but auto-execute is off in Settings |
| Entry Cutoff | generated at or after `session.entry_end` (14:00 IST): recorded, no trade |
| Rejected | before entry start, stale (bar closed > 150 s before the engine saw it), a conflicting or duplicate open trade on the same index, max trades (total 3, per strategy 2), daily loss limit (2%, realised), 3 losses in a row, index already through the stop, no option passed the pick rules, or one lot over the max loss |

Open trades are **not** closed at 14:00: stops, targets and flat-by keep working. Every time is
Asia/Kolkata, never the server's local zone.

## Performance

Per strategy, per IST date (history is kept; a new day starts from zero): signals, executable,
entry-cutoff, rejected, trades, open, wins, losses, net realised P&L, charges, best/worst.
**Win rate = winning completed trades ÷ completed trades × 100**; open trades and signals without
a trade are excluded. A trade with net P&L ≤ 0 (after charges) counts as a loss.

## API

`GET /api/v1/state` (the full snapshot, also pushed on Socket.IO `state` every 2 s, path `/ws`),
`POST /api/v1/engine/start|stop`, `POST /api/v1/trades/{id}/close`, `GET /api/v1/trades?date=`,
`GET /api/v1/signals?date=`, `GET /api/v1/stats/daily?days=`, `GET|POST /api/v1/settings`.
Socket.IO events `signal`, `trade_opened`, `trade_closed`, `engine` drive notifications.
With `APP_TOKEN` set, every route but `/health` needs `Authorization: Bearer <APP_TOKEN>` and Socket.IO
needs `auth: {token}`; without it the API is open, so only run it that way bound to 127.0.0.1.

## Tests

```bash
cd backend && venv/Scripts/python -m unittest discover tests -v     # engine rules + a simulated day
cd skillpack && python -m unittest discover tests                    # the skill pack's 273 tests
```

## Configuration

`trader/config.json` (editable on the Settings page): `account` limits, `session` times
(`entry_end` is the entry cutoff), `exit.max_premium_loss_pct`, `paper.auto_execute` and
`paper.symbols`, and `strategies.ORB` / `strategies.EMA_PULLBACK` parameters. `trader/calendar.json`
lists exchange holidays: fill it from the NSE/BSE circulars (the pack never guesses a holiday).
