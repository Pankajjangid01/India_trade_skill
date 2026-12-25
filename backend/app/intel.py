"""Smart Market Intelligence: one deterministic decision engine over every timeframe, used the same way live
(engine.py, each closed 1-minute bar) and in Replay / the Accuracy Lab (replay.py, minute by minute, no look-ahead).

Every input is Angel One data, all of it closed before the decision minute:
  b1      today's closed 1-minute INDEX bars              (the feed, or getCandleData ONE_MINUTE)
  prev    the previous trading day's 1-minute index bars  (getCandleData; seeds the EMAs / ADX of every timeframe,
          so a 15-minute trend exists at 09:16: nothing waits for 09:30)
  daily   the last ~20 daily OHLC of the index            (built from cached candles; pre-market levels)
  fut     today's closed 1-minute near-month FUTURES bars with volume and OI (the feed in SnapQuote mode, or
          getCandleData + getOIData). Index candles carry no volume: order flow and OI come from the futures.
  book    [(minute, total buy qty, total sell qty)] of the futures order book (live feed only; Replay has none)
  chain   OI_PCR's option-chain records {bar: oi_record} (live, or recorded on an earlier live day)
  vix     {"last", "prev_close"} India VIX
A layer whose data is missing is marked "unavailable" and its weight is spread over the others: nothing is invented.
Candle "volume delta" is a PROXY (close location x volume), never called true aggressor flow.

Layers (weights from the owner's design, settings intel.w_*):
  structure 20   the setup itself: break beyond a level, close location, room to the next opposing level
  orderflow 20   futures delta proxy / cumulative delta slope, absorption against, book imbalance
  oi        20   futures OI build-up (long build-up / short covering / short build-up / long unwinding), PCR trend
  trend     15   1m / 5m / 15m EMA alignment and the VWAP side
  volume    10   futures RVOL on the trigger
  walls     10   room to the option walls, PCR level
  ml         5   LORENTZIAN's prediction sign when it runs
Vetoes (no trade whatever the score): the 15-minute trend strongly against, no room for the minimum move, a choppy
tape (VWAP crossed again and again), a stop wider than max risk, both directions scoring alike (conflict).

Setups (candidates), each with a structure stop and an invalidation:
  OPENING_DRIVE    1m  09:16-09:40  consecutive bars one way from the open, beyond the first bar, with the gap / bias
  BREAK_RETEST     1m  a level (opening range, PDH/PDL, pivots, day high/low) broken, retested and held
  MOMENTUM_1M      1m  a wide-range 1m bar closing at its extreme, breaking the last 15 minutes, with the 5m/15m trend
  PULLBACK_5M      5m  5m trend with the 15m, a pullback to EMA9 / VWAP, then a close beyond the previous 5m bar
  VWAP_RECLAIM     5m  a 5m close back across VWAP after N bars on the other side, with the 15m trend
  TREND_15M        15m a 15m close beyond the previous 15m swing in a 15m trend
The decision is a signal for the "SMART" strategy, in strategies._signal's shape, traded by the same pipeline (gate,
option pick, sizing, in-risk) and managed by the same exits (ATR trail, break-even, points lock). The minimum move
(NIFTY 15, SENSEX 30, BANKNIFTY 35 points) is a MILESTONE and a room filter, never a fixed exit.
"""

import math

INDICES = ("NIFTY", "SENSEX", "BANKNIFTY")
OPEN_MIN = 555                # 09:15
LAYERS = ("structure", "orderflow", "oi", "trend", "volume", "walls", "ml")
SETUPS = ("OPENING_DRIVE", "BREAK_RETEST", "MOMENTUM_1M", "PULLBACK_5M", "VWAP_RECLAIM", "TREND_15M")
ROUND_STEP = {"NIFTY": 100, "SENSEX": 500, "BANKNIFTY": 500}

DEFAULTS = {
    # layer weights (out of 100)
    "w_structure": 20, "w_orderflow": 20, "w_oi": 20, "w_trend": 15, "w_volume": 10, "w_walls": 10, "w_ml": 5,
    # decision
    "min_score": 60.0, "conflict_gap": 12.0, "cooldown_min": 10, "max_signals_per_day": 4,
    "start": "09:16", "last_entry": "14:00",     # 13:00 -> 14:00: one year 39 -> 45 trades, PF 1.38 -> 1.57 (train and test both up)
    # per-index points: the minimum move (milestone + room filter) and the widest structure stop
    "min_move_NIFTY": 15.0, "min_move_SENSEX": 30.0, "min_move_BANKNIFTY": 35.0,
    "max_risk_NIFTY": 30.0, "max_risk_SENSEX": 75.0, "max_risk_BANKNIFTY": 80.0,
    "min_risk_mult": 0.5,          # a stop closer than this x min_move is widened to it (noise)
    "room_veto_mult": 0.8,         # room to the next opposing level under this x min_move: no trade
    "pa_veto": False,              # price action at S/R: no trade into a level that just rejected price (long wick)
    "pa_bonus": True,              # ... and a structure bonus off a level that just held. One year (auto lots): veto
                                   # 284 trades +60,111 (it dropped a winner: the room veto already keeps trades off
                                   # levels ahead); bonus 286 trades 80.4 % PF 1.70 +61,000, drawdown 19,056 (from
                                   # 285 / 80.4 % / 1.69 / +60,265 / 19,791)
    "pa_wick": 0.55, "pa_tol_mult": 0.3,   # wick share of the bar; "at the level" = within this x min_move
    "room_break_mult": 0.0,        # 5m momentum >= room_break_tf5: levels within this x min_move are being broken
    "room_break_tf5": 0.5,
    # setups on / off. Angel One replay 2026-10-30..12-24 (38 days x 3 indices, futures volume + OI, train = first 60 %
    # of the days): BREAK_RETEST 132 trades PF 0.65 and MOMENTUM_1M 30 trades PF 0.57 lost money; PULLBACK_5M 74 %
    # winners PF 1.31. Off: SMART 79 % winners PF 1.16 on train, 73 % PF 1.01 on test (min_score 60 chosen on train).
    # One year (2026-01-09..12-24, 705 sessions, Black-Scholes premium): PULLBACK_5M 454 trades PF 0.45 on train and
    # test alike, VWAP_RECLAIM 72 trades 85-88 % PF 1.0-2.2: PULLBACK_5M off; with last_entry 13:00 SMART made 67
    # trades 80.6 % winners PF 0.93 (train 81 % PF 0.71, test 79 % PF 1.48).
    "OPENING_DRIVE": True, "BREAK_RETEST": False, "MOMENTUM_1M": False, "PULLBACK_5M": False, "VWAP_RECLAIM": True,
    "TREND_15M": True,
    # filters
    "chop_crosses": 4,             # VWAP crossed this often in the last 30 minutes: choppy, no trade
    "htf_veto": True,              # the 15-minute trend strongly against: no trade
    # order flow (futures): vetoes when it is available
    "of_veto": True,               # delta of the last 5 minutes clearly against the trade (|delta| >= of_veto_delta)
    "of_veto_delta": 0.25,         # delta / volume, -1..1
    "of_divergence_veto": True,    # price at a new 15-minute extreme while cumulative delta is not: exhaustion
    "of_min_score_1m": 0.45,       # 1-minute setups need the order-flow layer at least this (when available)
    # confirmation of the other strategies' signals (engine.process): their score must reach this
    # 75 chosen on the same train days: ORB PF 0.74 -> 1.37; EMA_PULLBACK out of sample 72 % -> 77 % winners
    "confirm_strategies": True, "confirm_min_score": 75.0,
    # points lock (every strategy, on top of its own exits; it only ever raises the stop): once the index has moved
    # lock_at_mult x min_move in the trade's favour, the index stop goes to entry + lock_keep_mult x min_move and then
    # trails the best price by lock_trail_mult x min_move. keep must clear the round trip (charges + spread ~ 5 NIFTY
    # points at delta 0.5) or a "locked" trade still nets a loss. 2026-12 replay (27 days x 3 indices, price layers
    # only, modelled premium): 0.6 / 0.5 / 0.8 gave the best out-of-sample PF of the grid at ~58-61 % winners. Rerun
    # the Accuracy Lab's optimizer on your Angel One data (with futures volume and OI) before trusting it.
    "lock_on": True, "lock_at_mult": 0.6, "lock_keep_mult": 0.5, "lock_trail_mult": 0.6,
    # an index stop max_loss_mult x the minimum move from the entry (0 = only the strategy's own stop); set per strategy
    "max_loss_mult": 0.0,
}
# settings that may be 0
ZERO_OK = {"room_break_mult", "lock_keep_mult", "max_loss_mult", "w_structure", "w_orderflow", "w_oi", "w_trend", "w_volume", "w_walls", "w_ml", "conflict_gap",
           "cooldown_min", "chop_crosses", "confirm_min_score", "min_risk_mult", "room_veto_mult"}


