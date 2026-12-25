"""Replay mode and the Accuracy Lab: any past trading day replayed minute by minute through the SAME decision code the
live engine runs, with simulated paper trades, kept apart from the live paper record.

Data: Angel One only, through the skill pack's client, rate limiter and forever candle cache (smart.candles):
  index     ONE_MINUTE candles of the day and of the trading day before it (EMA / ADX seeds), ONE_DAY for ~30 days
  futures   the nearest index future listed in today's instrument master that expires on or after the replayed day:
            ONE_MINUTE candles (volume) and getOIData (open interest). Angel keeps history only for contracts still
            listed, so for older days there is none and the order-flow / OI layers say "unavailable".
  VIX       India VIX ONE_MINUTE and ONE_DAY
  chain     the option-chain records the live engine kept that day (trader/state/oi/<INDEX>_<date>.jsonl), if any
No look-ahead: at minute m only bars that closed by m exist for the strategies, the intelligence and the trades.

Trades: 1..3 lots of a modelled option (Angel serves no candles for expired contracts), priced by Black-Scholes on
the replayed index: IV = the previous day's India VIX (x IV_MULT for BANKNIFTY), time to the contract's real expiry
(15:30 of that day, so theta and gamma grow into expiry), the strike whose delta is nearest the middle of
options.delta_min..delta_max (the live chain pick's rule), the expiry as live picks it (options.expiry_day_contract:
"next" = the next expiry on an expiry day, "same" = that day's until session.expiry_day_last_entry). Bought at the
ask and sold at the bid (half the spread each way), charges from trader/charges.json. Exits as live: exit mode "atr" (exits.run on the premium's closed 5-minute candles,
the intra-candle emergency stop), or "fixed" (premium and index stop / target), plus the intelligence's points lock and,
for SMART, its index structure stop; flat-by. The premium is a MODEL: the index decisions are real, the rupees are not.
"""

import datetime
import json
import math
import logging
import os
import threading
import time

from app import exits, intel, lots as lotsmod, paper
from app import strategies as strat
from app.sp import smart

log = logging.getLogger("replay")
LOT = {"NIFTY": 65, "BANKNIFTY": 30, "SENSEX": 20}
MODEL = {"pricing": "black-scholes", "iv": "previous day's India VIX", "spread_pct": 0.4, "rate": 0.065}
IV_MULT = {"NIFTY": 1.0, "SENSEX": 1.0, "BANKNIFTY": 1.15}      # BANKNIFTY options trade above the VIX
STEP = {"NIFTY": 50, "BANKNIFTY": 100, "SENSEX": 100}
WEEKLY_SWITCH = datetime.date(2025, 9, 1)  # NSE expiries moved to Tuesday, BSE to Thursday
SPEEDS = (1, 2, 5, 10, 30, 60, 0)      # simulated minutes per second; 0 = as fast as possible
END_MIN = 15 * 60 + 30


def ist(date, m, sec=0):
    return smart.parse_ist("%s %s" % (date, intel.hm(m))) + datetime.timedelta(seconds=sec)


def _rows_to_bars(rows):
    return [{"start_ist": str(r[0])[11:16], "open": r[1], "high": r[2], "low": r[3], "close": r[4],
             "volume": r[5] if len(r) > 5 else None} for r in sorted(rows or []) if "09:15" <= str(r[0])[11:16] <= "15:29"]


def _nominal_expiries(sym, d):
    """The scheduled expiry dates (before holiday shifts) from d's week on: NIFTY weekly, SENSEX weekly, BANKNIFTY
    monthly on its last expiry weekday. Since 2025-09-01 NSE expires on Tuesday and BSE on Thursday (before: NSE
    Thursday, BSE Tuesday)."""
    nse, bse = (1, 3) if d >= WEEKLY_SWITCH else (3, 1)
    wd = bse if sym == "SENSEX" else nse
    x = d - datetime.timedelta(days=(d.weekday() - wd) % 7)
    out = []
    while len(out) < 8:
        if sym != "BANKNIFTY" or (x + datetime.timedelta(days=7)).month != x.month:
            out.append(x)
        x += datetime.timedelta(days=7)
    return out


def expiries(sym, d, cal=None, closed=()):
    """The next two expiries on or after d, each moved back to the trading day before when it falls on a holiday
    (calendar.json, or `closed`: weekdays Angel One has no daily candle for)."""
    d = datetime.date.fromisoformat(d) if isinstance(d, str) else d
    out = []
    for x in _nominal_expiries(sym, d):
        while (cal is not None and not smart.trading_day(x, cal)) or x in closed or x.weekday() > 4:
            x -= datetime.timedelta(days=1)
        if x >= d and x not in out:
            out.append(x)
        if len(out) == 2:
            break
    return out


def expiry_day(sym, d, cal=None, closed=()):
    d = datetime.date.fromisoformat(d) if isinstance(d, str) else d
    return expiries(sym, d, cal, closed)[0] == d


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(spot, strike, years, iv, call, rate=MODEL["rate"]):
    """(price, delta) of a European option; at expiry its intrinsic value."""
    if years <= 0 or iv <= 0:
        intr = max(0.0, spot - strike) if call else max(0.0, strike - spot)
        return intr, (1.0 if spot > strike else 0.0) if call else (-1.0 if spot < strike else 0.0)
    v = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + iv * iv / 2) * years) / v
    d2 = d1 - v
    if call:
        return spot * _ncdf(d1) - strike * math.exp(-rate * years) * _ncdf(d2), _ncdf(d1)
    return strike * math.exp(-rate * years) * _ncdf(-d2) - spot * _ncdf(-d1), _ncdf(d1) - 1


# ---------------------------------------------------------------- Angel One history

LC_HISTORY_DAYS = 30             # calendar days of 5-minute history for LORENTZIAN (max_bars_back 1000 = 14 sessions)
FUT_LISTED_DAYS = 95             # index futures list about three months before expiry


