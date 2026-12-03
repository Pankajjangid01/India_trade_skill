"""Exit mode "atr" wired into the engine: the entry's ATR seed and initial stop, monitor() on the premium's closed
5-minute candles, the trend exit's flags from scan(), the cooldown, the first-stop rule, the settings API and the
trade columns. Offline: getCandleData, prices and strategies.against_flags are fakes; the feed is a temp TickStore.
Run from backend/:  python -m unittest tests.test_exit_engine -v
"""

import asyncio
import os
import shutil
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from pydantic import ValidationError

from app import exits, paper, strategies as strat
from app.engine import Engine
from app.sp import smart
from app.store import Store
from test_logic import CFG, DAY, MASTER_ROWS, ROOT, SIG, at, ctx, series

ENTRY_SIG = dict(SIG, id="%s:ORB:NIFTY:10:50:bullish" % DAY, bar_start_ist="10:50", bar_close_ist="10:55")


def rows(day, start, end, close_last=None):
    """The option's 5-minute candles start..end on `day`, each with a true range of 7.5 (ATR 7.5)."""
    out, m = [], int(start[:2]) * 60 + int(start[3:])
    while m <= int(end[:2]) * 60 + int(end[3:]):
        out.append(["%sT%02d:%02d:00+05:30" % ((day,) + divmod(m, 60)), 150.0, 153.75, 146.25, 150.0, 1000])
        m += 5
    if close_last is not None:
        out[-1][4] = close_last
    return out


class Candles:
    """getCandleData of the option (token 999) only; ok=False: every call fails."""

    def __init__(self, data, ok=True):
        self.data, self.ok, self.calls = data, ok, []

    def call(self, name, body):
        self.calls.append(body)
        ok = self.ok and name == "getCandleData" and body["symboltoken"] == "999"
        return SimpleNamespace(ok=ok, data=self.data if ok else None, why=lambda: "test: refused")


OPTION = (rows("2026-11-25", "09:15", "15:25") + rows(DAY, "09:15", "10:50", close_last=151.0)
          + rows(DAY, "10:55", "10:55"))                               # 10:55 still forming at the 10:55:03 entry