def settings(cfg):
    return {**DEFAULTS, **((cfg or {}).get("intel") or {})}


def hm(m):
    return "%02d:%02d" % divmod(int(m), 60)


def mins(s):
    return int(s[:2]) * 60 + int(s[3:5])


# ---------------------------------------------------------------- bars and indicators

def norm(bars):
    """Sorted, unique, well-formed bars with "m" (minute of day) added; volume / oi kept when present.
    Bars that norm() already produced (they carry "m" and the _ok mark) pass through as they are."""
    if bars and isinstance(bars, list) and bars[0].get("_ok") and bars[-1].get("_ok"):
        return bars
    out, seen = [], set()
    for b in sorted(bars or [], key=lambda b: b.get("start_ist") or ""):
        try:
            o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        if b["start_ist"] in seen or min(o, h, l, c) <= 0 or not (l <= min(o, c) and max(o, c) <= h):
            continue
        seen.add(b["start_ist"])
        v, oi = b.get("volume"), b.get("oi")
        out.append({"start_ist": b["start_ist"], "m": mins(b["start_ist"]), "open": o, "high": h, "low": l,
                    "close": c, "volume": float(v) if v is not None else None,
                    "oi": float(oi) if oi is not None else None, "_ok": True})
    return out


_PREV = {}


def _prev_series(prev):
    """(5m, 15m) closed series of the previous day, computed once per bar list."""
    key = (id(prev), len(prev), prev[-1]["m"] if prev else None)
    if key not in _PREV:
        if len(_PREV) > 64:
            _PREV.clear()
        _PREV[key] = (closed(resample(prev, 5), 5, 10 ** 6), closed(resample(prev, 15), 15, 10 ** 6))
    return _PREV[key]


def resample(b1, n):
    """n-minute bars on the 09:15 grid from 1-minute bars; only buckets whose last minute is present are complete
    (the caller passes closed bars only, so a bucket is complete when its last minute is in)."""
    out = {}
    for b in b1:
        k = OPEN_MIN + (b["m"] - OPEN_MIN) // n * n
        x = out.get(k)
        if x is None:
            out[k] = dict(b, m=k, start_ist=hm(k), last=b["m"])
        else:
            x["high"], x["low"], x["close"], x["last"] = max(x["high"], b["high"]), min(x["low"], b["low"]), \
                b["close"], b["m"]
            if b.get("volume") is not None:
                x["volume"] = (x.get("volume") or 0) + b["volume"]
            if b.get("oi") is not None:
                x["oi"] = b["oi"]
    return [x for k, x in sorted(out.items())]


def closed(bars_n, n, now_m):
    """Bars of an n-minute series that have CLOSED by now_m (start + n <= now)."""
    return [b for b in bars_n if b["m"] + n <= now_m]


def ema(vals, n):
    k, out, e = 2.0 / (n + 1), [], None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(vals, n=14):
    if len(vals) < 2:
        return [50.0] * len(vals)
    out, ag, al = [50.0], None, None
    for i in range(1, len(vals)):
        d = vals[i] - vals[i - 1]
        g, l = max(d, 0.0), max(-d, 0.0)
        ag = g if ag is None else (ag * (n - 1) + g) / n
        al = l if al is None else (al * (n - 1) + l) / n
        out.append(100.0 if al == 0 else 100 - 100 / (1 + ag / al))
    return out


def atr(bars, n=14):
    """Wilder ATR at the last bar (mean of what there is below n bars)."""
    trs, prev = [], None
    for b in bars:
        trs.append(b["high"] - b["low"] if prev is None else
                   max(b["high"] - b["low"], abs(b["high"] - prev), abs(b["low"] - prev)))
        prev = b["close"]
    if not trs:
        return 0.0
    if len(trs) <= n:
        return sum(trs) / len(trs)
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def adx(bars, n=14):
    """Wilder ADX, +DI, -DI at the last bar; (None, None, None) with too few bars."""
    if len(bars) < 2 * n + 1:
        return None, None, None
    tr_s = pdm_s = mdm_s = None
    dxs, adx_v, pdi, mdi = [], None, 0.0, 0.0
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        up, dn = b["high"] - p["high"], p["low"] - b["low"]
        pdm, mdm = (up if up > dn and up > 0 else 0.0), (dn if dn > up and dn > 0 else 0.0)
        tr = max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"]))
        if tr_s is None:
            tr_s, pdm_s, mdm_s = tr, pdm, mdm
        else:
            tr_s, pdm_s, mdm_s = tr_s - tr_s / n + tr, pdm_s - pdm_s / n + pdm, mdm_s - mdm_s / n + mdm
        pdi = 100 * pdm_s / tr_s if tr_s else 0.0
        mdi = 100 * mdm_s / tr_s if tr_s else 0.0
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0
        dxs.append(dx)
        if len(dxs) == n:
            adx_v = sum(dxs) / n
        elif len(dxs) > n:
            adx_v = (adx_v * (n - 1) + dx) / n
    return adx_v, pdi, mdi


def vwap_series(bars, vol_bars=None):
    """Session VWAP per bar: typical price weighted by the futures volume of the same minute when there is one,
    else an equal-weight average of the typical price (a TWAP, labelled so)."""
    vol = {b["m"]: b.get("volume") for b in vol_bars or []}
    pv = vv = 0.0
    out, weighted = [], bool(vol_bars)
    for b in bars:
        tp = (b["high"] + b["low"] + b["close"]) / 3
        w = vol.get(b["m"]) if weighted else None
        w = w if w and w > 0 else (1.0 if not weighted else 0.0)
        pv, vv = pv + tp * w, vv + w
        out.append(pv / vv if vv else tp)
    return out, ("vwap" if weighted else "twap")


def swings(bars, k=2):
    """Confirmed pivot highs / lows: [(index, price)] each; a pivot needs k bars on both sides."""
    hs, ls = [], []
    for i in range(k, len(bars) - k):
        win = bars[i - k:i + k + 1]
        if bars[i]["high"] == max(x["high"] for x in win):
            hs.append((i, bars[i]["high"]))
        if bars[i]["low"] == min(x["low"] for x in win):
            ls.append((i, bars[i]["low"]))
    return hs, ls


def daily_of(bars):
    """{"open", "high", "low", "close"} of a day's bars, None without bars."""
    if not bars:
        return None
    return {"open": bars[0]["open"], "high": max(b["high"] for b in bars), "low": min(b["low"] for b in bars),
            "close": bars[-1]["close"]}


# ---------------------------------------------------------------- pre-market

def levels_of(pd, sym):
    """Pivot levels of the previous day: PDH/PDL/PDC, classic pivots and the CPR."""
    if not pd:
        return {}
    h, l, c = pd["high"], pd["low"], pd["close"]
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    return {"PDH": h, "PDL": l, "PDC": c, "P": round(p, 2), "R1": round(2 * p - l, 2), "S1": round(2 * p - h, 2),
            "R2": round(p + (h - l), 2), "S2": round(p - (h - l), 2), "CPR_TOP": round(max(tc, bc), 2),
            "CPR_BOTTOM": round(min(tc, bc), 2), "cpr_width_pct": round(abs(tc - bc) / p * 100, 3)}


