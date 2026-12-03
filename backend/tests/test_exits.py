"""app/exits.py: the ATR / ladder exit state machine (LC_RVOL_Pro.pine). Synthetic candles only.
Run from backend/:  python -m unittest tests.test_exits -v"""

import unittest

from app import exits as X


def C(high, low, close, start="10:00"):
    return {"start_ist": start, "high": high, "low": low, "close": close}


def S(**kw):
    return dict(X.DEFAULTS, **kw)


class InitialStop(unittest.TestCase):
    def test_the_owner_example_entry_110_atr_7_5_gives_95(self):
        self.assertEqual(X.initial_stop(110, 7.5, S()), (95.0, "SL_INITIAL"))

    def test_the_max_risk_cap_wins_when_2_atr_is_wider_than_20_pct(self):
        self.assertEqual(X.initial_stop(110, 15, S()), (88.0, "SL_MAX_RISK"))
        self.assertEqual(X.initial_stop(110, 15, S(max_risk_on=False)), (80.0, "SL_INITIAL"))

    def test_no_atr_falls_back_to_the_cap(self):
        self.assertEqual(X.initial_stop(110, None, S()), (88.0, "SL_MAX_RISK"))

    def test_emergency_backstop_is_30_pct_under_the_entry(self):
        self.assertEqual(X.emergency_stop(110, 30), 77.0)


class Atr(unittest.TestCase):
    def test_wilder_rma_seeded_with_the_mean_of_the_first_n(self):
        cs = [C(2, 0, 1), C(5, 1, 3), C(9, 3, 5), C(13, 5, 9)]          # true ranges 2, 4, 6, 8
        self.assertAlmostEqual(X.atr(cs, 3), (4 * 2 + 8) / 3)
        self.assertAlmostEqual(X.atr(cs[:2], 3), 3.0)                    # fewer than n: their mean
        self.assertIsNone(X.atr([], 3))


class Trail(unittest.TestCase):
    RUN = [C(118, 110, 116), C(124, 116, 122), C(130, 122, 128), C(136, 128, 134), C(140, 132, 138)]  # TR 8 each

    def test_the_owner_example_run_to_140_with_atr_8_trails_at_120(self):
        r = X.run(110, {"atr": 8, "close": 110}, self.RUN, [], S(ladder_on=False), lot=65)
        self.assertEqual((r["stop"], r["rule"], r["exit"]), (120.0, "SL_ATR_TRAIL", None))
        self.assertEqual(r["initial_stop"], 94.0)                         # 110 - 2 x 8
        self.assertEqual(r["locked_per_lot"], 650.0)                      # (120 - 110) x 65

    def test_a_wick_under_the_stop_is_not_an_exit_and_the_stop_never_drops(self):
        cs = self.RUN + [C(139, 119, 121, "10:25"), C(122, 115, 118, "10:30")]
        r = X.run(110, {"atr": 8, "close": 110}, cs[:6], [], S(ladder_on=False), lot=65)
        self.assertIsNone(r["exit"])                                      # low 119 < 120, close 121: holds
        self.assertEqual(r["stop"], 120.0)                                # ATR rose to 8.86: 117.86 is not used
        r = X.run(110, {"atr": 8, "close": 110}, cs, [], S(ladder_on=False), lot=65)
        self.assertEqual(r["exit"], {"i": 6, "start_ist": "10:30", "reason": "SL_ATR_TRAIL", "stop": 120.0,
                                     "close": 118})

    def test_without_a_seed_the_atr_builds_from_the_trade_candles(self):
        s = S(ladder_on=False)
        up = [C(105 + 5 * i, 100 + 5 * i, 105 + 5 * i, "%02d:%02d" % divmod(600 + 5 * i, 60)) for i in range(12)]
        self.assertEqual(X.run(100, {"atr": None, "close": None}, up[:1], [], s, 65)["atr"], 5.0)   # its range
        r = X.run(100, {"atr": None, "close": None}, up + [C(160, 120, 125, "11:00")], [], s, 65)
        self.assertEqual(r["initial_rule"], "SL_MAX_RISK")                # 80: no ATR at the entry
        self.assertEqual((r["exit"]["reason"], r["exit"]["stop"]), ("SL_ATR_TRAIL", 147.5))     # 160 - 2.5 x 5

    def test_the_initial_stop_exits_on_a_close_below_it(self):
        r = X.run(110, {"atr": 7.5, "close": 110}, [C(111, 100, 104), C(105, 90, 94.5)], [], S(), lot=65)
        self.assertEqual((r["exit"]["i"], r["exit"]["reason"]), (1, "SL_INITIAL"))


