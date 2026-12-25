"""Paper-trading rules: the entry gate, the premium plan, exits and P&L. Pure functions.

Every trade BUYS an option (CE for bullish, PE for bearish), so P&L is always
(exit - entry) x quantity, minus Angel One's charges for both legs (in-budget's
round_trip on trader/charges.json, split at the exchange freeze limit).
"""

import datetime
from decimal import Decimal

from app import exits
from app.sp import smart, size

FRESH_SIGNAL_SEC = 150      # a signal is only traded if its bar closed this recently


def gate(sig, now, cfg, ctx):
    """(status, reason) before any broker call. ctx: open_trades, trades_today, strategy_trades_today,
    strategy_first_exit and strategy_first_net (the exit reason and net P&L of the strategy's first trade today),
    last_exit (HH:MM:SS of the strategy's last exit on this index today), realized_today, losses_in_a_row,
    underlying_ltp, auto_execute, strategy settings `s`, engine_started_ist (ISO time the engine started: a stale
    signal says whether the engine was down or the bar data came in late)."""
    sess, acct = cfg.get("session") or {}, cfg.get("account") or {}
    start, cutoff = sess.get("entry_start", "09:30"), sess.get("entry_end", "14:00")
    start = (ctx.get("s") or {}).get("entry_start") or start     # SMART decides from 09:16: no fixed wait
    cutoff = (ctx.get("s") or {}).get("entry_end") or cutoff     # a strategy's own cutoff (ORB 14:30)
    hm = now.strftime("%H:%M")
    closed_at = smart.parse_ist("%s %s" % (sig["date"], sig["bar_close_ist"]))
    age = (now - closed_at).total_seconds()
    if age > FRESH_SIGNAL_SEC:
        if sig["bar_close_ist"] >= cutoff:
            return "ENTRY_CUTOFF", "after the %s entry cutoff (seen late, at %s)" % (cutoff, now.strftime("%H:%M:%S"))
        started = ctx.get("engine_started_ist")
        if not started:
            why = "the engine was not watching then"
        elif datetime.datetime.fromisoformat(started) >= closed_at:
            why = "the engine started at %s, after this bar closed" % started[11:19]
        else:   # running since before the close: the bar's data (index bar or LORENTZIAN's futures bar) came in late
            why = "the engine was running (since %s) but this bar's data came in %d s after its close" % (
                started[11:19], age)
        return "REJECTED", "stale: the bar closed at %s, first seen at %s (%s)" % (
            sig["bar_close_ist"], now.strftime("%H:%M:%S"), why)
    if hm >= cutoff:
        return "ENTRY_CUTOFF", "after the %s IST entry cutoff: recorded, no new trade" % cutoff
    if hm < start:
        return "REJECTED", "before the %s entry start" % start
    if not ctx["auto_execute"]:
        return "EXECUTABLE", "auto-execute is off: not traded"
    same = [t for t in ctx["open_trades"] if t["symbol"] == sig["symbol"]]
    if same:
        t = same[0]
        return "REJECTED", "%s: %s already has an open %s %s trade (%s)" % (
            "duplicate" if t["direction"] == sig["direction"] else "conflict", sig["symbol"], t["strategy"],
            t["direction"], t["id"])
    x, last = exits.settings(cfg, sig["strategy"]), ctx.get("last_exit")
    if x["mode"] == "atr" and last and not exits.cooled(last, sig["bar_start_ist"], x["cooldown_bars"]):
        return "REJECTED", "cooldown: %s on %s exited at %s, %d bars" % (sig["strategy"], sig["symbol"], last,
                                                                         int(x["cooldown_bars"]))
    capital = float(acct.get("capital_inr") or 0)
    max_trades, s = int(acct.get("max_trades_per_day", 3)), ctx["s"]
    if ctx["trades_today"] >= max_trades:
        return "REJECTED", "max trades per day reached (%d)" % max_trades
    if ctx["strategy_trades_today"] >= int(s.get("max_trades_per_day", max_trades)):
        return "REJECTED", "%s max trades per day reached (%d)" % (sig["strategy"], int(s["max_trades_per_day"]))
    first, net = ctx.get("strategy_first_exit"), ctx.get("strategy_first_net")
    # exit mode "atr": an SL_* exit that netted >= 0 (a ladder or ATR trail stop above the entry) is not a hit stop
    if s.get("stop_after_first_sl") and first and str(first).startswith("SL") and \
            (net is None or net < 0 or x["mode"] != "atr"):
        return "REJECTED", "%s's first trade today hit its stop (%s): no more %s trades today" % (
            sig["strategy"], first, sig["strategy"])
    max_loss = capital * float(acct.get("max_daily_loss_pct", 2.0)) / 100
    if ctx["realized_today"] <= -max_loss:
        return "REJECTED", "daily loss limit hit: realised %.2f, limit -%.2f" % (ctx["realized_today"], max_loss)
    streak = int(acct.get("max_consecutive_losses", 3))
    if ctx["losses_in_a_row"] >= streak:
        return "REJECTED", "%d losses in a row today (limit %d)" % (ctx["losses_in_a_row"], streak)
    u = ctx["underlying_ltp"]
    if u is not None and (u <= sig["stop_underlying"] if sig["direction"] == "bullish" else u >= sig["stop_underlying"]):
        return "REJECTED", "signal no longer valid: %s %.2f is already through the stop %.2f" % (
            sig["symbol"], u, sig["stop_underlying"])
    return "EXECUTE", None


