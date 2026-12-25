"""app/intel.py and app/replay.py: indicators, order flow (tick rule, divergence, vetoes), the points lock, no
look-ahead, and a replayed day through the same gate as live."""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import intel as I  # noqa: E402
from app import paper, replay as R, strategies as strat  # noqa: E402


def day(start=26000.0, drift=0.6, n=375, wave=4.0, vol=1000):
    out, p = [], start
    for i in range(n):
        m = 555 + i
        o = p
        c = o + drift + wave * math.sin(i / 7.0)
        h, l = max(o, c) + 2, min(o, c) - 2
        out.append({"start_ist": I.hm(m), "open": round(o, 2), "high": round(h, 2), "low": round(l, 2),
                    "close": round(c, 2), "volume": vol})
        p = c
    return out


CFG = {"session": {"entry_start": "09:30", "entry_end": "14:00", "flat_by": "15:10", "range_end": "09:30"},
       "account": {"capital_inr": 500000, "max_trades_per_day": 6, "max_daily_loss_pct": 5,
                   "max_consecutive_losses": 5}, "exit": {"max_premium_loss_pct": 30}, "paper": {"auto_execute": True}}


class Indicators(unittest.TestCase):
    def test_resample_5m(self):
        b = I.norm(day(n=12))
        r = I.resample(b, 5)
        self.assertEqual([x["start_ist"] for x in r], ["09:15", "09:20", "09:25"])
        self.assertEqual(r[0]["open"], b[0]["open"])
        self.assertEqual(r[0]["close"], b[4]["close"])
        self.assertEqual(r[0]["high"], max(x["high"] for x in b[:5]))
        self.assertEqual(r[0]["volume"], 5000)
        self.assertEqual(len(I.closed(r, 5, 555 + 12)), 2)          # the 09:25 bar is still open at 09:27

    def test_levels_and_premarket(self):
        prev = day(drift=1.0)
        pd = I.daily_of(I.norm(prev))
        lv = I.levels_of(pd, "NIFTY")
        self.assertAlmostEqual(lv["P"], round((pd["high"] + pd["low"] + pd["close"]) / 3, 2))
        pre = I.premarket("NIFTY", [dict(pd, date="d")], open_price=pd["high"] + 30)
        self.assertEqual(pre["bias"], "bullish")
        self.assertTrue(any("above the previous high" in r for r in pre["reasons"]))

    def test_lock_stop(self):
        s = dict(I.DEFAULTS)
        self.assertIsNone(I.lock_stop("bullish", 100, 108, "NIFTY", s))            # 8 < 0.6 x 15
        self.assertEqual(I.lock_stop("bullish", 100, 109, "NIFTY", s), 107.5)      # keep 0.5 x 15
        self.assertEqual(I.lock_stop("bullish", 100, 130, "NIFTY", s), 121.0)      # trail 130 - 0.6 x 15
        self.assertEqual(I.lock_stop("bearish", 100, 91, "NIFTY", s), 92.5)
        self.assertIsNone(I.lock_stop("bullish", 100, 130, "NIFTY", dict(s, lock_on=False)))