def atr_trade(**kw):
    """An open atr-mode trade: long 150.50 at 10:55:03 (entry candle 10:50), ATR 7.5, initial stop 135.50."""
    return dict({"id": "P20261126-001", "signal_id": "s1", "date": DAY, "strategy": "ORB", "symbol": "NIFTY",
                 "direction": "bullish", "tradingsymbol": "NIFTY01DEC2625900CE", "token": "999", "segment": "NFO",
                 "instrument": {"tick_size": 0.05, "lot_size": 65}, "lots": 1, "quantity": 65, "order_qtys": [65],
                 "entry_price": 150.5, "entry_time": at("10:55", 3).isoformat(), "entry_underlying": 25900.0,
                 "stop_premium": 135.5, "target_premium": None, "stop_underlying": 25850.0,
                 "target_underlying": 26000.0, "flat_by": "15:10", "status": "OPEN", "exit_mode": "atr",
                 "initial_stop": 135.5, "initial_rule": "SL_INITIAL", "atr_entry": 7.5, "atr_seed_close": 151.0,
                 "sl_rule": "SL_INITIAL", "next_stop": 135.5, "next_rule": "SL_INITIAL", "hi_since": 150.5,
                 "cost_per_lot": 130.0}, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        shutil.copy(os.path.join(ROOT, "trader", "config.json"), os.path.join(self.dir, "config.json"))
        self.eng = Engine(trader=self.dir)
        self.eng.day = DAY
        self.eng.market["NIFTY"] = {"ltp": 25905.0}
        self.eng.master_rows = MASTER_ROWS
        self.cfg = dict(smart.load_config(self.dir), exits={"mode": "atr", "ladder_on": True, "breakeven_on": False},
                        timemachine={"enabled": False})          # the ladder spec, as these tests were written
        self.ticks = None

    def tearDown(self):
        if self.ticks:
            self.ticks.close()
        self.eng.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake_pick(self, a):
        smart.write_json(os.path.join(self.dir, "pick.json"), {
            "underlying": a.underlying, "direction": a.direction, "as_of_ist": self.now.isoformat(),
            "premium": 150.0, "bid": 149.5, "ask": 150.5, "spread_pct": 0.67, "volume": 50000, "oi": 900000,
            "instrument": {"tradingsymbol": "NIFTY01DEC2625900CE", "token": "999", "segment": "NFO", "type": "CE",
                           "expiry": "2026-12-01", "lot_size": 65, "tick_size": 0.05, "freeze_qty": 1801}})
        return 0

    def run_at(self, now, fn, *args):
        self.now = now
        with mock.patch.object(smart, "now_ist", lambda pinned=None: now), \
                mock.patch("app.sp.chain.cmd_pick", self.fake_pick):
            return fn(*args)

    def enter(self, cfg=None, sig=ENTRY_SIG):
        self.run_at(at("10:55", 3), self.eng.process, dict(sig), cfg or self.cfg)
        return self.eng.store.signal(sig["id"])

    def tick(self, hms, ltp, ms=0, token="999"):
        """A feed tick at HH:MM:SS (+ms) on the exchange clock: the option's, or the index's (99926000)."""
        if self.ticks is None:
            self.ticks = smart.TickStore(smart.trader_paths(self.dir)["db"])
        t = int(at(hms[:5], int(hms[6:])).timestamp() * 1000) + ms
        self.ticks.add({"token": token, "exchange_type": 2 if token == "999" else 1, "exch_ms": t, "ltp": ltp}, t)
        self.ticks.flush()

    def watch(self, hms, ltp, cfg=None):
        now = at(hms[:5], int(hms[6:]))
        with mock.patch.object(self.eng, "prices", lambda tb, n: {"999": (ltp, "feed", 0.1)}):
            self.run_at(now, self.eng.monitor, now, cfg or self.cfg)
        return self.eng.store.trade("P20261126-001")


class EntryTest(Base):
    def test_the_atr_seed_sets_the_initial_stop_and_the_sizing(self):
        self.eng.client = Candles(OPTION)
        s = self.enter()
        self.assertEqual(s["status"], "EXECUTED", s["reason"])
        body = self.eng.client.calls[0]                                   # one call, the option's own candles
        self.assertEqual((len(self.eng.client.calls), body["exchange"], body["symboltoken"], body["interval"],
                          body["fromdate"]), (1, "NFO", "999", "FIVE_MINUTE", "2026-11-25 00:00"))
        t = self.eng.store.open_trades()[0]
        self.assertEqual((t["exit_mode"], t["atr_entry"], t["atr_seed_close"]), ("atr", 7.5, 151.0))   # the 10:50 candle
        self.assertEqual((t["stop_premium"], t["initial_stop"], t["initial_rule"], t["sl_rule"]),
                         (135.5, 135.5, "SL_INITIAL", "SL_INITIAL"))     # 150.50 - 2 x 7.5
        self.assertIsNone(t["target_premium"])
        self.assertEqual((t["next_stop"], t["hi_since"]), (135.5, 150.5))
        self.assertEqual(t["cost_per_lot"], round((self.eng.breakeven(t, 0.05) - 150.5) * 65, 2))
        self.assertGreater(t["cost_per_lot"], 0)
        self.assertEqual(s["meta"]["lot_limits"]["max loss"], int(s["meta"]["max_loss_inr"] // (15 * 65)))
        self.assertEqual(s["meta"]["plan"]["premium_stop"], 105.35)        # in-exit's plan, kept for the record

    def test_a_failed_fetch_falls_back_to_the_max_risk_cap(self):
        self.eng.client = Candles(OPTION, ok=False)
        self.assertEqual(self.enter()["status"], "EXECUTED")
        t = self.eng.store.open_trades()[0]
        self.assertIsNone(t["atr_entry"])
        self.assertEqual((t["stop_premium"], t["initial_rule"]), (120.4, "SL_MAX_RISK"))   # 20 % under 150.50
        s = self.eng.store.signal(ENTRY_SIG["id"])
        self.assertEqual(s["meta"]["lot_limits"]["max loss"], int(s["meta"]["max_loss_inr"] // 1956.5))   # 30.10 x 65

    def test_a_config_lot_size_that_differs_from_angels_is_rejected(self):
        self.eng.client = Candles(OPTION)
        s = self.enter(dict(self.cfg, exits={"mode": "atr", "lot_size": {"NIFTY": 75}}))
        self.assertEqual(s["status"], "REJECTED")
        self.assertEqual(s["reason"], "config lot size 75 for NIFTY differs from Angel's 65: fix Settings")
        self.assertEqual(self.eng.store.open_trades(), [])

    def test_fixed_mode_keeps_its_stop_and_target_and_records_the_seed(self):
        self.eng.client = Candles(OPTION)
        self.enter(dict(self.cfg, exits={"mode": "fixed", "lot_size": {"NIFTY": 75}}))
        t = self.eng.store.open_trades()[0]
        self.assertEqual((t["exit_mode"], t["stop_premium"], t["initial_stop"], t["initial_rule"], t["sl_rule"]),
                         ("fixed", 105.35, 105.35, None, None))
        self.assertIsNotNone(t["target_premium"])
        self.assertEqual((t["atr_entry"], t["atr_seed_close"]), (7.5, 151.0))
        self.assertGreater(t["cost_per_lot"], 0)


class MonitorTest(Base):
    def setUp(self):
        super().setUp()
        self.eng.store.open_trade(atr_trade(), "s1")

    def test_a_wick_under_the_stop_holds_a_close_under_it_exits(self):
        self.tick("10:55:10", 150.0)
        self.tick("10:56:00", 130.0)                                       # a wick under 135.50
        self.assertEqual(self.watch("10:56:05", 130.0)["status"], "OPEN")  # the live price under the stop: held
        self.tick("10:59:50", 140.0)
        self.tick("11:00:01", 140.0)                                       # the 10:55 candle closed at 140
        t = self.watch("11:00:02", 140.0)
        self.assertEqual((t["status"], t["stop_premium"], t["sl_rule"]), ("OPEN", 135.5, "SL_INITIAL"))
        self.tick("11:02:00", 133.0)
        self.tick("11:04:50", 134.0)
        self.tick("11:05:01", 134.0)                                       # the 11:00 candle closed at 134
        t = self.watch("11:05:02", 134.0)
        self.assertEqual((t["status"], t["exit_reason"], t["exit_price"]), ("CLOSED", "SL_INITIAL", 134.0))

    def test_one_run_per_closed_candle_on_the_exchange_clock(self):
        with mock.patch.object(exits, "run", wraps=exits.run) as run:
            self.tick("10:59:59", 151.0, 500)
            self.watch("11:00:01", 151.0)                                  # local 11:00, the exchange still 10:59
            self.assertEqual(run.call_count, 0)
            self.tick("11:00:00", 151.0, 300)
            self.watch("11:00:01", 151.0)
            self.watch("11:00:30", 151.0)
            self.assertEqual(run.call_count, 1)
            self.eng.against["P20261126-001"] = {"10:55": False}           # scan() brings the candle's flag
            self.watch("11:00:31", 151.0)
            self.assertEqual(run.call_count, 2)
            self.tick("11:05:00", 151.0, 100)
            self.watch("11:05:01", 151.0)
            self.assertEqual(run.call_count, 3)

    def test_the_atr_trail_then_the_ladder_raise_the_stop_and_exit_in_profit(self):
        for hms, px in (("10:55:10", 151.0), ("10:57:00", 166.5), ("10:59:50", 163.0), ("11:00:01", 163.0)):
            self.tick(hms, px)
        t = self.watch("11:00:02", 163.0)                                   # high 166.50, ATR 8.07
        self.assertEqual((t["stop_premium"], t["sl_rule"]), (146.3, "SL_ATR_TRAIL"))   # 166.50 - 2.5 x 8.07
        self.assertEqual((t["next_stop"], t["next_rule"], t["hi_since"]), (159.75, "SL_LADDER_L2", 166.5))
        for hms, px in (("11:02:00", 164.0), ("11:04:50", 162.0), ("11:05:01", 162.0)):
            self.tick(hms, px)
        t = self.watch("11:05:02", 162.0)                                   # +Rs 1,040 a lot locks Rs 600
        self.assertEqual((t["status"], t["stop_premium"], t["sl_rule"]), ("OPEN", 159.75, "SL_LADDER_L2"))
        for hms, px in (("11:07:00", 160.0), ("11:09:50", 158.0), ("11:10:01", 158.0)):
            self.tick(hms, px)
        t = self.watch("11:10:02", 158.0)
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "SL_LADDER_L2"))
        self.assertGreater(t["net_pnl"], 0)
        # the next ORB signal on NIFTY waits 3 bars after the exit; this first stop netted > 0, so it does not end
        # ORB's day even with stop_after_first_sl
        orb = dict((self.cfg.get("strategies") or {}).get("ORB") or {}, stop_after_first_sl=True)
        cfg = dict(self.cfg, strategies=dict(self.cfg.get("strategies") or {}, ORB=orb))
        soon = dict(SIG, id="soon", bar_start_ist="11:10", bar_close_ist="11:15")
        self.run_at(at("11:15", 3), self.eng.process, soon, cfg)
        self.assertEqual(self.eng.store.signal("soon")["reason"], "cooldown: ORB on NIFTY exited at 11:10:02, 3 bars")
        later = dict(SIG, id="later", bar_start_ist="11:20", bar_close_ist="11:25")
        self.tick("11:25:02", 150.5)
        self.tick("11:25:02", 25905.0, token="99926000")                    # in-risk's stale-data check reads the feed
        self.run_at(at("11:25", 3), self.eng.process, later, cfg)
        self.assertEqual(self.eng.store.signal("later")["status"], "EXECUTED", self.eng.store.signal("later")["reason"])

    def test_the_trend_exit_on_the_flags_scan_brings(self):
        e = self.eng
        cfg = dict(self.cfg, exits={"mode": "atr", "per_strategy": {"ORB": {"min_hold": 2, "confirm_bars": 2}}})
        for hms, px in (("10:55:10", 151.0), ("10:57:00", 151.5), ("10:59:50", 151.0), ("11:00:01", 151.0),
                        ("11:02:00", 150.5), ("11:05:01", 151.0), ("11:07:00", 151.5), ("11:10:01", 151.0)):
            self.tick(hms, px)
        self.assertEqual(self.watch("11:10:02", 151.0, cfg)["status"], "OPEN")    # no flags yet
        e.facts["NIFTY"] = {"token": "99926000", "segment": "NSE", "expiry_today": False, "expiries": []}
        e.prev_bars["NIFTY"] = series("09:15", [25800.0] * 75, 2)
        bars = series("09:15", [25900.0] * 23, 2)                           # 09:15 .. 11:05
        calls = []

        def against(*a, **k):
            calls.append((a, k))
            return {"10:55": False, "11:00": True, "11:05": True}
        now = at("11:10", 3)
        with mock.patch.object(smart, "now_ist", lambda pinned=None: now), \
                mock.patch.object(smart, "day_bars", lambda *a, **k: {"bars": bars, "source": "test", "partial": None}), \
                mock.patch.object(strat, "evaluate", lambda *a, **k: []), \
                mock.patch.object(strat, "against_flags", against, create=True), \
                mock.patch.object(e, "oi_records", lambda *a: None), mock.patch.object(e, "lc_records", lambda *a: None), \
                mock.patch.object(e, "lc_volume_missing", lambda *a: False), mock.patch.object(e, "lc_summary"), \
                mock.patch.object(e, "hybrid_state"), mock.patch.object(e, "oi_state"), \
                mock.patch.object(e, "update_market"), mock.patch.object(e, "monitor"):
            e.scan(now, cfg)
        self.assertEqual(calls, [(("ORB", "bullish", cfg, "NIFTY", DAY, e.prev_bars["NIFTY"], bars,
                                   (cfg.get("session") or {}).get("range_end", "09:30")), {"oi": None, "lc": None})])
        t = self.watch("11:10:04", 151.0, cfg)
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "TREND_EXIT"))

    def test_the_emergency_backstop_acts_inside_the_candle(self):
        floor = exits.emergency_stop(150.5, (self.cfg.get("exit") or {}).get("max_premium_loss_pct", 30))
        off = dict(self.cfg, exits={"mode": "atr", "per_strategy": {"ORB": {"emergency_on": False}}})
        self.assertEqual(self.watch("10:57:00", floor, off)["status"], "OPEN")
        t = self.watch("10:57:01", floor)
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "SL_EMERGENCY"))

    def test_without_a_live_feed_getcandledata_decides(self):
        candle = rows(DAY, "10:55", "10:55")
        candle[0][2:5] = [151.0, 133.0, 134.0]                              # closed at 134, under the 135.50 stop
        self.eng.client = Candles(candle)
        t = self.watch("11:00:05", 134.0)
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "SL_INITIAL"))
        self.assertEqual(self.eng.client.calls[0]["fromdate"], DAY + " 00:00")

    def test_the_snapshot_shows_rupees_a_lot_and_the_labels(self):
        self.eng.store.mark("P20261126-001", 160.0, at("11:00").isoformat(), None)
        t = self.run_at(at("11:00"), self.eng.snapshot)["open_trades"][0]
        self.assertEqual((t["lot_size"], t["profit_per_lot"], t["locked_per_lot"], t["sl_label"]),
                         (65, 617.5, -975.0, "SL initial"))
        self.watch("10:57:01", 1.0)                                          # the emergency backstop
        self.assertEqual(self.run_at(at("11:00"), self.eng.snapshot)["closed_trades"][0]["exit_label"], "SL emergency")