class AngelHistory:
    """A replayed day's inputs, from Angel One through the skill pack (cached)."""

    def __init__(self, trader, client, rows, cal):
        self.trader, self.client, self.rows, self.cal = trader, client, rows or [], cal or {}
        self.p = smart.trader_paths(trader)
        self.scale = smart.strike_scale(self.rows)[0] if self.rows else None

    def _candles(self, seg, token, interval, a, b):
        got, partial = smart.candles(self.client, self.p["cache"], seg, token, interval, a, b, smart.now_ist())
        return got, partial

    def index(self, sym):
        f = smart.underlying_facts(self.rows, sym, smart.now_ist().date(), self.scale)
        if not f.get("index_token"):
            raise smart.SmartError("%s has no index row in today's instrument master" % sym)
        return f["index_segment"], str(f["index_token"])

    def future(self, sym, d):
        futs = [r for r in self.rows if r.get("name") == sym and r.get("instrumenttype") == "FUTIDX"
                and smart.expiry_date(r.get("expiry")) and smart.expiry_date(r["expiry"]) >= d]
        if not futs:
            return None
        r = min(futs, key=lambda r: smart.expiry_date(r["expiry"]))
        if (smart.expiry_date(r["expiry"]) - d).days > FUT_LISTED_DAYS:
            return None                 # that contract was not listed yet on d (the expired ones are not in the master)
        return {"token": str(r["token"]), "segment": smart.segment(r["exch_seg"]), "symbol": r.get("symbol"),
                "expiry": str(smart.expiry_date(r["expiry"]))}

    def vix_token(self):
        for r in self.rows:
            if "VIX" in str(r.get("name") or r.get("symbol") or "").upper() and str(r.get("exch_seg")) == "NSE":
                return str(r["token"])
        return None

    def oi_history(self, fut, d):
        """[(HH:MM, oi)] of the futures for day d from getOIData, cached per (token, day) for past days."""
        folder = os.path.join(self.p["cache"], "oi_history")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "%s_%s.json" % (fut["token"], d))
        today = smart.now_ist().date()
        if d < today and os.path.exists(path):
            return smart.read_json(path) or []
        out = []
        for interval in ("ONE_MINUTE", "THREE_MINUTE", "FIVE_MINUTE"):
            r = self.client.call("getOIData", {"exchange": fut["segment"], "symboltoken": fut["token"],
                                               "interval": interval, "fromdate": "%s 09:15" % d,
                                               "todate": "%s 15:30" % d})
            if r.ok and r.data:
                out = sorted((str(x.get("time"))[11:16], float(x.get("oi") or 0)) for x in r.data if x.get("oi"))
                break
        if d < today and out:
            smart.write_json(path, out)
        return out

    def day(self, sym, d):
        """Everything a replay of `sym` on date d needs; raises SmartError when the index bars are missing."""
        if isinstance(d, str):
            d = datetime.date.fromisoformat(d)
        if not smart.trading_day(d, self.cal):
            raise smart.SmartError("%s is not a trading day (weekend or a holiday in calendar.json)" % d)
        seg, tok = self.index(sym)
        prev = smart.previous_trading_day(d, self.cal)
        got, partial = self._candles(seg, tok, "ONE_MINUTE", prev, d)
        b1 = _rows_to_bars(got.get(d.isoformat()))
        p1 = _rows_to_bars(got.get(prev.isoformat()))
        if not p1:                                          # a holiday calendar.json lacks: one more day back
            prev = smart.previous_trading_day(prev, self.cal)
            g2, _ = self._candles(seg, tok, "ONE_MINUTE", prev, prev)
            p1 = _rows_to_bars(g2.get(prev.isoformat()))
        if not b1:
            raise smart.SmartError("no %s 1-minute bars from Angel One for %s%s" % (sym, d, " (%s)" % partial if partial
                                                                                     else ""))
        # daily candles to the day before d; past d only to see which weekdays the exchange was closed (an expiry on
        # a holiday moves to the day before; calendar.json may not list it): no price after d is used
        last = min(d + datetime.timedelta(days=45), smart.now_ist().date() - datetime.timedelta(days=1))
        dg, _ = self._candles(seg, tok, "ONE_DAY", d - datetime.timedelta(days=45), last)
        opened = {k for k, v in dg.items() if v}
        closed = set()
        x = d - datetime.timedelta(days=45)
        while x <= last:
            if x.weekday() < 5 and x.isoformat() not in opened:
                closed.add(x)
            x += datetime.timedelta(days=1)
        dg = {k: v for k, v in dg.items() if k < d.isoformat()}
        daily = []
        for k in sorted(dg):
            for r in dg[k]:
                daily.append({"date": k, "open": r[1], "high": r[2], "low": r[3], "close": r[4]})
        if not daily and p1:
            daily = [dict(intel.daily_of(intel.norm(p1)), date=prev.isoformat())]
        notes = []
        fut, fb = self.future(sym, d), []
        if fut:
            fg, fp = self._candles(fut["segment"], fut["token"], "ONE_MINUTE", d, d)
            fb = _rows_to_bars(fg.get(d.isoformat()))
            if fb:
                oi = dict(self.oi_history(fut, d))
                for b in fb:
                    b["oi"] = oi.get(b["start_ist"])
                if not oi:
                    notes.append("no futures OI history (getOIData)")
            else:
                notes.append("%s was not trading on %s (Angel keeps history of listed contracts only): no futures "
                             "volume / OI" % (fut["symbol"], d))
        else:
            notes.append("no futures contract in today's master")
        vix = None
        vt = self.vix_token()
        if vt:
            vg, _ = self._candles("NSE", vt, "ONE_DAY", d - datetime.timedelta(days=10), d)
            vd = [(k, r) for k in sorted(vg) for r in vg[k]]
            before = [r for k, r in vd if k < d.isoformat()]
            today = [r for k, r in vd if k == d.isoformat()]
            if before:
                vix = {"prev_close": before[-1][4], "last": (today[-1][1] if today else before[-1][4])}
        chain = {}
        path = os.path.join(self.p["state"], "oi", "%s_%s.jsonl" % (sym, d))
        if os.path.exists(path):
            with open(path) as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                        chain[rec["bar"]] = rec
                    except (ValueError, KeyError):
                        continue
        lot = LOT[sym]
        opts = [r for r in self.rows if r.get("name") == sym and r.get("instrumenttype") == "OPTIDX"]
        if opts:
            lot = int(float(opts[0].get("lotsize") or lot))
        return {"symbol": sym, "date": d.isoformat(), "prev_date": prev.isoformat(), "b1": b1, "prev1": p1,
                "daily": daily[-30:], "fut": fb, "future": fut, "vix": vix, "chain": chain or None,
                "expiry_day": expiry_day(sym, d, self.cal, closed),
                "expiries": [x.isoformat() for x in expiries(sym, d, self.cal, closed)],
                "lot": lot, "notes": notes, "partial": partial, **self.lc_history(sym, d, seg, tok, fut)}

    def lc_history(self, sym, d, seg, tok, fut):
        """LORENTZIAN's 5-minute history before d (index candles, futures volume where the contract was listed)."""
        a = d - datetime.timedelta(days=LC_HISTORY_DAYS)
        ig, _ = self._candles(seg, tok, "FIVE_MINUTE", a, d - datetime.timedelta(days=1))
        fg = {}
        if fut:
            try:
                fg, _ = self._candles(fut["segment"], fut["token"], "FIVE_MINUTE", a, d - datetime.timedelta(days=1))
            except smart.SmartError:
                fg = {}
        return {"lc_index": {k: v for k, v in ig.items() if v}, "lc_fut": {k: v for k, v in fg.items() if v}}