def premarket(sym, daily, open_price=None, vix=None, s=None):
    """The pre-market view from data known before 09:15: the previous sessions, the indicative / first price and
    India VIX. A BIAS and scenarios, never a trade: the live tape overrides it.
    daily: [{"date", "open", "high", "low", "close"}] oldest first, the last one = the previous trading day."""
    s = s or DEFAULTS
    if not daily:
        return {"available": False, "note": "no previous sessions (getCandleData) yet"}
    pd = daily[-1]
    lv = levels_of(pd, sym)
    closes = [d["close"] for d in daily]
    e20 = ema(closes, min(20, len(closes)))[-1]
    ranges = [d["high"] - d["low"] for d in daily[-10:]]
    adr = sum(ranges) / len(ranges)
    clv = (2 * pd["close"] - pd["high"] - pd["low"]) / (pd["high"] - pd["low"]) if pd["high"] > pd["low"] else 0.0
    three = closes[-1] - closes[-4] if len(closes) >= 4 else closes[-1] - closes[0]
    score, why = 0.0, []
    if len(closes) < 5:
        why.append("fewer than 5 previous sessions: no daily trend read")
    elif pd["close"] > e20:
        score += 20
        why.append("closed above its 20-day EMA %.0f: the daily trend is up" % e20)
    else:
        score -= 20
        why.append("closed below its 20-day EMA %.0f: the daily trend is down" % e20)
    score += 20 * clv
    why.append("previous day closed in the %s of its range (CLV %+.2f)" % (
        "upper part" if clv > 0.3 else "lower part" if clv < -0.3 else "middle", clv))
    score += 10 if three > 0 else -10
    gap = gap_pct = None
    if open_price:
        gap = open_price - pd["close"]
        gap_pct = gap / pd["close"] * 100
        if open_price > pd["high"]:
            score += 25
            why.append("opening above the previous high %.0f (gap %+.2f%%): strength, watch for acceptance" % (
                pd["high"], gap_pct))
        elif open_price < pd["low"]:
            score -= 25
            why.append("opening below the previous low %.0f (gap %+.2f%%): weakness, watch for acceptance" % (
                pd["low"], gap_pct))
        elif lv and open_price > lv["CPR_TOP"]:
            score += 10
            why.append("opening above the CPR %.0f-%.0f" % (lv["CPR_BOTTOM"], lv["CPR_TOP"]))
        elif lv and open_price < lv["CPR_BOTTOM"]:
            score -= 10
            why.append("opening below the CPR %.0f-%.0f" % (lv["CPR_BOTTOM"], lv["CPR_TOP"]))
        else:
            why.append("opening inside the CPR: balance, a range day is likelier")
    vol_note = None
    if vix and vix.get("last"):
        v, vp = vix["last"], vix.get("prev_close")
        ch = (v / vp - 1) * 100 if vp else None
        vol_note = "India VIX %.2f%s: %s" % (v, " (%+.1f%%)" % ch if ch is not None else "",
                                             "high volatility, wider swings and faster reversals" if v >= 18 else
                                             "calm, moves are smaller" if v < 12 else "normal volatility")
    score = max(-100.0, min(100.0, score))
    bias = "bullish" if score >= 25 else "bearish" if score <= -25 else "neutral"
    narrow = lv and lv["cpr_width_pct"] < 0.15
    scen = []
    if lv:
        scen.append("Above %.0f (previous high) and holding: buy dips toward it, next %.0f (R1) / %.0f (R2)" % (
            lv["PDH"], lv["R1"], lv["R2"]))
        scen.append("Below %.0f (previous low) and holding: sell rallies toward it, next %.0f (S1) / %.0f (S2)" % (
            lv["PDL"], lv["S1"], lv["S2"]))
        scen.append("Between them: a range; trade only clean breaks of the opening range with volume")
        if narrow:
            scen.append("Narrow CPR (%.2f%%): trending days are likelier" % lv["cpr_width_pct"])
    return {"available": True, "bias": bias, "score": round(score, 1), "reasons": why, "levels": lv,
            "adr": round(adr, 2), "gap": None if gap is None else round(gap, 2),
            "gap_pct": None if gap_pct is None else round(gap_pct, 3), "open_price": open_price, "vix": vix,
            "vix_note": vol_note, "scenarios": scen, "prev_day": pd,
            "note": "a bias from data known before the open; the live tape overrides it"}


# ---------------------------------------------------------------- the live context at one minute

def _tf_trend(series, vw_last=None):
    """A timeframe's trend from its closed bars (previous day included): score -1..1 and the reasons."""
    if len(series) < 22:
        return {"score": 0.0, "label": "n/a", "bars": len(series)}
    c = [b["close"] for b in series]
    f, sl = ema(c, 9), ema(c, 21)
    r = rsi(c, 14)[-1]
    score = 0.0
    score += 0.4 if f[-1] > sl[-1] else -0.4
    score += 0.2 if sl[-1] > sl[-4] else -0.2
    score += 0.2 if c[-1] > f[-1] else -0.2
    hs, ls = swings(series[-40:], 2)
    if len(hs) >= 2 and len(ls) >= 2:
        if hs[-1][1] > hs[-2][1] and ls[-1][1] > ls[-2][1]:
            score += 0.2
        elif hs[-1][1] < hs[-2][1] and ls[-1][1] < ls[-2][1]:
            score -= 0.2
    label = "up" if score >= 0.6 else "down" if score <= -0.6 else "up (weak)" if score > 0.1 else \
        "down (weak)" if score < -0.1 else "flat"
    return {"score": round(score, 2), "label": label, "ema9": round(f[-1], 2), "ema21": round(sl[-1], 2),
            "rsi": round(r, 1), "close": c[-1], "bars": len(series)}


def _orderflow(fut, now_m, book):
    """Futures order flow up to now_m. Delta per minute: the TICK-RULE split of the volume (aggressive buys on
    upticks minus sells on downticks, recorded live by the feed: book rows (minute, book buy qty, book sell qty,
    buy volume, sell volume)) where there is one, else the candle PROXY (close location x volume). Then cumulative
    delta, its slope, delta / price divergence, RVOL, absorption and the order book's imbalance."""
    fb = [b for b in fut if b["m"] + 1 <= now_m and b.get("volume") is not None and b["volume"] >= 0]
    out = {"available": bool(len(fb) >= 3), "book": None}
    tape = {}
    if book:
        rows = [x for x in book if x[0] < now_m]
        for x in rows:
            if len(x) >= 5 and x[3] is not None and x[4] is not None and x[3] + x[4] > 0:
                tape[x[0]] = (x[3], x[4])
        rec = rows[-3:]
        imb = [(x[1] - x[2]) / (x[1] + x[2]) for x in rec if x[1] and x[2] and x[1] + x[2] > 0]
        if imb:
            out["book"] = {"imbalance": round(sum(imb) / len(imb), 3), "buy_qty": rec[-1][1], "sell_qty": rec[-1][2]}
    if not out["available"]:
        out["note"] = "no futures volume yet" if fut else "no futures bars (order flow unavailable)"
        return out
    deltas, real = [], 0
    for b in fb:
        if b["m"] in tape:
            bv, sv = tape[b["m"]]
            deltas.append((bv - sv) / (bv + sv) * b["volume"])     # the split, scaled to the bar's volume
            real += 1
            continue
        rng = b["high"] - b["low"]
        clv = ((b["close"] - b["low"]) - (b["high"] - b["close"])) / rng if rng > 0 else \
            (1.0 if b["close"] > b["open"] else -1.0 if b["close"] < b["open"] else 0.0)
        deltas.append(clv * b["volume"])
    cvd, run = [], 0.0
    for d in deltas:
        run += d
        cvd.append(run)
    vols = [b["volume"] for b in fb]
    avg20 = sum(vols[-21:-1]) / max(1, len(vols[-21:-1])) if len(vols) > 1 else vols[-1]
    rvol = vols[-1] / avg20 if avg20 > 0 else None
    rv3 = (sum(vols[-3:]) / 3) / avg20 if avg20 > 0 and len(vols) >= 3 else None
    tot5 = sum(vols[-5:]) or 1.0
    d5 = sum(deltas[-5:]) / tot5
    d15 = sum(deltas[-15:]) / (sum(vols[-15:]) or 1.0)
    rngs = [b["high"] - b["low"] for b in fb[-21:-1]] or [fb[-1]["high"] - fb[-1]["low"]]
    avg_rng = sum(rngs) / len(rngs)
    absorb = None
    for b, d in list(zip(fb, deltas))[-3:]:
        if avg20 > 0 and b["volume"] >= 2 * avg20 and (b["high"] - b["low"]) <= 0.6 * avg_rng:
            absorb = {"minute": b["start_ist"], "side": "selling absorbed (bullish)" if d < 0 else
                      "buying absorbed (bearish)", "dir": 1 if d < 0 else -1}
    # divergence: the futures at a new 15-minute high (low) while cumulative delta is not -> buyers (sellers) tiring
    div = None
    if len(fb) >= 16:
        ph, pl = max(b["high"] for b in fb[-16:-1]), min(b["low"] for b in fb[-16:-1])
        ch, cl = max(cvd[-16:-1]), min(cvd[-16:-1])
        if fb[-1]["high"] > ph and cvd[-1] < ch:
            div = {"dir": -1, "text": "price made a new 15-minute high but cumulative delta did not: buying is tiring"}
        elif fb[-1]["low"] < pl and cvd[-1] > cl:
            div = {"dir": 1, "text": "price made a new 15-minute low but cumulative delta did not: selling is tiring"}
    out.update(delta5=round(d5, 3), delta15=round(d15, 3), cvd=round(cvd[-1]), divergence=div,
               source="tick rule" if real == len(fb) else "tick rule + proxy" if real else "proxy",
               tick_rule_minutes=real,
               cvd_slope=round((cvd[-1] - cvd[-6]) / (tot5 or 1), 3) if len(cvd) >= 6 else None,
               rvol=None if rvol is None else round(rvol, 2), rvol3=None if rv3 is None else round(rv3, 2),
               absorption=absorb, last_volume=vols[-1], avg_volume=round(avg20, 1),
               label="tick rule: volume on upticks (aggressive buyers) minus downticks (sellers)" if real else
               "proxy: candle close-location x futures volume (not true aggressor flow)")
    return out