class ReviewFixesTest(Base):
    def setUp(self):
        super().setUp()
        self.eng.store.open_trade(atr_trade(), "s1")

    def ladder_to_l2_then_a_feed_hole(self):
        for hms, px in (("10:55:10", 151.0), ("10:57:00", 166.5), ("10:59:50", 163.0), ("11:00:01", 163.0)):
            self.tick(hms, px)
        self.watch("11:00:02", 163.0)
        for hms, px in (("11:02:00", 164.0), ("11:04:50", 162.0)):
            self.tick(hms, px)
        self.tick("11:05:01", 25900.0, token="99926000")
        self.assertEqual(self.watch("11:05:02", 162.0)["stop_premium"], 159.75)              # SL_LADDER_L2
        for hms, px in (("11:10:30", 151.0), ("11:14:50", 150.0)):        # no 11:05 candle; 11:10 closes at 150
            self.tick(hms, px)
        self.tick("11:15:01", 25900.0, token="99926000")

    def test_a_refused_candle_fallback_keeps_the_feed_candles_and_the_stop(self):
        self.ladder_to_l2_then_a_feed_hole()
        self.eng.client = Candles([], ok=False)
        t = self.watch("11:15:02", 150.0)
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "SL_LADDER_L2"))

    def test_an_unreachable_candle_server_does_not_break_the_cycle(self):
        class Down:
            def call(self, name, body):
                raise smart.SmartError("cannot reach apiconnect.angelbroking.com: timed out")
        self.ladder_to_l2_then_a_feed_hole()
        self.eng.client = Down()
        t = self.watch("11:15:02", 150.0)                                    # no exception out of monitor()
        self.assertEqual((t["status"], t["exit_reason"]), ("CLOSED", "SL_LADDER_L2"))

    def test_new_flag_values_for_the_same_bars_run_again(self):
        with mock.patch.object(exits, "run", wraps=exits.run) as run:
            self.tick("10:55:10", 151.0)
            self.tick("11:00:00", 151.0, 300)
            self.eng.against["P20261126-001"] = {"10:55": False}           # LORENTZIAN still waiting: all False
            self.watch("11:00:01", 151.0)
            self.eng.against["P20261126-001"] = {"10:55": True}            # the real flags, the same bar
            self.watch("11:00:02", 151.0)
            self.assertEqual(run.call_count, 2)


