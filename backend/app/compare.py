"""What the other exit mode would have done on a paper trade: the trade replayed from its entry on the day's minute
bars under exit mode "atr" (app/exits.py) and under mode "fixed" (engine.monitor's rules). Pure, no I/O: the engine
passes the trade row, its signal's plan, the feed's 1-minute bars, the day's index bars, cfg and the charges.

Bars: prem_1m and idx_1m are the trade day's 1-minute bars [start_ms, open, high, low, close, ...], oldest first,
start_ms an epoch-ms bar start read as an IST minute; idx_5m the engine's 5-minute index bars
({"start_ist": "HH:MM", "open", "high", "low", "close"}, as paper.no_progress reads them).
Both replays walk the 1-minute bars that START after the entry minute (no look-ahead) up to flat_by. Without an
earlier exit the trade closes at the close of the 1-minute bar ending at flat_by (TIME_EXIT), or at the close of the
last bar when the data ends before flat_by (END_OF_DATA). Every exit price is then the estimated bid
(paper.estimated_bid: less half the pick's spread_pct, when known) and P&L is paper.pnl's on the trade's order_qtys.
Both return {"mode", "exit_time" (HH:MM), "exit_price", "exit_reason", "gross_pnl", "charges", "net_pnl",
"initial_stop"} ("atr" adds "initial_rule"). ValueError when there is no 1-minute bar after the entry.
"""

import datetime
from decimal import Decimal

from app import exits, paper
from app.sp import size, smart