# ---------------------------------------------------------------- one replayed session

class Session:
    """One index, one day, minute by minute. step() advances one minute; nothing after `m` is ever read."""

    def __init__(self, data, cfg, strategies=None, ch=None, ctx_cache=None, lots=1, balance=None):
        """lots: 1..3 a fixed number per trade, 0 / None = the bot decides (app/lots.py). balance: the account
        balance at the day's start (default account.capital_inr): the money limits are taken on it."""
        self.d, self.cfg, self.sym, self.date = data, cfg, data["symbol"], data["date"]
        self.strategies = set(strategies or [k for k in strat.STRATEGIES if strat.strategy_cfg(cfg, k)["enabled"]])
        self.intel_s = intel.settings(cfg)
        self.ch = ch or {}
        self.b1 = intel.norm(data["b1"])
        self.prev1 = intel.norm(data["prev1"])
        self.prev5 = [dict(b, start_ist=b["start_ist"]) for b in intel.resample(self.prev1, 5)]
        self.fut = intel.norm(data["fut"]) if data.get("fut") else []
        self.by_m = {b["m"]: b for b in self.b1}
        self.m = intel.OPEN_MIN + 1
        self.signals, self.trades, self.decisions, self.smart_recent = [], [], [], []
        self.trades_refused = []
        self.seen, self.ctx, self.dec, self.against = set(), None, None, {}
        self.ctx_cache = ctx_cache
        self.lots = int(lots) if lots else 0
        self.balance = float(balance if balance is not None else (cfg.get("account") or {}).get("capital_inr") or 0)
        self.sess = cfg.get("session") or {}
        self.flat = self.sess.get("expiry_day_flat_by", "14:45") if data["expiry_day"] else self.sess.get("flat_by", "15:10")
        self.done = False
        vix = (data.get("vix") or {}).get("prev_close")
        self.iv = (float(vix) / 100 if vix else 0.14) * IV_MULT.get(self.sym, 1.0)
        self.exps = [datetime.date.fromisoformat(x) for x in (data.get("expiries") or [])] or \
            expiries(self.sym, self.date)
        self.lc_recs = self.lorentzian() if "LORENTZIAN" in self.strategies else None
        self.rs = paper.profit_lock_cfg(cfg)

    # -------------------------------------------------- LORENTZIAN: the model over its history and the day
    def lorentzian(self):
        """lorentzian.run over the 5-minute history and the whole day once: each record uses only the bars up to it
        (as live, which extends the model bar by bar), so a record is used only once its bar has closed. None when
        LORENTZIAN does not trade this index or there is no history."""
        from app import lorentzian as L
        s = strat.strategy_cfg(self.cfg, "LORENTZIAN")
        if not s["enabled"] or self.sym not in strat.oi_symbols(s) or not self.d.get("lc_index"):
            return None
        day5 = [[self.date + "T" + b["start_ist"] + ":00+05:30", b["open"], b["high"], b["low"], b["close"], 0]
                for b in intel.resample(self.b1, 5)]
        idx = dict(self.d["lc_index"], **{self.date: day5})
        fut = dict(self.d.get("lc_fut") or {})
        if self.fut:
            fut[self.date] = [[self.date + "T" + b["start_ist"] + ":00+05:30", b["open"], b["high"], b["low"],
                               b["close"], b.get("volume") or 0] for b in intel.resample(self.fut, 5)]
        bars = L.dataset(idx, fut, self.date, s["max_bars_back"])
        if sum(1 for b in bars if b["volume"]) < 0.8 * len(bars):
            s = dict(s, use_rvol_feature=False, use_volume_filter=False)   # no futures volume that far back
            self.lc_note = "no futures volume for these days: the RVOL feature is off"
        self.lc_s = s
        return L.run(bars, s)

    def lc_visible(self, m):
        return [r for r in self.lc_recs if r["date"] < self.date or intel.mins(r["start_ist"]) + 5 <= m]

    # -------------------------------------------------- data visible at minute m
    def visible(self, m):
        return [b for b in self.b1 if b["m"] + 1 <= m]

    def context(self, m):
        key = (self.sym, self.date, m)
        if self.ctx_cache is not None and key in self.ctx_cache:
            return self.ctx_cache[key]
        vis = self.visible(m)
        c = intel.context(self.sym, vis, self.prev1, self.d["daily"], fut=[b for b in self.fut if b["m"] + 1 <= m],
                          chain=self.d.get("chain"), vix=self.d.get("vix"), s=self.intel_s, now_m=m)
        if self.ctx_cache is not None:
            self.ctx_cache[key] = c
        return c

    # -------------------------------------------------- the modelled option
    def years(self, expiry, m):
        """Calendar time from minute m of the replayed day to 15:30 on expiry, in years."""
        if isinstance(expiry, str):
            expiry = datetime.date.fromisoformat(expiry)
        days = (expiry - datetime.date.fromisoformat(self.date)).days
        return max(0.0, (days * 1440 + END_MIN - m) / (365.0 * 1440))

    def contract(self, direction, spot, m):
        """(expiry, strike, call) as the live pick chooses: the expiry (the next one on an expiry day with
        options.expiry_day_contract "next", or past session.expiry_day_last_entry), the strike whose delta is nearest
        the middle of options.delta_min..delta_max."""
        o = self.cfg.get("options") or {}
        exp = self.exps[0]
        if len(self.exps) > 1 and exp.isoformat() == self.date and (
                o.get("expiry_day_contract", "next") == "next" or intel.hm(m) > self.sess.get("expiry_day_last_entry", "14:00")):
            exp = self.exps[1]
        call = direction == "bullish"
        mid = (float(o.get("delta_min", 0.35)) + float(o.get("delta_max", 0.55))) / 2
        step = STEP.get(self.sym, 50)
        atm = round(spot / step) * step
        yrs = self.years(exp, m)
        k = min((atm + i * step for i in range(-15, 16)), key=lambda k: abs(abs(bs(spot, k, yrs, self.iv, call)[1]) - mid))
        return exp, k, call

    def premium(self, t, idx, m):
        return max(0.05, bs(idx, t["strike"], self.years(t["expiry"], m), self.iv, t["call"])[0])

    def prem_bar(self, t, b):
        """The option's modelled 1-minute bar from the index bar b (a PE's high is the index low)."""
        hi_i, lo_i = (b["high"], b["low"]) if t["direction"] == "bullish" else (b["low"], b["high"])
        m = b["m"] + 1
        return {"start_ist": b["start_ist"], "m": b["m"], "open": self.premium(t, b["open"], b["m"]),
                "high": self.premium(t, hi_i, m), "low": self.premium(t, lo_i, m), "close": self.premium(t, b["close"], m)}

    # -------------------------------------------------- signals
    def ctx_gate(self, sig, s):
        today = [t for t in self.trades]
        closed = sorted((t for t in today if t["status"] == "CLOSED"), key=lambda t: t["exit_m"])
        streak = 0
        for t in reversed(closed):
            if t["net_pnl"] > 0:
                break
            streak += 1
        mine = [t for t in today if t["strategy"] == sig["strategy"]]
        here = [t for t in closed if t["strategy"] == sig["strategy"]]
        return {"open_trades": [t for t in today if t["status"] == "OPEN"], "trades_today": len(today),
                "strategy_first_exit": mine[0].get("exit_reason") if mine else None,
                "strategy_first_net": mine[0].get("net_pnl") if mine else None,
                "last_exit": intel.hm(here[-1]["exit_m"]) + ":00" if here else None,
                "strategy_trades_today": len(mine), "realized_today": sum(t["net_pnl"] for t in closed),
                "losses_in_a_row": streak, "underlying_ltp": None, "auto_execute": True, "s": s,
                "engine_started_ist": ist(self.date, intel.OPEN_MIN).isoformat()}

    def handle(self, sig, m, ctx):
        if sig["id"] in self.seen:
            return
        self.seen.add(sig["id"])
        s = strat.strategy_cfg(self.cfg, sig["strategy"])
        rec = dict(sig, seen_ist=intel.hm(m), status=None, reason=None)
        if sig["strategy"] not in ("SMART", "RUNNER") and self.intel_s["confirm_strategies"]:
            isx = intel.for_strategy(self.intel_s, s)
            sc, layers, vetoes = intel.confirm(sig, ctx, isx)
            rec["confirm"] = {"score": sc, "layers": layers, "vetoes": vetoes}
            if sc is not None and (sc < float(isx["confirm_min_score"]) or vetoes):
                rec.update(status="REJECTED", reason="intelligence: score %.0f%s" % (
                    sc, ("; " + "; ".join(vetoes)) if vetoes else " under %.0f" % float(isx["confirm_min_score"])))
                self.signals.append(rec)
                return
        tv = intel.trend_veto(ctx, sig["direction"], s.get("trend_filter", "off")) if sig["strategy"] not in ("SMART", "RUNNER") else None
        if tv:
            rec.update(status="REJECTED", reason="trend filter: " + tv)
            self.signals.append(rec)
            return
        status, reason = paper.gate(sig, ist(self.date, m, 2), self.cfg, self.ctx_gate(sig, s))
        if status == "EXECUTE":
            if self.open_trade(sig, m, s, ctx):
                status = "EXECUTED"
            else:
                status, reason = "REJECTED", self.trades_refused.pop()
        rec.update(status=status, reason=reason)
        self.signals.append(rec)

    def open_trade(self, sig, m, s, ctx=None):
        exp, strike, call = self.contract(sig["direction"], sig["entry_underlying"], m)
        p0 = max(0.05, bs(sig["entry_underlying"], strike, self.years(exp, m), self.iv, call)[0])
        entry_px = round(p0 * (1 + MODEL["spread_pct"] / 200), 2)
        x = exits.settings(self.cfg, sig["strategy"])
        lot = int(self.d["lot"])
        t = {"id": "R%s-%02d" % (self.sym[:1], len(self.trades) + 1), "signal_id": sig["id"], "strategy": sig["strategy"],
             "symbol": self.sym, "direction": sig["direction"], "entry_m": m, "entry_time": intel.hm(m),
             "entry_underlying": sig["entry_underlying"], "stop_underlying": sig["stop_underlying"],
             "target_underlying": sig["target_underlying"], "p0": round(p0, 2), "entry_price": entry_px, "lot": lot,
             "expiry": exp.isoformat(), "strike": strike, "call": call, "option": "%s %s %d %s" % (self.sym, exp.isoformat(), strike,
                                                                                     "CE" if call else "PE"),
             "signal_bar": sig.get("bar_start_ist"),
             "dte": (exp - datetime.date.fromisoformat(self.date)).days,
             "qtys": [lot], "status": "OPEN", "exit_mode": x["mode"], "x": x, "best": sig["entry_underlying"],
             "lock": None, "setup": (sig.get("intel") or {}).get("setup"), "tf": (sig.get("intel") or {}).get("tf"),
             "score": (sig.get("intel") or {}).get("score") or (sig.get("confirm") or {}).get("score")}
        # the ATR seed: the modelled premium's 5-minute candles before the entry
        pre = [self.prem_bar(t, b) for b in self.b1 if b["m"] + 1 <= m]
        c5 = intel.resample([dict(b) for b in pre], 5)
        done5 = [c for c in c5 if c["m"] + 5 <= m]
        t["seed"] = {"atr": exits.atr(done5, int(x["atr_len"])) if done5 else None,
                     "close": done5[-1]["close"] if done5 else None}
        t["istop"], t["irule"] = exits.initial_stop(entry_px, t["seed"]["atr"], x)
        t["sl"], t["sl_rule"] = t["istop"], t["irule"]
        loss = float((self.cfg.get("exit") or {}).get("max_premium_loss_pct", 30))
        t["emergency"] = exits.emergency_stop(entry_px, loss)
        t["loss_stop"] = intel.loss_stop(sig["direction"], sig["entry_underlying"], self.sym,
                                         intel.for_strategy(self.intel_s, s))
        t["pstop"], t["ptarget"] = paper.premium_plan(entry_px, {"tick_size": 0.05}, self.cfg, float(s.get("target_r") or 2))
        # lots: the bot's choice (or the fixed number), then the money limits on the balance
        if self.lots:
            n, why = min(self.lots, lotsmod.HARD_MAX), ["fixed %d lot(s) (Replay / Lab setting)" % self.lots]
        else:
            g = self.ctx_gate(sig, s)
            n, why = lotsmod.decide(ctx, sig["direction"], self.cfg, g["losses_in_a_row"], g["realized_today"],
                                    self.balance + g["realized_today"])
        seg = "NFO" if self.sym != "SENSEX" else "BFO"
        per_lot = paper.pnl(entry_px, entry_px, [lot], seg, self.ch)[1] if self.ch else 0.0
        bal = self.balance + sum(x["net_pnl"] for x in self.trades if x["status"] == "CLOSED")
        free = bal - sum(x["entry_price"] * sum(x["qtys"]) for x in self.trades if x["status"] == "OPEN")
        risk_stop = t["istop"]
        if t["strategy"] == "RUNNER" and t.get("loss_stop") is not None:     # its premium at the index stop
            risk_stop = min(entry_px, self.premium(t, t["loss_stop"], m))
        lim, cap = lotsmod.money_cap(entry_px, risk_stop, lot, per_lot, self.cfg, bal, free)
        if cap < n:
            why.append("money limit: %s" % ", ".join("%s %d" % kv for kv in lim))
            n = cap
        if n < 1:
            self.trades_refused.append("one lot of %s risks or costs more than the limits allow (%s)" % (
                t["option"], ", ".join("%s %d" % kv for kv in lim)))
            return False
        t.update(qtys=[lot] * n, lots=n, lots_why=why)
        self.trades.append(t)
        return True

    def close_trade(self, t, m, price, reason, und):
        bid = paper.estimated_bid(round(price, 2), MODEL["spread_pct"], 0.05)
        gross, charges, net = paper.pnl(t["entry_price"], bid, t["qtys"], "NFO" if self.sym != "SENSEX" else "BFO",
                                        self.ch) if self.ch else ((bid - t["entry_price"]) * sum(t["qtys"]), 0.0,
                                                                  (bid - t["entry_price"]) * sum(t["qtys"]))
        sign = 1 if t["direction"] == "bullish" else -1
        t.update(status="CLOSED", exit_m=m, exit_time=intel.hm(m), exit_price=bid, exit_reason=reason,
                 exit_underlying=round(und, 2), points=round((und - t["entry_underlying"]) * sign, 2),
                 gross_pnl=round(gross, 2), charges=round(charges, 2), net_pnl=round(net, 2))

    # -------------------------------------------------- trade management on the bar that just closed
    def manage(self, b, m):
        for t in [t for t in self.trades if t["status"] == "OPEN"]:
            if b["m"] < t["entry_m"]:
                continue
            sign = 1 if t["direction"] == "bullish" else -1
            pb = self.prem_bar(t, b)
            # index stops: SMART's structure stop, and the points lock once armed (the worse of the two not counted)
            istops = []
            if t["strategy"] == "SMART" or t["exit_mode"] == "fixed":
                istops.append((t["stop_underlying"], "SL_UNDERLYING"))
            if t.get("loss_stop") is not None:
                istops.append((t["loss_stop"], "SL_POINTS"))
            if t["lock"] is not None:
                istops.append((t["lock"], "POINTS_LOCK"))
            if istops:
                lvl, why = max(istops, key=lambda x: x[0] * sign)
                hit_open = (b["open"] - lvl) * sign <= 0
                if hit_open or ((b["low"] if sign > 0 else b["high"]) - lvl) * sign <= 0:
                    px_i = b["open"] if hit_open else lvl
                    self.close_trade(t, m, self.premium(t, px_i, m), why, px_i)
                    continue
            runner = t["strategy"] == "RUNNER"           # its own index stop and trail only, then the flat-by time
            if runner:
                pass
            elif t["exit_mode"] == "atr":
                if t["x"].get("emergency_on") and pb["low"] <= t["emergency"]:
                    self.close_trade(t, m, min(pb["open"], t["emergency"]), "SL_EMERGENCY", b["close"])
                    continue
            else:
                if pb["low"] <= t["pstop"]:
                    self.close_trade(t, m, min(pb["open"], t["pstop"]), "SL_PREMIUM", b["close"])
                    continue
                if pb["high"] >= t["ptarget"]:
                    self.close_trade(t, m, max(pb["open"], t["ptarget"]), "TARGET_PREMIUM", b["close"])
                    continue
                if ((b["high"] if sign > 0 else b["low"]) - t["target_underlying"]) * sign >= 0:
                    self.close_trade(t, m, self.premium(t, t["target_underlying"], m), "TARGET_UNDERLYING",
                                     t["target_underlying"])
                    continue
            # the ATR machine on closed 5-minute premium candles, at each 5-minute close
            if not runner and t["exit_mode"] == "atr" and (m - intel.OPEN_MIN) % 5 == 0:
                first = intel.OPEN_MIN + (t["entry_m"] - intel.OPEN_MIN) // 5 * 5
                bars = [self.prem_bar(t, x) for x in self.b1 if first + 5 <= x["m"] and x["m"] + 1 <= m]
                c5 = [c for c in intel.resample(bars, 5) if c["m"] + 5 <= m]
                if c5:
                    flags = [bool(self.against.get((t["id"], c["start_ist"]))) for c in c5]
                    r = exits.run(t["entry_price"], t["seed"], c5, flags, t["x"], t["lot"],
                                  cost=t["entry_price"] * 0.02 * t["lot"])
                    t["sl"], t["sl_rule"] = r["stop"], r["rule"]
                    if r["exit"]:
                        self.close_trade(t, m, r["exit"]["close"], r["exit"]["reason"], b["close"])
                        continue
            # the rupee profit lock (config exit.profit_lock_*): per lot, after charges, at the estimated bid
            if not runner and self.rs["profit_lock_rs_per_lot"] > 0:
                seg = "NFO" if self.sym != "SENSEX" else "BFO"
                fl = paper.profit_floor(t.get("rs_peak"), self.rs)
                if fl is not None:
                    lo_net = paper.net_per_lot(t["entry_price"], paper.estimated_bid(round(pb["low"], 2), MODEL["spread_pct"]),
                                               t["lot"], seg, self.ch)
                    if lo_net is not None and lo_net <= fl:
                        op_net = paper.net_per_lot(t["entry_price"], paper.estimated_bid(round(pb["open"], 2),
                                                                                         MODEL["spread_pct"]), t["lot"], seg, self.ch)
                        px = pb["open"] if op_net <= fl else paper.bid_for_net(t["entry_price"], fl, t["lot"], seg, self.ch) \
                            / (1 - MODEL["spread_pct"] / 200)
                        self.close_trade(t, m, px, "PROFIT_LOCK", b["close"])
                        continue
                hi_net = paper.net_per_lot(t["entry_price"], paper.estimated_bid(round(pb["high"], 2), MODEL["spread_pct"]),
                                           t["lot"], seg, self.ch)
                t["rs_peak"] = max(t.get("rs_peak") or -1e9, hi_net)
                fl = paper.profit_floor(t["rs_peak"], self.rs)
                cl_net = paper.net_per_lot(t["entry_price"], paper.estimated_bid(round(pb["close"], 2), MODEL["spread_pct"]),
                                           t["lot"], seg, self.ch)
                if fl is not None and cl_net <= fl:       # the best came first, the close fell back through the floor
                    self.close_trade(t, m, paper.bid_for_net(t["entry_price"], fl, t["lot"], seg, self.ch)
                                     / (1 - MODEL["spread_pct"] / 200), "PROFIT_LOCK", b["close"])
                    continue
            if m >= intel.mins(self.flat):
                self.close_trade(t, m, pb["close"], "TIME_EXIT", b["close"])
                continue
            # after the bar: the best price and the points lock for the next bars
            t["best"] = max(t["best"] * sign, (b["high"] if sign > 0 else b["low"]) * sign) * sign
            lk = intel.lock_stop(t["direction"], t["entry_underlying"], t["best"], self.sym,
                                 intel.for_strategy(self.intel_s, strat.strategy_cfg(self.cfg, t["strategy"])))
            if lk is not None and (t["lock"] is None or (lk - t["lock"]) * sign > 0):
                t["lock"] = lk
            # the bar made its best and then closed back through the lock: live (tick by tick) is out at the lock
            if t["lock"] is not None and (b["close"] - t["lock"]) * sign <= 0:
                self.close_trade(t, m, self.premium(t, t["lock"], m), "POINTS_LOCK", t["lock"])
                continue
            t["ltp"] = round(pb["close"], 2)
            t["unrealized"] = round((paper.estimated_bid(t["ltp"], MODEL["spread_pct"]) - t["entry_price"]) *
                                    sum(t["qtys"]), 2)

    # -------------------------------------------------- one minute
    def step(self):
        """Process minute m: the 1-minute bar m-1 has just closed."""
        if self.done:
            return False
        m = self.m
        b = self.by_m.get(m - 1)
        if b is not None:
            self.manage(b, m)
            ctx = self.context(m)
            self.ctx = ctx
            # SMART: every minute
            if "SMART" in self.strategies and strat.strategy_cfg(self.cfg, "SMART")["enabled"] and \
                    self.sym in strat.oi_symbols(strat.strategy_cfg(self.cfg, "SMART")):
                dec = intel.decide(ctx, self.intel_s, self.smart_recent, self.date)
                self.dec = dec
                if dec["decision"]:
                    sig = dec["decision"]
                    self.smart_recent.append({"direction": sig["direction"], "m": m})
                    self.handle(sig, m, ctx)
                if dec["candidates"] or dec["decision"]:
                    self.decisions.append({"time": intel.hm(m), "decision": bool(dec["decision"]),
                                           "why_not": dec["why_not"],
                                           "best": {k: dec["candidates"][0][k] for k in ("setup", "tf", "direction",
                                                                                         "score", "grade", "vetoes")}
                                           if dec["candidates"] else None})
            # the 5-minute strategies at each 5-minute close
            if (m - intel.OPEN_MIN) % 5 == 0:
                vis5 = [dict(x, start_ist=x["start_ist"]) for x in intel.resample(self.visible(m), 5) if x["m"] + 5 <= m]
                range_end = self.sess.get("range_end", "09:30")
                cfg = dict(self.cfg, strategies={k: dict(strat.strategy_cfg(self.cfg, k),
                                                         enabled=k in self.strategies and
                                                         strat.strategy_cfg(self.cfg, k)["enabled"])
                                                 for k in strat.STRATEGIES if k not in ("SMART", "LORENTZIAN")})
                cfg["strategies"]["LORENTZIAN"] = dict(strat.strategy_cfg(self.cfg, "LORENTZIAN"), enabled=False)
                for sig in strat.evaluate(cfg, self.sym, self.date, self.prev5, vis5, range_end,
                                          oi=self.d.get("chain")):
                    self.handle(sig, m, ctx)
                if self.lc_recs is not None:
                    from app import lorentzian as L
                    recs = self.lc_visible(m)
                    for sig in strat.lorentzian_signals(self.sym, self.date, recs, self.lc_s):
                        self.handle(sig, m, ctx)
                    for t in self.trades:
                        if t["status"] != "OPEN" or t["strategy"] != "LORENTZIAN":
                            continue
                        i = next((k for k, r in enumerate(recs) if r["date"] == self.date and
                                  r["start_ist"] == t["signal_bar"]), None)
                        if i is not None:
                            j, why = L.exit_bar(recs, i, t["direction"] == "bullish", self.lc_s)
                            if j is not None:
                                b5 = self.by_m.get(m - 1)
                                self.close_trade(t, m, self.premium(t, b5["close"], m), why, b5["close"])
                for t in self.trades:
                    if t["status"] == "OPEN" and vis5:
                        last5 = vis5[-1]["start_ist"]
                        if t["strategy"] == "SMART":
                            self.against[(t["id"], last5)] = intel.against(ctx, t["direction"])
                        else:
                            f = strat.against_flags(t["strategy"], t["direction"], self.cfg, self.sym, self.date,
                                                    self.prev5, vis5, range_end, oi=self.d.get("chain"),
                                                    lc=self.lc_visible(m) if self.lc_recs is not None else None)
                            for k, v in f.items():
                                self.against[(t["id"], k)] = v
        self.m += 1
        if self.m > END_MIN or self.m > (self.b1[-1]["m"] + 2 if self.b1 else 0):
            last = self.b1[-1] if self.b1 else None
            for t in self.trades:
                if t["status"] == "OPEN" and last:
                    self.close_trade(t, self.m, self.prem_bar(t, last)["close"], "TIME_EXIT", last["close"])
            self.done = True
        return not self.done

    def run(self):
        while self.step():
            pass
        return self

    # -------------------------------------------------- what the UI shows
    def stats(self):
        return metrics([t for t in self.trades if t["status"] == "CLOSED"])

    def state(self, bars=True):
        vis = self.visible(self.m)
        out = {"symbol": self.sym, "date": self.date, "now": intel.hm(min(self.m, END_MIN)), "done": self.done,
               "notes": self.d.get("notes"), "future": self.d.get("future"), "expiry_day": self.d["expiry_day"],
               "signals": self.signals[-60:], "decisions": self.decisions[-40:],
               "trades": [{k: v for k, v in t.items() if k not in ("x", "seed")} for t in self.trades],
               "stats": self.stats(), "by_strategy": by_strategy([t for t in self.trades if t["status"] == "CLOSED"]),
               "intel": intel.view(self.ctx, self.dec) if self.ctx else None,
               "data": {"bars": len(self.b1), "prev_bars": len(self.prev1), "fut_bars": len(self.fut),
                        "chain_records": len(self.d.get("chain") or {}), "vix": self.d.get("vix")}}
        if bars:
            out["bars"] = [[b["start_ist"], b["open"], b["high"], b["low"], b["close"]] for b in vis]
            vw = (self.ctx or {}).get("vwap_series")
            out["vwap"] = [round(x, 2) for x in vw] if vw else []
        return out


