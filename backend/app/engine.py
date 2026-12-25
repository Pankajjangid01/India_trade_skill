"""The trading engine: one background thread that runs the trading day by itself.

Every CYCLE_SEC seconds, on trading days:
  09:00-15:45  log in once per IST day (smart.Session: reuse, token refresh, re-login),
               keep the skill pack's live feed (in-common/feed.py, the only WebSocket)
               running and restart it with backoff if it dies, subscribe the indices and
               every open trade's option, read prices from the feed's tick store
               (REST quote fallback when a tick is stale), manage open paper trades
               (exit mode "atr": exits.py's ATR / ladder stop on the premium's closed 5-minute
               candles; "fixed": premium/underlying stop and target; both: flat-by time).
  09:15-15:30  on every closed 5-minute bar, run both strategies on each index; record
               every new signal; trade it on paper only if the backend gate passes
               (entry cutoff 14:00 IST, limits, no conflicting position, fresh signal).
Outside those hours it idles. Stop ends the thread and the feed; open trades stay
OPEN in the database and are managed again after Start. It never places a real
order: the skill pack has no order function at all.
"""

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from decimal import Decimal

from app import compare, config, exits, intel, lorentzian, lots as lotsmod, paper, replay, research, skills, timemachine
from app import strategies as strat
from app.sp import FEED_SCRIPT, chain, exitplan, firstrun, risk, size, smart, tm
from app.store import Store

log = logging.getLogger("engine")
CYCLE_SEC = 1             # position checks are local SQLite reads: cheap, and expiry-day premiums move fast
LIVE_TICK_SEC = 15          # an older feed tick is not used for exits: REST quote instead
QUOTE_EVERY_SEC = 5
QUOTE_STALE_SEC = 30        # a REST quote older than this is no price: the calls since have failed
BAR_RETRY_SEC = 10
LC_HISTORY_RETRY_SEC = 300  # LORENTZIAN: a history fetched partly is fetched again after this
FEED_STALE_MS = 60000       # smart.day_bars: a feed this long without a tick has stopped, getCandleData instead
BAR_LATE_SEC = 120          # a bar still missing this long after its close is logged (it is still waited for)
OPENING = "opening the paper trade"
LOGIN_RETRY_SEC = 60
ALERTS_EVERY_SEC = 60
# paper.demo_mode: higher limits for paper trading, so the strategies trade more (never below the user's own; the
# saved settings are not changed). Per-trade risk, i.e. the lot sizing, is not touched.
DEMO_ACCOUNT = {"max_trades_per_day": 30, "max_daily_loss_pct": 10.0, "max_consecutive_losses": 10}
DEMO_STRATEGY_TRADES = 6
# exit.protect_*: profit protection on the option premium (engine.protect). From the 2026-12-01 audit, part 2: on the
# 43 calls of 27 Nov - 1 Dec it beat the fixed stops at 2 lots and at the real lots, and stopped no winner early;
# 64 of 72 neighbouring settings did too. Locking a share of the peak, ATR or swing trails cut more winners than
# they saved on these paths. R = the entry less the initial premium stop.
PROTECT_DEFAULTS = {"protect_enabled": True, "protect_peak": "high", "protect_reduce_at_r": 0.5,
                    "protect_reduce_stop_r": -0.5, "protect_breakeven_at_r": 1.0}
PROBE_RETRY_SEC = 300      # in-setup probe again while quotes or the stream are unconfirmed (pre-open may not tick)
NEEDS = ("quote_options", "stream")   # probe-confirmed features the engine needs: the option pick, the live feed
OPTIONS_NOTE = ("No historical option prices: Angel One's getCandleData serves contracts that still trade, not "
                "expired weeklies, and in-chain's own snapshots (trader/history/chain/) cover too few days. Results "
                "here are index moves in R with option costs estimated in R; they are not option P&L.")
FRESH_WAIT_SEC = 5          # in-risk's stale-data check: wait this long for fresh option and index ticks
DEFAULT_SYMBOLS = ["NIFTY", "SENSEX", "BANKNIFTY"]
SKILL_IO = threading.Lock()  # contextlib.redirect_stdout is process-wide: one in-process skill call at a time



def lot_cfg(cfg, want, bal):
    """cfg for in-budget's size(): the lots the bot wants as the lot cap, the money limits on the current balance."""
    acct = dict(cfg.get("account") or {}, max_lots_per_trade=want)
    if bal and bal > 0:
        acct["capital_inr"] = round(bal, 2)
    return dict(cfg, account=acct)

class EngineError(Exception):
    pass


def hm_to_min(hm):
    return int(hm[:2]) * 60 + int(hm[3:5])


def last_closed_bar(now):
    """Start (HH:MM) of the newest 5-minute bar closed by now, 09:15..15:25, or None before 09:20."""
    m = (now.hour * 60 + now.minute) - 555
    idx = min(m // 5 - 1, 74)          # 74 = the 15:25 bar, the last of the day
    return None if idx < 0 else "%02d:%02d" % divmod(555 + 5 * idx, 60)


def protect_cfg(cfg):
    ex = cfg.get("exit") or {}
    return {k: v if ex.get(k) is None else ex[k] for k, v in PROTECT_DEFAULTS.items()}


def demo_cfg(cfg):
    """cfg with demo mode's limits while paper.demo_mode is on: what paper.gate and in-risk read for a new trade."""
    if not (cfg.get("paper") or {}).get("demo_mode"):
        return cfg
    acct = dict(cfg.get("account") or {})
    for k, v in DEMO_ACCOUNT.items():
        acct[k] = max(type(v)(acct.get(k) or 0), v)
    sts = {}
    for k in strat.STRATEGIES:
        s = strat.strategy_cfg(cfg, k)
        sts[k] = dict(s, max_trades_per_day=max(int(s["max_trades_per_day"]), DEMO_STRATEGY_TRADES))
    return dict(cfg, account=acct, strategies=sts)


def phase(now, cal):
    if not smart.trading_day(now.date(), cal):
        holiday = (cal.get("holidays") or {}).get(now.date().isoformat())
        return "closed", "holiday (%s)" % holiday if holiday else "weekend"
    hm = now.strftime("%H:%M")
    for until, name, why in (("09:00", "closed", "before 09:00 IST"), ("09:15", "pre_open", "pre-open"),
                             ("15:30", "open", "market open"), ("15:45", "post_close", "after the close")):
        if hm < until:
            return name, why
    return "closed", "after 15:45 IST"


class InstanceLock:
    """An OS file lock: one engine per trader folder, released when the process dies."""

    def __init__(self, path):
        self.path, self.fh = path, None

    def acquire(self):
        if self.fh:
            return True
        fh = open(self.path, "a")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self.fh = fh
        return True


class FeedSupervisor:
    """Keeps in-common/feed.py running. feed_status.json younger than 15 s means a feed is alive
    (ours or one started by hand); feed.py itself refuses a second feed per folder."""

    def __init__(self, trader):
        self.trader, self.proc, self.next_try, self.backoff = trader, None, 0.0, 5.0
        self.status_path = os.path.join(trader, "state", "feed_status.json")
        self.log_path = os.path.join(trader, "state", "feed.log")
        self.pid_path = os.path.join(trader, "state", "feed.pid")
        self.caps_path = os.path.join(trader, "state", "capabilities.json")
        self.restarts, self.note = 0, None              # note: why there is no live feed (shown while it is down)

    def status(self):
        try:
            st = smart.read_json(self.status_path, {}) or {}
            self.last = st
        except (OSError, ValueError):   # Windows: the feed is replacing the file this instant; use the last read
            st = getattr(self, "last", {})
        alive = bool(st.get("running")) and time.time() * 1000 - (st.get("updated_ms") or 0) < 15000
        return dict(st, alive=alive, managed=self.proc is not None and self.proc.poll() is None,
                    restarts=self.restarts, note=None if alive else self.note)

    def tail(self):
        """The last line feed.py wrote: why it exited."""
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 2000))
                lines = [x.strip() for x in fh.read().decode("utf-8", "replace").splitlines() if x.strip()]
        except OSError:
            return "no feed.log"
        return lines[-1][:300] if lines else "no output"

    def ensure(self):
        if self.status()["alive"]:
            self.backoff, self.note = 5.0, None
            return
        if self.proc is not None and self.proc.poll() is None:
            return                                          # starting up
        if time.time() < self.next_try:
            return
        # feed.py refuses an unconfirmed stream: no start-and-exit loop meanwhile (the engine runs the probe)
        if not ((smart.read_json(self.caps_path, {}) or {}).get("confirmed") or {}).get("stream"):
            self.note = "not started: the live stream is not confirmed on this account yet (in-setup probe)"
            return
        if self.proc is not None:
            self.restarts += 1
            self.note = "exited (code %s): %s" % (self.proc.returncode, self.tail())
            log.warning("feed %s; restarting, see %s", self.note, self.log_path)
        logf = open(self.log_path, "a", encoding="utf-8")
        logf.write("\n--- feed start %s ---\n" % smart.now_ist().isoformat())
        logf.flush()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # the base interpreter, not a venv launcher stub, so proc.pid is the feed's own pid (feed.py is stdlib only)
        python = getattr(sys, "_base_executable", None) or sys.executable
        self.proc = subprocess.Popen([python, FEED_SCRIPT, "run", "--trader", self.trader],
                                     cwd=str(config.BACKEND_DIR), stdout=logf, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, creationflags=flags)
        logf.close()
        with open(self.pid_path, "w") as fh:
            fh.write(str(self.proc.pid))
        log.info("feed started (pid %s)", self.proc.pid)
        self.next_try = time.time() + self.backoff
        self.backoff = min(self.backoff * 2, 60.0)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log.info("feed stopped")
        elif self.proc is None:
            # a feed this engine started before a crash: feed_status still names our pid
            st = self.status()
            mine = (smart.read_json(self.pid_path) if os.path.exists(self.pid_path) else None)
            if st["alive"] and mine and st.get("pid") == mine:
                try:
                    os.kill(int(mine), 15)
                    log.info("stopped the feed left by an earlier backend (pid %s)", mine)
                except OSError as ex:
                    log.warning("could not stop feed pid %s: %s", mine, ex)
        self.proc, self.note = None, None