def _buildup(dp, doi):
    if dp is None or doi is None or doi == 0 or dp == 0:
        return None
    if dp > 0 and doi > 0:
        return "long build-up", 1.0
    if dp > 0 > doi:
        return "short covering", 0.6
    if dp < 0 < doi:
        return "short build-up", -1.0
    return "long unwinding", -0.6


def _oi(fut, now_m, chain):
    """Futures OI build-up over 5 and 15 minutes; option chain PCR and walls when records exist."""
    fb = [b for b in fut if b["m"] + 1 <= now_m and b.get("oi")]
    out = {"available": False, "futures": {}, "chain": None}
    for look in (5, 15):
        if len(fb) > look:
            a, b = fb[-1 - look], fb[-1]
            dp, doi = b["close"] - a["close"], b["oi"] - a["oi"]
            k = _buildup(dp, doi / a["oi"] * 100 if a["oi"] else None)
            out["futures"]["%dm" % look] = {"price_change": round(dp, 2), "oi_change_pct": round(doi / a["oi"] * 100, 3)
                                            if a["oi"] else None, "kind": k[0] if k else "flat",
                                            "score": k[1] if k else 0.0}
            out["available"] = True
    if chain:
        keys = sorted(k for k in chain if mins(k) + 5 <= now_m)
        if keys:
            rec = chain[keys[-1]]
            prev = chain[keys[-4]] if len(keys) >= 4 else chain[keys[0]]
            t = {float(k): (ce, pe) for k, ce, pe in rec.get("oi") or []}
            spot = rec.get("spot")
            above = [(v[0] or 0, k) for k, v in t.items() if spot and k > spot]
            below = [(v[1] or 0, k) for k, v in t.items() if spot and k < spot]
            out["chain"] = {"as_of": rec.get("as_of_ist"), "pcr": rec.get("pcr"), "pcr_prev": prev.get("pcr"),
                            "call_wall": max(above)[1] if above else None, "put_wall": max(below)[1] if below else None,
                            "spot": spot, "expiry": rec.get("expiry")}
            out["available"] = True
    return out


def context(sym, b1, prev, daily=None, fut=None, book=None, chain=None, vix=None, lc=None, s=None, now_m=None,
            open_price=None):
    """Everything the decision needs at now_m (default: one minute after the last closed bar). Pure; only bars
    that closed by now_m are read."""
    s = s or DEFAULTS
    b1, prev = norm(b1), norm(prev)
    if now_m is None:
        now_m = (b1[-1]["m"] + 1) if b1 else OPEN_MIN
    b1 = [b for b in b1 if b["m"] + 1 <= now_m]
    fut = norm(fut) if fut else []
    pre = premarket(sym, daily or ([dict(daily_of(prev), date="prev")] if prev else []),
                    open_price or (b1[0]["open"] if b1 else None), vix, s)
    ctx = {"symbol": sym, "now": hm(now_m), "now_m": now_m, "bars": len(b1), "premarket": pre}
    if not b1:
        ctx["ready"] = False
        return ctx
    # previous day shifted to before today's open so it seeds every timeframe in order
    shift = [dict(b, m=b["m"] - 1440) for b in prev]
    allb = shift + b1
    tf = {}
    p5, p15 = _prev_series(prev)
    s5 = p5 + closed(resample(b1, 5), 5, now_m)
    s15 = p15 + closed(resample(b1, 15), 15, now_m)
    tf["1m"], tf["5m"], tf["15m"] = _tf_trend(allb[-200:]), _tf_trend(s5[-120:]), _tf_trend(s15[-80:])
    fut_today = [b for b in fut if b["m"] + 1 <= now_m]
    vw, vw_kind = vwap_series(b1, fut_today if fut_today and any(b.get("volume") for b in fut_today) else None)
    last = b1[-1]
    crosses = 0
    for i in range(max(1, len(b1) - 30), len(b1)):
        if (b1[i]["close"] - vw[i]) * (b1[i - 1]["close"] - vw[i - 1]) < 0:
            crosses += 1
    a5 = atr(s5[-60:], 14)
    a1 = atr(allb[-60:], 14)
    ad, pdi, mdi = adx(s5[-80:], 14)
    day = daily_of(b1)
    lv = pre.get("levels") or {}
    orng = daily_of([b for b in b1 if b["m"] < OPEN_MIN + 15])
    lvls = []
    for k in ("PDH", "PDL", "PDC", "R1", "S1", "R2", "S2", "CPR_TOP", "CPR_BOTTOM"):
        if lv.get(k):
            lvls.append((k, lv[k]))
    if orng and now_m >= OPEN_MIN + 15:
        lvls += [("OR_HIGH", orng["high"]), ("OR_LOW", orng["low"])]
    hist = b1[:-1]
    if len(hist) >= 5:
        lvls += [("DAY_HIGH", max(b["high"] for b in hist)), ("DAY_LOW", min(b["low"] for b in hist))]
    of = _orderflow(fut, now_m, book)
    oi = _oi(fut, now_m, chain)
    ml = None
    if lc:
        rec = [r for r in lc if r.get("start_ist") and mins(r["start_ist"]) + 5 <= now_m]
        if rec and rec[-1].get("prediction") is not None:
            ml = {"prediction": rec[-1]["prediction"], "bar": rec[-1]["start_ist"]}
    vix_hi = bool(vix and vix.get("last") and vix["last"] >= 18)
    regime = "volatile" if vix_hi and ad and ad > 25 else "trending" if ad and ad >= 23 else \
        "range" if ad is not None and ad < 18 else "normal"
    if crosses >= int(s["chop_crosses"]) and int(s["chop_crosses"]) > 0:
        regime = "choppy"
    ctx.update(ready=True, last=last, tf=tf, vwap=round(vw[-1], 2), vwap_kind=vw_kind, vwap_series=vw,
               vwap_crosses_30m=crosses, atr1=round(a1, 2), atr5=round(a5, 2),
               adx=None if ad is None else round(ad, 1), di_plus=None if pdi is None else round(pdi, 1),
               di_minus=None if mdi is None else round(mdi, 1), regime=regime, day=day, opening_range=orng,
               levels=lvls, orderflow=of, oi=oi, ml=ml, b1=b1, s5=s5, s15=s15, fut=fut_today, prev=prev)
    return ctx