# ---------------------------------------------------------------- metrics

def metrics(trades):
    pn = [t["net_pnl"] for t in trades]
    n = len(pn)
    if not n:
        return {"trades": 0}
    w = [x for x in pn if x > 0]
    l = [x for x in pn if x <= 0]
    eq = dd = peak = 0.0
    for x in pn:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    pts = [t.get("points") or 0 for t in trades]
    return {"trades": n, "wins": len(w), "losses": len(l), "win_rate": round(100.0 * len(w) / n, 1),
            "net_pnl": round(sum(pn), 2), "avg_pnl": round(sum(pn) / n, 2),
            "avg_win": round(sum(w) / len(w), 2) if w else 0.0, "avg_loss": round(sum(l) / len(l), 2) if l else 0.0,
            "profit_factor": round(sum(w) / -sum(l), 2) if l and sum(l) < 0 else None,
            "max_drawdown": round(dd, 2), "avg_points": round(sum(pts) / n, 2),
            "reasons": {r: sum(1 for t in trades if t.get("exit_reason") == r) for r in
                        sorted({t.get("exit_reason") for t in trades})}}


def by_strategy(trades):
    keys = sorted({t["strategy"] for t in trades})
    return {k: metrics([t for t in trades if t["strategy"] == k]) for k in keys}


