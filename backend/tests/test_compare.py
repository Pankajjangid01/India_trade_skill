"""app/compare.py: one trade replayed under exit mode "fixed" and "atr" on synthetic minute bars.
Run from backend/:  python -m unittest tests.test_compare -v"""

import datetime
import unittest

from app import compare as K
from app import exits as X
from app import paper

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
CH = {"brokerage_per_order_inr": 30, "stt_option_sell_pct": 0.15, "exchange_txn_pct": {"NFO": 0.03553, "BFO": 0.0325},
      "sebi_per_crore_inr": 10, "stamp_option_buy_pct": 0.003, "gst_pct": 18}       # skillpack charges.example.json
TRADE = {"id": "T1", "date": "2026-12-01", "entry_time": "2026-12-01T10:00:10+05:30", "entry_price": 100.0,
         "direction": "bullish", "order_qtys": [130], "segment": "NFO", "entry_underlying": 26000.0,
         "stop_underlying": 25900.0, "target_underlying": 26100.0, "no_progress_bars": 6}
PLAN = {"premium_stop": 70.0, "target_premium": 160.0}


def ms(hm):
    h, m = divmod(hm, 60)
    return int(datetime.datetime(2026, 12, 1, h, m, tzinfo=IST).timestamp() * 1000)


def bars(rows, start=600):
    """1-minute bars from 10:00 (minute 600): rows of (open, high, low, close)."""
    return [[ms(start + i), o, h, l, c] for i, (o, h, l, c) in enumerate(rows)]


def flat(n, px=100.0, start=600):
    return bars([(px, px, px, px)] * n, start)


def fixed(prem, idx=None, idx5=(), flat_by="15:10", spread=None, cfg=None):
    return K.replay_fixed(TRADE, PLAN, prem, idx if idx is not None else flat(400, 26000.0), list(idx5), cfg or {},
                          0.05, flat_by, spread, CH, delta=0.5)


class Fixed(unittest.TestCase):
    def test_premium_stop_fills_at_the_stop_and_the_entry_minute_is_skipped(self):
        prem = bars([(100, 100, 50, 60), (100, 101, 99, 100), (95, 96, 60, 65)])       # 10:00 is the entry minute
        r = fixed(prem)
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", 70.0, "SL_PREMIUM"))

    def test_premium_target(self):
        r = fixed(bars([(100, 100, 100, 100), (100, 120, 99, 118), (118, 165, 117, 150)]))
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", 160.0, "TARGET_PREMIUM"))

    def test_index_stop_fills_by_delta_from_the_option_open(self):
        idx = flat(2, 26000.0) + bars([(25920, 25925, 25890, 25895)], 602)
        r = fixed(bars([(100, 100, 100, 100), (100, 100, 100, 100), (95, 96, 75, 80)]), idx)
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", 85.0, "SL_UNDERLYING"))

    def test_index_target(self):
        idx = flat(2, 26000.0) + bars([(26080, 26110, 26070, 26105)], 602)
        r = fixed(bars([(100, 100, 100, 100), (100, 100, 100, 100), (110, 125, 108, 120)]), idx)
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", 120.0, "TARGET_UNDERLYING"))

    def test_stop_before_target_inside_one_minute(self):
        r = fixed(bars([(100, 100, 100, 100), (100, 165, 65, 100)]))
        self.assertEqual(r["exit_reason"], "SL_PREMIUM")

    def test_plus_half_r_halves_the_risk_from_the_next_minute(self):
        # 10:01 reaches 116 (+0.53R) and dips to 84 in the same minute: the old stop 70 holds; 10:02 exits at 85
        r = fixed(bars([(100, 100, 100, 100), (100, 116, 84, 100), (100, 101, 84, 90)]))
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", 85.0, "SL_PROTECT"))

    def test_plus_one_r_moves_the_stop_to_break_even(self):
        be = K.breakeven(100.0, [130], "NFO", None, 0.05, CH)
        self.assertTrue(100 < be < 101.5)
        r = fixed(bars([(100, 100, 100, 100), (100, 131, 99, 125), (125, 126, 95, 96)]))
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:02", be, "PROTECT"))
        self.assertAlmostEqual(r["net_pnl"], 0, delta=0.05 * 130)

    def test_no_progress_at_the_close_of_the_sixth_index_bar(self):
        idx5 = [{"start_ist": "%02d:%02d" % divmod(600 + 5 * i, 60), "open": 26000, "high": 26010, "low": 25990,
                 "close": 25995} for i in range(6)]
        r = fixed(bars([(100, 100, 100, 100 + i / 10) for i in range(60)]), idx5=idx5)
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:30", 102.9, "NO_PROGRESS"))

    def test_time_exit_at_the_close_of_the_bar_ending_at_flat_by_less_half_the_spread(self):
        r = fixed(bars([(100, 101, 99, 100 + i) for i in range(40)]), flat_by="10:20", spread=1.0)
        self.assertEqual((r["exit_time"], r["exit_reason"]), ("10:20", "TIME_EXIT"))
        self.assertEqual(r["exit_price"], paper.estimated_bid(119, 1.0, 0.05))              # the 10:19 bar's close
        g, c, n = paper.pnl(100.0, r["exit_price"], [130], "NFO", CH)
        self.assertEqual((r["gross_pnl"], r["charges"], r["net_pnl"]), (round(g, 2), round(c, 2), round(n, 2)))

    def test_protect_defaults_match_the_engine(self):
        from app import engine
        self.assertEqual(K.PROTECT, engine.PROTECT_DEFAULTS)