class OrderFlow(unittest.TestCase):
    def fut(self, n=30, up=True):
        out = []
        for i in range(n):
            o = 100 + i * (1 if up else -1)
            c = o + (0.9 if up else -0.9)
            out.append({"start_ist": I.hm(555 + i), "m": 555 + i, "open": o, "high": max(o, c) + 0.05,
                        "low": min(o, c) - 0.05, "close": c, "volume": 100.0, "oi": 1000.0 + i})
        return out

    def test_proxy_then_tick_rule(self):
        f = self.fut()
        of = I._orderflow(f, 555 + 30, None)
        self.assertEqual(of["source"], "proxy")
        self.assertGreater(of["delta5"], 0.5)
        # the tape says sellers were the aggressors on rising candles: the tick rule wins over the candle
        book = [(555 + i, 500, 500, 10.0, 90.0) for i in range(30)]
        of = I._orderflow(f, 555 + 30, book)
        self.assertEqual(of["source"], "tick rule")
        self.assertLess(of["delta5"], -0.5)

    def test_veto_when_delta_against(self):
        b1 = day(n=60, drift=1.0)
        f = self.fut(60)
        book = [(555 + i, 500, 500, 10.0, 90.0) for i in range(60)]
        ctx = I.context("NIFTY", b1, day(25900), fut=f, book=book, now_m=555 + 60)
        cand = I._cand("TEST", "5m", "bullish", ctx["last"]["close"], ctx["last"]["close"] - 10, "t", "10:14", "x")
        vetoes = I.score(cand, ctx, I.DEFAULTS)[2]
        self.assertTrue(any("order flow against" in v for v in vetoes), vetoes)

    def test_divergence(self):
        f = self.fut(20)
        f[-1] = dict(f[-1], high=f[-1]["high"] + 5, close=f[-1]["open"] - 0.5, low=f[-1]["open"] - 0.6)
        book = [(555 + i, 0, 0, 90.0, 10.0) for i in range(19)] + [(555 + 19, 0, 0, 0.0, 400.0)]
        of = I._orderflow([dict(x, volume=400.0) if x is f[-1] else x for x in f], 555 + 20, book)
        self.assertEqual((of["divergence"] or {}).get("dir"), -1)

    def test_buildup(self):
        self.assertEqual(I._buildup(5, 1)[0], "long build-up")
        self.assertEqual(I._buildup(5, -1)[0], "short covering")
        self.assertEqual(I._buildup(-5, 1)[0], "short build-up")
        self.assertEqual(I._buildup(-5, -1)[0], "long unwinding")


class NoLookAhead(unittest.TestCase):
    def test_context_ignores_future_bars(self):
        b1, prev = day(), day(25800)
        a = I.context("NIFTY", b1[:100], prev, now_m=555 + 100)
        b = I.context("NIFTY", b1, prev, now_m=555 + 100)       # the whole day passed: nothing after 10:55 read
        self.assertEqual(I.view(a), I.view(b))

    def test_replay_is_deterministic_and_separate(self):
        data = {"symbol": "NIFTY", "date": "2026-12-01", "b1": day(drift=0.8), "prev1": day(25700, drift=0.5),
                "daily": [], "fut": [], "vix": None, "chain": None, "expiry_day": False, "lot": 65, "notes": []}
        a = R.Session(data, CFG, None, {}).run()
        b = R.Session(data, CFG, None, {}).run()
        self.assertEqual([t["signal_id"] for t in a.trades], [t["signal_id"] for t in b.trades])
        for t in a.trades:
            self.assertEqual(t["status"], "CLOSED")
            self.assertGreaterEqual(t["exit_m"], t["entry_m"])
        for sg in a.signals:                                    # every signal decided on bars closed by then
            self.assertLessEqual(sg["bar_close_ist"], sg["seen_ist"])


class Gate(unittest.TestCase):
    def test_smart_may_enter_before_the_session_start(self):
        sig = {"id": "x", "strategy": "SMART", "symbol": "NIFTY", "date": "2026-12-01", "direction": "bullish",
               "bar_start_ist": "09:17", "bar_close_ist": "09:18", "stop_underlying": 1, "entry_underlying": 2}
        ctx = {"open_trades": [], "trades_today": 0, "strategy_trades_today": 0, "realized_today": 0,
               "losses_in_a_row": 0, "underlying_ltp": None, "auto_execute": True,
               "s": strat.strategy_cfg(CFG, "SMART")}
        now = R.ist("2026-12-01", 9 * 60 + 18, 3)
        self.assertEqual(paper.gate(sig, now, CFG, ctx)[0], "EXECUTE")
        ctx["s"] = strat.strategy_cfg(CFG, "ORB")
        self.assertEqual(paper.gate(dict(sig, strategy="ORB"), now, CFG, ctx)[0], "REJECTED")