class FrozenAndShadowTest(Base):
    PATH = (("10:55:10", 151.0), ("10:56:00", 151.0), ("10:58:00", 140.0), ("10:59:50", 134.0), ("11:02:00", 125.0),
            ("11:05:00", 120.0), ("11:10:00", 118.0))               # the 10:55 candle closes at 134, under 135.50

    def test_a_settings_change_does_not_touch_an_open_trade(self):
        self.eng.client = Candles(OPTION)
        self.enter(dict(self.cfg, exits={"mode": "atr", "emergency_on": False}))
        floor = exits.emergency_stop(150.5, (self.cfg.get("exit") or {}).get("max_premium_loss_pct", 30))
        t = self.watch("10:57:01", floor, dict(self.cfg, exits={"mode": "atr", "emergency_on": True}))
        self.assertEqual(t["status"], "OPEN")                               # it entered with the backstop off
        self.assertFalse(self.eng.store.signal(ENTRY_SIG["id"])["meta"]["exits"]["emergency_on"])

    def shadow(self, mode):
        self.eng.client = Candles(OPTION)
        self.enter(dict(self.cfg, exits={"mode": mode}))
        self.eng.facts["NIFTY"] = {"token": "99926000", "segment": "NSE", "expiry_today": False, "expiries": []}
        for hms, px in self.PATH:
            self.tick(hms, px)
            self.tick(hms, 25890.0, token="99926000")
        self.eng.save_shadows(self.cfg)
        return self.eng.store.trade("P20261126-001")["shadow"]

    def test_a_fixed_trade_gets_the_atr_replay(self):
        s = self.shadow("fixed")
        self.assertEqual((s["mode"], s["exit_reason"], s["exit_time"]), ("atr", "SL_INITIAL", "11:00"))
        self.assertEqual(s["exit_price"], paper.estimated_bid(134.0, 0.67, 0.05))      # the candle's close, at the bid

    def test_an_atr_trade_gets_the_fixed_replay(self):
        s = self.shadow("atr")
        self.assertEqual((s["mode"], s["exit_reason"]), ("fixed", "END_OF_DATA"))      # 105.35 never reached
        self.assertEqual(s["exit_price"], paper.estimated_bid(118.0, 0.67, 0.05))

    def test_a_trade_the_replay_cannot_do_is_skipped(self):
        self.eng.client = Candles(OPTION)
        self.enter(dict(self.cfg, exits={"mode": "fixed"}))
        self.eng.save_shadows(self.cfg)                                      # no minute bars after the entry
        self.assertIsNone(self.eng.store.trade("P20261126-001")["shadow"])