# ---------------------------------------------------------------- setups

def _cand(setup, tf, direction, entry, stop, why, trigger, invalid, quality=0.7):
    return {"setup": setup, "tf": tf, "direction": direction, "entry": round(entry, 2), "stop": round(stop, 2),
            "why": why, "trigger": trigger, "invalidation": invalid, "quality": quality}


def candidates(ctx, s):
    """Every setup that triggered on the bar that just closed (1m), or on the 5m / 15m bar that just closed."""
    if not ctx.get("ready"):
        return []
    b1, s5, s15, now_m = ctx["b1"], ctx["s5"], ctx["s15"], ctx["now_m"]
    last, vw = b1[-1], ctx["vwap_series"]
    out = []
    a1 = max(ctx["atr1"], 0.01)
    # OPENING_DRIVE: 09:16-09:40, the bars since the open moved one way, beyond the first minute, with the gap / bias
    if s["OPENING_DRIVE"] and OPEN_MIN + 2 <= now_m <= OPEN_MIN + 25 and len(b1) >= 2:
        first = b1[0]
        seg = b1[-3:] if len(b1) >= 3 else b1
        move = last["close"] - b1[0]["open"]
        bias = ctx["premarket"].get("score") or 0
        for d, sign in (("bullish", 1), ("bearish", -1)):
            beyond = last["close"] > first["high"] if sign > 0 else last["close"] < first["low"]
            same = all((b["close"] - b["open"]) * sign > 0 for b in seg[-2:])
            strong = move * sign >= 2.0 * a1
            if beyond and same and strong and bias * sign > -25:
                lo = min(b["low"] for b in b1) if sign > 0 else max(b["high"] for b in b1)
                out.append(_cand("OPENING_DRIVE", "1m", d, last["close"], lo,
                                 "opening drive: %+.1f points since the open, beyond the first minute's %s %.2f" % (
                                     move, "high" if sign > 0 else "low", first["high"] if sign > 0 else first["low"]),
                                 last["start_ist"], "back %s the day's %s %.2f" % ("under" if sign > 0 else "over",
                                                                                 "low" if sign > 0 else "high", lo),
                                 0.75 if bias * sign > 0 else 0.6))
    # BREAK_RETEST: a level broken by a close, the last bar retested it (touched within 0.25 ATR5) and closed away
    if s["BREAK_RETEST"] and len(b1) >= 6:
        tol = max(0.25 * ctx["atr5"], 0.4 * a1)
        for name, L in ctx["levels"]:
            if name in ("DAY_HIGH", "DAY_LOW"):
                continue
            for d, sign in (("bullish", 1), ("bearish", -1)):
                recent = b1[-12:-1]
                broke = any((b["close"] - L) * sign > 0 for b in recent) and (b1[-13]["close"] - L) * sign < 0 \
                    if len(b1) >= 13 else False
                touch = (last["low"] <= L + tol and last["close"] > L) if sign > 0 else \
                    (last["high"] >= L - tol and last["close"] < L)
                held = all((b["close"] - L) * sign >= -tol for b in recent[-5:])
                rej = (last["close"] - last["open"]) * sign > 0
                if broke and touch and held and rej:
                    stop = (min(last["low"], L) - 0.3 * a1) if sign > 0 else (max(last["high"], L) + 0.3 * a1)
                    out.append(_cand("BREAK_RETEST", "1m", d, last["close"], stop,
                                     "%s %.2f broken, retested and held: a %s retest" % (name, L,
                                                                                       "support" if sign > 0 else
                                                                                       "resistance"),
                                     last["start_ist"], "a close back %s %s %.2f" % ("under" if sign > 0 else "over",
                                                                                   name, L), 0.8))
    # MOMENTUM_1M: a wide 1m bar at its extreme breaking the last 15 minutes, with the 5m and 15m trend
    if s["MOMENTUM_1M"] and len(b1) >= 16:
        rng = last["high"] - last["low"]
        avg = sum(b["high"] - b["low"] for b in b1[-21:-1]) / len(b1[-21:-1])
        prior = b1[-16:-1]
        for d, sign in (("bullish", 1), ("bearish", -1)):
            ext = (last["close"] - last["low"]) >= 0.75 * rng if sign > 0 else (last["high"] - last["close"]) >= 0.75 * rng
            brk = last["close"] > max(b["high"] for b in prior) if sign > 0 else last["close"] < min(b["low"] for b in prior)
            trend = ctx["tf"]["5m"]["score"] * sign > 0.1 and ctx["tf"]["15m"]["score"] * sign > 0.1
            if avg > 0 and rng >= 2.2 * avg and ext and brk and trend:
                stop = (last["low"] + 0.33 * rng) if sign > 0 else (last["high"] - 0.33 * rng)
                stop = min(stop, last["close"] - a1) if sign > 0 else max(stop, last["close"] + a1)
                out.append(_cand("MOMENTUM_1M", "1m", d, last["close"], stop,
                                 "momentum bar %.1f points (%.1fx the average), closing at its %s, through the 15-minute "
                                 "%s" % (rng, rng / avg, "high" if sign > 0 else "low", "high" if sign > 0 else "low"),
                                 last["start_ist"], "a close back inside the bar's lower third" if sign > 0 else
                                 "a close back inside the bar's upper third", 0.65))
    # 5-minute setups: only on the minute a 5m bar closes
    t5 = [b for b in s5 if b["m"] >= OPEN_MIN]
    if t5 and t5[-1]["m"] + 5 == now_m and len(s5) >= 25:
        c5 = [b["close"] for b in s5]
        f5, sl5 = ema(c5, 9), ema(c5, 21)
        b, p = s5[-1], s5[-2]
        vw5 = vw[-1]
        for d, sign in (("bullish", 1), ("bearish", -1)):
            htf = ctx["tf"]["15m"]["score"] * sign
            if s["PULLBACK_5M"] and htf > 0.1 and (f5[-1] - sl5[-1]) * sign > 0:
                win = s5[-4:-1]
                touched = any((x["low"] <= f5[-4 + k] + 0.1 * ctx["atr5"]) if sign > 0 else
                              (x["high"] >= f5[-4 + k] - 0.1 * ctx["atr5"]) for k, x in enumerate(win))
                held = all((x["close"] - sl5[-4 + k]) * sign > 0 for k, x in enumerate(win))
                resumed = (b["close"] > p["high"]) if sign > 0 else (b["close"] < p["low"])
                if touched and held and resumed:
                    stop = min(x["low"] for x in s5[-4:]) if sign > 0 else max(x["high"] for x in s5[-4:])
                    out.append(_cand("PULLBACK_5M", "5m", d, b["close"], stop,
                                     "5m pullback to EMA9 %.2f in a %s 15m trend, then a close beyond the previous bar"
                                     % (f5[-1], "rising" if sign > 0 else "falling"), b["start_ist"],
                                     "a 5m close %s EMA21 %.2f" % ("under" if sign > 0 else "over", sl5[-1]), 0.8))
            if s["VWAP_RECLAIM"] and htf > 0 and len(t5) >= 4:
                before = t5[-4:-1]
                vwb = [vw[min(len(vw) - 1, max(0, next(i for i, x in enumerate(b1) if x["m"] >= y["m"] + 4)
                                                 if any(x["m"] >= y["m"] + 4 for x in b1) else len(b1) - 1))]
                       for y in before]
                other = all((y["close"] - w) * sign < 0 for y, w in zip(before, vwb))
                now_side = (b["close"] - vw5) * sign > 0 and abs(b["close"] - vw5) >= 0.2 * ctx["atr5"]
                if other and now_side:
                    stop = min(b["low"], vw5 - 0.5 * ctx["atr5"]) if sign > 0 else max(b["high"], vw5 + 0.5 * ctx["atr5"])
                    out.append(_cand("VWAP_RECLAIM", "5m", d, b["close"], stop,
                                     "5m close back %s %s %.2f after 3 bars on the other side, with the 15m trend" % (
                                         "above" if sign > 0 else "below", ctx["vwap_kind"].upper(), vw5),
                                     b["start_ist"], "a 5m close back %s %s" % ("under" if sign > 0 else "over",
                                                                              ctx["vwap_kind"].upper()), 0.7))
    # 15-minute trend continuation
    t15 = [b for b in s15 if b["m"] >= OPEN_MIN]
    if s["TREND_15M"] and t15 and t15[-1]["m"] + 15 == now_m and len(s15) >= 25:
        hs, ls = swings(s15[-30:-1], 2)
        b = s15[-1]
        for d, sign in (("bullish", 1), ("bearish", -1)):
            if ctx["tf"]["15m"]["score"] * sign < 0.6:
                continue
            ref = hs[-1][1] if sign > 0 and hs else ls[-1][1] if sign < 0 and ls else None
            if ref is not None and (b["close"] - ref) * sign > 0 and (s15[-2]["close"] - ref) * sign <= 0:
                stop = (ls[-1][1] if ls else b["low"]) if sign > 0 else (hs[-1][1] if hs else b["high"])
                stop = max(stop, b["close"] - 1.5 * atr(s15[-30:], 14)) if sign > 0 else \
                    min(stop, b["close"] + 1.5 * atr(s15[-30:], 14))
                out.append(_cand("TREND_15M", "15m", d, b["close"], stop,
                                 "15m close beyond the last 15m swing %s %.2f in a 15m %s trend" % (
                                     "high" if sign > 0 else "low", ref, "up" if sign > 0 else "down"),
                                 b["start_ist"], "a 15m close back %s %.2f" % ("under" if sign > 0 else "over", ref),
                                 0.8))
    return out