# ---------------------------------------------------------------- the replay player (one at a time)

class Player:
    """Plays one date for one or more indices in a background thread at a chosen speed (minutes a second)."""

    def __init__(self, engine):
        self.engine, self.lock = engine, threading.RLock()
        self.sessions, self.thread, self.speed, self.paused, self.stop_ev = {}, None, 5, False, threading.Event()
        self.status = {"state": "idle", "error": None, "date": None, "symbols": []}

    def start(self, date, symbols, strategies=None, speed=5, lots=0):
        self.stop()
        self.lots = max(0, min(3, int(lots or 0)))           # 0 = the bot decides
        self.status = {"state": "loading", "error": None, "date": date, "symbols": symbols, "strategies": strategies,
                       "lots": self.lots}
        self.speed, self.paused = int(speed), False
        self.stop_ev.clear()
        self.thread = threading.Thread(target=self._run, args=(date, symbols, strategies), daemon=True, name="replay")
        self.thread.start()

    def _run(self, date, symbols, strategies):
        try:
            hist, cfg, ch = self.engine.history_access()
            sess = {}
            for sym in symbols:
                sess[sym] = Session(hist.day(sym, date), cfg, strategies, ch, lots=getattr(self, "lots", 1))
            with self.lock:
                self.sessions = sess
                self.status["state"] = "playing"
            while not self.stop_ev.is_set():
                if self.paused:
                    time.sleep(0.2)
                    continue
                with self.lock:
                    alive = [s.step() for s in self.sessions.values()]
                if not any(alive):
                    break
                if self.speed:
                    time.sleep(1.0 / self.speed)
            self.status["state"] = "finished" if not self.stop_ev.is_set() else "stopped"
        except Exception as e:                             # shown on the page; the engine is not touched
            log.exception("replay failed")
            self.status.update(state="error", error="%s: %s" % (type(e).__name__, str(e)[:300]))

    def control(self, action, speed=None):
        if action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False
        elif action == "step":
            with self.lock:
                for s in self.sessions.values():
                    s.step()
        elif action == "speed" and speed is not None:
            self.speed = int(speed)
        elif action == "stop":
            self.stop()
        if self.status["state"] == "playing" and self.paused:
            self.status["state"] = "paused"
        elif self.status["state"] == "paused" and not self.paused:
            self.status["state"] = "playing"
        return self.state(False)

    def stop(self):
        self.stop_ev.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(5)

    def state(self, bars=True):
        with self.lock:
            ss = {k: s.state(bars) for k, s in self.sessions.items()}
        trades = [t for s in ss.values() for t in s["trades"] if t["status"] == "CLOSED"]
        return {"status": self.status, "speed": self.speed, "paused": self.paused, "sessions": ss,
                "combined": metrics(trades), "by_strategy": by_strategy(trades),
                "model": dict(MODEL, note="premium is modelled (Black-Scholes on the real index); index decisions are real")}