def premium_plan(entry, inst, cfg, target_r):
    """(premium stop, premium target): exit.max_premium_loss_pct under the entry, target_r x that risk above."""
    prem, tick = Decimal(str(entry)), Decimal(str(inst["tick_size"]))
    loss = Decimal(str((cfg.get("exit") or {}).get("max_premium_loss_pct", 30)))
    pstop = smart.round_tick(prem * (1 - loss / 100), tick, "down")
    if not 0 < pstop < prem:
        raise ValueError("premium %s too small for a %s%% stop" % (prem, loss))
    ptarget = smart.round_tick(prem + Decimal(str(target_r)) * (prem - pstop), tick)
    return float(pstop), float(ptarget)


def estimated_bid(ltp, spread_pct, tick=0.05):
    """A paper exit's price: a real sell gets the bid, and the feed carries no bid, so the LTP less half the spread the
    pick measured at entry ((ask - bid) / mid, in %), rounded down to the tick. The LTP when no spread is known."""
    if ltp is None or not spread_pct or spread_pct <= 0:
        return ltp
    t = Decimal(str(tick or 0.05))
    bid = smart.round_tick(Decimal(str(ltp)) * (1 - Decimal(str(spread_pct)) / 200), t, "down")
    return max(float(bid), float(t))


def sizing(entry, pstop, inst, cfg, ch, cash=None):
    """in-budget's size(): lots from the max loss per trade and the capital cap, charges included (and the free cash
    when given)."""
    return size.size({"instrument": inst, "entry_premium": entry, "premium_stop": pstop}, cfg, ch, cash)


def exit_reason(t, opt_ltp, und_ltp, hm):
    """Why this open trade must close now, or None. Premium and underlying levels, whichever first, then flat-by."""
    if opt_ltp is not None:
        if opt_ltp <= t["stop_premium"]:
            return "SL_PREMIUM"
        if opt_ltp >= t["target_premium"]:
            return "TARGET_PREMIUM"
    if und_ltp is not None:
        up = t["direction"] == "bullish"
        if (und_ltp <= t["stop_underlying"]) if up else (und_ltp >= t["stop_underlying"]):
            return "SL_UNDERLYING"
        if (und_ltp >= t["target_underlying"]) if up else (und_ltp <= t["target_underlying"]):
            return "TARGET_UNDERLYING"
    if t.get("flat_by") and hm >= t["flat_by"]:
        return "TIME_EXIT"
    return None