# ---------------------------------------------------------------- scoring

def _room(ctx, direction, entry, s):
    """Points to the nearest strong opposing level beyond the entry (None: open air)."""
    sign = 1 if direction == "bullish" else -1
    buf = 0.1 * ctx.get("atr1", 0)
    # a breakout: with strong 5-minute momentum a level this close is being broken, not a wall: measure past it
    brk = float(s.get("room_break_mult", 0) or 0) * float(s.get("min_move_%s" % ctx.get("symbol"), 15))
    mom = (((ctx.get("tf") or {}).get("5m") or {}).get("score") or 0) * sign
    if brk and mom >= float(s.get("room_break_tf5", 0.5)):
        buf = max(buf, brk)
    ahead = [(abs(L - entry), n, L) for n, L in ctx.get("levels") or [] if (L - entry) * sign > buf]
    ch = (ctx.get("oi") or {}).get("chain") or {}
    wall = ch.get("call_wall") if sign > 0 else ch.get("put_wall")
    if wall and (wall - entry) * sign > buf:
        ahead.append((abs(wall - entry), "%s wall" % ("call" if sign > 0 else "put"), wall))
    return min(ahead) if ahead else None


def price_action(ctx, direction, s, mm):
    """Price action at support / resistance on the last closed 1-minute bar and the 5-minute bar so far:
    ("reject", why) when a bar touched a level ahead of the trade and was pushed back with a long wick (a bullish trade
    into a rejected resistance, a bearish one into a rejected support); ("bounce", why) when a bar touched a level
    behind the trade and was pushed back in the trade's favour (a bullish trade off a held support); else None."""
    sign = 1 if direction == "bullish" else -1
    tol = float(s.get("pa_tol_mult", 0.3)) * mm
    need = float(s.get("pa_wick", 0.55))
    bars = [b for b in ((ctx.get("b1") or [])[-1:] + (ctx.get("s5") or [])[-1:]) if b]
    for b in bars:
        rng = b["high"] - b["low"]
        if rng <= 0:
            continue
        up, dn = b["high"] - max(b["open"], b["close"]), min(b["open"], b["close"]) - b["low"]
        for name, lv in ctx.get("levels") or []:
            if sign > 0 and abs(b["high"] - lv) <= tol and b["close"] < lv and up >= need * rng:
                return "reject", "price action: rejected at %s %.2f (upper wick %.0f %% of the bar)" % (name, lv, 100 * up / rng)
            if sign < 0 and abs(b["low"] - lv) <= tol and b["close"] > lv and dn >= need * rng:
                return "reject", "price action: rejected at %s %.2f (lower wick %.0f %% of the bar)" % (name, lv, 100 * dn / rng)
            if sign > 0 and abs(b["low"] - lv) <= tol and b["close"] > lv and dn >= need * rng:
                return "bounce", "price action: support %s %.2f held (lower wick %.0f %%)" % (name, lv, 100 * dn / rng)
            if sign < 0 and abs(b["high"] - lv) <= tol and b["close"] < lv and up >= need * rng:
                return "bounce", "price action: resistance %s %.2f held (upper wick %.0f %%)" % (name, lv, 100 * up / rng)
    return None


