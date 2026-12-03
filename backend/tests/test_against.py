"""Tests for strategies.against_flags: each strategy's opposite condition (exits.run's TREND_EXIT), both directions,
the missing-data cases, and that the entry signals are unchanged.

All data is synthetic (controlled test data): no network, no broker.
"""

import unittest

from app import strategies as S

DAY = "2026-11-26"


def series(start, closes, spread=6.0):
    """Bars every 5 minutes from `start`, each opening at the previous close."""
    out, t, prev = [], int(start[:2]) * 60 + int(start[3:]), closes[0]
    for c in closes:
        out.append({"start_ist": "%02d:%02d" % divmod(t, 60), "open": prev, "high": max(prev, c) + spread / 2,
                    "low": min(prev, c) - spread / 2, "close": c})
        prev, t = c, t + 5
    return out


PREV = series("09:15", [24800.0 + i * 3 for i in range(75)])                     # yesterday: steady uptrend
TODAY = series("09:15", [25030.0 + i * 8 for i in range(10)] + [25088.0, 25074.0, 25070.0, 25085.0, 25093.0]
               + [25080.0 - i * 15 for i in range(15)])                           # up, then down from 10:30
TIMES = [b["start_ist"] for b in TODAY]


def flags(strategy, direction, **kw):
    return S.against_flags(strategy, direction, kw.pop("cfg", {}), "NIFTY", DAY, kw.pop("prev", PREV),
                           kw.pop("bars", TODAY), **kw)


def true_from(times, first):
    return {t: t >= first for t in times}