class Trend(unittest.TestCase):
    FLAT = [C(101, 99, 100, "%02d:%02d" % divmod(600 + 5 * i, 60)) for i in range(8)]   # trail stays at 96

    def go(self, against):
        return X.run(100, {"atr": 2, "close": 100}, self.FLAT, against, S(ladder_on=False), lot=65)["exit"]

    def test_two_opposite_bars_after_the_minimum_hold_exit(self):
        self.assertEqual(self.go([False, False, True, True]), {"i": 3, "start_ist": "10:15", "reason": "TREND_EXIT",
                                                                "stop": 96.0, "close": 100})

    def test_opposite_bars_inside_the_minimum_hold_do_not_exit_and_a_normal_bar_resets_the_count(self):
        self.assertIsNone(self.go([True, True, False, True, False, True, False]))

    def test_the_count_carries_from_inside_the_hold(self):
        self.assertEqual(self.go([True, True, True, True])["i"], 3)

    def test_trend_exit_can_be_turned_off(self):
        r = X.run(100, {"atr": 2, "close": 100}, self.FLAT, [True] * 8, S(ladder_on=False, trend_exit_on=False), 65)
        self.assertIsNone(r["exit"])


class Ladder(unittest.TestCase):
    def test_levels_and_the_steps_past_the_table(self):
        s = S()
        self.assertEqual(X.ladder_lock(499, s), (0, None))
        self.assertEqual(X.ladder_lock(500, s), (1, 0))
        self.assertEqual(X.ladder_lock(1000, s), (2, 600))
        self.assertEqual(X.ladder_lock(2499, s), (4, 1400))
        self.assertEqual(X.ladder_lock(2500, s), (5, 1800))
        self.assertEqual(X.ladder_lock(3100, s), (6, 2200))

    def test_a_spike_locks_600_a_lot_from_the_next_candle(self):
        s = S(trail_mult=100, ladder_on=True, breakeven_on=False)      # the ATR trail out of the way
        cs = [C(115.4, 100, 101), C(110, 109.3, 109.3), C(109.5, 108, 109.2)]
        r = X.run(100, {"atr": 2, "close": 100}, cs[:1], [], s, lot=65)
        self.assertEqual((r["stop"], r["next_stop"], r["next_rule"]), (96.0, 109.25, "SL_LADDER_L2"))
        self.assertIsNone(r["exit"])                                      # closed at 101: not yet the ladder's
        r = X.run(100, {"atr": 2, "close": 100}, cs, [], s, lot=65)
        self.assertEqual((r["exit"]["i"], r["exit"]["reason"], r["exit"]["stop"]), (2, "SL_LADDER_L2", 109.25))

    def test_level_1_is_the_entry_plus_the_cost(self):
        s = S(trail_mult=100, ladder_on=True, breakeven_on=False)      # the ladder alone
        r = X.run(100, {"atr": 2, "close": 100}, [C(107.7, 100, 105), C(106, 103, 104)], [], s, lot=65, cost=130)
        self.assertEqual((r["stop"], r["rule"]), (102.0, "SL_LADDER_L1"))

    def test_break_even_at_1r_when_turned_on(self):
        s = S(trail_mult=100, ladder_on=False, breakeven_on=True)
        r = X.run(100, {"atr": 2, "close": 100}, [C(104, 100, 103), C(103, 99, 99.9)], [], s, lot=65)
        self.assertEqual((r["exit"]["reason"], r["exit"]["stop"]), ("SL_BREAKEVEN", 100.0))
        r = X.run(100, {"atr": 2, "close": 100}, [C(104, 100, 103), C(103, 99, 99.9)], [], dict(s, breakeven_on=False), 65)
        self.assertIsNone(r["exit"])


class SettingsAndCooldown(unittest.TestCase):
    def test_shared_then_per_strategy_and_unknown_keys_ignored(self):
        cfg = {"exits": {"trail_mult": 3.0, "per_strategy": {"ORB": {"trail_mult": 2.0, "bogus": 1}}}}
        self.assertEqual(X.settings(cfg, "ORB")["trail_mult"], 2.0)
        self.assertEqual(X.settings(cfg, "EMA_PULLBACK")["trail_mult"], 3.0)
        self.assertNotIn("bogus", X.settings(cfg, "ORB"))
        d = X.settings({})
        self.assertEqual((d["mode"], d["ladder_on"], d["breakeven_on"]), ("atr", False, True))   # the owner's pick

    def test_three_bars_after_the_exit_bar(self):
        self.assertFalse(X.cooled("10:20:03", "10:25", 3))               # exit after the 10:15 bar closed
        self.assertTrue(X.cooled("10:20:03", "10:30", 3))
        self.assertTrue(X.cooled("10:22", "10:30", 3))                   # an intra-bar exit: same bar
        self.assertTrue(X.cooled("10:20:03", "10:20", 0))

    def test_labels(self):
        self.assertEqual(X.label("SL_LADDER_L3"), "SL ladder L3")
        self.assertEqual(X.label("SL_ATR_TRAIL"), "SL ATR trail")
        self.assertEqual(X.label("TIME_EXIT"), "TIME_EXIT")


if __name__ == "__main__":
    unittest.main()