class GateTest(unittest.TestCase):
    def test_cooldown_after_an_exit_in_atr_mode_only(self):
        atr = dict(CFG, exits={"mode": "atr"})
        now = at("13:55", 4)
        st, why = paper.gate(SIG, now, atr, ctx(last_exit="13:47:00"))      # exit with the 13:40 bar closed
        self.assertEqual((st, why), ("REJECTED", "cooldown: ORB on NIFTY exited at 13:47:00, 3 bars"))
        self.assertEqual(paper.gate(SIG, now, atr, ctx(last_exit="13:42:03"))[0], "EXECUTE")
        self.assertEqual(paper.gate(SIG, now, dict(CFG, exits={"mode": "fixed"}), ctx(last_exit="13:47:00"))[0],
                         "EXECUTE")

    def test_a_first_sl_exit_in_profit_is_not_a_hit_stop(self):
        sig = dict(SIG, strategy="EMA_ORB")
        s = strat.strategy_cfg(CFG, "EMA_ORB")                               # stop_after_first_sl on
        for first, net, want in (("SL_LADDER_L2", 120.0, "EXECUTE"), ("SL_ATR_TRAIL", 0.0, "EXECUTE"),
                                 ("SL_LADDER_L1", -40.0, "REJECTED"), ("SL_INITIAL", None, "REJECTED")):
            st, why = paper.gate(sig, at("13:55", 4), CFG, ctx(s=s, strategy_first_exit=first, strategy_first_net=net))
            self.assertEqual(st, want, (first, net, why))