def score(cand, ctx, s, sym=None):
    """(score 0..100, {layer: {"score" 0..1 or None, "weight", "note"}}, vetoes, reasons, beginner notes)."""
    sym = sym or ctx["symbol"]
    sign = 1 if cand["direction"] == "bullish" else -1
    mm = float(s.get("min_move_%s" % sym, 15))
    L, vetoes, reasons, learn = {}, [], [], []

    # structure: setup quality, room to the next level, risk size
    room = _room(ctx, cand["direction"], cand["entry"], s)
    room_pts = room[0] if room else None
    q = cand["quality"]
    if room_pts is None:
        q += 0.15
        reasons.append("no strong level ahead: open air")
    elif room_pts >= 2 * mm:
        q += 0.1
        reasons.append("%.0f points of room to %s %.2f" % (room_pts, room[1], room[2]))
    elif room_pts < float(s["room_veto_mult"]) * mm:
        vetoes.append("only %.1f points to %s %.2f, under the %.0f-point minimum move" % (room_pts, room[1], room[2], mm))
    else:
        q -= 0.15
        reasons.append("tight room: %.0f points to %s %.2f" % (room_pts, room[1], room[2]))
    pa = price_action(ctx, cand["direction"], s, mm)
    if pa:
        kind, txt = pa
        if kind == "reject" and s.get("pa_veto"):
            vetoes.append(txt)
        elif kind == "bounce" and s.get("pa_bonus"):
            q += 0.1
            reasons.append(txt)
        else:
            reasons.append(txt)
    L["structure"] = {"score": max(0.0, min(1.0, q)), "note": cand["why"]}
    learn.append("Setup %s on %s: %s. It is wrong if %s." % (cand["setup"], cand["tf"], cand["why"],
                                                             cand["invalidation"]))

    # trend: 15m counts most, then 5m, then 1m; VWAP side
    tf = ctx["tf"]
    t = (0.45 * tf["15m"]["score"] + 0.35 * tf["5m"]["score"] + 0.2 * tf["1m"]["score"]) * sign
    vside = (ctx["last"]["close"] - ctx["vwap"]) * sign > 0
    ts = max(0.0, min(1.0, 0.5 + 0.4 * t + (0.15 if vside else -0.15)))
    L["trend"] = {"score": ts, "note": "15m %s, 5m %s, 1m %s; price %s %s %.2f" % (
        tf["15m"]["label"], tf["5m"]["label"], tf["1m"]["label"], "above" if ctx["last"]["close"] > ctx["vwap"] else
        "below", ctx["vwap_kind"].upper(), ctx["vwap"])}
    if s["htf_veto"] and tf["15m"]["score"] * sign <= -0.6:
        vetoes.append("the 15-minute trend is strongly %s" % ("down" if sign > 0 else "up"))
    learn.append("Timeframes: 15m gives the direction (%s), 5m the setup (%s), 1m the entry timing (%s). %s is the "
                 "average price paid today: buyers are in control above it, sellers below." % (
                     tf["15m"]["label"], tf["5m"]["label"], tf["1m"]["label"], ctx["vwap_kind"].upper()))

    # order flow
    of = ctx["orderflow"]
    if of.get("available"):
        x = 0.5 + 0.35 * max(-1, min(1, (of.get("delta5") or 0) * 3)) * sign + \
            0.15 * max(-1, min(1, (of.get("delta15") or 0) * 3)) * sign
        if of.get("absorption"):
            x += 0.2 * of["absorption"]["dir"] * sign
        if of.get("book"):
            x += 0.15 * max(-1, min(1, of["book"]["imbalance"] * 3)) * sign
        if of.get("divergence"):
            x += 0.2 * of["divergence"]["dir"] * sign
        d5 = (of.get("delta5") or 0) * sign
        if s.get("of_veto") and d5 <= -float(s["of_veto_delta"]):
            vetoes.append("order flow against: 5-minute delta %+.2f (%s)" % (of.get("delta5") or 0, of.get("source")))
        if of.get("absorption") and of["absorption"]["dir"] * sign < 0:
            vetoes.append("absorption against at %s: %s" % (of["absorption"]["minute"], of["absorption"]["side"]))
        if s.get("of_divergence_veto") and of.get("divergence") and of["divergence"]["dir"] * sign < 0:
            vetoes.append("delta divergence: %s" % of["divergence"]["text"])
        x = max(0.0, min(1.0, x))
        if cand["tf"] == "1m" and x < float(s.get("of_min_score_1m", 0)):
            vetoes.append("a 1-minute entry without order-flow support (%.2f under %.2f)" % (
                x, float(s["of_min_score_1m"])))
        L["orderflow"] = {"score": x, "note": "%s delta 5m %+.2f, 15m %+.2f%s%s%s" % (
            of.get("source"), of.get("delta5") or 0, of.get("delta15") or 0,
            ", %s" % of["divergence"]["text"] if of.get("divergence") else "",
            ", %s at %s" % (of["absorption"]["side"], of["absorption"]["minute"]) if of.get("absorption") else "",
            ", book imbalance %+.2f" % of["book"]["imbalance"] if of.get("book") else "")}
        learn.append("Order flow: delta is aggressive buying minus aggressive selling in the futures (live: each "
                     "trade on an uptick counts as a buy, on a downtick as a sell). Cumulative delta rising with "
                     "price confirms the move; price at a new high without delta (divergence) warns that buyers "
                     "are tiring. Absorption is heavy volume that fails to move price: someone big is taking the "
                     "other side. Book imbalance compares pending buy and sell orders.")
    else:
        L["orderflow"] = {"score": None, "note": of.get("note") or "unavailable"}

    # volume (RVOL on the trigger)
    if of.get("available") and of.get("rvol3") is not None:
        rv = of["rvol3"]
        L["volume"] = {"score": max(0.0, min(1.0, (rv - 0.6) / 1.0)), "note": "futures RVOL %.2f (last 3 minutes)" % rv}
    else:
        L["volume"] = {"score": None, "note": "no futures volume"}

    # OI
    oi = ctx["oi"]
    if oi.get("available"):
        parts, notes = [], []
        for k in ("5m", "15m"):
            f = oi["futures"].get(k)
            if f:
                parts.append(f["score"] * sign)
                notes.append("%s %s" % (k, f["kind"]))
        ch = oi.get("chain")
        if ch and ch.get("pcr") is not None and ch.get("pcr_prev") is not None:
            parts.append((0.5 if ch["pcr"] > ch["pcr_prev"] else -0.5) * sign)
            notes.append("PCR %.2f from %.2f" % (ch["pcr"], ch["pcr_prev"]))
        L["oi"] = {"score": max(0.0, min(1.0, 0.5 + 0.5 * (sum(parts) / len(parts)))) if parts else None,
                   "note": "futures OI: " + ", ".join(notes) if notes else "no OI change yet"}
        learn.append("OI: price up with OI up is long build-up (fresh buyers), price up with OI down is short covering "
                     "(sellers exiting, weaker); price down with OI up is short build-up, with OI down long unwinding.")
    else:
        L["oi"] = {"score": None, "note": "no futures OI / chain records"}

    # walls + PCR level
    ch = (oi or {}).get("chain")
    if ch and ch.get("pcr") is not None:
        p = ch["pcr"]
        w = 0.5 + (0.25 if (p > 1.0) == (sign > 0) else -0.25)
        if room and "wall" in room[1]:
            w += 0.25 if room_pts >= 2 * mm else -0.25
        L["walls"] = {"score": max(0.0, min(1.0, w)), "note": "PCR %.2f, call wall %s, put wall %s" % (
            p, ch.get("call_wall"), ch.get("put_wall"))}
    else:
        L["walls"] = {"score": None, "note": "no option chain records"}

    # ML
    ml = ctx.get("ml")
    if ml:
        L["ml"] = {"score": 1.0 if ml["prediction"] * sign > 0 else 0.0 if ml["prediction"] * sign < 0 else 0.5,
                   "note": "Lorentzian prediction %+g" % ml["prediction"]}
    else:
        L["ml"] = {"score": None, "note": "LORENTZIAN not running"}

    # regime
    if ctx["regime"] == "choppy":
        vetoes.append("choppy tape: %d VWAP crosses in 30 minutes" % ctx["vwap_crosses_30m"])
    if ctx["regime"] == "range" and cand["setup"] in ("MOMENTUM_1M", "TREND_15M"):
        L["structure"]["score"] *= 0.8
        reasons.append("range regime (ADX %s): breakouts fail more often" % ctx["adx"])

    # pre-market bias: a small tilt; live evidence overrides it
    pb = (ctx["premarket"].get("score") or 0) / 100.0 * sign
    tot = wsum = 0.0
    for k in LAYERS:
        w = float(s["w_%s" % k])
        L[k]["weight"] = w
        if L[k]["score"] is not None and w > 0:
            tot += L[k]["score"] * w
            wsum += w
    sc = 100.0 * tot / wsum if wsum else 0.0
    sc = max(0.0, min(100.0, sc + 5.0 * pb))
    coverage = wsum / sum(float(s["w_%s" % k]) for k in LAYERS) if sum(float(s["w_%s" % k]) for k in LAYERS) else 0
    risk = abs(cand["entry"] - cand["stop"])
    if risk > float(s.get("max_risk_%s" % sym, 2 * mm)):
        vetoes.append("structure stop %.1f points away, over the %.0f-point max risk" % (
            risk, float(s.get("max_risk_%s" % sym, 2 * mm))))
    return round(sc, 1), L, vetoes, reasons, learn, round(coverage, 2), room


def grade(sc):
    return "A+" if sc >= 85 else "A" if sc >= 78 else "B" if sc >= 70 else "C" if sc >= 60 else "D"


