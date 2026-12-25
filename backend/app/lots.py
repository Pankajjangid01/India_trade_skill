"""How many lots a signal gets. The user sets the maximum (account.max_lots_per_trade, 1..3); the bot decides each
time, between 1 and that maximum, and never simply takes the maximum:

  risk      lots = the max loss per trade (risk_per_trade_pct of the CURRENT balance) / this trade's real loss per
            lot at its stop (premium risk + round-trip charges). A wide stop or an expensive premium buys fewer lots.
  capital   at most max_capital_per_trade_pct of the balance in premium, and never more than the free cash
            (balance - the premium already in open trades).
  defence   1 lot after 2 losses in a row today, or once half the daily loss limit is used; one lot fewer while the
            balance is under 95 % of the starting capital.

The balance: account.capital_inr + the net P&L of every closed paper trade. So profits raise the risk budget and
losses shrink it: the account is managed, not a fixed number.

Why not more lots on a "strong" trend: on the one-year Angel One replay (2026-01-09..12-24, 271 trades of SMART /
ORB / LORENTZIAN, decisions at signal time) sizing up on the 15-minute trend or ADX gave less net for the same
drawdown (net / max drawdown 1.4-1.8) than this risk-based sizing (2.5: 52 trades at 1 lot, 100 at 2, 119 at 3).
account.lot_mode "fixed" asks for the maximum every time (the risk and cash limits still apply).
"""

HARD_MAX = 3                      # in-budget's HARD_MAX_LOTS: the absolute cap per trade
DRAWDOWN_PCT = 95.0               # balance under this % of the starting capital: one lot fewer


def user_max(cfg):
    v = (cfg.get("account") or {}).get("max_lots_per_trade")
    return HARD_MAX if v is None else max(1, min(int(v), HARD_MAX))


def mode(cfg):
    return (cfg.get("account") or {}).get("lot_mode") or "auto"


def balance(capital, realized, open_cost):
    """{"capital", "realized", "balance", "open_cost", "free_cash"} in rupees."""
    capital, realized, open_cost = float(capital or 0), float(realized or 0), float(open_cost or 0)
    bal = capital + realized
    return {"capital": round(capital, 2), "realized": round(realized, 2), "balance": round(bal, 2),
            "open_cost": round(open_cost, 2), "free_cash": round(bal - open_cost, 2)}


def decide(ctx, direction, cfg, losses_in_a_row=0, realized_today=0.0, bal=None):
    """(the most lots this signal may take before the money limits, [reasons]). The money limits (money_cap here,
    in-budget's size() live) then size it on the risk and the balance."""
    top = user_max(cfg)
    if mode(cfg) == "fixed":
        return top, ["fixed lot mode: the maximum %d" % top]
    n, why = top, ["risk-based: up to your maximum of %d, sized on this trade's stop and the balance" % top]
    acct = cfg.get("account") or {}
    capital = float(acct.get("capital_inr") or 0)
    limit = capital * float(acct.get("max_daily_loss_pct") or 0) / 100
    if losses_in_a_row >= 2:
        n = 1
        why.append("%d losses in a row today: 1 lot" % losses_in_a_row)
    elif limit > 0 and realized_today <= -limit / 2:
        n = 1
        why.append("half the daily loss limit used (Rs %.0f): 1 lot" % -realized_today)
    if bal is not None and capital > 0 and bal < capital * DRAWDOWN_PCT / 100 and n > 1:
        n -= 1
        why.append("balance Rs %.0f is under %g %% of the capital: one lot fewer" % (bal, DRAWDOWN_PCT))
    return max(1, min(n, top)), why


def money_cap(entry, stop, lot, charges_per_lot, cfg, bal, free_cash):
    """The most lots the money allows on the balance: max loss per trade (risk_per_trade_pct, premium risk + charges),
    the capital cap (max_capital_per_trade_pct) and the free cash. ([(limit, lots)], lots)."""
    acct = cfg.get("account") or {}
    risk_lot = max(0.0, (float(entry) - float(stop)) * lot) + float(charges_per_lot or 0)
    cost_lot = float(entry) * lot
    lim = []
    if acct.get("risk_per_trade_pct") and risk_lot > 0:
        lim.append(("max loss", int(bal * float(acct["risk_per_trade_pct"]) / 100 // risk_lot)))
    if acct.get("max_capital_per_trade_pct") and cost_lot > 0:
        lim.append(("capital cap", int(bal * float(acct["max_capital_per_trade_pct"]) / 100 // cost_lot)))
    if cost_lot > 0:
        lim.append(("free cash", int(max(free_cash, 0) // cost_lot)))
    return lim, min([x[1] for x in lim] or [HARD_MAX])
