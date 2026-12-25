"""app/lots.py: the bot's lot decision and the account balance."""
import unittest

from app import lots

CFG = {"account": {"capital_inr": 500000, "max_daily_loss_pct": 2, "risk_per_trade_pct": 1,
                   "max_capital_per_trade_pct": 30, "max_lots_per_trade": 3}}


class Decide(unittest.TestCase):
    def test_risk_based_up_to_the_max(self):
        self.assertEqual(lots.decide(None, "bullish", CFG)[0], 3)
        two = {"account": dict(CFG["account"], max_lots_per_trade=2)}
        self.assertEqual(lots.decide(None, "bullish", two)[0], 2)
        self.assertEqual(lots.user_max({"account": {"max_lots_per_trade": 9}}), 3)
        fixed = {"account": dict(CFG["account"], lot_mode="fixed")}
        self.assertEqual(lots.decide(None, "bullish", fixed, losses_in_a_row=5)[0], 3)

    def test_losses_and_drawdown_cut(self):
        self.assertEqual(lots.decide(None, "bullish", CFG, losses_in_a_row=2)[0], 1)
        self.assertEqual(lots.decide(None, "bullish", CFG, realized_today=-5000)[0], 1)      # half of 10,000
        self.assertEqual(lots.decide(None, "bullish", CFG, realized_today=-4000)[0], 3)
        self.assertEqual(lots.decide(None, "bullish", CFG, bal=470000)[0], 2)                # under 95 %

    def test_balance_and_money_cap(self):
        b = lots.balance(500000, -2500, 10000)
        self.assertEqual((b["balance"], b["free_cash"]), (497500.0, 487500.0))
        # 100 -> 70 on 65 units: 1,950 + 60 charges a lot; 1 % of 4,00,000 = 4,000 -> 1 lot
        lim, cap = lots.money_cap(100, 70, 65, 60, CFG, 400000, 400000)
        self.assertEqual(cap, 1)
        lim, cap = lots.money_cap(100, 70, 65, 60, CFG, 500000, 6600)                 # cash for 1 lot only
        self.assertEqual((dict(lim)["free cash"], cap), (1, 1))


if __name__ == "__main__":
    unittest.main()