def no_progress(t, bars, now):
    """in-exit's no-progress exit (as in-alerts watches it): True when the first `no_progress_bars` closed
    5-minute underlying bars from the one holding the entry all closed without going beyond the entry
    (above for bullish, below for bearish). Missing bars or bars not closed yet decide nothing (False)."""
    n, level = t.get("no_progress_bars"), t.get("entry_underlying")
    if not n or level is None or not bars:
        return False
    fill = smart.parse_ist(t["entry_time"])
    m = fill.hour * 60 + fill.minute
    first = 555 + max(0, (m - 555) // 5) * 5                      # 555 = 09:15, the bars' anchor
    want = ["%02d:%02d" % divmod(first + 5 * i, 60) for i in range(int(n))]
    got = {b["start_ist"]: b for b in bars if b.get("start_ist") in want}
    up = t["direction"] == "bullish"
    if any((b["close"] > level) if up else (b["close"] < level) for b in got.values()):
        return False
    last_close = smart.parse_ist("%s %s" % (t["date"], want[-1])) + datetime.timedelta(minutes=5)
    return now >= last_close and len(got) == len(want)


# One-year Angel One replay (auto lots): Rs 500 / 50 % flat 79.3 % winners, PF 1.73, +64,092; Rs 200 with the ladder
# 40 -> 80 % at 6x: 80.4 % winners, PF 1.69, +60,265, max drawdown 19,791 (the owner's choice: more winners, ~6 % less)
PROFIT_LOCK_DEFAULTS = {"profit_lock_rs_per_lot": 200.0, "profit_lock_keep_pct": 40.0,
                        # the ladder: the % kept rises from keep_pct (at the lock) to keep_max_pct once the best is
                        # ramp_x times the lock (a bigger move locks more of itself); keep_max_pct = keep_pct: flat
                        "profit_lock_keep_max_pct": 80.0, "profit_lock_ramp_x": 6.0}


def profit_lock_cfg(cfg):
    """The rupee profit lock's settings (config exit.profit_lock_*): once a trade's net profit per lot has reached
    profit_lock_rs_per_lot (0 = off), it is out when the profit falls back to profit_lock_keep_pct % of its best."""
    x = dict(PROFIT_LOCK_DEFAULTS)
    x.update({k: float(v) for k, v in (cfg.get("exit") or {}).items() if k in PROFIT_LOCK_DEFAULTS and v is not None})
    return x


def net_per_lot(entry, bid, lot, segment, ch):
    """Net rupees of one lot bought at entry and sold at bid, after its round-trip charges."""
    if bid is None:
        return None
    return pnl(entry, bid, [int(lot)], segment, ch)[2] if ch else (float(bid) - float(entry)) * int(lot)


def profit_floor(peak, x):
    """The net profit per lot the rupee lock keeps once armed (the best so far `peak` reached the lock), else None."""
    lock = float(x["profit_lock_rs_per_lot"])
    if lock <= 0 or peak is None or peak < lock:
        return None
    lo, hi = float(x["profit_lock_keep_pct"]), max(float(x["profit_lock_keep_pct"]), float(x.get("profit_lock_keep_max_pct", 0)))
    ramp = max(1.01, float(x.get("profit_lock_ramp_x", 4.0)))
    keep = lo + (hi - lo) * min(1.0, (peak / lock - 1.0) / (ramp - 1.0))
    return round(peak * keep / 100.0, 2)


def bid_for_net(entry, net, lot, segment, ch):
    """The bid at which one lot nets `net` rupees (charges taken at the entry price: they barely move)."""
    c = pnl(entry, entry, [int(lot)], segment, ch)[1] if ch else 0.0
    return float(entry) + (float(net) + c) / int(lot)


def pnl(entry, exit_price, qtys, segment, ch):
    """(gross, charges, net) in rupees for a bought option sold at exit_price."""
    gross = (Decimal(str(exit_price)) - Decimal(str(entry))) * sum(qtys)
    charges = size.round_trip(qtys, Decimal(str(entry)), Decimal(str(exit_price)), segment, ch)
    return float(gross), float(charges), float(gross - charges)


def valid_price(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x > 0 and x == x and x != float("inf") else None