# ---------------------------------------------------------------- the Accuracy Lab

# the optimizer's per-strategy settings: points lock (arm, keep), its trail and the trend filter, each strategy
# choosing its own on the train days
GRID = [{"lock_at_mult": la, "lock_keep_mult": kp, "lock_trail_mult": tr, "trend_filter": tf}
        for la, kp in ((0.5, 0.4), (0.6, 0.5), (0.8, 0.6)) for tr in (0.6, 1.0) for tf in ("off", "5m", "15m")]
WINDOWS = (5, 10, 20, 30, 60, 90, 120, 250)


def windows(trades, dates, sizes=WINDOWS, tries=200, seed=7):
    """Random N-trading-day windows (a random start, seeded so a run repeats): per size, the windows with 3+ trades,
    their lowest / median win rate and the share at 70 % or more."""
    import random
    import statistics
    rnd, out = random.Random(seed), []
    for n in sizes:
        if n > len(dates):
            continue
        wr = []
        for _ in range(tries if n < len(dates) else 1):
            j = rnd.randrange(0, len(dates) - n + 1)
            w = [t for t in trades if dates[j] <= t["date"] <= dates[j + n - 1]]
            if len(w) >= 3:
                wr.append(100.0 * sum(1 for t in w if t["net_pnl"] > 0) / len(w))
        if wr:
            out.append({"days": n, "windows": len(wr), "min": round(min(wr), 1), "median": round(statistics.median(wr), 1),
                        "share_70": round(100.0 * sum(1 for x in wr if x >= 70) / len(wr), 1)})
    return out