class Engine:
    def __init__(self, trader=config.TRADER_DIR):
        self.trader = trader
        firstrun.ensure(firstrun.trader_paths(trader))      # folders + config/calendar/charges templates
        self.p = smart.trader_paths(trader)
        self.store = Store(os.path.join(self.p["state"], "paper.sqlite"))
        self.instance = InstanceLock(os.path.join(self.p["state"], "engine.lock"))
        self.feed = FeedSupervisor(trader)
        self.thread, self.stop_event, self.op = None, threading.Event(), threading.RLock()
        self.listeners = []
        self.client, self.client_day, self.next_login = None, None, 0.0
        self.day, self.facts, self.prev_bars, self.prev_close = None, {}, {}, {}
        self.market, self.last_eval, self.next_eval, self.next_quote, self.quote_cache = {}, {}, {}, {}, {}
        self.subscribed = None
        self.tm_window, self.tm_cache, self.master_rows, self.bars = None, {}, None, {}
        self.oi = {}                                    # OI_PCR: {symbol: {bar: oi_record}} for today
        self.lc, self.lc_job, self.lc_partial = {}, None, {}                 # LORENTZIAN: {symbol: today's model and view}, the backtest
        self.waited = set()                             # (day, symbol, what, bar) logged as late (once)
        self.next_probe, self.signal_base, self.paths_day, self.protect_min = 0.0, {}, None, {}   # signal_base: {trade: (entry, stop, spread)}
        self.background, self.news_day, self.next_alerts = skills.Background(), None, 0.0        # in-timemachine: the rolling window store, verdicts by day
        self.against, self.atr_seen = {}, {}            # exit mode "atr": {trade: {bar: opposite}}, {trade: last run}
        self.exit_cfg = {}                              # {trade: the exits.settings it entered with}
        # app/intel.py: {symbol: context view}, the minute last decided, the inputs fetched once a day,
        # the best index price of each open trade since entry (the points lock)
        self.intel, self.intel_ctx, self.intel_min, self.intel_in, self.und_best = {}, {}, {}, {}, {}
        self.rs_peak, self.rs_charges = {}, None             # the rupee profit lock: {trade id: best net a lot}
        self.intel_lc = {}                              # {symbol: LORENTZIAN's records today}
        self.hist_rows = (None, None)                   # (day, master rows) for Replay / the Accuracy Lab
        self.replay, self.lab = replay.Player(self), replay.Lab(self)
        self.status = {"phase": None, "phase_reason": None, "last_cycle_ist": None, "last_error": None,
                       "errors": 0, "started_at": None, "cycles": 0}
        self.angel = {"logged_in": False, "session_date": None, "last_ok_ist": None, "last_error": None}

    # ------------------------------------------------------------ lifecycle
    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive() and not self.stop_event.is_set()

    def start(self):
        if self.running:
            return
        if not self.instance.acquire():
            raise EngineError("another engine instance already runs on %s (one per trader folder)" % self.trader)
        if self.thread is not None and self.thread.is_alive():
            raise EngineError("the previous engine thread is still stopping; try again in a few seconds")
        # a backend stopped mid-entry (closed, crashed, PC off) left its signal "opening": no trade was opened
        n = self.store.fail_unfinished(OPENING, "not traded: the backend stopped while this paper trade was being opened")
        if n:
            log.warning("%d signal(s) left half-opened by the last run marked REJECTED", n)
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="engine", daemon=True)
        self.thread.start()
        self.store.put("desired_running", "1")
        self.status["started_at"] = smart.now_ist().isoformat()
        log.info("engine started")
        self.emit("engine", {"running": True})

    def stop(self, remember=True):
        if self.instance.fh is None:
            # this process never held the lock: the engine, its feed and subscriptions belong to another one
            if remember:
                raise EngineError("this backend does not run the engine: another instance holds %s" % self.trader)
            return
        if remember:
            self.store.put("desired_running", "0")
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(60)
            if self.thread.is_alive():
                raise EngineError("the engine did not stop within 60 s (a broker call is still in flight)")
        self.feed.stop()
        try:
            smart.subscribe(self.trader, "engine", [])
        except OSError as e:
            log.warning("could not clear subscriptions: %s", e)
        self.subscribed = None
        log.info("engine stopped")
        self.emit("engine", {"running": False})

    def _run(self):
        while not self.stop_event.is_set():
            t0 = time.time()
            try:
                with self.op:
                    self.cycle(smart.now_ist())
                self.status["last_error"] = None
            except Exception as e:                      # one bad cycle never ends the day
                log.exception("cycle failed")
                self.status["last_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
                self.status["errors"] += 1
            self.status["last_cycle_ist"] = smart.now_ist().isoformat()
            self.status["cycles"] += 1
            self.stop_event.wait(max(0.5, CYCLE_SEC - (time.time() - t0)))

    def emit(self, event, data):
        for fn in list(self.listeners):
            try:
                fn(event, data)
            except Exception:
                log.exception("listener failed")

    # ------------------------------------------------------------ the cycle
    def cycle(self, now):
        cfg = smart.load_config(self.trader)
        cal = smart.read_json(self.p["calendar"], {}) or {}
        ph, why = phase(now, cal)
        self.status.update(phase=ph, phase_reason=why)
        self.close_old_trades(now, cfg)
        if ph == "closed":
            self.feed.stop()
            return
        if not self.ensure_client(now):
            return
        self.ensure_day(now, cfg, cal)
        self.feed.ensure()
        self.update_subscriptions(cfg)
        self.update_market(now, cfg)
        self.monitor(now, cfg)
        self.scheduled_skills(now, cfg)
        if ph in ("pre_open", "open"):
            try:
                self.intelligence(now, cfg, ph)
            except Exception as e:                      # never blocks the strategies or the exits
                log.exception("intelligence failed")
                self.status["last_error"] = "intelligence: %s: %s" % (type(e).__name__, str(e)[:200])
        if ph == "open":
            self.scan(now, cfg)
        if ph == "post_close" and self.paths_day != self.day:
            self.save_premium_paths()
            self.save_shadows(cfg)

    def save_shadows(self, cfg):
        """Each of today's paper trades replayed under the OTHER exit mode (app/compare.py) on the feed's 1-minute
        bars, into its shadow column: old and new exits compared on the same entries. An "atr" trade gets the
        "fixed" rules (its plan's premium stop and target, index levels, protection, no-progress); any other one
        the "atr" rules with the settings it entered with and the trend flags scan() kept (none after a restart:
        no trend exit then). A trade the replay cannot do is logged and left without one."""
        ch = smart.read_json(self.p["charges"], {}) or {}
        start, end = (int(smart.parse_ist("%s %s" % (self.day, hm)).timestamp() * 1000) for hm in ("09:15", "15:30"))
        for t in self.store.trades(self.day):
            try:
                meta = (self.store.signal(t["signal_id"]) or {}).get("meta") or {}
                pick, tick = meta.get("pick") or {}, (t.get("instrument") or {}).get("tick_size") or 0.05
                prem = [b[:5] for b in smart.read_bars(self.p["db"], t["token"], 1, start, end)]
                if t.get("exit_mode") == "atr":
                    idx = [b[:5] for b in smart.read_bars(self.p["db"], self.facts[t["symbol"]]["token"], 1, start, end)]
                    out = compare.replay_fixed(t, meta["plan"], prem, idx, self.bars.get(t["symbol"]) or [], cfg, tick,
                                               t["flat_by"], pick.get("spread_pct"), ch, abs(pick.get("delta") or 0.45))
                else:
                    out = compare.replay_atr(t, {"atr": t.get("atr_entry"), "close": t.get("atr_seed_close")}, prem,
                                             self.against.get(t["id"]), dict(self.trade_exits(t, cfg), mode="atr"),
                                             t["quantity"] // t["lots"], t.get("cost_per_lot") or 0.0, tick,
                                             t["flat_by"], self.trade_exits(t, cfg).get("emergency_pct") or
                                             (cfg.get("exit") or {}).get("max_premium_loss_pct", 30),
                                             pick.get("spread_pct"), ch)
            except (KeyError, TypeError, ValueError) as e:
                log.warning("shadow %s: not replayed (%s: %s)", t["id"], type(e).__name__, e)
                continue
            self.store.set_shadow(t["id"], out)
            log.info("SHADOW %s %s (%s): %s would have exited %s @ %.2f (%s), net %.2f against %.2f", t["id"],
                     t["tradingsymbol"], t.get("exit_mode") or "fixed", out["mode"], out["exit_time"], out["exit_price"],
                     out["exit_reason"], out["net_pnl"], t["net_pnl"] or 0)

    def save_premium_paths(self):
        """Each of today's paper trades' option premium, minute by minute from its entry to 15:30 (the feed's 1-minute
        bars, which it keeps 10 days), into state/premium_paths/<day>.json: the data to compare premium-based stops
        and targets with the index levels on real trades (Angel One has no history for expired options)."""
        self.paths_day = self.day
        end = int(smart.parse_ist("%s 15:30" % self.day).timestamp() * 1000)
        out = {}
        for t in self.store.trades(self.day):
            since = int(datetime.datetime.fromisoformat(t["entry_time"]).timestamp() * 1000) // 60000 * 60000
            bars = [b[:5] for b in smart.read_bars(self.p["db"], t["token"], 1, since, end)]
            out[t["id"]] = dict({k: t.get(k) for k in (
                "signal_id", "strategy", "symbol", "direction", "tradingsymbol", "token", "entry_time", "entry_price",
                "stop_premium", "target_premium", "exit_time", "exit_price", "exit_reason", "net_pnl")},
                bars_1m=bars, bars_note="[start_ms, open, high, low, close] of the option, the feed's 1-minute bars")
        if out:
            path = os.path.join(self.p["state"], "premium_paths", "%s.json" % self.day)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            smart.write_json(path, out)
            log.info("premium paths of %d trade(s) saved to %s", len(out), path)

    def scheduled_skills(self, now, cfg):
        """in-news once a trading day from the pre-open (news.json: events, ban list, flags), in-alerts every
        ALERTS_EVERY_SEC while trades filled by hand with in-ticket are open. Each in its own thread."""
        auto = cfg.get("skills") or {}
        day = now.date().isoformat()
        # 09:00 to 15:45 (this runs only then): until the probe has confirmed option quotes and the live stream on
        # this account, the option pick refuses every signal and the feed does not start (bars and prices from REST)
        if time.time() >= self.next_probe:
            missing = self.unconfirmed()
            self.next_probe = time.time() + (PROBE_RETRY_SEC if missing else 60)
            if missing and self.background.start("in-setup", "probe", None, self.trader):
                log.warning("in-setup probe started by the engine: %s not confirmed on this account yet",
                            ", ".join(missing))
        if auto.get("news_daily", True) and self.news_day != day:
            if self.background.start("in-news", "run", None, self.trader):
                self.news_day = day
        if auto.get("alerts", True) and time.time() >= self.next_alerts and now.strftime("%H:%M") >= "09:15":
            self.next_alerts = time.time() + ALERTS_EVERY_SEC
            journal = (smart.read_json(self.p["journal"]) or {}).get("trades", [])
            if any(t.get("date") == day and t.get("fill_price") is not None and t.get("exit_price") is None
                   for t in journal):
                self.background.start("in-alerts", "check", None, self.trader)

    def probe_status(self):
        last = skills.last("in-setup", "probe", self.trader) or {}
        return {"probe_running": ("in-setup", "probe") in self.background.busy,
                "last_probe": {"ok": last.get("ok"), "reason": last.get("reason"),
                               "started_ist": (last.get("data") or {}).get("started_ist")} if last else None}

    def unconfirmed(self):
        """The NEEDS this account's probe has not confirmed yet (state/capabilities.json)."""
        got = (smart.read_json(self.p["caps"], {}) or {}).get("confirmed") or {}
        return [f for f in NEEDS if not got.get(f)]

    def symbols(self, cfg):
        syms = [s.upper() for s in ((cfg.get("paper") or {}).get("symbols") or DEFAULT_SYMBOLS)]
        return [s for s in syms if s in DEFAULT_SYMBOLS]

    def ensure_client(self, now):
        day = now.date().isoformat()
        if self.client is not None and self.client_day == day:
            return True
        if time.time() < self.next_login:
            return False
        try:
            self.client, self.limiter = smart.open_client(self.trader, now)
        except (smart.SmartError, OSError) as e:
            self.client, self.next_login = None, time.time() + LOGIN_RETRY_SEC
            self.angel.update(logged_in=False, last_error=str(e)[:300])
            log.error("Angel One login failed: %s (retry in %d s)", e, LOGIN_RETRY_SEC)
            return False
        self.client_day = day
        self.angel.update(logged_in=True, session_date=day, last_ok_ist=now.isoformat(), last_error=None)
        log.info("Angel One session ready for %s", day)
        return True

    def ensure_day(self, now, cfg, cal):
        day = now.date().isoformat()
        if self.day == day and all(s in self.facts for s in self.symbols(cfg)):
            return
        rows = smart.load_master(self.p["cache"], day)
        scale = smart.strike_scale(rows)[0]
        facts = {}
        for s in self.symbols(cfg):
            f = smart.underlying_facts(rows, s, now.date(), scale)
            if not f.get("index_token"):
                log.error("%s has no index row in today's instrument master", s)
                continue
            exps = f.get("expiries") or []
            futs = [r for r in rows if r.get("name") == s and r.get("instrumenttype") == "FUTIDX"
                    and smart.expiry_date(r.get("expiry")) and smart.expiry_date(r["expiry"]) >= now.date()]
            fut = min(futs, key=lambda r: smart.expiry_date(r["expiry"])) if futs else None
            facts[s] = {"token": str(f["index_token"]), "segment": f["index_segment"],
                        # LORENTZIAN's volume: index candles have none, the near-month futures have it
                        "fut": {"token": str(fut["token"]), "segment": smart.segment(fut["exch_seg"]),
                                "symbol": fut["symbol"], "expiry": str(smart.expiry_date(fut["expiry"])),
                                "lot": int(float(fut.get("lotsize") or 1))} if fut else None,
                        "expiry_today": bool(exps) and exps[0][0] == day,
                        "expiries": sorted({str(smart.expiry_date(r.get("expiry"))) for r in rows
                                            if r.get("instrumenttype") == "OPTIDX" and r.get("name") == s
                                            and smart.expiry_date(r.get("expiry"))})}
        names = set(facts)
        # what in-risk needs from the master: today's index options and the indices themselves
        self.master_rows = [r for r in rows if r.get("name") in names and r.get("instrumenttype") in ("OPTIDX", "AMXIDX")]
        del rows
        if self.day != day:
            self.prev_bars, self.prev_close, self.last_eval, self.next_eval = {}, {}, {}, {}
            self.tm_cache, self.bars, self.oi, self.lc = {}, {}, {}, {}
            self.intel, self.intel_ctx, self.intel_min, self.intel_in = {}, {}, {}, {}
        self.day, self.facts = day, facts
        log.info("instrument master loaded for %s: %s", day,
                 ", ".join("%s token %s" % (s, f["token"]) for s, f in facts.items()))
        if timemachine.settings(cfg)["enabled"]:
            for s in facts:                              # roll the 60-day windows now, not at the first signal
                self.timemachine_window(s, now, cfg, cal)

    def update_subscriptions(self, cfg):
        items = [{"segment": self.facts[s]["segment"], "token": self.facts[s]["token"], "mode": "quote"}
                 for s in self.symbols(cfg) if s in self.facts]
        items += [{"segment": t["segment"], "token": t["token"], "mode": "quote"} for t in self.store.open_trades()]
        # today's closed trades' options too, until the feed stops: their premium after the exit (save_premium_paths)
        items += [{"segment": t["segment"], "token": t["token"], "mode": "quote"}
                  for t in self.store.trades(self.day, "CLOSED") if t.get("token")]
        items = list({(i["segment"], i["token"]): i for i in items}.values())
        lc = strat.strategy_cfg(cfg, "LORENTZIAN")
        if lc["enabled"]:                                 # the futures' volume, bar by bar, for LORENTZIAN
            items += [{"segment": f["fut"]["segment"], "token": f["fut"]["token"], "mode": "quote"}
                      for s, f in self.facts.items() if s in strat.oi_symbols(lc) and f.get("fut")]
        sm = strat.strategy_cfg(cfg, "SMART")
        if sm["enabled"]:                                 # SMART's order flow and OI: the futures, SnapQuote
            items += [{"segment": f["fut"]["segment"], "token": f["fut"]["token"], "mode": "snapquote"}
                      for s, f in self.facts.items() if s in strat.oi_symbols(sm) and f.get("fut")]
            items = list({(i["segment"], i["token"]): i for i in items}.values())
        key = sorted((i["segment"], i["token"], i["mode"]) for i in items)
        if key != self.subscribed:
            smart.subscribe(self.trader, "engine", items)
            self.subscribed = key

    # ------------------------------------------------------------ prices
    def prices(self, tokens_by_seg, now):
        """{token: (ltp, source, age_sec)} from the feed, REST quote LTP for tokens with no live tick."""
        now_ms = int(time.time() * 1000)
        tokens = [t for ts in tokens_by_seg.values() for t in ts]
        latest = smart.read_latest(self.p["db"], tokens, now_ms, LIVE_TICK_SEC * 1000)
        out, need = {}, {}
        for seg, ts in tokens_by_seg.items():
            for t in ts:
                x = latest.get(t)
                ltp = paper.valid_price(x["ltp"]) if x else None
                if ltp is not None and not x["stale"]:
                    out[t] = (ltp, "feed", max(0.0, x["age_ms"] / 1000.0))
                elif time.time() >= self.next_quote.get(t, 0):
                    need.setdefault(seg, []).append(t)
                elif t in self.quote_cache:
                    # between REST calls, the last quote with its real age; none once the calls have kept failing
                    ltp, at = self.quote_cache[t]
                    if time.time() - at <= QUOTE_STALE_SEC:
                        out[t] = (ltp, "quote", round(time.time() - at, 1))
        if need and self.client is not None:
            for t in (t for ts in need.values() for t in ts):
                self.next_quote[t] = time.time() + QUOTE_EVERY_SEC
            r = self.client.call("quote", {"mode": "LTP", "exchangeTokens": need})
            if r.ok:
                self.angel.update(last_ok_ist=now.isoformat(), last_error=None)
                cache = self.quote_cache
                for f in (r.data or {}).get("fetched") or []:
                    ltp = paper.valid_price(f.get("ltp"))
                    if ltp is not None:
                        cache[str(f.get("symbolToken"))] = (ltp, time.time())
                        out[str(f.get("symbolToken"))] = (ltp, "quote", 0.0)
            else:
                self.angel["last_error"] = "quote: %s" % r.why().strip()[:200]
                log.warning("quote fallback failed: %s", r.why().strip())
        return out

    def update_market(self, now, cfg):
        syms = [s for s in self.symbols(cfg) if s in self.facts]
        by_seg = {}
        for s in syms:
            by_seg.setdefault(self.facts[s]["segment"], []).append(self.facts[s]["token"])
        px = self.prices(by_seg, now)
        stale_sec = float((cfg.get("freshness") or {}).get("stale_tick_sec", 3))
        for s in syms:
            ltp, source, age = px.get(self.facts[s]["token"], (None, None, None))
            # every key exists from the start: the UI thread copies this dict while this thread updates it
            m = self.market.setdefault(s, {"symbol": s, "bars_source": None, "bars": 0, "last_bar_ist": None,
                                           "bars_note": None, "hybrid": None, "oi_pcr": None, "lorentzian": None})
            prev = self.prev_close.get(s)
            m.update(ltp=ltp, source=source, age_sec=round(age, 1) if age is not None else None,
                     stale=ltp is None or (source == "feed" and age > stale_sec), prev_close=prev,
                     change=round(ltp - prev, 2) if ltp and prev else None,
                     change_pct=round((ltp / prev - 1) * 100, 2) if ltp and prev else None,
                     expiry_today=self.facts[s]["expiry_today"], as_of_ist=now.isoformat())

    # ------------------------------------------------------------ positions
    def monitor(self, now, cfg):
        trades = self.store.open_trades()
        if not trades:
            return
        by_seg = {}
        for t in trades:
            by_seg.setdefault(t["segment"], []).append(t["token"])
        px = self.prices(by_seg, now)
        hm = now.strftime("%H:%M")
        for t in trades:
            opt = px.get(t["token"], (None,))[0]
            und = (self.market.get(t["symbol"]) or {}).get("ltp")
            self.store.mark(t["id"], opt, now.isoformat() if opt else None, und)
            if t["strategy"] == "RUNNER":
                # its own index stop and trail (intel_exit) and the flat-by time only: no premium / ATR / rupee exits
                reason = paper.exit_reason(t, None, None, hm)
            elif t.get("exit_mode") == "atr":
                # exits.py on the premium's closed candles; intra-candle only the emergency backstop and flat-by
                x = self.trade_exits(t, cfg)
                floor = exits.emergency_stop(t["entry_price"], x.get("emergency_pct") or
                                             (cfg.get("exit") or {}).get("max_premium_loss_pct", 30),
                                             (t.get("instrument") or {}).get("tick_size"))
                reason = "SL_EMERGENCY" if x["emergency_on"] and opt is not None and opt <= floor else \
                    paper.exit_reason(t, None, None, hm) or self.atr_exit(t, x, now)
            else:
                protected = self.protect(t, cfg, now)
                trailed = self.trail(t, strat.strategy_cfg(cfg, t["strategy"]))
                reason = paper.exit_reason(t, opt, und, hm)
                if reason == "SL_UNDERLYING" and trailed:
                    reason = "TRAIL_STOP"
                elif reason == "SL_PREMIUM" and protected:          # under the entry it is still a stop-loss
                    reason = "PROTECT" if t["stop_premium"] >= t["entry_price"] else "SL_PROTECT"
                if not reason and paper.no_progress(t, self.bars.get(t["symbol"]), now):
                    reason = "NO_PROGRESS"
            if not reason:
                reason = self.intel_exit(t, und, cfg)
            if not reason and t["strategy"] != "RUNNER":
                reason = self.profit_lock(t, opt, cfg)
            if not reason and hm >= "15:30":
                reason = "TIME_EXIT"
            if not reason:
                continue
            price = opt if opt is not None else (paper.valid_price(t.get("ltp")) if hm >= "15:30" else None)
            if price is None:
                log.warning("%s %s exit due (%s) but no valid option price yet", t["id"], t["tradingsymbol"], reason)
                continue
            self.close(t, price, reason, now)

    def trail(self, t, s):
        """The trailing stop (strategies.py: trail_trigger_r > 0 turns it on). Once the best closed 5-minute index bar
        since entry is trail_trigger_r x the planned risk past the fill (the open of the bar after the signal bar),
        the index stop follows that best at trail_r x the risk (0: the fill, break-even), only ever tightening.
        As research tested it: computed from closed bars only, so the new stop applies from the next bar.
        Returns True when this trade's stop has moved from the signal's (now or earlier)."""
        entry, stop0 = self.base(t)[:2]
        trig = float(s.get("trail_trigger_r") or 0)
        if trig > 0 and entry and stop0 and entry != stop0:
            bull, planned = t["direction"] == "bullish", abs(entry - stop0)
            start = ":".join(t["signal_id"].split(":")[3:5])         # date:STRATEGY:SYMBOL:HH:MM:direction
            after = [b for b in (self.bars.get(t["symbol"]) or []) if b["start_ist"] > start]
            if after:
                fill = after[0]["open"]
                best = max(b["high"] for b in after) if bull else min(b["low"] for b in after)
                if ((best - fill) if bull else (fill - best)) / planned >= trig:
                    d = float(s.get("trail_r") or 0) * planned
                    new = round(fill if d <= 0 else (best - d if bull else best + d), 2)
                    if (new > t["stop_underlying"]) if bull else (new < t["stop_underlying"]):
                        log.info("TRAIL %s %s: index stop %.2f -> %.2f (best %.2f since entry)", t["id"],
                                 t["tradingsymbol"], t["stop_underlying"], new, best)
                        self.store.set_stop(t["id"], new)
                        t["stop_underlying"] = new
        return stop0 is not None and abs(t["stop_underlying"] - stop0) > 1e-9

    def base(self, t):
        """(entry, stop, spread_pct, premium stop) of the trade's signal: the original index stop, the pick's spread
        and the plan's initial premium stop (the trade's own may have been raised by protect). Cached."""
        b = self.signal_base.get(t["id"])
        if b is None:
            row = self.store.signal(t["signal_id"]) or {}
            meta = row.get("meta") or {}
            b = self.signal_base[t["id"]] = (row.get("entry_underlying"), row.get("stop_underlying"),
                                             (meta.get("pick") or {}).get("spread_pct"),
                                             (meta.get("plan") or {}).get("premium_stop") or t["stop_premium"])
        return b

    def protect(self, t, cfg, now):
        """Profit protection on the option premium (PROTECT_DEFAULTS, config exit.protect_*). Once the best 1-minute
        high since the entry minute (protect_peak "close": the best close) is protect_reduce_at_r x R above the
        entry, the premium stop rises to entry + protect_reduce_stop_r x R (-0.5: half the risk); at
        protect_breakeven_at_r x R to break-even (the entry plus a unit's round-trip charges, grossed up for the
        estimated-bid exit). As tested: decided once a minute on closed bars, only ever raised. True when the stop
        sits above the initial one (its exit is labelled PROTECT)."""
        x = protect_cfg(cfg)
        stop0 = float(self.base(t)[3])
        entry = float(t["entry_price"])
        # once per minute of the EXCHANGE clock: the local minute can turn before the feed's first tick of the
        # minute is stored, and the bar that just closed would wait a whole minute more
        now_ms = int(now.timestamp() * 1000)
        ex_now = min(smart.exchange_clock(self.p["db"]) or now_ms, now_ms)
        risk, minute = entry - stop0, ex_now // 60000
        if x["protect_enabled"] and risk > 0 and self.protect_min.get(t["id"]) != minute:
            self.protect_min[t["id"]] = minute
            since = (int(datetime.datetime.fromisoformat(t["entry_time"]).timestamp()) // 60 + 1) * 60000
            bars = smart.read_bars(self.p["db"], t["token"], 1, since, ex_now)
            if bars:
                peak = max(b[4] if x["protect_peak"] == "close" else b[2] for b in bars)
                gain, tick = (peak - entry) / risk, (t.get("instrument") or {}).get("tick_size") or 0.05
                new = None
                if 0 < float(x["protect_breakeven_at_r"]) <= gain:
                    new = self.breakeven(t, tick)
                elif 0 < float(x["protect_reduce_at_r"]) <= gain:
                    new = float(smart.round_tick(entry + float(x["protect_reduce_stop_r"]) * risk, tick, "down"))
                if new is not None and new > t["stop_premium"]:
                    log.info("PROTECT %s %s: premium stop %.2f -> %.2f (best %.2f since entry, +%.2fR)", t["id"],
                             t["tradingsymbol"], t["stop_premium"], new, peak, gain)
                    self.store.set_premium_stop(t["id"], new)
                    t["stop_premium"] = new
        return t["stop_premium"] > stop0 + 1e-9

    def breakeven(self, t, tick):
        """The premium whose estimated-bid exit nets about Rs 0: the entry plus the round-trip charges a unit, over
        (1 - half the pick's spread)."""
        ch = smart.read_json(self.p["charges"], {}) or {}
        e = Decimal(str(t["entry_price"]))
        unit = e + size.round_trip(t["order_qtys"], e, e, smart.segment(t["segment"]), ch) / Decimal(t["quantity"])
        spread = self.base(t)[2]
        if spread:
            unit = unit / (1 - Decimal(str(spread)) / 200)
        return float(smart.round_tick(unit, tick, "up"))

    def trade_exits(self, t, cfg):
        """The exits.settings the trade entered with (its signal's meta "exits"): a settings change made while it is
        open cannot move its stop down. A trade from before that was recorded: the current settings."""
        x = self.exit_cfg.get(t["id"])
        if x is None:
            x = ((self.store.signal(t["signal_id"]) or {}).get("meta") or {}).get("exits")
            if x is None:
                return exits.settings(cfg, t["strategy"])
            self.exit_cfg[t["id"]] = x
        return x

    def atr_exit(self, t, x, now):
        """Exit mode "atr": exits.run() on the trade's closed 5-minute premium candles after its entry candle, with
        x = its strategy's exits.settings. Run once per newly closed candle, decided on the exchange clock as in
        protect() (the local clock while the feed is stale), and again when scan() brings that candle's opposite
        condition (self.against). Candles: the feed's 1-minute bars of the option on the 09:15 grid; getCandleData
        when the feed is stale (FEED_STALE_MS) or misses a candle, asked again every BAR_RETRY_SEC while the newest
        is not in. Stores the stop (stop_premium is the current final SL), its rule, the next candle's stop and the
        highest premium since the entry. Returns the exit reason due, or None."""
        entry_bar = last_closed_bar(datetime.datetime.fromisoformat(t["entry_time"]))
        now_ms = int(now.timestamp() * 1000)
        clock = smart.exchange_clock(self.p["db"])
        live = clock is not None and now_ms - clock <= FEED_STALE_MS
        ex_now = min(clock, now_ms) if live else now_ms
        last = last_closed_bar(datetime.datetime.fromtimestamp(ex_now / 1000, smart.IST))
        flags = self.against.get(t["id"]) or {}
        key, seen = (last, tuple(sorted(flags.items()))), self.atr_seen.get(t["id"])   # new flag values: run again
        if not last or last <= entry_bar or seen and (seen[0] == key or time.time() < seen[1]):
            return seen[2] if seen else None
        want = ["%02d:%02d" % divmod(m, 60) for m in range(hm_to_min(entry_bar) + 5, hm_to_min(last) + 5, 5)]
        candles, source = [], "feed"
        if live:
            since = int(smart.parse_ist("%s %s" % (t["date"], want[0])).timestamp() * 1000)
            candles = [{"start_ist": datetime.datetime.fromtimestamp(b[0] / 1000, smart.IST).strftime("%H:%M"),
                        "high": b[2], "low": b[3], "close": b[4]}
                       for b in smart.read_bars(self.p["db"], t["token"], 5, since, ex_now)]
        if [c["start_ist"] for c in candles] != want and self.client is not None:
            try:
                days, partial = smart.candles(self.client, self.p["cache"], t["segment"], t["token"], "FIVE_MINUTE",
                                              now.date(), now.date(), now)
            except Exception as e:                          # unreachable: the feed's candles meanwhile, asked again
                days, partial = {}, "%s: %s" % (type(e).__name__, str(e)[:200])
            if partial:
                log.warning("%s %s premium candles: %s", t["id"], t["tradingsymbol"], partial)
            rest = {str(r[0])[11:16]: {"start_ist": str(r[0])[11:16], "high": r[2], "low": r[3], "close": r[4]}
                    for r in days.get(t["date"]) or [] if want[0] <= str(r[0])[11:16] <= last}
            if rest:                                        # the exchange's candles first, the feed's fill the rest
                candles = sorted({**{c["start_ist"]: c for c in candles}, **rest}.values(), key=lambda c: c["start_ist"])
                source = "candles" if len(rest) == len(candles) else "feed and candles"
        r = exits.run(t["entry_price"], {"atr": t.get("atr_entry"), "close": t.get("atr_seed_close")}, candles,
                      [flags.get(c["start_ist"], False) for c in candles], x, t["quantity"] // t["lots"],
                      t.get("cost_per_lot") or 0.0, (t.get("instrument") or {}).get("tick_size") or 0.05)
        held = t["stop_premium"]
        if r["stop"] < held - 1e-9:                         # fewer or other candles than a run before: never lower
            log.warning("%s %s: this run's stop %.2f (%d candle(s) from the %s) is under the stored %.2f: kept",
                        t["id"], t["tradingsymbol"], r["stop"], len(candles), source, held)
            nxt = (r["next_stop"], r["next_rule"]) if r["next_stop"] > held else (held, t.get("sl_rule"))
            r.update(stop=held, rule=t.get("sl_rule"), next_stop=nxt[0], next_rule=nxt[1],
                     hi=max(r["hi"], t.get("hi_since") or 0))
            if not r["exit"] and candles and candles[-1]["close"] < held:
                c = candles[-1]
                r["exit"] = {"i": len(candles) - 1, "start_ist": c["start_ist"], "reason": r["rule"], "stop": held,
                             "close": c["close"]}
        names = ("stop_premium", "sl_rule", "next_stop", "next_rule", "hi_since")
        state = (r["stop"], r["rule"], r["next_stop"], r["next_rule"], r["hi"])
        if state != tuple(t.get(k) for k in names):
            if (r["stop"], r["rule"]) != (t["stop_premium"], t.get("sl_rule")):
                log.info("SL %s %s: premium stop %.2f -> %.2f (%s), next %.2f (%s), high %.2f, ATR %s, %d candle(s) "
                         "from the %s", t["id"], t["tradingsymbol"], t["stop_premium"], r["stop"], r["rule"],
                         r["next_stop"], r["next_rule"], r["hi"], r["atr"], len(candles), source)
            self.store.set_exit_state(t["id"], *state)
            t.update(zip(names, state))
        ex, done = r["exit"], candles[-1]["start_ist"] if candles else None
        if ex:
            log.info("%s due for %s %s: the %s candle closed at %.2f (stop %.2f)%s", ex["reason"], t["id"],
                     t["tradingsymbol"], ex["start_ist"], ex["close"], ex["stop"],
                     "" if ex["start_ist"] == done else ", seen late: the %s candle has closed since" % done)
        self.atr_seen[t["id"]] = ((done, key[1]), 0 if done == last else time.time() + BAR_RETRY_SEC,
                                  ex and ex["reason"])
        return ex and ex["reason"]

    def close(self, t, price, reason, now):
        # a real sell gets the bid: the LTP less half the spread the pick measured (the feed carries no bid)
        price = paper.estimated_bid(price, self.base(t)[2], (t.get("instrument") or {}).get("tick_size"))
        ch = smart.read_json(self.p["charges"], {}) or {}
        gross, charges, net = paper.pnl(t["entry_price"], price, t["order_qtys"], t["segment"], ch)
        if self.store.close_trade(t["id"], price, now.isoformat(), reason, round(gross, 2), round(charges, 2),
                                  round(net, 2)):
            log.info("PAPER EXIT %s %s %s @ %.2f (%s) net %.2f", t["id"], t["strategy"], t["tradingsymbol"], price,
                     reason, net)
            self.emit("trade_closed", self.store.trade(t["id"]))

    def close_old_trades(self, now, cfg):
        """A trade left OPEN from an earlier day (the backend was down at the close) is closed at its last price."""
        today = now.date().isoformat()
        for t in self.store.open_trades():
            if t["date"] < today:
                self.close(t, paper.valid_price(t.get("ltp")) or t["entry_price"], "SESSION_END_UNMONITORED", now)

    def close_manual(self, tid):
        with self.op:
            t = self.store.trade(tid)
            if not t or t["status"] != "OPEN":
                raise EngineError("trade %s is not open" % tid)
            now = smart.now_ist()
            px = self.prices({t["segment"]: [t["token"]]}, now) if self.client is not None else {}
            price = px.get(t["token"], (None,))[0]
            if price is None:
                raise EngineError("no live price for %s: cannot close it at a real price now" % t["tradingsymbol"])
            self.close(t, price, "MANUAL", now)
            return self.store.trade(tid)

    # ------------------------------------------------------------ signals
    def scan(self, now, cfg):
        expected = last_closed_bar(now)
        if expected is None:
            return
        for s in [s for s in self.symbols(cfg) if s in self.facts]:
            if self.last_eval.get(s) == expected or time.time() < self.next_eval.get(s, 0):
                continue
            oi = self.oi_records(s, expected, now, cfg)      # right at the bar close, before the bars arrive
            f = self.facts[s]
            d = smart.day_bars(self.trader, f["segment"], f["token"], 5, now, self.client, stale_ms=FEED_STALE_MS)
            bars = strat.clean_bars(d["bars"])
            self.bars[s] = bars                             # for in-exit's no-progress exit in monitor()
            m = self.market.setdefault(s, {"symbol": s})
            m.update(bars_source=d["source"], bars=len(bars), last_bar_ist=bars[-1]["start_ist"] if bars else None,
                     bars_note=d.get("partial"))
            # a bar is decided only with its data: until the index bar is in, retry. Evaluating without it and marking
            # it done made its signal appear only at the next bar's scan, rejected as stale (2026-11-27 09:40
            # BANKNIFTY). Re-evaluating is safe: a signal already recorded is skipped. paper.gate's freshness rule
            # decides whether a bar that came in late is still traded.
            if not bars or bars[-1]["start_ist"] < expected:
                if self.late(s, "index bar", expected, now):
                    m["bars_note"] = "waiting for the %s bar: not in from %s yet" % (expected, d["source"] or "any source")
                self.next_eval[s] = time.time() + BAR_RETRY_SEC
                continue
            prev = self.previous_day_bars(s, now)
            range_end = (cfg.get("session") or {}).get("range_end", "09:30")
            m["hybrid"] = self.hybrid_state(s, prev, bars, cfg)
            m["oi_pcr"] = self.oi_state(s, bars, oi, cfg, range_end)
            lc = self.lc_records(s, bars, now, cfg)
            self.intel_lc[s] = lc                           # the intelligence's ML layer
            # LORENTZIAN's volume is the futures bar: waited for as the index bar is (the backtest always has it),
            # else its entry is decided without it, or confirmed only at the next bar's scan and rejected as stale
            lc_wait = self.lc_volume_missing(s, lc, expected, now, cfg)
            m["lorentzian"] = self.lc_summary(s, lc, cfg)
            for sig in strat.evaluate(cfg, s, self.day, prev, bars, range_end, oi=oi, lc=None if lc_wait else lc):
                if not self.store.has_signal(sig["id"]):
                    self.process(sig, cfg)
            # the trend exit's opposite condition: open "atr" trades, and today's "fixed" ones for their after-close
            # "atr" replay (save_shadows), which runs past their own exit
            # a strategy whose inputs are not in yet keeps its flags from before (all False would hide a due exit)
            ready = {"LORENTZIAN": lc is not None and not lc_wait, "EMA_PULLBACK": prev is not None,
                     "EMA_ORB": prev is not None, "OI_PCR": oi is not None}
            for t in self.store.trades(self.day):
                if t["symbol"] == s and (t["status"] == "OPEN" or t.get("exit_mode") != "atr") and \
                        ready.get(t["strategy"], True):
                    self.against[t["id"]] = strat.against_flags(t["strategy"], t["direction"], cfg, s, self.day, prev,
                                                                bars, range_end, oi=oi, lc=None if lc_wait else lc)
            if lc and not lc_wait:
                self.lc_exits(s, lc, smart.now_ist(), cfg)
            if prev is None or lc_wait:                     # EMA_PULLBACK waits for the previous day's bars
                self.next_eval[s] = time.time() + BAR_RETRY_SEC
            else:
                self.last_eval[s] = expected
            now = smart.now_ist()                           # candle calls take time: keep positions managed
            self.update_market(now, cfg)
            self.monitor(now, cfg)

    def hybrid_state(self, sym, prev, bars, cfg):
        """EMA_ORB's live view for the dashboard, from the same strat.ema_orb_evaluate the signals come from:
        the opening range, the breakout status, the EMA trend and the last setups with their reasons."""
        s = strat.strategy_cfg(cfg, "EMA_ORB")
        range_end = (cfg.get("session") or {}).get("range_end", "09:30")
        _, st = strat.ema_orb_evaluate(sym, self.day, strat.clean_bars(prev or []), bars, s, range_end)
        rng, bo = st["opening_range"], st["breakout"]
        out = {"enabled": bool(s["enabled"]), "opening_range": rng, "min_or_pct": float(s["min_or_pct"]),
               "range_ok": bool(rng and rng["complete"] and rng["pct"] >= float(s["min_or_pct"])),
               "breakout": "above the high since %s" % bo["bullish"] if bo["bullish"] and (
                   not bo["bearish"] or bo["bullish"] > bo["bearish"]) else
               "below the low since %s" % bo["bearish"] if bo["bearish"] else "inside the range" if rng else None,
               "ema": None, "setups": st["setups"][-6:], "prev_day": prev is not None}
        allb = strat.clean_bars(prev or []) + list(bars)
        if len(allb) > int(s["slow"]) + 3:
            closes = [b["close"] for b in allb]
            f, sl = strat.ema(closes, int(s["fast"])), strat.ema(closes, int(s["slow"]))
            trend = "bullish" if f[-1] > sl[-1] and sl[-1] > sl[-4] else "bearish" if f[-1] < sl[-1] and \
                sl[-1] < sl[-4] else "no trend"
            out["ema"] = {"fast": round(f[-1], 2), "slow": round(sl[-1], 2), "trend": trend,
                          "period": [int(s["fast"]), int(s["slow"])]}
        return out

    def oi_records(self, sym, bar, now, cfg):
        """OI_PCR's {bar: oi_record} for sym today, after taking this closed bar's record (once per bar: in-chain's
        take_snapshot, +/- strikes_each_side). Kept in state/oi/<SYM>_<day>.jsonl, so a restart keeps the 09:30
        battleground. None when OI_PCR does not trade sym. A failed snapshot leaves that bar without a record."""
        s = strat.strategy_cfg(cfg, "OI_PCR")
        if not s["enabled"] or sym not in strat.oi_symbols(s):
            return None
        path = os.path.join(self.p["state"], "oi", "%s_%s.jsonl" % (sym, self.day))
        recs = self.oi.get(sym)
        if recs is None:
            recs = self.oi[sym] = {}
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except ValueError:                  # a line cut short by a crash
                            continue
                        recs.setdefault(r.get("bar"), r)
        if bar in recs:
            return recs
        a = argparse.Namespace(trader=self.trader, underlying=sym, offline=None, now=None)
        c = dict(cfg, options=dict(cfg.get("options") or {}, strikes_each_side=int(s["strikes_each_side"])))
        try:
            # ponytail: take_snapshot parses the whole instrument master (~2 s) each bar; pass rows in if it lags
            doc, _ = chain.take_snapshot(a, self.p, c, now)
        except Exception as e:                  # never lets a chain failure stop the other strategies' scan
            log.warning("OI_PCR: no %s chain record for the %s bar: %s: %s", sym, bar, type(e).__name__, e)
            return recs
        finally:
            smart.subscribe(self.trader, "in-chain:" + sym, [])   # the snapshot's chain tokens are not needed after it
        rec = strat.oi_record(doc, bar)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        recs[bar] = rec
        log.info("OI_PCR %s %s record: PCR %s, %d strikes%s", sym, bar, rec["pcr"], len(rec["oi"]),
                 " (partial: %s)" % rec["partial"] if rec["partial"] else "")
        return recs

    def oi_state(self, sym, bars, recs, cfg, range_end):
        """OI_PCR's live view for the dashboard, from the same strat.oi_pcr_evaluate its signals come from."""
        s = strat.strategy_cfg(cfg, "OI_PCR")
        out = {"enabled": bool(s["enabled"]), "traded": recs is not None, "symbols": strat.oi_symbols(s)}
        if recs is not None:
            _, st = strat.oi_pcr_evaluate(sym, self.day, bars, recs, s, range_end)
            out.update(st, decisions=st["decisions"][-6:])
        return out

    # ------------------------------------------------------------ LORENTZIAN
    def lc_history(self, sym, now, s, cal=None):
        """The max_bars_back closed 5-minute bars before today, each with its near-month futures bar's volume:
        the indicator's training data for today (fetched once a day; the candle cache keeps past days)."""
        cal = cal if cal is not None else (smart.read_json(self.p["calendar"], {}) or {})
        f = self.facts[sym]
        n = math.ceil(int(s["max_bars_back"]) / research.FULL_DAY_BARS) + 2
        w = timemachine.history_window(self.trader, f["segment"], f["token"], self.client, n, now, cal, seed_day=False)
        idx = {d: w["bars"][d] for d in w["dates"] if w["bars"].get(d)}
        if w.get("partial"):
            log.warning("LORENTZIAN %s index history partial: %s (the model is rebuilt in %d s)", sym, w["partial"],
                        LC_HISTORY_RETRY_SEC)
            self.lc_partial[sym] = w["partial"]
        fut = {}
        if f.get("fut") and idx:
            fut, partial = smart.candles(self.client, self.p["cache"], f["fut"]["segment"], f["fut"]["token"],
                                         "FIVE_MINUTE", datetime.date.fromisoformat(min(idx)),
                                         datetime.date.fromisoformat(max(idx)), now)
            short = [d for d, rows in sorted(fut.items()) if d < now.date().isoformat() and smart.cut_short(rows)]
            partial = "; ".join(filter(None, [partial] + ["%s ends before the close" % d for d in short])) or None
            if partial:
                log.warning("LORENTZIAN %s futures history partial: %s (the model is rebuilt in %d s)", sym, partial,
                            LC_HISTORY_RETRY_SEC)
                self.lc_partial[sym] = partial
        return lorentzian.dataset(idx, fut, now.date().isoformat(), s["max_bars_back"])

    def lc_model(self, sym, now, s, key):
        """Today's model state: the history (lc_history), a fresh Ann, and whether the history came partly."""
        self.lc_partial.pop(sym, None)
        hist = self.lc_history(sym, now, s)
        return {"key": key, "hist": hist, "partial": self.lc_partial.pop(sym, None),
                "retry_at": time.time() + LC_HISTORY_RETRY_SEC,
                "ann": lorentzian.Ann(s["neighbors_count"], s["max_bars_back"]), "view": None}

    def lc_records(self, sym, bars, now, cfg):
        """lorentzian.run over the history and today's closed bars (index OHLC, futures volume): one model per index
        per day, extended bar by bar (a bar already computed is never recomputed unless its data changed).
        None when LORENTZIAN does not trade sym or its data is unavailable (the other strategies go on)."""
        s = strat.strategy_cfg(cfg, "LORENTZIAN")
        if not s["enabled"] or sym not in strat.oi_symbols(s):
            self.lc.pop(sym, None)
            return None
        key = json.dumps([self.day, s], sort_keys=True)
        st = self.lc.get(sym)
        try:
            # a history fetched partly (a failed futures call) is fetched again until whole: 2026-12-01's model had
            # no 30-Nov futures volume at all and kept it the whole day
            if st is None or st["key"] != key:
                st = self.lc[sym] = self.lc_model(sym, now, s, key)
            elif st.get("partial") and time.time() >= st["retry_at"]:
                try:
                    st = self.lc[sym] = self.lc_model(sym, now, s, key)
                except Exception as e:                  # the partial model goes on; tried again later
                    st["retry_at"] = time.time() + LC_HISTORY_RETRY_SEC
                    log.warning("LORENTZIAN %s history fetch failed again: %s: %s", sym, type(e).__name__, e)
                log.info("LORENTZIAN %s: %d history bars from %s, %d with futures volume", sym, len(st["hist"]),
                         st["hist"][0]["date"] if st["hist"] else "-", sum(1 for b in st["hist"] if b["volume"]))
            fut, fb = self.facts[sym].get("fut"), {}
            if fut:
                d = smart.day_bars(self.trader, fut["segment"], fut["token"], 5, now, self.client, stale_ms=FEED_STALE_MS)
                # the feed counts units, getCandleData lots (1 Dec: feed / candle = 65, the lot size): today's
                # volume in the history's unit, or RVOL compares the two
                # ponytail: measured for NFO only (BFO's ratio unverified): SENSEX feed volume is left as it comes
                per = (fut.get("lot") or 1) if d["source"] == "feed" and fut["segment"] == "NFO" else 1
                fb = {b["start_ist"]: dict(b, volume=b["volume"] / per if b.get("volume") else b.get("volume"))
                      for b in d["bars"]}
            today = []
            for b in bars:
                x = fb.get(b["start_ist"]) or {}
                today.append({"date": self.day, "start_ist": b["start_ist"], "open": b["open"], "high": b["high"],
                              "low": b["low"], "close": b["close"], "volume": x.get("volume") or None,
                              "vol_open": x.get("open"), "vol_close": x.get("close")})
            recs = lorentzian.run(st["hist"] + today, s, st["ann"])
        except Exception as e:                  # a broker or data failure never stops the other strategies
            log.warning("LORENTZIAN %s unavailable: %s: %s", sym, type(e).__name__, e)
            if st is not None and st.get("key") == key:
                st["error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
            else:
                self.lc.pop(sym, None)
            return None
        st["error"] = None
        st["view"] = self.lc_view_doc(sym, s, st, recs, now)
        return recs

    def late(self, sym, what, bar, now):
        """True once `what` of this bar is still missing BAR_LATE_SEC after the bar closed (logged once per bar)."""
        late = (now - smart.parse_ist("%s %s" % (self.day, bar))).total_seconds() - 300
        if late < BAR_LATE_SEC:
            return False
        if (self.day, sym, what, bar) not in self.waited:
            self.waited.add((self.day, sym, what, bar))
            log.warning("%s: the %s %s is still not in %d s after the bar closed: waiting for it", sym, bar, what, late)
        return True

    def lc_volume_missing(self, sym, recs, bar, now, cfg):
        """True while the newest closed bar has no futures volume yet and LORENTZIAN reads volume (the volume
        filter or the RVOL feature): its entry and exit on that bar are not decided until the volume is in.
        An index without a futures contract never gets volume: nothing to wait for."""
        s = strat.strategy_cfg(cfg, "LORENTZIAN")
        if not recs or not (s["use_volume_filter"] or s.get("use_rvol_feature")) or not self.facts[sym].get("fut"):
            return False
        r = recs[-1]
        if r["date"] != self.day or r["start_ist"] != bar or r["volume"] is not None:
            return False
        self.late(sym, "futures bar (LORENTZIAN's volume)", bar, now)
        return True

    def lc_summary(self, sym, recs, cfg):
        s = strat.strategy_cfg(cfg, "LORENTZIAN")
        out = {"enabled": bool(s["enabled"]), "traded": recs is not None}
        if recs:
            r = recs[-1]
            out.update(bar=r["start_ist"], prediction=r["prediction"], direction=r["direction"], signal=r["signal"],
                       kernel_dir=r["kernel_dir"])
        return out

    def lc_view_doc(self, sym, s, st, recs, now):
        """The Lorentzian tab's view: the latest bar in full, today's bars (and the 30 before) for the chart,
        every entry the indicator made today with why it was or was not confirmed."""
        today = [r for r in recs if r["date"] == self.day]
        hist = [r for r in recs if r["date"] != self.day]
        keep = ("date", "start_ist", "open", "high", "low", "close", "prediction", "color", "kernel", "kernel2",
                "kernel_dir", "signal", "start_long", "start_short", "confirmed_long", "confirmed_short", "end_long",
                "end_short", "volume", "rvol")
        dec = []
        for r in today:
            for side, flag, why in (("bullish", "start_long", "volume_reject_long"),
                                    ("bearish", "start_short", "volume_reject_short")):
                if r[flag]:
                    dec.append({"bar_start_ist": r["start_ist"], "bar_close_ist": strat.add_min(r["start_ist"], 5),
                                "direction": side, "accepted": r[why] is None, "prediction": r["prediction"],
                                "rvol": r["rvol"], "reason": r[why] or ("volume confirmed: RVOL %.2f" % r["rvol"]
                                                                        if s["use_volume_filter"] else
                                                                        "volume filter off")})
        exits = [{"bar_start_ist": r["start_ist"], "direction": "bullish" if r["end_long"] else "bearish",
                  "mode": r["exit_mode"]} for r in today if r["end_long"] or r["end_short"]]
        fut = self.facts.get(sym, {}).get("fut") or {}
        return {"symbol": sym, "as_of_ist": now.isoformat(), "date": self.day, "enabled": True, "traded": True,
                "settings": s, "feature_names": lorentzian.feature_names(s), "error": st.get("error"),
                "data": {"history_bars": len(hist), "history_from": hist[0]["date"] if hist else None,
                         "history_to": hist[-1]["date"] if hist else None,
                         "history_volume_bars": sum(1 for r in hist if r["volume"]), "today_bars": len(today),
                         "today_volume_bars": sum(1 for r in today if r["volume"]), "futures": fut.get("symbol"),
                         "timeframe": "5 minutes, closed bars only"},
                "latest": recs[-1] if recs else None,
                "bars": [{k: r[k] for k in keep} for r in recs[-(len(today) + 30):]],
                "decisions": dec, "exits": exits}

    def lc_view(self, sym, build=False):
        """The tab's view of sym: the live one, or (build, e.g. after the close) one built now from history and
        today's closed bars."""
        cfg = smart.load_config(self.trader)
        s = strat.strategy_cfg(cfg, "LORENTZIAN")
        st = self.lc.get(sym) or {}
        if st.get("view") and not build:
            return dict(st["view"], error=st.get("error"))
        base = {"symbol": sym, "enabled": bool(s["enabled"]), "traded": sym in strat.oi_symbols(s), "settings": s,
                "feature_names": lorentzian.feature_names(s), "latest": None, "bars": [], "decisions": [], "exits": []}
        if not build:
            return dict(base, note="no model yet: the engine builds it at the first closed bar of the session, "
                                   "or press Build now")
        now = smart.now_ist()
        cal = smart.read_json(self.p["calendar"], {}) or {}
        with self.op:
            if not self.ensure_client(now):
                raise EngineError("no broker session: %s" % (self.angel.get("last_error") or "login failed"))
            if sym not in self.facts or self.day != now.date().isoformat():
                self.ensure_day(now, dict(cfg, paper=dict(cfg.get("paper") or {}, symbols=sorted(
                    set(self.symbols(cfg)) | {sym}))), cal)
            if sym not in self.facts:
                raise EngineError("%s is not in today's instrument master" % sym)
            f = self.facts[sym]
            d = smart.day_bars(self.trader, f["segment"], f["token"], 5, now, self.client, stale_ms=FEED_STALE_MS)
            one = dict(cfg, strategies=dict(cfg.get("strategies") or {}, LORENTZIAN=dict(s, enabled=True,
                                                                                    symbols=sym)))
            recs = self.lc_records(sym, strat.clean_bars(d["bars"]), now, one)
            if recs is None:
                raise EngineError((self.lc.get(sym) or {}).get("error") or "the Lorentzian model could not be built")
            return dict(self.lc[sym]["view"], enabled=bool(s["enabled"]), traded=sym in strat.oi_symbols(s))

    def lc_exits(self, sym, recs, now, cfg):
        """The indicator's own exit for an open LORENTZIAN trade on sym: the first closed bar after its signal bar
        with the fixed 4-bar (or dynamic kernel) exit, or the signal flipping (exit_on_flip). The premium and index
        stops, the target and flat-by keep running in monitor() as for every trade. Not for exit mode "atr" (its
        trend exit is the indicator's opposite condition, in atr_exit)."""
        s = strat.strategy_cfg(cfg, "LORENTZIAN")
        at = {(r["date"], r["start_ist"]): i for i, r in enumerate(recs)}
        for t in self.store.open_trades():
            if t["strategy"] != "LORENTZIAN" or t["symbol"] != sym or t.get("exit_mode") == "atr":
                continue
            part = t["signal_id"].split(":")                 # date:LORENTZIAN:SYMBOL:HH:MM:direction
            i = at.get((part[0], ":".join(part[3:5])))
            if i is None:
                continue
            j, why = lorentzian.exit_bar(recs, i, t["direction"] == "bullish", s)
            if j is None:
                continue
            price = self.prices({t["segment"]: [t["token"]]}, now).get(t["token"], (None,))[0]
            if price is None:
                log.warning("%s %s: the indicator's exit is due (%s) but there is no valid option price yet", t["id"],
                            t["tradingsymbol"], why)
                continue
            log.info("LORENTZIAN exit %s at the %s bar close: %s", t["id"], recs[j]["start_ist"], why)
            self.close(t, price, why, now)

    def lc_backtest_start(self, symbol, days):
        """The four volume configurations on symbol's last `days` trading days with futures volume, in a thread."""
        if self.lc_job and self.lc_job.get("status") == "running":
            raise EngineError("a Lorentzian backtest is already running (%s of %s days)" % tuple(self.lc_job["progress"]))
        self.lc_job = {"status": "running", "symbol": symbol, "days": days, "progress": [0, days], "result": None,
                       "error": None, "started_ist": smart.now_ist().isoformat()}
        threading.Thread(target=self._lc_backtest, args=(symbol, days), name="lc-backtest", daemon=True).start()
        return self.lc_job

    def _lc_backtest(self, symbol, days):
        job = self.lc_job
        try:
            cfg0 = smart.load_config(self.trader)
            s = strat.strategy_cfg(cfg0, "LORENTZIAN")
            hist_days = math.ceil(int(s["max_bars_back"]) / research.FULL_DAY_BARS) + 2
            cfg, windows, expiries, costs, risk_inr, now = self.research_inputs(days + hist_days, [symbol])
            f, client = self.facts[symbol], self.client
            w = windows[symbol]
            idx = {d: w["bars"][d] for d in w["dates"] if w["bars"].get(d)}
            fut = {}
            if f.get("fut") and idx:
                fut, _ = smart.candles(client, self.p["cache"], f["fut"]["segment"], f["fut"]["token"], "FIVE_MINUTE",
                                       datetime.date.fromisoformat(min(idx)), datetime.date.fromisoformat(max(idx)),
                                       now)
            fvol = {d: sum(1 for r in fut.get(d) or [] if len(r) > 5 and r[5]) for d in idx}
            dates = sorted(idx)
            with_vol = [d for d in dates[hist_days - 1:] if fvol[d] >= 0.9 * len(idx[d])]
            test = with_vol[-days:]
            job["progress"] = [0, len(test)]
            folder = os.path.join(self.p["state"], "lorentzian", "backtest", symbol)
            os.makedirs(folder, exist_ok=True)

            def model(d, bars, ss):                       # one day's model, cached on its data and settings
                h = hashlib.sha1(json.dumps([ss, bars], sort_keys=True, default=str).encode()).hexdigest()[:16]
                path = os.path.join(folder, "%s_%s.json" % (d, h))
                got = smart.read_json(path)
                if got is None:
                    recs = lorentzian.run(bars, ss)
                    first = next(i for i, r in enumerate(recs) if r["date"] == d)
                    keep = ("date", "start_ist", "open", "high", "low", "close", "start_long", "start_short",
                            "confirmed_long", "confirmed_short", "end_long", "end_short", "exit_mode", "signal",
                            "signal_change")
                    got = [{k: r[k] for k in keep} for r in recs[max(0, first - 10):]]
                    smart.write_json(path, got)
                return got

            def progress(n, total):
                job["progress"] = [n, total]

            rule = timemachine._rule(cfg, s)
            acct = int((cfg.get("account") or {}).get("max_trades_per_day", 3))
            res = lorentzian.compare([(d, lorentzian.dataset(idx, fut, d, s["max_bars_back"])) for d in test], s,
                                     rule, costs[symbol]["cost_r"], research.DEFAULTS["stop_slippage_r"], risk_inr,
                                     min(int(s["max_trades_per_day"]), acct), set(expiries[symbol]), symbol,
                                     model=model, progress=progress)
            res.update(symbol=symbol, days_asked=days, days_used=len(test), as_of_ist=now.isoformat(),
                       futures=(f.get("fut") or {}).get("symbol"), costs=costs[symbol], risk_inr=risk_inr, rule=rule,
                       settings=s, history_bars=int(s["max_bars_back"]),
                       coverage={"index_days": len(dates), "first_day": dates[0] if dates else None,
                                 "days_with_futures_volume": len(with_vol),
                                 "excluded_no_volume": [d for d in dates[hist_days - 1:] if d not in with_vol]},
                       note="Index moves in R with option charges and slippage estimated in R (research.cost_model), "
                            "entries at the next bar's open, the stop checked before the target. Volume is the "
                            "near-month futures'; days without it are left out for every configuration alike.")
            job.update(status="done", result=research.finite(res), finished_ist=smart.now_ist().isoformat())
        except Exception as e:
            log.exception("Lorentzian backtest failed")
            job.update(status="error", error="%s: %s" % (type(e).__name__, str(e)[:400]))

    # ------------------------------------------------------------ app/intel.py: the intelligence
    def intel_inputs(self, sym, now):
        """What the intelligence reads once a day: the previous day's 1-minute index bars, ~30 daily candles,
        India VIX (previous close). Fetched through the candle cache; retried while missing."""
        x = self.intel_in.get(sym)
        if x and (x["prev1"] or time.time() < x["retry"]):
            return x
        cal = smart.read_json(self.p["calendar"], {}) or {}
        f = self.facts[sym]
        prev = smart.previous_trading_day(now.date(), cal)
        got, _ = smart.candles(self.client, self.p["cache"], f["segment"], f["token"], "ONE_MINUTE", prev, prev, now)
        prev1 = replay._rows_to_bars(got.get(prev.isoformat()))
        dg, _ = smart.candles(self.client, self.p["cache"], f["segment"], f["token"], "ONE_DAY",
                              now.date() - datetime.timedelta(days=45), prev, now)
        daily = [{"date": k, "open": r[1], "high": r[2], "low": r[3], "close": r[4]} for k in sorted(dg) for r in dg[k]]
        vix = (x or {}).get("vix")
        if vix is None:
            tok = next((str(r["token"]) for r in self.master_rows or [] if "VIX" in str(r.get("name") or "").upper()),
                       None) or "99926017"
            vg, _ = smart.candles(self.client, self.p["cache"], "NSE", tok, "ONE_DAY",
                                  now.date() - datetime.timedelta(days=10), prev, now)
            rows = [r for k in sorted(vg) for r in vg[k]]
            vix = {"prev_close": rows[-1][4], "last": rows[-1][4], "token": tok} if rows else None
        self.intel_in[sym] = x = {"prev1": prev1, "daily": daily[-30:], "vix": vix, "retry": time.time() + 120}
        return x

    def intelligence(self, now, cfg, ph):
        """Once per closed 1-minute bar (and once a minute in pre-open): the context of every index, SMART's
        decision, and the view the Intelligence page shows. Signals go through process() like any strategy's."""
        isx, sm = intel.settings(cfg), strat.strategy_cfg(cfg, "SMART")
        m = now.hour * 60 + now.minute
        for sym in [x for x in self.symbols(cfg) if x in self.facts]:
            if self.intel_min.get(sym) == m:
                continue
            self.intel_min[sym] = m
            inp = self.intel_inputs(sym, now)
            ltp = (self.market.get(sym) or {}).get("ltp")
            if ph == "pre_open":
                pre = intel.premarket(sym, inp["daily"], ltp, inp["vix"], isx)
                self.intel[sym] = {"symbol": sym, "now": intel.hm(m), "ready": False, "premarket": pre,
                                   "why_not": "pre-open: the bias is from the previous sessions and the indicative "
                                              "price; no trade before %s" % isx["start"]}
                continue
            f = self.facts[sym]
            d = smart.day_bars(self.trader, f["segment"], f["token"], 1, now, self.client, stale_ms=FEED_STALE_MS)
            b1 = d["bars"]
            fut, book = [], None
            if f.get("fut"):
                anchor = int(now.replace(hour=9, minute=15, second=0, microsecond=0).timestamp() * 1000)
                clock = smart.exchange_clock(self.p["db"])
                if clock:
                    fut = [{"start_ist": datetime.datetime.fromtimestamp(r[0] / 1000, smart.IST).strftime("%H:%M"),
                            "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5], "oi": r[6]}
                           for r in smart.read_bars(self.p["db"], f["fut"]["token"], 1, anchor, min(clock,
                                                                                                   int(now.timestamp() * 1000)))]
                    book = [((r[0] // 60000 + 330) % 1440,) + tuple(r[1:])
                            for r in smart.read_book(self.p["db"], f["fut"]["token"], anchor)]
            ctx = intel.context(sym, b1, inp["prev1"], inp["daily"], fut=fut, book=book, chain=self.oi.get(sym),
                                vix=inp["vix"], lc=self.intel_lc.get(sym), s=isx, now_m=m)
            self.intel_ctx[sym] = ctx
            dec = None
            if sm["enabled"] and sym in strat.oi_symbols(sm) and ctx.get("ready"):
                recent = [{"direction": x["direction"], "m": intel.mins(x["id"].split(":")[3] + ":" + x["id"].split(":")[4])}
                          for x in self.store.signals(self.day, 500) if x.get("strategy") == "SMART" and x["symbol"] == sym]
                dec = intel.decide(ctx, isx, recent, self.day)
                sig = dec.get("decision")
                if sig and not self.store.has_signal(sig["id"]):
                    self.process(sig, cfg)
            v = intel.view(ctx, dec)
            v["bars_source"], v["bars_note"] = d.get("source"), d.get("partial")
            self.intel[sym] = v

    def intel_exit(self, t, und, cfg):
        """The points lock (every strategy) and SMART's index structure stop in exit mode "atr" (fixed mode already
        checks the index stop): the exit reason due on this index price, or None."""
        if und is None:
            return None
        isx, sign = intel.settings(cfg), 1 if t["direction"] == "bullish" else -1
        best = self.und_best.get(t["id"], t["entry_underlying"])
        if t["strategy"] == "SMART" and t.get("exit_mode") == "atr" and (und - t["stop_underlying"]) * sign <= 0:
            return "SL_UNDERLYING"
        ssx = intel.for_strategy(isx, strat.strategy_cfg(cfg, t["strategy"]))
        ls = intel.loss_stop(t["direction"], t["entry_underlying"], t["symbol"], ssx)
        if ls is not None and (und - ls) * sign <= 0:
            return "SL_POINTS"
        lk = intel.lock_stop(t["direction"], t["entry_underlying"], best, t["symbol"], ssx)
        if lk is not None and (und - lk) * sign <= 0:
            return "POINTS_LOCK"
        self.und_best[t["id"]] = max(best * sign, und * sign) * sign        # after the check: decided on the next price
        return None

    def profit_lock(self, t, opt, cfg):
        """The rupee profit lock (paper.profit_lock_cfg): "PROFIT_LOCK" once the trade's best net profit per lot has
        reached exit.profit_lock_rs_per_lot and the profit at this price (estimated bid, after one lot's charges) is
        back at exit.profit_lock_keep_pct % of that best; else None. The best is updated after the check."""
        x = paper.profit_lock_cfg(cfg)
        if x["profit_lock_rs_per_lot"] <= 0 or opt is None:
            return None
        inst = t.get("instrument") or {}
        lot = int(inst.get("lot_size") or (t.get("order_qtys") or [0])[0] or 0)
        if lot <= 0:
            return None
        if self.rs_charges is None:
            self.rs_charges = smart.read_json(self.p["charges"], {}) or {}
        bid = paper.estimated_bid(opt, self.base(t)[2], inst.get("tick_size"))
        net = paper.net_per_lot(t["entry_price"], bid, lot, t["segment"], self.rs_charges)
        peak = self.rs_peak.get(t["id"])
        fl = paper.profit_floor(peak, x)
        if fl is not None and net <= fl:
            log.info("PROFIT LOCK %s %s: %.0f a lot, back from a best of %.0f to the %.0f it keeps", t["id"],
                     t["tradingsymbol"], net, peak, fl)
            return "PROFIT_LOCK"
        self.rs_peak[t["id"]] = net if peak is None else max(peak, net)
        return None

    def history_access(self):
        """(replay.AngelHistory, cfg, charges) for Replay and the Accuracy Lab: an Angel One session (logged in now
        if the engine has none, any time of day) and today's master (indices, futures, options, VIX)."""
        now = smart.now_ist()
        with self.op:
            if not self.ensure_client(now):
                raise smart.SmartError("no Angel One session: %s" % (self.angel.get("last_error") or
                                                                      "check backend/.env (ANGEL_* credentials)"))
            day = now.date().isoformat()
            if self.hist_rows[0] != day:
                rows = smart.load_master(self.p["cache"], day)
                keep = [r for r in rows if r.get("name") in DEFAULT_SYMBOLS and
                        r.get("instrumenttype") in ("OPTIDX", "FUTIDX", "AMXIDX")
                        or "VIX" in str(r.get("name") or "").upper() and str(r.get("exch_seg")) == "NSE"]
                del rows
                self.hist_rows = (day, keep)
        cal = smart.read_json(self.p["calendar"], {}) or {}
        cfg = smart.load_config(self.trader)
        ch = smart.read_json(self.p["charges"], {}) or {}
        return replay.AngelHistory(self.trader, self.client, self.hist_rows[1], cal), cfg, ch

    def previous_day_bars(self, s, now):
        if s not in self.prev_bars:
            cal = smart.read_json(self.p["calendar"], {}) or {}
            prev = smart.previous_trading_day(now.date(), cal)
            f = self.facts[s]
            days, partial = smart.candles(self.client, self.p["cache"], f["segment"], f["token"], "FIVE_MINUTE",
                                          prev, prev, now)
            rows = days.get(prev.isoformat()) or []
            if partial and not rows:
                log.warning("%s previous-day bars unavailable (%s): EMA_PULLBACK retries in %d s", s, partial,
                            BAR_RETRY_SEC)
                return None
            self.prev_bars[s] = [{"start_ist": str(r[0])[11:16], "open": r[1], "high": r[2], "low": r[3],
                                  "close": r[4]} for r in rows]
            self.prev_close[s] = rows[-1][4] if rows else None
        return self.prev_bars[s]

    def account(self, cfg):
        """The paper account: capital + every closed trade's net P&L; free cash = that - the premium of open trades."""
        cap = float((cfg.get("account") or {}).get("capital_inr") or 0)
        realized = sum(float(t["net_pnl"] or 0) for t in self.store.trades(None, "CLOSED", limit=100000))
        open_cost = sum(float(t["entry_price"] or 0) * int(t["quantity"] or 0) for t in self.store.open_trades())
        return lotsmod.balance(cap, realized, open_cost)

    def lot_decision(self, sig, cfg, now):
        """(lots wanted, reasons, account): app/lots.py on the intelligence context, today's results and the balance."""
        today = now.date().isoformat()
        closed = sorted((t for t in self.store.trades(today, "CLOSED") if t["exit_time"]), key=lambda t: t["exit_time"])
        streak = 0
        for t in reversed(closed):
            if (t["net_pnl"] or 0) > 0:
                break
            streak += 1
        acct = self.account(cfg)
        want, why = lotsmod.decide(self.intel_ctx.get(sig["symbol"]), sig["direction"], cfg, streak,
                                   sum(t["net_pnl"] or 0 for t in closed), acct["balance"])
        return want, why, acct

    def process(self, sig, cfg):
        cfg = demo_cfg(cfg)                                  # the gate and in-risk both read these limits
        now = smart.now_ist()
        s = strat.strategy_cfg(cfg, sig["strategy"])
        today = now.date().isoformat()
        closed = [t for t in self.store.trades(today, "CLOSED") if t["exit_time"]]
        closed.sort(key=lambda t: t["exit_time"])
        streak = 0
        for t in reversed(closed):
            if (t["net_pnl"] or 0) > 0:
                break
            streak += 1
        mine = sorted((t for t in self.store.trades(today) if t["strategy"] == sig["strategy"]),
                      key=lambda t: t["entry_time"])
        here = [t for t in closed if t["strategy"] == sig["strategy"] and t["symbol"] == sig["symbol"]]
        ctx = {"open_trades": self.store.open_trades(), "trades_today": self.store.count_trades(today),
               "strategy_first_exit": mine[0]["exit_reason"] if mine else None,
               "strategy_first_net": mine[0]["net_pnl"] if mine else None,
               "last_exit": here[-1]["exit_time"][11:19] if here else None,
               "strategy_trades_today": self.store.count_trades(today, sig["strategy"]),
               "realized_today": sum(t["net_pnl"] or 0 for t in closed), "losses_in_a_row": streak,
               "underlying_ltp": (self.market.get(sig["symbol"]) or {}).get("ltp"),
               "auto_execute": (cfg.get("paper") or {}).get("auto_execute", True), "s": s,
               "engine_started_ist": self.status.get("started_at")}
        status, reason = paper.gate(sig, now, cfg, ctx)
        isx = intel.for_strategy(intel.settings(cfg), s)
        if sig["strategy"] not in ("SMART", "RUNNER") and isx["confirm_strategies"] and status in ("EXECUTE", "EXECUTABLE"):
            ic = self.intel_ctx.get(sig["symbol"])
            if ic and ic.get("ready"):
                sc, layers, vetoes = intel.confirm(sig, ic, isx)
                sig["intel"] = {"confirm_score": sc, "layers": layers, "vetoes": vetoes, "as_of": ic.get("now")}
                if sc is not None and (sc < float(isx["confirm_min_score"]) or vetoes):
                    status, reason = "REJECTED", "intelligence: score %.0f%s" % (
                        sc, ("; " + "; ".join(vetoes)) if vetoes else " under %.0f" % float(isx["confirm_min_score"]))
        if sig["strategy"] not in ("SMART", "RUNNER") and status in ("EXECUTE", "EXECUTABLE"):
            tv = intel.trend_veto(self.intel_ctx.get(sig["symbol"]), sig["direction"], s.get("trend_filter", "off"))
            if tv:
                status, reason = "REJECTED", "trend filter: " + tv
        meta = {k: sig[k] for k in ("oi", "lorentzian", "intel") if sig.get(k)} or None   # each strategy's evidence
        if status in ("EXECUTE", "EXECUTABLE") and timemachine.settings(cfg)["enabled"] and \
                not self.store.has_signal(sig["id"]):
            doc = self.timemachine_verdict(sig["symbol"], sig["strategy"], now, cfg)
            log.info("TIME MACHINE %s %s: %s", "BLOCK" if not doc["ok"] else "PASS" if doc["data"] else "SKIP", sig["id"],
                     doc["reason"])
            sig["timemachine"] = timemachine.summary(doc)
            meta = dict(meta or {}, timemachine=sig["timemachine"])
            if not doc["ok"]:
                status, reason = "REJECTED", "time machine: %s" % doc["reason"]
        if not self.store.add_signal(sig, "EXECUTABLE" if status == "EXECUTE" else status,
                                     OPENING if status == "EXECUTE" else reason, now.isoformat(),
                                     meta):
            return
        log.info("SIGNAL %s %s %s %s @ %.2f: %s%s", sig["strategy"], sig["symbol"], sig["direction"],
                 sig["bar_close_ist"], sig["entry_underlying"], status, " (%s)" % reason if reason else "")
        if status == "EXECUTE":
            try:
                self.execute(sig, now, cfg, s)
            except Exception as e:
                log.exception("paper entry failed for %s", sig["id"])
                self.store.set_signal(sig["id"], "REJECTED", "entry failed: %s" % str(e)[:250])
        self.emit("signal", next((x for x in self.store.signals(today, 50) if x["id"] == sig["id"]), sig))

    def execute(self, sig, now, cfg, s):
        """The skill pack's pipeline for one signal, before any paper trade opens:
        in-chain pick -> in-exit plan -> in-budget size -> in-timemachine (after charges) -> in-risk PASS/BLOCK."""
        sym, side = sig["symbol"], sig["direction"]
        a = argparse.Namespace(trader=self.trader, underlying=sym, direction=side, now=None, offline=None, cmd="pick")
        out = io.StringIO()
        try:
            with SKILL_IO, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = chain.cmd_pick(a)
        except smart.SmartError as e:
            rc, out = 1, io.StringIO(str(e))
        text = out.getvalue().strip().splitlines()
        try:
            self._execute_picked(sig, now, cfg, s, rc, text)
        finally:
            smart.subscribe(self.trader, "in-chain:" + sym, [])  # the pick's chain tokens: kept until in-risk ran
            smart.subscribe(self.trader, "engine:pending", [])   # an opened trade is in the engine's own list now

    def entry_seed(self, inst, fill, n, now):
        """exits.run's seed for an option bought at `fill`: {"atr": ATR(n) of its 5-minute candles from the previous
        trading day's 09:15 to the entry candle (the last one closed by the fill: 10:05:03 -> 10:00), "close": that
        candle's close}, from one getCandleData call. atr None when the call fails or brings no candle (the initial
        stop is then the max-risk cap); never raises."""
        bar, day = last_closed_bar(fill), fill.date()
        try:
            prev = smart.previous_trading_day(day, smart.read_json(self.p["calendar"], {}) or {})
            days, partial = smart.candles(self.client, self.p["cache"], inst["segment"], str(inst["token"]),
                                          "FIVE_MINUTE", prev, day, now) if self.client is not None else \
                ({}, "no broker session")
        except Exception as e:                              # a failed fetch never fails the entry
            days, partial = {}, "%s: %s" % (type(e).__name__, str(e)[:200])
        cs = [{"start_ist": str(r[0])[11:16], "high": r[2], "low": r[3], "close": r[4]}
              for d, rows in days.items() for r in rows if (d, str(r[0])[11:16]) <= (day.isoformat(), bar)]
        seed = {"atr": exits.atr(cs, int(n)), "close": cs[-1]["close"] if cs else None}
        if not cs or partial or cs[-1]["start_ist"] != bar:
            log.warning("%s ATR seed: %d candle(s), the last %s, entry candle %s%s", inst.get("tradingsymbol"),
                        len(cs), cs[-1]["start_ist"] if cs else "none", bar, "; " + partial if partial else "")
        return seed

    def _reject(self, sig, reason, meta=None):
        self.store.set_signal(sig["id"], "REJECTED", reason[:600], meta=meta)
        log.info("REJECTED %s: %s", sig["id"], reason)

    def _execute_picked(self, sig, now, cfg, s, rc, text):
        sym, side = sig["symbol"], sig["direction"]
        meta = {k: sig[k] for k in ("timemachine", "oi", "lorentzian", "intel") if sig.get(k)}
        if rc != 0:
            return self._reject(sig, "no option passed the pick rules: %s" % (text[-1] if text else "in-chain refused"),
                                meta or None)
        pick = smart.read_json(self.p["pick"]) or {}
        inst = pick.get("instrument") or {}
        if pick.get("underlying") != sym or pick.get("direction") != side or \
                (now - smart.parse_ist(pick["as_of_ist"])).total_seconds() > 60:
            return self._reject(sig, "pick.json does not match this signal", meta or None)
        entry = paper.valid_price(pick.get("ask")) or paper.valid_price(pick.get("premium"))
        if entry is None:
            return self._reject(sig, "no valid option price for %s" % inst.get("tradingsymbol"), meta or None)
        meta.update(tradingsymbol=inst.get("tradingsymbol"),
                    pick={k: pick.get(k) for k in ("premium", "bid", "ask", "spread_pct", "delta", "volume", "oi",
                                                   "greeks_source", "one_lot_cost_inr")})
        x, tick = exits.settings(cfg, sig["strategy"]), inst.get("tick_size") or 0.05
        x = dict(x, emergency_pct=float((cfg.get("exit") or {}).get("max_premium_loss_pct", 30)))
        meta["exits"] = x                                   # the trade keeps these (trade_exits)
        own =((cfg.get("exits") or {}).get("lot_size") or {}).get(sym)
        if x["mode"] == "atr" and own and int(own) != int(inst["lot_size"]):
            return self._reject(sig, "config lot size %s for %s differs from Angel's %s: fix Settings" % (
                own, sym, inst["lot_size"]), meta)
        seed = self.entry_seed(inst, smart.parse_ist(pick["as_of_ist"]), x["atr_len"], now)   # both modes: recorded

        # in-exit: the plan (premium stop and target, flat-by, no-progress), from the engine's own entry.json
        try:
            plan = self.exit_plan(sig, s, entry, cfg, now)
        except smart.SmartError as e:
            return self._reject(sig, "in-exit refused: %s" % e, meta)
        pstop, ptarget, rule = plan["premium_stop"], plan["target_premium"], None
        meta["plan"] = {k: plan.get(k) for k in ("premium_stop", "target_premium", "underlying_stop",
                                                 "target_underlying", "flat_by", "no_progress_bars", "r_value_inr",
                                                 "in_exit_underlying_stop", "in_exit_check")}
        if x["mode"] == "atr":                              # exits.py's initial stop, no target; sized on it below
            (pstop, rule), ptarget = exits.initial_stop(entry, seed["atr"], x, tick), None
        if sig["strategy"] == "RUNNER":                     # sized on its index stop: the premium there, by the delta
            move = sig["entry_underlying"] * float(s.get("stop_pct") or 0.4) / 100
            d = abs(float(pick.get("delta") or 0.5))
            pstop, rule = max(tick, round((entry - d * move) / tick) * tick), "RUNNER index stop %.2f %%" % float(s.get("stop_pct") or 0.4)

        # in-budget: lots from the max loss, charges included
        ch = smart.read_json(self.p["charges"], {}) or {}
        want, why, acct = self.lot_decision(sig, cfg, now)
        z = paper.sizing(entry, pstop, inst, lot_cfg(cfg, want, acct["balance"]), ch, acct["free_cash"])
        meta.update(lots_wanted=want, lots_why=why, account=acct)
        meta.update(lots=z["lots"], sized_by=z["decided"], max_loss_inr=float(z["max_loss"]),
                    risk_inr=float(z["premium_risk"] + z["charges"]), lot_limits=dict(z["limits"]))
        log.info("LOTS %s: %d of max %d, bot wants %d (%s); money limits: %s; balance Rs %.0f, free cash Rs %.0f",
                 sig["id"], z["lots"], lotsmod.user_max(cfg), want, "; ".join(why),
                 ", ".join("%s %d" % kv for kv in z["limits"] if kv[0] != "lot cap"), acct["balance"], acct["free_cash"])
        if z["lots"] < 1:
            return self._reject(sig, "one lot of %s risks more than the max loss Rs %s (%s)" % (
                inst.get("tradingsymbol"), z["max_loss"], z["decided"]), meta)

        # in-timemachine again, now with one lot's charges in R taken off every replayed trade
        if timemachine.settings(cfg)["enabled"]:
            gross = self.timemachine_verdict(sym, sig["strategy"], now, cfg)
            try:
                charges_r = tm.plan_charges(plan, ch)["in_r"]
            except smart.SmartError:
                charges_r = None
            if charges_r is not None and gross.get("data"):
                net = timemachine.with_charges(gross, charges_r, cfg)
                meta["timemachine"] = timemachine.summary(net)
                meta["timemachine"]["charges_r"] = charges_r
                log.info("TIME MACHINE %s %s after charges: %s", "PASS" if net["ok"] else "BLOCK", sig["id"],
                         net["reason"])
                if not net["ok"]:
                    return self._reject(sig, "time machine: %s" % net["reason"], meta)

        # in-risk: every check on the ticket in-budget would draft; a BLOCK is final
        tid = self.store.next_trade_id(self.day)
        ticket = size.draft(plan, z, tid, now)
        fresh = self.await_fresh_ticks(inst, sym, cfg)
        if fresh:
            meta["feed_wait"] = fresh
        result = self.risk_check(ticket, plan, cfg, smart.now_ist())
        meta["risk"] = {"verdict": result["verdict"], "reasons": result["reasons"],
                        "advisory": result.get("advisory", []),
                        "checks": [{"name": c["name"], "ok": c["ok"], "detail": c["detail"]} for c in result["checks"]]}
        log.info("RISK %s %s%s", result["verdict"], sig["id"], ": " + "; ".join(result["reasons"]) if result["reasons"] else "")
        if result["verdict"] == "BLOCK":
            return self._reject(sig, "in-risk BLOCK: %s" % "; ".join(result["reasons"]), meta)

        # the last check before the trade exists: lots within the cap and quantity = lots x the lot size
        cap, lot = size.max_lots(cfg), int(inst["lot_size"])
        if not 1 <= z["lots"] <= cap or sum(z["qtys"]) != z["lots"] * lot:
            log.error("REFUSED %s: %d lot(s), quantity %d (lot size %d, cap %d lots)", sig["id"], z["lots"],
                      sum(z["qtys"]), lot, cap)
            return self._reject(sig, "refused: %d lot(s) / quantity %d breaks the %d-lot cap or lots x lot size %d"
                                % (z["lots"], sum(z["qtys"]), cap, lot), meta)
        flat = plan["flat_by"]
        t = {"id": tid, "signal_id": sig["id"], "date": self.day,
             "strategy": sig["strategy"], "symbol": sym, "direction": side, "tradingsymbol": inst["tradingsymbol"],
             "token": str(inst["token"]), "segment": inst["segment"], "instrument": inst, "lots": z["lots"],
             "quantity": sum(z["qtys"]), "order_qtys": z["qtys"], "entry_price": entry,
             "entry_time": smart.parse_ist(pick["as_of_ist"]).isoformat(),     # when the ask was quoted: the fill
             "entry_underlying": sig["entry_underlying"], "stop_premium": pstop, "target_premium": ptarget,
             "stop_underlying": sig["stop_underlying"], "target_underlying": sig["target_underlying"],
             "flat_by": flat, "status": "OPEN", "no_progress_bars": plan.get("no_progress_bars"),
             "exit_mode": x["mode"], "initial_stop": pstop, "initial_rule": rule, "atr_entry": seed["atr"],
             "atr_seed_close": seed["close"], "sl_rule": rule, "next_stop": pstop if rule else None, "next_rule": rule,
             "hi_since": entry if rule else None}
        # Rs a lot that "at cost" adds to the entry: the setting, else break-even's round-trip charges and half spread
        # (base() as it reads once the signal's meta is stored: set only now, when nothing can reject the trade)
        self.signal_base[tid] = (sig["entry_underlying"], sig["stop_underlying"], pick.get("spread_pct"),
                                 plan["premium_stop"])
        self.exit_cfg[tid] = x
        t["cost_per_lot"] = float(x["cost_buffer_inr"]) if x["cost_buffer_inr"] is not None else \
            round((self.breakeven(t, tick) - entry) * lot, 2)
        self.store.open_trade(t, sig["id"])
        self.store.set_signal(sig["id"], "EXECUTED", None, t["id"], meta)
        log.info("PAPER ENTRY %s %s %s %s x%d @ %.2f SL %.2f %s (underlying SL %.2f TGT %.2f); exit mode %s: ATR %s, "
                 "initial stop %.2f (%s), cost Rs %.2f a lot", t["id"], t["strategy"], t["tradingsymbol"], side,
                 t["quantity"], entry, pstop, "no target" if ptarget is None else "TGT %.2f" % ptarget,
                 t["stop_underlying"], t["target_underlying"], x["mode"],
                 "none" if seed["atr"] is None else "%.2f" % seed["atr"], pstop, rule or "in-exit plan",
                 t["cost_per_lot"])
        self.emit("trade_opened", self.store.trade(t["id"]))
        self.update_subscriptions(cfg)

    # ------------------------------------------------------------ in-exit and in-risk
    def engine_paths(self):
        """smart.trader_paths with entry.json and plan.json moved to state/engine/: the engine's pipeline never
        overwrites the files of a trade the user plans by hand with the skills."""
        d = os.path.join(self.p["state"], "engine")
        os.makedirs(d, exist_ok=True)
        return dict(self.p, entry=os.path.join(d, "entry.json"), plan=os.path.join(d, "plan.json"))

    def exit_plan(self, sig, s, premium, cfg, now):
        """in-exit's make_plan for this signal: writes the in-entry shaped entry.json it reads, returns plan.json.
        The underlying stop and target stay the signal's (ORB is cross-checked against in-exit's or-mid/or-opposite;
        EMA_PULLBACK's swing stop is not an in-exit rule, so it is given to in-exit as the equal percentage)."""
        p = self.engine_paths()
        rng = sig.get("opening_range") or {"high": sig["entry_underlying"], "low": sig["entry_underlying"]}
        smart.write_json(p["entry"], {
            "created_by": "in-entry", "symbol": sig["symbol"], "date": sig["date"], "status": "triggered",
            "direction": sig["direction"], "trigger_level": rng["high"] if sig["direction"] == "bullish" else rng["low"],
            "bar_start_ist": sig["bar_start_ist"], "bar_close_ist": sig["bar_close_ist"],
            "bar_close": sig["entry_underlying"], "opening_range": dict(rng, start="09:15", end=(
                cfg.get("session") or {}).get("range_end", "09:30")), "filters_applied": [],
            "notes": ["paper engine %s signal %s" % (sig["strategy"], sig["id"])], "source": "engine",
            "as_of_ist": now.isoformat()})
        orb = sig["strategy"] == "ORB" and bool(sig.get("opening_range"))
        if orb:
            stop = s.get("stop_rule") or "or-mid"
        else:
            stop = "pct:%.6f" % (abs(sig["entry_underlying"] - sig["stop_underlying"]) / sig["entry_underlying"] * 100)
        a = argparse.Namespace(trader=self.trader, stop=stop, entry_premium=premium, offline=None, now=None)
        pcfg = dict(cfg, exit=dict(cfg.get("exit") or {}, target_r=float(s.get("target_r") or 2.0)))
        plan, _, _ = exitplan.make_plan(a, p, pcfg, now)
        plan["in_exit_underlying_stop"] = plan["underlying_stop"]
        if orb:
            plan["in_exit_check"] = "match" if abs(plan["underlying_stop"] - sig["stop_underlying"]) < 0.001 else \
                "in-exit stop %.2f, engine %.2f" % (plan["underlying_stop"], sig["stop_underlying"])
            if plan["in_exit_check"] != "match":
                log.warning("in-exit cross-check %s: %s", sig["id"], plan["in_exit_check"])
        plan.update(underlying_stop=sig["stop_underlying"], target_underlying=sig["target_underlying"])
        smart.write_json(p["plan"], plan)
        return plan

    def await_fresh_ticks(self, inst, sym, cfg):
        """in-risk's stale_data check reads the feed's last tick of the option and its index. A just-picked
        option may not have ticked yet: subscribe it and wait up to FRESH_WAIT_SEC for both ticks to be younger
        than freshness.stale_tick_sec. None without a live feed (in-risk then judges the pick's own age)."""
        if not self.feed.status()["alive"]:
            return None
        tokens = [str(inst["token"])] + ([self.facts[sym]["token"]] if sym in self.facts else [])
        smart.subscribe(self.trader, "engine:pending", [{"segment": inst["segment"], "token": str(inst["token"]),
                                                         "mode": "quote"}])
        stale_ms = float((cfg.get("freshness") or {}).get("stale_tick_sec", 3)) * 1000
        t0 = time.time()
        while True:
            latest = smart.read_latest(self.p["db"], tokens, int(time.time() * 1000), stale_ms)
            if all(t in latest and not latest[t]["stale"] for t in tokens):
                return "fresh ticks after %.1f s" % (time.time() - t0)
            if time.time() - t0 >= FRESH_WAIT_SEC or self.stop_event.is_set():
                late = [t for t in tokens if t not in latest or latest[t]["stale"]]
                log.warning("no fresh tick for %s within %d s: in-risk decides on the feed as it is", late,
                            FRESH_WAIT_SEC)
                return "still stale after %d s: %s" % (FRESH_WAIT_SEC, ", ".join(late))
            self.stop_event.wait(0.2)

    def risk_check(self, ticket, plan, cfg, now):
        """in-risk's verdict() on the ticket, with the paper journal as today's trades. Checks named in
        risk.engine_advisory_checks are recorded but do not block (default: none, every check blocks)."""
        p = self.p
        today = now.date().isoformat()
        journal = [{"date": t["date"], "fill_price": t["entry_price"], "net_pnl_inr": t.get("net_pnl"),
                    "exit_time_ist": (t.get("exit_time") or "")[11:16] or None}
                   for t in self.store.trades(today) if t.get("entry_price") is not None]
        events = smart.read_json(p["events"])
        rows = self.master_rows or []
        x = {"cfg": cfg, "capital": smart.require_account(cfg), "now": now,
             "calendar": smart.read_json(p["calendar"], {}) or {}, "trades": journal, "ban": risk.ban_list(p["ban"]),
             "events": None if events is None else events.get("events", []), "pick": smart.read_json(p["pick"]),
             "entry": smart.read_json(self.engine_paths()["entry"]), "db": p["db"], "rows": rows,
             "master": {(smart.segment(r.get("exch_seg")), str(r.get("token"))): r for r in rows}}
        try:
            result = risk.verdict(ticket, x)
        except smart.SmartError as e:                       # a limit missing from config.json: never a silent PASS
            return {"verdict": "BLOCK", "reasons": ["config: %s" % e], "checks": [], "checked_at_ist": now.isoformat()}
        soft = set((cfg.get("risk") or {}).get("engine_advisory_checks") or [])
        hard = [c for c in result["checks"] if not c["ok"] and c["name"] not in soft]
        result["advisory"] = ["%s: %s" % (c["name"], c["detail"]) for c in result["checks"]
                              if not c["ok"] and c["name"] in soft]
        result["verdict"] = "BLOCK" if hard else "PASS"
        result["reasons"] = ["%s: %s" % (c["name"], c["detail"]) for c in hard]
        return result

    # ------------------------------------------------------------ in-timemachine
    def timemachine_window(self, sym, now, cfg, cal=None):
        """The rolling window of the last N closed trading days for sym: drops the oldest, fetches only new or
        missing days. Never raises: a failure comes back as an empty window that names it."""
        cal = cal if cal is not None else (smart.read_json(self.p["calendar"], {}) or {})
        f = self.facts.get(sym)
        if not f:
            return {"dates": [], "bars": {}, "missing": [], "partial": "%s is not in today's instrument master" % sym}
        try:
            if self.tm_window is None:
                self.tm_window = timemachine.Window(self.trader)
            end = smart.previous_trading_day(now.date(), cal).isoformat()
            return timemachine.ensure_timemachine_window(
                self.trader, end, sym, f["segment"], f["token"], self.client, now,
                int(timemachine.settings(cfg)["days"]), cal, store=self.tm_window)
        except Exception as e:                               # a broker or disk failure never ends the cycle
            log.warning("time machine window for %s failed: %s", sym, e)
            return {"dates": [], "bars": {}, "missing": [], "partial": "%s: %s" % (type(e).__name__, str(e)[:200])}

    def timemachine_verdict(self, sym, strategy, now, cfg):
        """in-timemachine's replay of `strategy` on sym's window: {"ok", "reason", "data"}, once per day and rule."""
        key = json.dumps([self.day, sym, strategy, strat.strategy_cfg(cfg, strategy), cfg.get("session"),
                          timemachine.settings(cfg)], sort_keys=True, default=str)
        if key in self.tm_cache:
            return self.tm_cache[key]
        window = self.timemachine_window(sym, now, cfg)
        doc = timemachine.check(self.trader, sym, strategy, cfg, window, (self.facts.get(sym) or {}).get("expiries", ()))
        if doc["data"] is not None:                          # an unavailable replay is retried at the next signal
            self.tm_cache[key] = doc
        return doc

    # ------------------------------------------------------------ the backtest
    def backtest(self, symbol, strategy, days, overrides=None):
        """Replay `strategy` on `symbol`'s last `days` closed trading days with these strategy settings
        (the saved ones, with `overrides` on top). History needs a broker session: one is opened if the
        engine has none (outside market hours too: history is exempt from the market-hours rule)."""
        now = smart.now_ist()
        cfg = smart.load_config(self.trader)
        cal = smart.read_json(self.p["calendar"], {}) or {}
        if symbol not in DEFAULT_SYMBOLS:
            raise EngineError("symbol must be one of %s" % ", ".join(DEFAULT_SYMBOLS))
        if overrides:
            cfg = dict(cfg, strategies=dict(cfg.get("strategies") or {}, **{
                strategy: {**((cfg.get("strategies") or {}).get(strategy) or {}), **overrides}}))
        with self.op:
            if not self.ensure_client(now):
                raise EngineError("no broker session for history: %s" % (self.angel.get("last_error") or "login failed"))
            if symbol not in self.facts or self.day != now.date().isoformat():
                self.ensure_day(now, dict(cfg, paper=dict(cfg.get("paper") or {}, symbols=sorted(
                    set(self.symbols(cfg)) | {symbol}))), cal)
            f = self.facts.get(symbol)
            client = self.client
        if not f:
            raise EngineError("%s is not in today's instrument master" % symbol)
        try:
            return timemachine.backtest(self.trader, symbol, f["segment"], f["token"], client, cfg, strategy, days,
                                        now, cal, f.get("expiries", ()))
        except smart.SmartError as e:
            raise EngineError(str(e))

    def research_inputs(self, days, symbols, premiums=None, option_slippage_pct=None):
        """History windows (one seed day + `days` days with bars), expiries, costs and 1R in rupees for the
        comparison and the sweep. One broker session, history from the candle cache when it is there."""
        now = smart.now_ist()
        cfg = smart.load_config(self.trader)
        cal = smart.read_json(self.p["calendar"], {}) or {}
        bad = [s for s in symbols if s not in DEFAULT_SYMBOLS]
        if bad or not symbols:
            raise EngineError("symbols must be a non-empty subset of %s" % ", ".join(DEFAULT_SYMBOLS))
        with self.op:
            if not self.ensure_client(now):
                raise EngineError("no broker session for history: %s" % (self.angel.get("last_error") or "login failed"))
            if any(s not in self.facts for s in symbols) or self.day != now.date().isoformat() or not self.master_rows:
                self.ensure_day(now, dict(cfg, paper=dict(cfg.get("paper") or {}, symbols=sorted(
                    set(self.symbols(cfg)) | set(symbols)))), cal)
            facts, client, rows = dict(self.facts), self.client, list(self.master_rows or [])
        windows = {}
        try:
            for s in symbols:
                f = facts.get(s)
                if not f:
                    raise EngineError("%s is not in today's instrument master" % s)
                windows[s] = timemachine.history_window(self.trader, f["segment"], f["token"], client, days, now, cal)
            lots = research.lots_from_master(rows, symbols, now.date())
            missing = [s for s in symbols if not lots.get(s)]
            if missing:
                raise EngineError("no option lot size in today's master for %s" % ", ".join(missing))
            ch = smart.read_json(self.p["charges"], {}) or {}
            costs = research.cost_model(cfg, ch, lots, premiums, option_slippage_pct)
            acct = cfg.get("account") or {}
            risk_inr = float(smart.require_account(cfg)) * float(acct.get("risk_per_trade_pct", 1.0)) / 100
        except smart.SmartError as e:
            raise EngineError(str(e))
        return cfg, windows, {s: facts[s].get("expiries", ()) for s in symbols}, costs, risk_inr, now

    def backtest_compare(self, days, symbols, premiums=None, option_slippage_pct=None, stop_slippage_r=None):
        cfg, windows, expiries, costs, risk_inr, now = self.research_inputs(days, symbols, premiums,
                                                                            option_slippage_pct)
        out = research.compare(windows, cfg, expiries, costs, risk_inr, stop_slippage_r)
        out.update(as_of_ist=now.isoformat(), days=days, symbols=symbols, options=OPTIONS_NOTE)
        return research.finite(out)

    def backtest_sweep(self, days, symbols, version="EMA_ORB_C", premiums=None, option_slippage_pct=None,
                       stop_slippage_r=None):
        cfg, windows, expiries, costs, risk_inr, now = self.research_inputs(days, symbols, premiums,
                                                                            option_slippage_pct)
        out = research.sweep(windows, cfg, expiries, costs, risk_inr, version, stop_slippage_r)
        out.update(as_of_ist=now.isoformat(), days=days, symbols=symbols, options=OPTIONS_NOTE)
        return research.finite(out)

    # ------------------------------------------------------------ the UI's view
    def snapshot(self):
        cfg = smart.read_json(self.p["config"], {}) or {}
        ch = smart.read_json(self.p["charges"], {}) or {}
        now = smart.now_ist()
        today = now.date().isoformat()
        opens = []
        for t in self.store.open_trades():
            ltp = paper.valid_price(t.get("ltp"))
            lot = t["quantity"] // t["lots"]
            if ltp is not None:
                g, c, n = paper.pnl(t["entry_price"], ltp, t["order_qtys"], t["segment"], ch)
                t.update(unrealized_gross=round(g, 2), unrealized_net=round(n, 2), est_charges=round(c, 2))
            t.update(lot_size=lot, profit_per_lot=None if ltp is None else round((ltp - t["entry_price"]) * lot, 2),
                     locked_per_lot=round((t["stop_premium"] - t["entry_price"]) * lot, 2),
                     sl_label=exits.label(t.get("sl_rule")))
            opens.append(t)
        closed = self.store.trades(today, "CLOSED", 200)
        for t in closed:
            t["exit_label"] = exits.label(t["exit_reason"])
        keys = list(strat.STRATEGIES)
        sess, pap = cfg.get("session") or {}, cfg.get("paper") or {}
        fs = self.feed.status()
        lag = fs.get("lag_ms_last_minute") or {}
        return {
            "server_time_ist": now.isoformat(), "today": today,
            "engine": dict(self.status, running=self.running,
                           desired_running=self.store.get("desired_running", "1") == "1"),
            "angel": dict(self.angel, feed={
                "alive": fs["alive"], "managed": fs["managed"], "connected": bool(fs.get("connected")) and fs["alive"],
                "reconnects": fs.get("reconnects", 0), "ticks": fs.get("ticks", 0), "subscribed": fs.get("subscribed"),
                "lag_median_ms": lag.get("median"), "lag_worst_ms": lag.get("worst"), "stale": fs.get("stale", 0),
                "last_error": fs.get("last_error"), "updated_ist": fs.get("updated_ist"), "restarts": fs["restarts"],
                "note": fs.get("note")}),
            "capabilities": dict(self.probe_status(), missing=self.unconfirmed()),
            "market": [dict(self.market[s], stale=bool(self.market[s].get("stale")) or not self.running)
                       for s in self.symbols(cfg) if s in self.market],
            "config": {"entry_start": sess.get("entry_start", "09:30"), "entry_cutoff": sess.get("entry_end", "14:00"),
                       "flat_by": sess.get("flat_by", "15:10"), "auto_execute": pap.get("auto_execute", True),
                       "demo_mode": bool(pap.get("demo_mode")), "symbols": self.symbols(cfg), "capital_inr": (cfg.get("account") or {}).get("capital_inr")},
            "strategies": [{"key": k, "name": strat.STRATEGIES[k]["name"], **strat.strategy_cfg(cfg, k)} for k in keys],
            "signals": self.store.signals(today, 200),
            "open_trades": opens,
            "closed_trades": closed,
            "stats_today": self.store.stats(today, keys),
            "stats_all_time": self.store.stats(None, keys),
            "unrealized_net": round(sum(t.get("unrealized_net") or 0 for t in opens), 2),
            "intel": {k: self.intel.get(k) for k in self.symbols(cfg) if self.intel.get(k)},
        }


engine = Engine()