class ExitsAndReplayModel(unittest.TestCase):
    def test_loss_stop_trend_veto_and_overrides(self):
        s = dict(I.DEFAULTS)
        self.assertIsNone(I.loss_stop("bullish", 100, "NIFTY", s))                   # 0 = off
        ss = I.for_strategy(s, {"max_loss_mult": 2.5, "lock_at_mult": 0.5, "fast": 9})
        self.assertEqual(I.loss_stop("bullish", 100, "NIFTY", ss), 62.5)
        self.assertEqual(I.loss_stop("bearish", 100, "SENSEX", ss), 175.0)
        self.assertEqual(ss["lock_at_mult"], 0.5)
        self.assertNotIn("fast", ss)
        ctx = {"tf": {"5m": {"score": -0.6, "label": "down"}, "15m": {"score": 0.4, "label": "up"}}}
        self.assertIn("against the 5m trend", I.trend_veto(ctx, "bullish", "5m"))
        self.assertIsNone(I.trend_veto(ctx, "bearish", "5m"))
        self.assertIsNone(I.trend_veto(ctx, "bullish", "15m"))
        self.assertIsNone(I.trend_veto(ctx, "bullish", "off"))
        self.assertIsNone(I.trend_veto({}, "bullish", "5m"))

    def test_expiries_and_black_scholes(self):
        import datetime as dt
        from app import replay as R
        d = dt.date(2026, 12, 23)
        self.assertEqual(R.expiries("NIFTY", d), [dt.date(2026, 12, 29), dt.date(2027, 1, 5)])
        self.assertEqual(R.expiries("SENSEX", dt.date(2026, 12, 24))[0], dt.date(2026, 12, 24))
        self.assertEqual(R.expiries("BANKNIFTY", d)[0], dt.date(2026, 12, 29))
        # a holiday on the expiry moves it to the day before
        self.assertEqual(R.expiries("NIFTY", d, closed={dt.date(2026, 12, 29)})[0], dt.date(2026, 12, 28))
        self.assertEqual(R.expiries("NIFTY", "2025-06-02")[0], dt.date(2025, 6, 5))       # Thursday before 2025-09
        c0, dc = R.bs(25000, 25000, 0.0, 0.13, True)
        self.assertEqual(c0, 0.0)
        c7, d7 = R.bs(25000, 25000, 7 / 365, 0.13, True)
        c1, d1 = R.bs(25000, 25000, 1 / 365, 0.13, True)
        self.assertTrue(c7 > c1 > 0 and 0.45 < d7 < 0.6)                             # theta: less time, less value
        p7, pd7 = R.bs(25000, 25000, 7 / 365, 0.13, False)
        self.assertTrue(-0.55 < pd7 < -0.4 and p7 > 0)

if __name__ == "__main__":
    unittest.main()


class RunnerTest(unittest.TestCase):
    def bars(self, closes, start="09:15"):
        out, h, m = [], 9, 15
        for c in closes:
            out.append({"start_ist": "%02d:%02d" % (h, m), "open": c - 1, "high": c + 1, "low": c - 2, "close": c})
            m += 5
            if m >= 60:
                h, m = h + 1, m - 60
        return out

    def test_new_day_high_on_a_trend_day(self):
        from app import strategies as strat
        s = dict(strat.STRATEGIES["RUNNER"]["defaults"])
        closes = [25000 + 6 * i for i in range(30)]                   # a steady up day: +0.7 % by 11:40
        sigs = strat.runner_signals("NIFTY", "2026-12-23", self.bars(closes), s)
        self.assertEqual(len(sigs), 1)
        g = sigs[0]
        self.assertEqual((g["direction"], g["bar_start_ist"] >= "10:15"), ("bullish", True))
        self.assertAlmostEqual(g["entry_underlying"] - g["stop_underlying"], g["entry_underlying"] * 0.004, delta=0.1)
        flat = strat.runner_signals("NIFTY", "2026-12-23", self.bars([25000 + (i % 3) for i in range(30)]), s)
        self.assertEqual(flat, [])                                     # no trend day, no runner

    def test_percent_stop_and_trail(self):
        from app import intel
        s = {"stop_pct": 0.4, "trail_pct": 0.3}
        self.assertEqual(intel.loss_stop("bullish", 25000, "NIFTY", s), 24900.0)
        self.assertEqual(intel.loss_stop("bearish", 25000, "NIFTY", s), 25100.0)
        self.assertIsNone(intel.lock_stop("bullish", 25000, 25050, "NIFTY", s))     # 0.2 %: not armed
        self.assertEqual(intel.lock_stop("bullish", 25000, 25200, "NIFTY", s), round(25200 * 0.997, 2))