# engine.PROTECT_DEFAULTS (config exit.protect_*), mirrored so this module does not import the engine;
# tests/test_compare.py fails if the two drift apart
PROTECT = {"protect_enabled": True, "protect_peak": "high", "protect_reduce_at_r": 0.5,
           "protect_reduce_stop_r": -0.5, "protect_breakeven_at_r": 1.0}
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _min(ms):
    return (int(ms) // 60000 + 330) % 1440          # epoch ms -> IST minute of the day


def _hm(m):
    return "%02d:%02d" % divmod(m, 60)


def _hm_min(hm):
    return int(hm[:2]) * 60 + int(hm[3:5])


def breakeven(entry, qtys, segment, spread_pct, tick, ch):
    """engine.breakeven: the premium whose estimated-bid exit nets about Rs 0, i.e. the entry plus the round-trip
    charges a unit, over (1 - half the spread), rounded up to the tick. (breakeven - entry) x the lot size is the
    "cost" a lot that exits.run's ladder and break-even add to the entry (cost_buffer_inr None, the auto rule)."""
    e = Decimal(str(entry))
    unit = e + size.round_trip(qtys, e, e, smart.segment(segment), ch) / Decimal(sum(qtys))
    if spread_pct:
        unit = unit / (1 - Decimal(str(spread_pct)) / 200)
    return float(smart.round_tick(unit, tick or 0.05, "up"))


def atr_seed(c5, entry_time, n):
    """exits.run's seed from the option's 5-minute candles [start_ms, open, high, low, close, ...] (oldest first,
    earlier days included): {"atr": ATR(n) at the entry candle's close, "close": that close}. The entry candle is
    the last candle closed at or before entry_time (ISO). No such candle: {"atr": None, "close": None}."""
    t = smart.parse_ist(entry_time).timestamp() * 1000
    done = [{"high": b[2], "low": b[3], "close": b[4]} for b in c5 if b[0] + 300000 <= t]
    return {"atr": exits.atr(done, n), "close": done[-1]["close"] if done else None}


def _walk(trade, prem_1m, flat_by):
    """(entry minute, flat_by minute, [(minute, o, h, l, c)] of the bars starting after the entry minute and
    before flat_by)."""
    t = trade["entry_time"]
    em, flat = _hm_min(t[11:16]), _hm_min(flat_by)
    path = [(m, b[1], b[2], b[3], b[4]) for b in prem_1m for m in (_min(b[0]),) if em < m < flat]
    if not path:
        raise ValueError("%s: no 1-minute bar between the entry %s and flat-by %s" % (
            trade.get("id") or trade.get("tradingsymbol"), t[11:16], flat_by))
    return em, flat, path


def _end(path, flat):
    m, c = path[-1][0], path[-1][4]
    return (flat, c, "TIME_EXIT") if m + 1 >= flat else (m + 1, c, "END_OF_DATA")


def _result(mode, trade, out, spread_pct, tick, ch, **extra):
    price = paper.estimated_bid(round(out[1], 2), spread_pct, tick)
    gross, charges, net = paper.pnl(trade["entry_price"], price, trade["order_qtys"], trade["segment"], ch)
    return dict(mode=mode, exit_time=_hm(out[0]), exit_price=price, exit_reason=out[2], gross_pnl=round(gross, 2),
                charges=round(charges, 2), net_pnl=round(net, 2), **extra)


def replay_atr(trade, seed, prem_1m, against, s, lot, cost, tick, flat_by, emergency_pct, spread_pct, ch):
    """Exit mode "atr" on one trade. prem_1m is aggregated into 5-minute candles on the 09:15 grid, from the candle
    after the entry candle (the last one closed at or before the entry time; its own ATR and close are `seed`, see
    atr_seed()) to the last one closing by flat_by, and exits.run decides on them with `s` (exits.settings), `lot` units
    a lot and `cost` Rs a lot. against: {start_ist: bool}, strategies.against_flags for the trade's strategy and
    direction (None: no trend exit). A candle-close exit fills at that candle's close, at its close time.
    With s["emergency_on"], the first 1-minute bar whose low reaches exits.emergency_stop(entry, emergency_pct)
    exits at that level, or at the bar's open when it opened under it (a gap), as SL_EMERGENCY, if it starts before
    the close of the exiting candle. Then TIME_EXIT at flat_by. The first candle is the one holding the entry time,
    whole, as the live 5-minute candle has it: minutes of it before the fill count too (seconds, for the engine's
    entries just after a candle close)."""
    entry = float(trade["entry_price"])
    em, flat, path = _walk(trade, prem_1m, flat_by)
    first, k5 = 555 + (em - 555) // 5 * 5, {}
    for b in prem_1m:
        m = _min(b[0])
        k = 555 + (m - 555) // 5 * 5
        if first <= k and k + 5 <= flat:
            c = k5.get(k)
            k5[k] = [b[2], b[3], b[4]] if c is None else [max(c[0], b[2]), min(c[1], b[3]), b[4]]
    candles = [{"start_ist": _hm(k), "high": h, "low": l, "close": c} for k, (h, l, c) in sorted(k5.items())]
    flags = [bool((against or {}).get(c["start_ist"])) for c in candles]
    r = exits.run(entry, seed, candles, flags, s, lot, cost, tick)
    x = r["exit"]
    out = (_hm_min(x["start_ist"]) + 5, x["close"], x["reason"]) if x else None
    if s["emergency_on"]:
        es = exits.emergency_stop(entry, emergency_pct, tick)
        hit = next(((m, min(o, es), "SL_EMERGENCY") for m, o, h, l, c in path if l <= es), None)
        if hit and (out is None or hit[0] < out[0]):
            out = hit
    return _result("atr", trade, out or _end(path, flat), spread_pct, tick, ch, initial_stop=r["initial_stop"],
                   initial_rule=r["initial_rule"])


def replay_fixed(trade, plan, prem_1m, idx_1m, idx_5m, cfg, tick, flat_by, spread_pct, ch, delta=0.45):
    """Exit mode "fixed" on one trade, minute by minute, as engine.monitor runs it: the plan's premium stop and
    target (premium_stop, target_premium) on the option, the trade's index stop and target on the index 1-minute
    bar of the same minute, profit protection (engine.protect with cfg exit.protect_*: from the best 1-minute high
    since the entry minute, +0.5R moves the stop to entry - 0.5R, +1R to breakeven(); decided on a closed bar,
    applied from the next), NO_PROGRESS (paper.no_progress on idx_5m, at the close of the bar ending when it fires),
    TIME_EXIT at flat_by. The engine's index trail (trail_trigger_r, off by default) is not replayed.
    Inside a minute stops come before targets (conservative): a bar opening through a level fills at its open; else
    the premium stop fills at the stop, the target at the target, an index level at the option's open moved by
    delta (the pick's |delta|) x the index distance from its open to the level, kept inside the option bar.
    Labels as the engine's: SL_PREMIUM, PROTECT (stop at or above the entry) / SL_PROTECT (raised, still under it),
    SL_UNDERLYING, TARGET_PREMIUM, TARGET_UNDERLYING, NO_PROGRESS, TIME_EXIT (END_OF_DATA: the data ended first)."""
    entry, bull = float(trade["entry_price"]), trade["direction"] == "bullish"
    p0, pt = float(plan["premium_stop"]), float(plan["target_premium"])
    ist, itg = float(trade["stop_underlying"]), float(trade["target_underlying"])
    ex = cfg.get("exit") or {}
    x = {k: v if ex.get(k) is None else ex[k] for k, v in PROTECT.items()}
    em, flat, path = _walk(trade, prem_1m, flat_by)
    idx = {_min(b[0]): b for b in idx_1m}
    day = datetime.datetime.fromisoformat(trade["date"]).replace(tzinfo=IST)
    be = breakeven(entry, trade["order_qtys"], trade["segment"], spread_pct, tick, ch)
    risk, stop, peak, out = entry - p0, p0, entry, None
    for m, o, h, l, c in path:
        sl = "SL_PREMIUM" if stop <= p0 + 1e-9 else "PROTECT" if stop >= entry else "SL_PROTECT"
        i = idx.get(m)
        io = i[1] if i else None
        hit_s = i is not None and (i[3] <= ist if bull else i[2] >= ist)
        hit_t = i is not None and (i[2] >= itg if bull else i[3] <= itg)
        if o <= stop:
            out = (m, o, sl)
        elif i is not None and (io <= ist if bull else io >= ist):
            out = (m, o, "SL_UNDERLYING")
        elif o >= pt:
            out = (m, o, "TARGET_PREMIUM")
        elif i is not None and (io >= itg if bull else io <= itg):
            out = (m, o, "TARGET_UNDERLYING")
        else:
            bad = ([(min(o, stop), sl)] if l <= stop else []) + \
                  ([(min(max(o - delta * abs(io - ist), l), h), "SL_UNDERLYING")] if hit_s else [])
            good = ([(max(o, pt), "TARGET_PREMIUM")] if h >= pt else []) + \
                   ([(min(max(o + delta * abs(itg - io), l), h), "TARGET_UNDERLYING")] if hit_t else [])
            if bad or good:
                out = (m,) + (max(bad) if bad else min(good))
        if out:
            break
        if paper.no_progress(trade, idx_5m, day + datetime.timedelta(minutes=m + 1)):
            out = (m + 1, c, "NO_PROGRESS")
            break
        peak = max(peak, c if x["protect_peak"] == "close" else h)       # the bar closed: protect for the next
        if x["protect_enabled"] and risk > 0:
            gain, new = (peak - entry) / risk, None
            if 0 < float(x["protect_breakeven_at_r"]) <= gain:
                new = be
            elif 0 < float(x["protect_reduce_at_r"]) <= gain:
                new = float(smart.round_tick(entry + float(x["protect_reduce_stop_r"]) * risk, tick or 0.05, "down"))
            if new is not None and new > stop:
                stop = new
    return _result("fixed", trade, out or _end(path, flat), spread_pct, tick, ch, initial_stop=p0)