def decide(ctx, s, recent=None, date=None):
    """The decision at this minute: {"candidates": [...scored...], "decision": signal or None, "why_not": str}.
    recent: the SMART signals already given today [{"direction", "bar_start_ist", "m"}] (cooldown, daily cap)."""
    sym = ctx["symbol"]
    out = {"now": ctx.get("now"), "candidates": [], "decision": None, "why_not": None}
    if not ctx.get("ready"):
        out["why_not"] = "no closed 1-minute bar yet"
        return out
    now_m = ctx["now_m"]
    if now_m < mins(s["start"]) or now_m > mins(s["last_entry"]):
        out["why_not"] = "outside %s-%s" % (s["start"], s["last_entry"])
    recent = recent or []
    scored = []
    for c in candidates(ctx, s):
        sc, layers, vetoes, reasons, learn, cov, room = score(c, ctx, s, sym)
        c.update(score=sc, grade=grade(sc), layers=layers, vetoes=vetoes, reasons=reasons, learn=learn,
                 coverage=cov, room=None if room is None else {"points": round(room[0], 1), "level": room[1],
                                                               "price": room[2]})
        scored.append(c)
    # one per direction: the best
    best = {}
    for c in scored:
        if not c["vetoes"] and (c["direction"] not in best or c["score"] > best[c["direction"]]["score"]):
            best[c["direction"]] = c
    out["candidates"] = sorted(scored, key=lambda c: -c["score"])
    if out["why_not"]:
        return out
    if not scored:
        out["why_not"] = "no setup on this bar"
        return out
    if not best:
        out["why_not"] = "every setup vetoed: " + "; ".join(scored[0]["vetoes"])
        return out
    if len(best) == 2 and abs(best["bullish"]["score"] - best["bearish"]["score"]) < float(s["conflict_gap"]):
        out["why_not"] = "conflict: bullish %.0f vs bearish %.0f" % (best["bullish"]["score"], best["bearish"]["score"])
        return out
    c = max(best.values(), key=lambda c: c["score"])
    if c["score"] < float(s["min_score"]):
        out["why_not"] = "best setup %s %s scored %.0f, under %.0f" % (c["setup"], c["direction"], c["score"],
                                                                      float(s["min_score"]))
        return out
    if len(recent) >= int(s["max_signals_per_day"]):
        out["why_not"] = "%d SMART signals today already" % len(recent)
        return out
    same = [r for r in recent if r["direction"] == c["direction"]]
    if same and now_m - same[-1]["m"] < int(s["cooldown_min"]):
        out["why_not"] = "cooldown: last %s signal at %s" % (c["direction"], hm(same[-1]["m"]))
        return out
    out["decision"] = to_signal(c, ctx, s, date)
    return out


def to_signal(c, ctx, s, date):
    """A SMART signal in strategies._signal's shape. The target is the minimum-move milestone (or 2R if further):
    informational in exit mode "atr", where the trailing stop decides the exit."""
    sym, sign = ctx["symbol"], 1 if c["direction"] == "bullish" else -1
    mm = float(s.get("min_move_%s" % sym, 15))
    entry = c["entry"]
    stop = c["stop"]
    floor = float(s["min_risk_mult"]) * mm
    if abs(entry - stop) < floor:
        stop = entry - sign * floor
    stop = round(math.floor(stop * 20) / 20 if sign > 0 else math.ceil(stop * 20) / 20, 2)
    risk = abs(entry - stop)
    target = round(entry + sign * max(mm, 2 * risk), 2)
    n = {"1m": 1, "5m": 5, "15m": 15}[c["tf"]]
    start = c["trigger"]
    return {"id": "%s:SMART:%s:%s:%s" % (date, sym, ctx["now"], c["direction"]),
            "strategy": "SMART", "symbol": sym, "date": date, "direction": c["direction"],
            "bar_start_ist": start, "bar_close_ist": hm(mins(start) + n), "entry_underlying": entry,
            "stop_underlying": stop, "target_underlying": target, "risk_points": round(risk, 2),
            "note": "%s %s (%s) score %.0f %s: %s" % (c["setup"], c["direction"], c["tf"], c["score"], c["grade"], c["why"]),
            "intel": {"setup": c["setup"], "tf": c["tf"], "score": c["score"], "grade": c["grade"],
                      "coverage": c["coverage"], "min_move": mm, "room": c["room"], "reasons": c["reasons"],
                      "invalidation": c["invalidation"], "learn": c["learn"],
                      "layers": {k: {"score": None if v["score"] is None else round(v["score"], 2),
                                     "weight": v["weight"], "note": v["note"]} for k, v in c["layers"].items()},
                      "regime": ctx["regime"], "premarket_bias": ctx["premarket"].get("bias")}}


def confirm(sig, ctx, s):
    """The confluence score of another strategy's signal (ORB, EMA_PULLBACK, ...) at its bar: the same layers, the
    structure layer at a fixed 0.7 (the strategy found the setup). (score, layers, vetoes)."""
    if not ctx.get("ready"):
        return None, {}, ["no context"]
    c = _cand(sig["strategy"], "5m", sig["direction"], sig["entry_underlying"], sig["stop_underlying"],
              sig.get("note") or sig["strategy"], sig["bar_start_ist"], "the strategy's stop", 0.7)
    s2 = dict(s, **{"max_risk_%s" % ctx["symbol"]: 10 ** 9})        # the strategy's own stop rules stand
    sc, layers, vetoes, reasons, learn, cov, room = score(c, ctx, s2, ctx["symbol"])
    return sc, {k: {"score": None if v["score"] is None else round(v["score"], 2), "note": v["note"]}
                for k, v in layers.items()}, vetoes


def against(ctx, direction):
    """SMART's opposite condition at this bar for the trend exit: the 5m trend turned against AND price is across
    VWAP. False without a context."""
    if not ctx.get("ready"):
        return False
    sign = 1 if direction == "bullish" else -1
    return ctx["tf"]["5m"]["score"] * sign <= -0.6 and (ctx["last"]["close"] - ctx["vwap"]) * sign < 0


def view(ctx, dec=None):
    """What the UI shows of a context (no bar arrays)."""
    if not ctx:
        return None
    keep = {k: v for k, v in ctx.items() if k not in ("b1", "s5", "s15", "fut", "prev", "vwap_series")}
    if dec:
        keep["decision"] = dec.get("decision")
        keep["why_not"] = dec.get("why_not")
        keep["candidates"] = [{k: v for k, v in c.items()} for c in dec.get("candidates", [])[:6]]
    return keep


PER_STRATEGY = ("lock_on", "lock_at_mult", "lock_keep_mult", "lock_trail_mult", "confirm_min_score", "max_loss_mult",
                "stop_pct", "trail_pct")      # RUNNER: its index stop and trail in % of the price


def trend_veto(ctx, direction, mode):
    """A strategy's trend filter: why its signal is against the 5-minute (or 15-minute) trend at this minute, else
    None. mode "off" (or no trend known yet) never vetoes."""
    if mode not in ("5m", "15m") or not ctx or not (ctx.get("tf") or {}).get(mode):
        return None
    sc = ctx["tf"][mode].get("score")
    if sc is None:
        return None
    sign = 1 if direction == "bullish" else -1
    if sc * sign < 0:
        return "against the %s trend (%s)" % (mode, ctx["tf"][mode].get("label"))
    return None


def loss_stop(direction, entry, sym, s):
    """The index stop max_loss_mult x the minimum move from the entry (a strategy's own stop further away is cut to
    it), or None when max_loss_mult is 0."""
    sign = 1 if direction == "bullish" else -1
    if float(s.get("stop_pct") or 0) > 0:                   # RUNNER: the stop in % of the entry
        return round(entry - sign * entry * float(s["stop_pct"]) / 100, 2)
    k = float(s.get("max_loss_mult") or 0)
    if k <= 0:
        return None
    return round(entry - sign * k * float(s.get("min_move_%s" % sym, 15)), 2)


def for_strategy(s, ss):
    """The intelligence settings s with a strategy's own points lock / confirmation score (its config ss) on top."""
    return dict(s, **{k: ss[k] for k in PER_STRATEGY if k in (ss or {})})


def lock_stop(direction, entry, best, sym, s):
    """The points lock's index stop for a trade whose best index price since entry is `best`, or None while it is not
    armed (lock_on off, or the move has not reached lock_at_mult x the minimum move)."""
    if best is None:
        return None
    sign = 1 if direction == "bullish" else -1
    tp = float(s.get("trail_pct") or 0)
    if tp > 0:                      # RUNNER: once trail_pct % in profit, the stop follows the best at trail_pct %
        if (best - entry) * sign < entry * tp / 100:
            return None
        return round(best - sign * best * tp / 100, 2)
    if not s.get("lock_on"):
        return None
    mm = float(s.get("min_move_%s" % sym, 15))
    if (best - entry) * sign < float(s["lock_at_mult"]) * mm:
        return None
    keep = entry + sign * float(s["lock_keep_mult"]) * mm
    trail = best - sign * float(s["lock_trail_mult"]) * mm
    return round(max(keep, trail) if sign > 0 else min(keep, trail), 2)