class AgainstTest(unittest.TestCase):
    def test_orb_close_back_inside_the_range(self):
        rng = S.opening_range(TODAY)                                  # 25027-25049 from the 09:15-09:25 bars
        bull, bear = flags("ORB", "bullish"), flags("ORB", "bearish")
        self.assertEqual(list(bull), TIMES)
        for b in TODAY:
            t, c = b["start_ist"], b["close"]
            self.assertEqual(bull[t], t >= "09:30" and c <= rng["high"], t)
            self.assertEqual(bear[t], t >= "09:30" and c >= rng["low"], t)
        self.assertEqual(bull, true_from(TIMES, "10:45"))             # 25050 > 25049 at 10:40, 25035 at 10:45
        self.assertEqual(bear, {t: "09:30" <= t < "10:50" for t in TIMES})
        self.assertFalse(any(flags("ORB", "bullish", bars=TODAY[:2]).values()))     # incomplete range
        self.assertFalse(any(flags("ORB", "bearish", bars=TODAY[:2] + TODAY[3:8]).values()))  # 09:25 bar missing

    def test_ema_trend_turns_against(self):
        self.assertEqual(flags("EMA_PULLBACK", "bullish"), true_from(TIMES, "10:55"))
        self.assertEqual(flags("EMA_PULLBACK", "bearish"), {t: t < "10:45" for t in TIMES})
        self.assertEqual(flags("EMA_ORB", "bullish"), flags("EMA_PULLBACK", "bullish"))     # same defaults
        slow = flags("EMA_ORB", "bullish", cfg={"strategies": {"EMA_ORB": {"fast": 21, "slow": 50}}})
        self.assertNotEqual(slow, flags("EMA_ORB", "bullish"))                              # its own settings
        none = flags("EMA_PULLBACK", "bullish", prev=None)
        self.assertEqual((list(none), any(none.values())), (TIMES, False))

    def test_oi_pcr_falling_or_rising_beyond_its_threshold(self):
        bars = series("09:25", [25000.0 + i for i in range(6)])                       # 09:25..09:50
        oi = {"09:25": {"pcr": 1.0}, "09:30": {"pcr": 0.8}, "09:35": {"pcr": 0.82}, "09:45": {"pcr": 0.7},
              "09:50": {"pcr": None}}
        self.assertEqual(flags("OI_PCR", "bullish", bars=bars, oi=oi),
                         {"09:25": False, "09:30": True, "09:35": False, "09:40": False, "09:45": True,
                          "09:50": False})                                          # 09:45 vs 09:35's record
        oi = {"09:25": {"pcr": 1.0}, "09:30": {"pcr": 1.2}, "09:35": {"pcr": 1.15}, "09:40": {"pcr": 1.3},
              "09:45": {"pcr": 1.05}, "09:50": {"pcr": 1.12}}
        self.assertEqual(flags("OI_PCR", "bearish", bars=bars, oi=oi),
                         {"09:25": False, "09:30": True, "09:35": False, "09:40": True, "09:45": False,
                          "09:50": True})
        self.assertFalse(flags("OI_PCR", "bullish", bars=bars, oi=oi)["09:45"])        # 1.05: not under 0.85
        none = flags("OI_PCR", "bullish", bars=bars, oi=None)
        self.assertEqual((len(none), any(none.values())), (6, False))

    def test_lorentzian_prediction_and_kernel_against(self):
        nan = float("nan")
        bars = series("09:15", [25000.0 + i for i in range(6)])

        def rec(d, t, p, k):
            return {"date": d, "start_ist": t, "prediction": p, "kernel": 1.0, "kernel_dir": k}
        lc = [rec("2026-11-25", "15:25", -4.0, "bearish"),
              rec(DAY, "09:15", -2.0, "bearish"), rec(DAY, "09:20", -2.0, "bullish"), rec(DAY, "09:25", 3.0, "bullish"),
              rec(DAY, "09:30", nan, "bearish"), rec(DAY, "09:35", None, "bullish"), rec(DAY, "09:40", -1.0, None)]
        self.assertEqual(flags("LORENTZIAN", "bullish", bars=bars, lc=lc),
                         {"09:15": True, "09:20": False, "09:25": False, "09:30": False, "09:35": False,
                          "09:40": False})                                     # yesterday's record: no key
        self.assertEqual(flags("LORENTZIAN", "bearish", bars=bars, lc=lc),
                         {"09:15": False, "09:20": False, "09:25": True, "09:30": False, "09:35": False,
                          "09:40": False})
        none = flags("LORENTZIAN", "bearish", bars=bars, lc=None)
        self.assertEqual((len(none), any(none.values())), (6, False))

    def test_lorentzian_kernel_settings_as_the_pine(self):
        bars = series("09:15", [25000.0, 25001.0])
        lc = [{"date": DAY, "start_ist": "09:15", "prediction": -3.0, "kernel": 10.0, "kernel2": 9.5,
               "kernel_dir": "bullish"},                                 # rising kernel, smoothed line under it
              {"date": DAY, "start_ist": "09:20", "prediction": -3.0, "kernel": 10.0, "kernel2": None,
               "kernel_dir": "bearish"}]
        cfg = lambda **kw: {"strategies": {"LORENTZIAN": kw}}
        self.assertEqual(flags("LORENTZIAN", "bullish", bars=bars, lc=lc), {"09:15": False, "09:20": True})
        self.assertEqual(flags("LORENTZIAN", "bullish", bars=bars, lc=lc, cfg=cfg(kernel_smoothing=True)),
                         {"09:15": True, "09:20": False})                 # kernel2 <= kernel; no kernel2: False
        self.assertEqual(flags("LORENTZIAN", "bullish", bars=bars, lc=lc, cfg=cfg(use_kernel_filter=False)),
                         {"09:15": True, "09:20": True})                  # the prediction alone

    def test_unknown_strategy(self):
        self.assertEqual(flags("NOPE", "bullish"), {})

    def test_entry_signals_unchanged(self):
        orb = S.orb_signals("NIFTY", DAY, TODAY, S.strategy_cfg({}, "ORB"))
        self.assertEqual([(s["id"], s["stop_underlying"], s["target_underlying"]) for s in orb],
                         [("2026-11-26:ORB:NIFTY:09:30:bullish", 25038.0, 25086.0),
                          ("2026-11-26:ORB:NIFTY:10:50:bearish", 25038.0, 24984.0)])
        ema = S.ema_pullback_signals("NIFTY", DAY, PREV, TODAY, S.strategy_cfg({}, "EMA_PULLBACK"))
        self.assertEqual([(s["id"], s["stop_underlying"], s["target_underlying"]) for s in ema],
                         [("2026-11-26:EMA_PULLBACK:NIFTY:10:20:bullish", 25067.0, 25121.0)])


if __name__ == "__main__":
    unittest.main()