class SettingsTest(unittest.TestCase):
    def setUp(self):
        from app import config, main
        self.main, self.dir = main, tempfile.mkdtemp()
        shutil.copy(os.path.join(ROOT, "trader", "config.json"), os.path.join(self.dir, "config.json"))
        self.trader = mock.patch.object(config, "TRADER_DIR", self.dir)
        self.trader.start()

    def tearDown(self):
        self.trader.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def post(self, exits_body):
        return asyncio.run(self.main.post_settings(self.main.SettingsIn.model_validate({"exits": exits_body})))["exits"]

    def test_bad_values_are_refused(self):
        for bad in ({"ladder": [[1000, 600], [500, 0]]}, {"ladder": [[500, 500]]}, {"ladder": [[500, 300], [1000, 200]]},
                    {"ladder": []}, {"ladder": [[0, 0]]}, {"ladder": [[500]]}, {"mode": "both"}, {"atr_len": 1},
                    {"trail_mult": 11}, {"cost_buffer_inr": -1}, {"bogus": 1},
                    {"per_strategy": {"NOPE": {"trail_mult": 2}}}, {"per_strategy": {"ORB": {"bogus": 1}}},
                    {"per_strategy": {"ORB": {"min_hold": 0}}}, {"lot_size": {"FINNIFTY": 40}},
                    {"lot_size": {"NIFTY": 0}}):
            with self.assertRaises(ValidationError, msg=bad):
                self.main.SettingsIn.model_validate({"exits": bad})
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self.post({"ladder_every": 300})                                 # the default ladder_add is 400
        self.assertEqual(cm.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            self.post({"per_strategy": {"ORB": {"ladder_every": 100}}})

    def test_partial_merges_nulls_remove_and_the_get_shape(self):
        x = self.post({"trail_mult": 3.0, "cost_buffer_inr": 150, "per_strategy": {"ORB": {"trail_mult": 2.0,
                                                                                            "min_hold": 2}},
                       "lot_size": {"NIFTY": 65, "SENSEX": 20}})
        self.assertEqual((x["trail_mult"], x["cost_buffer_inr"], x["per_strategy"], x["lot_size"]),
                         (3.0, 150, {"ORB": {"trail_mult": 2.0, "min_hold": 2}}, {"NIFTY": 65, "SENSEX": 20}))
        x = self.post({"cost_buffer_inr": None, "per_strategy": {"ORB": {"trail_mult": None}},
                       "lot_size": {"NIFTY": None}})
        self.assertEqual((x["trail_mult"], x["cost_buffer_inr"], x["per_strategy"], x["lot_size"]),
                         (3.0, None, {"ORB": {"min_hold": 2}}, {"SENSEX": 20}))
        x = self.post({"per_strategy": {"ORB": {"min_hold": None}}})
        self.assertEqual(x["per_strategy"], {})
        got = asyncio.run(self.main.get_settings())["exits"]
        self.assertEqual(set(got), set(exits.DEFAULTS) | {"per_strategy", "lot_size"})
        self.assertEqual((got["mode"], got["trail_mult"], got["lot_size"]), ("atr", 3.0, {"SENSEX": 20}))


class StoreMigrationTest(unittest.TestCase):
    OLD = """CREATE TABLE trades (
      id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE, date TEXT NOT NULL, strategy TEXT NOT NULL,
      symbol TEXT NOT NULL, direction TEXT NOT NULL, tradingsymbol TEXT, token TEXT, segment TEXT, instrument TEXT,
      lots INTEGER, quantity INTEGER, order_qtys TEXT, entry_price REAL NOT NULL, entry_time TEXT NOT NULL,
      entry_underlying REAL, stop_premium REAL, target_premium REAL, stop_underlying REAL, target_underlying REAL,
      flat_by TEXT, status TEXT NOT NULL, ltp REAL, ltp_time TEXT, underlying_ltp REAL, exit_price REAL,
      exit_time TEXT, exit_reason TEXT, gross_pnl REAL, charges REAL, net_pnl REAL)"""

    def test_an_old_database_keeps_its_rows_and_gains_the_columns(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "old.sqlite")
            db = sqlite3.connect(path)
            db.execute(self.OLD)
            db.execute("INSERT INTO trades (id, signal_id, date, strategy, symbol, direction, entry_price, entry_time, "
                       "stop_premium, status) VALUES ('P1', 's', ?, 'ORB', 'NIFTY', 'bullish', 100, ?, 70, 'OPEN')",
                       (DAY, at("10:00").isoformat()))
            db.commit()
            db.close()
            st = Store(path)
            t = st.trade("P1")
            self.assertEqual((t["entry_price"], t["stop_premium"]), (100.0, 70.0))
            for k in ("no_progress_bars", "exit_mode", "initial_stop", "initial_rule", "atr_entry", "atr_seed_close",
                      "sl_rule", "next_stop", "next_rule", "hi_since", "cost_per_lot", "shadow"):
                self.assertIn(k, t)
                self.assertIsNone(t[k])
            st.set_exit_state("P1", 101.0, "SL_LADDER_L1", 103.0, "SL_LADDER_L2", 110.0)
            st.db.execute("UPDATE trades SET shadow = ? WHERE id = 'P1'", ('{"atr": {"net_pnl": 1.0}}',))
            t = st.trade("P1")
            self.assertEqual((t["stop_premium"], t["sl_rule"], t["next_stop"], t["next_rule"], t["hi_since"]),
                             (101.0, "SL_LADDER_L1", 103.0, "SL_LADDER_L2", 110.0))
            self.assertEqual(t["shadow"], {"atr": {"net_pnl": 1.0}})       # parsed
            st.db.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