def expand(candles, start=600):
    """5-minute candles (high, low, close) as 1-minute bars: the high and low in the first minute, then the close."""
    rows, prev = [], 100.0
    for h, l, c in candles:
        rows += [(prev, h, l, c)] + [(c, c, c, c)] * 4
        prev = c
    return bars(rows, start)


def atr(prem, against=None, flat_by="15:10", **kw):
    s = dict(X.DEFAULTS, **kw)
    return K.replay_atr(TRADE, {"atr": 8.0, "close": 100.0}, prem, against, s, 65, 120.0, 0.05, flat_by, 30, None, CH)


class Atr(unittest.TestCase):
    RUN = [(108, 99, 106), (114, 105, 112), (120, 111, 118), (126, 117, 124), (130, 121, 128), (129, 109, 111),
           (112, 104, 108)]

    def test_agrees_with_exits_run_on_the_5_minute_candles(self):
        for kw in ({}, {"ladder_on": False}):
            r = atr(expand(self.RUN), emergency_on=False, **kw)
            cs = [{"start_ist": "%02d:%02d" % divmod(600 + 5 * i, 60), "high": h, "low": l, "close": c}
                  for i, (h, l, c) in enumerate(self.RUN)]
            x = X.run(100.0, {"atr": 8.0, "close": 100.0}, cs, [], dict(X.DEFAULTS, emergency_on=False, **kw), 65,
                      120.0)
            self.assertIsNotNone(x["exit"])
            self.assertEqual((r["exit_reason"], r["exit_price"], r["initial_stop"], r["initial_rule"]),
                             (x["exit"]["reason"], x["exit"]["close"], x["initial_stop"], x["initial_rule"]))
            self.assertEqual(r["exit_time"], "%02d:%02d" % divmod(600 + 5 * x["exit"]["i"] + 5, 60))

    def test_emergency_gap_fills_at_the_open(self):
        rows = [(100, 101, 99, 100)] * 3 + [(65, 66, 60, 62)] + [(62, 62, 62, 62)] * 10
        r = atr(bars(rows))
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:03", 65.0, "SL_EMERGENCY"))

    def test_emergency_inside_a_bar_fills_at_the_level_before_the_candle_close(self):
        rows = [(100, 101, 99, 100)] * 3 + [(80, 81, 60, 62)] + [(62, 62, 62, 62)] * 10
        r = atr(bars(rows))
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:03", 70.0, "SL_EMERGENCY"))
        self.assertEqual(atr(bars(rows), emergency_on=False)["exit_reason"], "SL_INITIAL")    # 100 - 2 x 8 = 84

    def test_trend_exit_from_the_against_flags(self):
        r = atr(flat(60), {"10:10": True, "10:15": True})
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:20", 100.0, "TREND_EXIT"))
        self.assertEqual(atr(flat(60), {"10:10": True, "10:15": True}, trend_exit_on=False)["exit_reason"],
                         "END_OF_DATA")                                       # the bars end at 10:59

    def test_time_exit_at_flat_by(self):
        r = atr(bars([(100, 101, 99, 100 + i / 10) for i in range(40)]), flat_by="10:20")
        self.assertEqual((r["exit_time"], r["exit_price"], r["exit_reason"]), ("10:20", 101.9, "TIME_EXIT"))

    def test_the_seed_is_the_last_candle_closed_by_the_entry(self):
        c5 = [[ms(585 + 5 * i), 0, 100 + i, 98 - i, 99] for i in range(4)]                # 09:45 .. 10:00
        got = K.atr_seed(c5, TRADE["entry_time"], 14)                                       # 10:00:10: up to 09:55
        self.assertEqual(got, {"atr": X.atr([{"high": b[2], "low": b[3], "close": b[4]} for b in c5[:3]], 14),
                               "close": 99})


if __name__ == "__main__":
    unittest.main()
