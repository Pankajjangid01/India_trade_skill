"""ATR and profit-ladder exits on the option premium, shared by every strategy (exit mode "atr"; mode "fixed"
keeps the premium stop and target, the index levels and profit protection of engine.monitor).

The TRADE STATE MACHINE of LC_RVOL_Pro.pine, on the CLOSED 5-minute candles of the option bought:
  ATR        ATR(atr_len) as TradingView's ta.atr: Wilder's RMA of the true range, recomputed every candle.
  Initial    entry - init_stop_mult x the ATR at the entry candle's close; with max_risk_on never more than
             max_risk_pct % of the entry below it (labelled SL_MAX_RISK then).
  ATR trail  highest high since entry - trail_mult x the current ATR. As in the Pine, decided on the candle's
             own high and checked against the same candle's close.
  Ladder     (off by default) profit a lot = (highest high since entry - entry) x the lot size; the table locks
             Rs a lot, at entry + max(lock, cost) / lot size, from the NEXT closed candle. Past the last row,
             every ladder_every Rs more locks ladder_add Rs more.
  Break-even (on by default) once the high is breakeven_at_r x the initial risk above the entry: the entry
             plus the cost, from the next closed candle.
  Final SL   the highest of these, never lowered. A candle that CLOSES below it exits, labelled by the rule
             that set it: SL_INITIAL, SL_MAX_RISK, SL_ATR_TRAIL, SL_LADDER_L<n>, SL_BREAKEVEN.
  Trend      after min_hold candles in the trade, the strategy's own opposite condition true on confirm_bars
             consecutive closed candles exits (TREND_EXIT). The stop is checked first, as in the Pine.
  Cooldown   after an exit the same strategy on the same index waits cooldown_bars bars (cooled()).
The highest high starts at the fill, not at the entry candle's high (the Pine's): a price before the fill was
never the trade's. run() replays the whole trade from its entry on every call: a restart loses nothing.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

BAR_MIN = 5
# Ladder off and break-even on by default: the owner's choice (2026-12-03) after the replay of 27 Nov - 1 Dec 2026
# (reports/exits_2026-12-03/replay.md, 43 calls at 2 lots): ladder on -Rs 10,249, ladder off +Rs 38,746, ladder off
# with break-even at 1R +Rs 35,119 (the best on the 11 real trades), the old fixed rules +Rs 32,333. A Rs step a lot is
# a fixed number of premium points (Rs 500 = 7.7 on a NIFTY lot of 65), inside the option's 5-minute ATR (10-21).
DEFAULTS = {"mode": "atr", "atr_len": 14, "init_stop_mult": 2.0, "trail_mult": 2.5, "min_hold": 4,
            "confirm_bars": 2, "cooldown_bars": 3, "trend_exit_on": True, "max_risk_on": True,
            "max_risk_pct": 20.0, "breakeven_on": True, "breakeven_at_r": 1.0, "ladder_on": False,
            "ladder": [[500, 0], [1000, 600], [1500, 1000], [2000, 1400]], "ladder_every": 500,
            "ladder_add": 400, "cost_buffer_inr": None, "emergency_on": True}
MODES = ("atr", "fixed")
LABELS = {"SL_INITIAL": "SL initial", "SL_MAX_RISK": "Max-risk cap", "SL_ATR_TRAIL": "SL ATR trail",
          "SL_BREAKEVEN": "Break-even", "TREND_EXIT": "Trend exit", "SL_EMERGENCY": "SL emergency"}


def settings(cfg, strategy=None):
    """The exit settings of `strategy`: DEFAULTS, then config exits.*, then exits.per_strategy.<strategy>."""
    x = cfg.get("exits") or {}
    own = (x.get("per_strategy") or {}).get(strategy) or {} if strategy else {}
    return {**DEFAULTS, **{k: v for k, v in x.items() if k in DEFAULTS},
            **{k: v for k, v in own.items() if k in DEFAULTS}}


def label(reason):
    """The words for an exit reason: SL_LADDER_L3 -> "SL ladder L3"."""
    if reason and reason.startswith("SL_LADDER_L"):
        return "SL ladder " + reason[len("SL_LADDER_"):]
    return LABELS.get(reason, reason)


def _tick(x, tick, up):
    t = Decimal(str(tick or 0.05))
    q = (Decimal(str(x)) / t).quantize(Decimal(1), rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return float(q * t)


def true_range(c, prev_close):
    h, l = c["high"], c["low"]
    return h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))


def atr(candles, n):
    """ta.atr(n) at the last candle: the RMA of the true range, seeded with the mean of the first n. With fewer
    than n candles, the mean of those there are; None with none."""
    trs, prev = [], None
    for c in candles:
        trs.append(true_range(c, prev))
        prev = c["close"]
    if not trs:
        return None
    if len(trs) < n:
        return sum(trs) / len(trs)
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a


def initial_stop(entry, a, s, tick=0.05):
    """(stop, rule) at entry: init_stop_mult x ATR under it, capped at max_risk_pct % of it (SL_MAX_RISK).
    No ATR: the cap. Never under one tick, never at or over the entry."""
    cap = entry * float(s["max_risk_pct"]) / 100
    d, rule = (float(s["init_stop_mult"]) * a, "SL_INITIAL") if a else (cap, "SL_MAX_RISK")
    if s["max_risk_on"] and cap < d:
        d, rule = cap, "SL_MAX_RISK"
    d = max(d, float(tick or 0.05))
    return max(_tick(entry - d, tick, False), float(tick or 0.05)), rule


def ladder_lock(profit_per_lot, s):
    """(level, Rs locked a lot) of the highest ladder row reached; (0, None) below the first."""
    rows = sorted((float(a), float(k)) for a, k in s["ladder"])
    level, lock = 0, None
    for i, (at, keep) in enumerate(rows, 1):
        if profit_per_lot >= at:
            level, lock = i, keep
    every = float(s.get("ladder_every") or 0)
    if rows and level == len(rows) and every > 0:
        extra = int((profit_per_lot - rows[-1][0]) // every)
        level, lock = level + extra, lock + extra * float(s.get("ladder_add") or 0)
    return level, lock


def run(entry, seed, candles, against, s, lot, cost=0.0, tick=0.05):
    """The trade replayed over its closed in-trade candles.
    entry     the fill (premium).
    seed      {"atr": ATR at the entry candle's close, "close": that candle's close}. ATR None (the entry's fetch
              failed): the initial stop is the max-risk cap and the trail's ATR builds from the in-trade candles
              (their mean up to atr_len of them, then the RMA).
    candles   closed premium candles after the entry candle, oldest first: {"start_ist", "high", "low", "close"}.
    against   one bool per candle: the strategy's opposite condition at its close (missing: False).
    lot       units a lot; cost: Rs a lot that "at cost" adds to the entry (charges and spread).
    Returns {"initial_stop", "initial_rule", "risk", "stop", "rule", "next_stop", "next_rule", "hi", "atr",
    "bars", "profit_per_lot", "locked_per_lot", "exit"}: exit None, or {"i", "start_ist", "reason", "stop",
    "close"} of the candle that exits."""
    n, lot = int(s["atr_len"]), float(lot)
    stop, rule = initial_stop(entry, seed.get("atr"), s, tick)
    out = {"initial_stop": stop, "initial_rule": rule, "risk": round(entry - stop, 4), "exit": None}
    risk, a, prev, hi, bear, pending, bars = entry - stop, seed.get("atr"), seed.get("close"), entry, 0, None, 0
    seeded, trs = a is not None, []          # no seed: the ATR builds from these candles, as atr() would
    for i, c in enumerate(candles):
        bars = i + 1
        if pending and pending[0] > stop:
            stop, rule = pending
        hi = max(hi, c["high"])
        tr = true_range(c, prev)
        if not seeded:
            trs.append(tr)
        a = sum(trs) / len(trs) if not seeded and len(trs) <= n else (a * (n - 1) + tr) / n
        trail = _tick(hi - float(s["trail_mult"]) * a, tick, False)
        if trail > stop:
            stop, rule = trail, "SL_ATR_TRAIL"
        prev = c["close"]
        bear = bear + 1 if i < len(against) and against[i] else 0
        if c["close"] < stop:
            out["exit"] = {"i": i, "start_ist": c.get("start_ist"), "reason": rule, "stop": stop, "close": c["close"]}
        elif s["trend_exit_on"] and bars >= int(s["min_hold"]) and bear >= int(s["confirm_bars"]):
            out["exit"] = {"i": i, "start_ist": c.get("start_ist"), "reason": "TREND_EXIT", "stop": stop,
                           "close": c["close"]}
        if out["exit"]:
            break
        cand = []
        if s["ladder_on"] and lot > 0:
            level, lock = ladder_lock(round((hi - entry) * lot, 2), s)
            if lock is not None:
                cand.append((_tick(entry + max(lock, cost) / lot, tick, True), "SL_LADDER_L%d" % level))
        if s["breakeven_on"] and risk > 0 and hi - entry >= float(s["breakeven_at_r"]) * risk and lot > 0:
            cand.append((_tick(entry + cost / lot, tick, True), "SL_BREAKEVEN"))
        pending = max(cand) if cand else None
    nxt = pending if pending and pending[0] > stop and not out["exit"] else (stop, rule)
    out.update(stop=stop, rule=rule, next_stop=nxt[0], next_rule=nxt[1], hi=hi,
               atr=None if a is None else round(a, 4), bars=bars,
               profit_per_lot=round((candles[-1]["close"] - entry) * lot, 2) if candles else 0.0,
               locked_per_lot=round((stop - entry) * lot, 2))
    return out


def emergency_stop(entry, max_premium_loss_pct, tick=0.05):
    """The intra-candle backstop (emergency_on): exit.max_premium_loss_pct under the entry, on the live price."""
    return max(_tick(entry * (1 - float(max_premium_loss_pct) / 100), tick, False), float(tick or 0.05))


def bar_index(hm):
    """The 5-minute bar a HH:MM falls in, counted from 09:15 (0)."""
    return (int(hm[:2]) * 60 + int(hm[3:5]) - 555) // BAR_MIN


def cooled(exit_hm, bar_start_hm, cooldown_bars):
    """True when a signal on the bar starting bar_start_hm may trade after an exit at exit_hm (HH:MM[:SS]): as in
    the Pine, the exit belongs to the last bar closed by then, and a new entry needs cooldown_bars bars after it."""
    sell_bar = bar_index(exit_hm[:5]) - 1
    return bar_index(bar_start_hm) - sell_bar >= int(cooldown_bars)