def objective(m):
    """Highest win rate among settings that still make money: net > 0 and PF >= 1.1, at least 10 trades."""
    if not m.get("trades") or m["trades"] < 10 or m["net_pnl"] <= 0 or (m.get("profit_factor") or 0) < 1.1:
        return None
    return (m["win_rate"], m["profit_factor"])


class Lab:
    """Every enabled strategy replayed over the last N trading days of each index; per-strategy accuracy; and the
    SMART / points-lock optimizer, chosen on the first 60 % of the days and reported on the last 40 % only."""

    def __init__(self, engine):
        self.engine, self.thread = engine, None
        self.job = {"state": "idle"}

    def start(self, days, symbols, optimize=False, end=None, lots=(0, 1, 2, 3)):
        if self.thread is not None and self.thread.is_alive():
            raise smart.SmartError("an Accuracy Lab run is already in progress")
        lots = sorted({int(x) for x in lots}) or [1]
        self.job = {"state": "running", "progress": 0, "total": 0, "days": days, "symbols": symbols, "lots": lots,
                    "optimize": optimize, "started_ist": smart.now_ist().isoformat(), "errors": [], "phase": "data"}
        self.thread = threading.Thread(target=self._run, args=(int(days), symbols, optimize, end, lots), daemon=True,
                                       name="lab")
        self.thread.start()

    def _dates(self, n, cal, end=None):
        d = datetime.date.fromisoformat(end) if end else smart.previous_trading_day(smart.now_ist().date(), cal)
        if not smart.trading_day(d, cal):
            d = smart.previous_trading_day(d, cal)
        out = [d]
        while len(out) < n:
            out.append(smart.previous_trading_day(out[-1], cal))
        return [x.isoformat() for x in reversed(out)]

    def _run(self, days, symbols, optimize, end, lots=(1,)):
        try:
            hist, cfg, ch = self.engine.history_access()
            dates = self._dates(days, hist.cal, end)
            self.job["total"] = len(dates) * len(symbols) * (1 + len(lots) + (len(GRID) if optimize else 0))
            data, cache = [], {}
            for d in dates:
                for sym in symbols:
                    try:
                        data.append(hist.day(sym, d))
                    except smart.SmartError as e:
                        self.job["errors"].append("%s %s: %s" % (sym, d, e))
                    self.job["progress"] += 1
            self.job["phase"] = "replay"
            dates = sorted({x["date"] for x in data}) or dates
            cut = dates[int(len(dates) * 0.6)] if len(dates) > 2 else dates[-1]
            per_lot, curve = {}, {}
            capital = float((cfg.get("account") or {}).get("capital_inr") or 0)
            for n in lots:                                  # 0 = the bot decides the lots
                tl, bal, pts = [], capital, []
                for x in sorted(data, key=lambda x: (x["date"], x["symbol"])):
                    s = Session(x, cfg, None, ch, cache, lots=n, balance=bal).run()
                    for t in s.trades:
                        if t["status"] == "CLOSED":
                            tl.append(dict({k: v for k, v in t.items() if k not in ("x", "seed")}, date=x["date"],
                                           expiry_day=x["expiry_day"]))
                            bal += t["net_pnl"]
                    pts.append([x["date"], round(bal, 2)])
                    self.job["progress"] += 1
                per_lot[n], curve[n] = tl, pts
            trades = per_lot[lots[0]]
            names = sorted({t["strategy"] for t in trades})
            res = {"dates": [dates[0], dates[-1]], "days": len(dates), "symbols": symbols, "lots": lots,
                   "by_lots": {("auto" if n == 0 else str(n)): {"combined": metrics(v), "by_strategy": by_strategy(v),
                                                                 "lots_used": {str(k): sum(1 for t in v if t.get("lots") == k)
                                                                               for k in (1, 2, 3)},
                                                                 "balance_end": curve[n][-1][1] if curve[n] else capital}
                               for n, v in per_lot.items()},
                   "capital": capital,
                   "split": {"train": [dates[0], cut], "test_from": cut,
                             "train_by": by_strategy([t for t in trades if t["date"] < cut]),
                             "test_by": by_strategy([t for t in trades if t["date"] >= cut])},
                   "windows": {k: windows([t for t in trades if t["strategy"] == k], dates) for k in names},
                   "combined": metrics(trades), "by_strategy": by_strategy(trades),
                   "by_symbol": {k: by_strategy([t for t in trades if t["symbol"] == k]) for k in symbols},
                   "by_setup": {k: metrics([t for t in trades if t.get("setup") == k])
                                for k in sorted({t.get("setup") for t in trades if t.get("setup")})},
                   "expiry": {"expiry_day": by_strategy([t for t in trades if t["expiry_day"]]),
                              "other_days": by_strategy([t for t in trades if not t["expiry_day"]])},
                   "trades": trades[-400:], "model": dict(MODEL),
                   "data_notes": sorted({n for x in data for n in x.get("notes") or []})[:20],
                   "target": "80 % winners is the goal; a setting is only shown as better when it also nets money "
                             "(PF >= 1.1) out of sample"}
            if optimize and data:
                self.job["phase"] = "optimize"
                res["optimizer"] = self.optimize(data, cfg, ch, cache)
            self.job.update(state="done", result=res, finished_ist=smart.now_ist().isoformat())
        except Exception as e:
            log.exception("accuracy lab failed")
            self.job.update(state="error", error="%s: %s" % (type(e).__name__, str(e)[:300]))

    def optimize(self, data, cfg, ch, cache):
        """Each GRID setting applied to every enabled strategy at once; each strategy then chooses its own on the
        train days (objective) and is reported on the test days for that choice only."""
        dates = sorted({x["date"] for x in data})
        cut = dates[int(len(dates) * 0.6)] if len(dates) > 2 else dates[-1]
        names = [k for k in strat.STRATEGIES if strat.strategy_cfg(cfg, k)["enabled"]]
        runs = []
        for g in GRID:
            c = dict(cfg, strategies={k: dict(strat.strategy_cfg(cfg, k), **(g if k in names else {}))
                                      for k in strat.STRATEGIES})
            tr = {"train": [], "test": []}
            for x in data:
                s = Session(x, c, None, ch, cache).run()
                tr["train" if x["date"] < cut else "test"] += [t for t in s.trades if t["status"] == "CLOSED"]
                self.job["progress"] += 1
            runs.append((g, tr))
        per, chosen = {}, {}
        for k in names:
            rows = [{"settings": g, "train": metrics([t for t in tr["train"] if t["strategy"] == k]),
                     "test": metrics([t for t in tr["test"] if t["strategy"] == k])} for g, tr in runs]
            ok = [r for r in rows if objective(r["train"])]
            best = max(ok, key=lambda r: objective(r["train"])) if ok else None
            for r in rows:
                r["chosen"] = r is best
                if r is not best:
                    r.pop("test")
            per[k] = rows
            if best:
                chosen[k] = best["settings"]
        return {"split": {"train": [dates[0], cut], "test_from": cut}, "by_strategy": per, "chosen": chosen or None,
                "rule": "per strategy, chosen on the train days: the highest win rate with net > 0, PF >= 1.1 and "
                        "10+ trades; the test days are shown for the chosen setting only"}
