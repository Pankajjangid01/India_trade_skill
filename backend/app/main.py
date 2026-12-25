"""Backend: FastAPI (REST) + Socket.IO (live state push) around the trading engine."""

import asyncio
import hmac
import logging
import logging.handlers
import os
import re
from contextlib import asynccontextmanager
from typing import Dict, List, Optional

import socketio
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import config

os.makedirs(os.path.join(config.TRADER_DIR, "state"), exist_ok=True)
logging.basicConfig(level=getattr(logging, config.LOG_LEVEL, logging.INFO),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_fh = logging.handlers.RotatingFileHandler(os.path.join(config.TRADER_DIR, "state", "engine.log"),
                                           maxBytes=5_000_000, backupCount=3, encoding="utf-8")
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.getLogger().addHandler(_fh)
log = logging.getLogger("backend")

from app import exits, intel, lorentzian, paper, replay, research, skills  # noqa: E402
from app.engine import EngineError, engine, protect_cfg  # noqa: E402
from app.sp import smart  # noqa: E402
from app.strategies import INDICES, STOP_METHODS, STRATEGIES, TREND_FILTERS, ZERO_OK, strategy_cfg  # noqa: E402

sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins=config.CORS_ORIGINS)
PUSH_SEC = 2


async def push_loop():
    while True:
        try:
            await sio.emit("state", await run_in_threadpool(engine.snapshot))
        except Exception:
            log.exception("state push failed")
        await asyncio.sleep(PUSH_SEC)


@asynccontextmanager
async def lifespan(app):
    loop = asyncio.get_running_loop()
    engine.listeners.append(lambda ev, data: asyncio.run_coroutine_threadsafe(sio.emit(ev, data), loop))
    pusher = asyncio.create_task(push_loop())
    if config.AUTO_START and engine.store.get("desired_running", "1") == "1":
        try:
            await run_in_threadpool(engine.start)
        except EngineError as e:
            log.error("auto-start refused: %s", e)
    yield
    pusher.cancel()
    await run_in_threadpool(engine.stop, False)    # keep the user's choice for the next start


def authorized(token):
    """True when no APP_TOKEN is set (local only) or `token` matches it (constant-time compare)."""
    if not config.APP_TOKEN:
        return True
    return isinstance(token, str) and hmac.compare_digest(token.encode(), config.APP_TOKEN.encode())


api = FastAPI(title=config.APP_NAME, lifespan=lifespan)


@api.middleware("http")
async def require_token(request: Request, call_next):
    # everything but the health check (Render probes it) needs "Authorization: Bearer <APP_TOKEN>", /docs included
    header = request.headers.get("authorization", "")
    if request.url.path != "/health" and not authorized(header[7:] if header.startswith("Bearer ") else None):
        return JSONResponse({"detail": "access token missing or wrong"}, status_code=401)
    return await call_next(request)


# added after the token check so it wraps it: preflights pass and a 401 still carries CORS headers
api.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])
app = socketio.ASGIApp(sio, api, socketio_path="/ws")


@sio.event
async def connect(sid, environ, auth=None):
    if not authorized((auth or {}).get("token") if isinstance(auth, dict) else None):
        raise socketio.exceptions.ConnectionRefusedError("unauthorized")
    await sio.emit("state", await run_in_threadpool(engine.snapshot), to=sid)


@api.get("/health")
async def health():
    return {"ok": True, "engine_running": engine.running}


@api.get("/api/v1/state")
async def state():
    return await run_in_threadpool(engine.snapshot)


@api.post("/api/v1/engine/start")
async def start():
    try:
        await run_in_threadpool(engine.start)
    except EngineError as e:
        raise HTTPException(409, str(e))
    if not engine.running:
        raise HTTPException(500, "the engine thread did not start")
    return await run_in_threadpool(engine.snapshot)


@api.post("/api/v1/engine/stop")
async def stop():
    try:
        await run_in_threadpool(engine.stop)
    except EngineError as e:
        raise HTTPException(409, str(e))
    if engine.running:
        raise HTTPException(500, "the engine is still running")
    return await run_in_threadpool(engine.snapshot)


@api.post("/api/v1/trades/{trade_id}/close")
async def close_trade(trade_id: str):
    try:
        return await run_in_threadpool(engine.close_manual, trade_id)
    except EngineError as e:
        raise HTTPException(409, str(e))


@api.get("/api/v1/trades")
async def trades(date: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), status: Optional[str] = None):
    return engine.store.trades(date, status)


@api.get("/api/v1/signals")
async def signals(date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$")):
    return engine.store.signals(date)


@api.get("/api/v1/stats/daily")
async def daily(days: int = Query(30, ge=1, le=365)):
    return engine.store.daily(days)


# ---------------------------------------------------------------- settings (trader/config.json)

HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class Account(BaseModel):
    capital_inr: Optional[float] = Field(None, gt=0)
    risk_per_trade_pct: Optional[float] = Field(None, gt=0, le=10)
    max_daily_loss_pct: Optional[float] = Field(None, gt=0, le=50)
    max_trades_per_day: Optional[int] = Field(None, ge=1, le=50)
    max_consecutive_losses: Optional[int] = Field(None, ge=1, le=50)
    max_lots_per_trade: Optional[int] = Field(None, ge=1, le=3)      # in-budget's HARD_MAX_LOTS is 3
    lot_mode: Optional[str] = Field(None, pattern=r"^(auto|fixed)$")  # auto: the bot decides 1..max (app/lots.py)
    max_capital_per_trade_pct: Optional[float] = Field(None, gt=0, le=100)


class Session(BaseModel):
    entry_start: Optional[str] = Field(None, pattern=HHMM)
    entry_end: Optional[str] = Field(None, pattern=HHMM)
    flat_by: Optional[str] = Field(None, pattern=HHMM)
    expiry_day_flat_by: Optional[str] = Field(None, pattern=HHMM)
    # in-chain's choose_expiry: on the nearest's expiry day, the next expiry from this time (09:15 = never the
    # expiring contract; 2026-12-01's 14:00 bought NIFTY options that expired the same afternoon)
    expiry_day_last_entry: Optional[str] = Field(None, pattern=HHMM)


class Exit(BaseModel):
    max_premium_loss_pct: Optional[float] = Field(None, gt=0, lt=100)
    # the rupee profit lock (paper.profit_lock_cfg): 0 turns it off
    profit_lock_rs_per_lot: Optional[float] = Field(None, ge=0, le=100000)
    profit_lock_keep_pct: Optional[float] = Field(None, ge=10, le=95)
    profit_lock_keep_max_pct: Optional[float] = Field(None, ge=10, le=95)   # the ladder's top (= keep_pct: flat)
    profit_lock_ramp_x: Optional[float] = Field(None, ge=1.5, le=20)        # ... reached at this x the lock
    # profit protection on the premium (engine.PROTECT_DEFAULTS); a trigger of 0 turns that stage off
    protect_enabled: Optional[bool] = None
    protect_peak: Optional[str] = Field(None, pattern=r"^(high|close)$")
    protect_reduce_at_r: Optional[float] = Field(None, ge=0, le=5)
    protect_reduce_stop_r: Optional[float] = Field(None, ge=-1, le=0)
    protect_breakeven_at_r: Optional[float] = Field(None, ge=0, le=5)

    @field_validator("protect_reduce_at_r", "protect_breakeven_at_r")
    @classmethod
    def trigger(cls, v):
        if v is not None and 0 < v < 0.25:
            raise ValueError("a protection trigger is 0 (off) or at least 0.25 R")
        return v


class ExitFields(BaseModel):
    """exits.DEFAULTS, each optional: a field sent as null removes that override (back to the shared or default)."""
    model_config = ConfigDict(extra="forbid")
    mode: Optional[str] = None
    atr_len: Optional[int] = Field(None, ge=2, le=100)
    init_stop_mult: Optional[float] = Field(None, ge=0.5, le=10)
    trail_mult: Optional[float] = Field(None, ge=0.5, le=10)
    min_hold: Optional[int] = Field(None, ge=1, le=50)
    confirm_bars: Optional[int] = Field(None, ge=1, le=20)
    cooldown_bars: Optional[int] = Field(None, ge=0, le=50)
    trend_exit_on: Optional[bool] = None
    max_risk_on: Optional[bool] = None
    max_risk_pct: Optional[float] = Field(None, ge=1, le=90)
    breakeven_on: Optional[bool] = None
    breakeven_at_r: Optional[float] = Field(None, ge=0.25, le=10)
    ladder_on: Optional[bool] = None
    ladder: Optional[List[List[float]]] = None       # [[profit_inr, lock_inr], ...] a lot
    ladder_every: Optional[float] = Field(None, ge=0)
    ladder_add: Optional[float] = Field(None, ge=0)
    cost_buffer_inr: Optional[float] = Field(None, ge=0, le=100000)   # null: auto (charges and half the spread)
    emergency_on: Optional[bool] = None

    @field_validator("mode")
    @classmethod
    def known_mode(cls, v):
        if v is not None and v not in exits.MODES:
            raise ValueError("mode must be one of %s" % ", ".join(exits.MODES))
        return v

    @field_validator("ladder")
    @classmethod
    def ladder_rows(cls, v):
        if v is None:
            return v
        if not 1 <= len(v) <= 12 or any(len(r) != 2 for r in v):
            raise ValueError("ladder is 1 to 12 rows of [profit_inr, lock_inr]")
        at, keep = [r[0] for r in v], [r[1] for r in v]
        if at[0] <= 0 or any(b <= a for a, b in zip(at, at[1:])):
            raise ValueError("ladder profits must be above 0 and strictly ascending")
        if any(not 0 <= k < a for a, k in v):
            raise ValueError("each ladder lock must be at least 0 and below its profit")
        if any(b < a for a, b in zip(keep, keep[1:])):
            raise ValueError("ladder locks must never decrease")
        return v


class Exits(ExitFields):
    per_strategy: Optional[Dict[str, ExitFields]] = None
    lot_size: Optional[Dict[str, Optional[int]]] = None    # {index: lots' units}, checked against Angel's; null removes

    @field_validator("per_strategy")
    @classmethod
    def known_strategies(cls, v):
        bad = [k for k in v or {} if k not in STRATEGIES]
        if bad:
            raise ValueError("unknown strategy %s (one of %s)" % (", ".join(bad), ", ".join(STRATEGIES)))
        return v

    @field_validator("lot_size")
    @classmethod
    def lot_sizes(cls, v):
        if any(k not in INDICES or (n is not None and not 1 <= n <= 10000) for k, n in (v or {}).items()):
            raise ValueError("lot_size wants {%s: 1..10000 or null}" % "|".join(INDICES))
        return v


class Paper(BaseModel):
    auto_execute: Optional[bool] = None
    demo_mode: Optional[bool] = None        # engine.DEMO_ACCOUNT / DEMO_STRATEGY_TRADES while on
    symbols: Optional[List[str]] = None

    @field_validator("symbols")
    @classmethod
    def known(cls, v):
        bad = [s for s in v or [] if s.upper() not in ("NIFTY", "SENSEX", "BANKNIFTY")]
        if bad or (v is not None and not v):
            raise ValueError("symbols must be a non-empty subset of NIFTY, SENSEX, BANKNIFTY")
        return [s.upper() for s in v] if v else v


class SettingsIn(BaseModel):
    account: Optional[Account] = None
    session: Optional[Session] = None
    exit: Optional[Exit] = None
    exits: Optional[Exits] = None
    paper: Optional[Paper] = None
    strategies: Optional[Dict[str, Dict[str, object]]] = None
    intel: Optional[Dict[str, object]] = None


def clean_intel(vals):
    """intel settings checked against intel.DEFAULTS' types: 422 on anything unknown or out of range."""
    clean = {}
    for k, v in (vals or {}).items():
        if k not in intel.DEFAULTS:
            raise HTTPException(422, "intel has no setting %s" % k)
        want = type(intel.DEFAULTS[k])
        if want is bool and isinstance(v, str):
            v = v.strip().lower() in ("true", "1")
        try:
            v = want(v) if want is not bool else bool(v)
        except (TypeError, ValueError):
            raise HTTPException(422, "intel.%s must be %s" % (k, want.__name__))
        if want in (int, float) and (v < 0 if k in intel.ZERO_OK else v <= 0):
            raise HTTPException(422, "intel.%s must be %s 0" % (k, "at least" if k in intel.ZERO_OK else "above"))
        if k in ("min_score", "confirm_min_score") and v > 100:
            raise HTTPException(422, "intel.%s is a score out of 100" % k)
        if k in ("start", "last_entry") and not re.match(HHMM, v):
            raise HTTPException(422, "intel.%s must be HH:MM" % k)
        clean[k] = v
    return clean


def settings_view(cfg):
    x = cfg.get("exits") or {}
    return {"account": cfg.get("account") or {}, "session": cfg.get("session") or {},
            "exit": {**paper.PROFIT_LOCK_DEFAULTS, **(cfg.get("exit") or {}), **protect_cfg(cfg)},
            "exits": {**exits.settings(cfg), "per_strategy": x.get("per_strategy") or {},
                      "lot_size": x.get("lot_size") or {}},
            "paper": {"auto_execute": True, "demo_mode": False, "symbols": ["NIFTY", "SENSEX", "BANKNIFTY"],
                      **(cfg.get("paper") or {})},
            "strategies": {k: {"name": v["name"], **strategy_cfg(cfg, k)} for k, v in STRATEGIES.items()},
            "intel": intel.settings(cfg)}


def merge_exits(x, sent):
    """config exits with the fields sent merged in: a null removes that override; per_strategy and lot_size merge
    by key (a null strategy field or index removes it)."""
    x = dict(x or {})
    for k, v in sent.items():
        if v is None:
            x.pop(k, None)
        elif k == "per_strategy":
            ps = dict(x.get(k) or {})
            for key, vals in v.items():
                ps[key] = {f: w for f, w in {**(ps.get(key) or {}), **vals}.items() if w is not None}
            x[k] = {key: vals for key, vals in ps.items() if vals}
        elif k == "lot_size":
            x[k] = {i: n for i, n in {**(x.get(k) or {}), **v}.items() if n is not None}
        else:
            x[k] = v
    return x


def clean_strategy(key, vals):
    """A strategy's settings checked against its defaults' types: 422 on anything unknown or out of range."""
    if key not in STRATEGIES:
        raise HTTPException(422, "unknown strategy %s" % key)
    defaults = STRATEGIES[key]["defaults"]
    clean = {}
    for k, v in (vals or {}).items():
        if k not in defaults:
            raise HTTPException(422, "%s has no setting %s" % (key, k))
        want = type(defaults[k])
        if want is bool and isinstance(v, str):           # bool("false") is True: read the word
            if v.strip().lower() not in ("true", "false", "1", "0"):
                raise HTTPException(422, "%s.%s must be true or false" % (key, k))
            v = v.strip().lower() in ("true", "1")
        try:
            v = want(v) if want is not bool else bool(v)
        except (TypeError, ValueError):
            raise HTTPException(422, "%s.%s must be %s" % (key, k, want.__name__))
        lim = lorentzian.RANGES.get(k) if key == "LORENTZIAN" else None
        if lim:
            if not lim[0] <= v <= lim[1]:
                raise HTTPException(422, "%s.%s must be %g to %g" % (key, k, lim[0], lim[1]))
        elif want in (int, float) and (v < 0 if k in ZERO_OK else v <= 0):
            raise HTTPException(422, "%s.%s must be %s 0" % (key, k, "at least" if k in ZERO_OK else "above"))
        if k == "stop_method" and v not in STOP_METHODS:
            raise HTTPException(422, "%s.stop_method must be one of %s" % (key, ", ".join(STOP_METHODS)))
        if k == "entry_end" and v and not re.match(HHMM, v):
            raise HTTPException(422, "%s.entry_end must be HH:MM or empty" % key)
        if k in ("start_after", "entry_start") and not re.match(HHMM, v):
            raise HTTPException(422, "%s.start_after must be HH:MM" % key)
        if k == "trend_filter" and v not in TREND_FILTERS:
            raise HTTPException(422, "%s.trend_filter must be one of %s" % (key, ", ".join(TREND_FILTERS)))
        if k == "stop_rule" and v not in ("or-mid", "or-opposite"):
            raise HTTPException(422, "%s.stop_rule must be or-mid or or-opposite" % key)
        if key == "LORENTZIAN" and k in lorentzian.CHOICES:
            v = v.strip().lower() if k == "source" else v.strip().upper()
            if v not in lorentzian.CHOICES[k]:
                raise HTTPException(422, "%s.%s must be one of %s" % (key, k, ", ".join(lorentzian.CHOICES[k])))
        if k == "symbols":
            names = [x.strip().upper() for x in v.split(",") if x.strip()]
            if not names or any(x not in INDICES for x in names):
                raise HTTPException(422, "%s.symbols must be a comma-separated subset of %s" % (key, ", ".join(INDICES)))
            v = ",".join(names)
        clean[k] = v
    return clean


@api.get("/api/v1/settings")
async def get_settings():
    return settings_view(smart.load_config(config.TRADER_DIR))


@api.post("/api/v1/settings")
async def post_settings(body: SettingsIn):
    path = smart.trader_paths(config.TRADER_DIR)["config"]
    with smart.FileLock(path + ".lock"):
        cfg = smart.load_config(config.TRADER_DIR)
        for section in ("account", "session", "exit", "paper"):
            part = getattr(body, section)
            if part is not None:
                cfg[section] = {**(cfg.get(section) or {}), **part.model_dump(exclude_none=True)}
        if body.exits is not None:
            cfg["exits"] = merge_exits(cfg.get("exits"), body.exits.model_dump(exclude_unset=True))
            for key in (None,) + tuple(STRATEGIES):
                x = exits.settings(cfg, key)
                if x["ladder_every"] > 0 and x["ladder_add"] > x["ladder_every"]:
                    raise HTTPException(422, "exits%s: ladder_add %g must not exceed ladder_every %g" % (
                        ".per_strategy." + key if key else "", x["ladder_add"], x["ladder_every"]))
        s = cfg.get("session") or {}
        if not s.get("entry_start", "09:30") < s.get("entry_end", "14:00") <= s.get("flat_by", "15:10"):
            raise HTTPException(422, "need entry_start < entry cutoff <= flat_by")
        for key, vals in (body.strategies or {}).items():
            clean = clean_strategy(key, vals)
            cfg.setdefault("strategies", {})[key] = {**(cfg["strategies"].get(key) or {}), **clean}
        if body.intel is not None:
            cfg["intel"] = {**(cfg.get("intel") or {}), **clean_intel(body.intel)}
        lc = strategy_cfg(cfg, "LORENTZIAN")
        if int(lc["kernel_lag"]) >= int(lc["kernel_lookback"]):
            raise HTTPException(422, "LORENTZIAN.kernel_lag must be below kernel_lookback (the Gaussian kernel's "
                                     "lookback is kernel_lookback - kernel_lag)")
        smart.write_json(path, cfg)
    log.info("settings updated: %s", ", ".join(k for k, v in body.model_dump(exclude_none=True).items() if v))
    return settings_view(cfg)


# ---------------------------------------------------------------- the skill pack, the time machine, the backtest

@api.get("/api/v1/skills")
async def skill_catalog():
    """Every runnable command, with the last run of each (its ok, reason and time)."""
    out = {}
    for skill, cmds in skills.catalog().items():
        out[skill] = {}
        for cmd, desc in cmds.items():
            last = skills.last(skill, cmd) or {}
            out[skill][cmd] = {"description": desc, "last": {"ok": last.get("ok"), "reason": last.get("reason"),
                                                             "started_ist": (last.get("data") or {}).get("started_ist")}
                               if last else None}
    return out


class SkillRun(BaseModel):
    args: Dict[str, object] = Field(default_factory=dict)


@api.post("/api/v1/skills/{skill}/{command}")
async def skill_run(skill: str, command: str, body: SkillRun):
    try:
        skills.argv_for(skill, command, body.args)        # 422 before anything runs
    except skills.SkillError as e:
        raise HTTPException(422, str(e))
    return await run_in_threadpool(skills.run, skill, command, body.args)


@api.get("/api/v1/skills/{skill}/{command}")
async def skill_last(skill: str, command: str):
    if command not in skills.COMMANDS.get(skill, {}):
        raise HTTPException(404, "unknown skill command")
    doc = skills.last(skill, command)
    if doc is None:
        raise HTTPException(404, "%s %s has not run yet" % (skill, command))
    return doc


@api.get("/api/v1/timemachine/{symbol}/{strategy}")
async def timemachine_last(symbol: str, strategy: str):
    """The engine's last pre-trade verdict for this index and strategy (state/timemachine/<S>_<STRATEGY>.json)."""
    if symbol.upper() not in ("NIFTY", "SENSEX", "BANKNIFTY") or strategy not in STRATEGIES:
        raise HTTPException(404, "unknown symbol or strategy")
    doc = smart.read_json(os.path.join(config.TRADER_DIR, "state", "timemachine",
                                       "%s_%s.json" % (symbol.upper(), strategy)))
    if doc is None:
        raise HTTPException(404, "no verdict yet: one is made at the first signal of the day")
    return doc


class LcBacktestIn(BaseModel):
    symbol: str = Field("NIFTY", pattern=r"^(NIFTY|SENSEX|BANKNIFTY)$")
    days: int = Field(40, ge=10, le=120)


# the backtest routes before /lorentzian/{symbol}: FastAPI matches in order
@api.post("/api/v1/lorentzian/backtest")
async def lc_backtest_start(body: LcBacktestIn):
    """Starts the four-configuration comparison in the background; GET the same path for its progress and result."""
    try:
        return engine.lc_backtest_start(body.symbol, body.days)
    except EngineError as e:
        raise HTTPException(409, str(e))


@api.get("/api/v1/lorentzian/backtest")
async def lc_backtest_status():
    return engine.lc_job or {"status": "idle"}


@api.get("/api/v1/lorentzian/{symbol}")
async def lorentzian_view(symbol: str, build: bool = False):
    """The Lorentzian tab: the live model's latest bar, today's bars and decisions; build=true builds it now."""
    if symbol.upper() not in INDICES:
        raise HTTPException(404, "unknown index %s" % symbol)
    try:
        return research.finite(await run_in_threadpool(engine.lc_view, symbol.upper(), build))
    except EngineError as e:
        raise HTTPException(409, str(e))


class BacktestIn(BaseModel):
    symbol: str = Field("NIFTY", pattern=r"^(NIFTY|SENSEX|BANKNIFTY)$")
    strategy: str = "ORB"
    days: int = Field(60, ge=20, le=250)
    overrides: Dict[str, object] = Field(default_factory=dict)


@api.post("/api/v1/backtest")
async def backtest(body: BacktestIn):
    overrides = clean_strategy(body.strategy, body.overrides)
    try:
        return await run_in_threadpool(engine.backtest, body.symbol, body.strategy, body.days, overrides)
    except EngineError as e:
        raise HTTPException(409, str(e))


class ResearchIn(BaseModel):
    days: int = Field(250, ge=60, le=250)
    symbols: List[str] = Field(default_factory=lambda: ["NIFTY", "BANKNIFTY", "SENSEX"])
    assumed_premium: Dict[str, float] = Field(default_factory=dict)
    option_slippage_pct: Optional[float] = Field(None, ge=0, le=10)
    stop_slippage_r: Optional[float] = Field(None, ge=0, le=1)

    @field_validator("symbols")
    @classmethod
    def known_symbols(cls, v):
        v = [s.upper() for s in v]
        if not v or any(s not in ("NIFTY", "SENSEX", "BANKNIFTY") for s in v):
            raise ValueError("symbols must be a non-empty subset of NIFTY, SENSEX, BANKNIFTY")
        return v

    @field_validator("assumed_premium")
    @classmethod
    def premiums(cls, v):
        if any(k.upper() not in ("NIFTY", "SENSEX", "BANKNIFTY") or not 1 <= x <= 5000 for k, x in v.items()):
            raise ValueError("assumed_premium wants {NIFTY|SENSEX|BANKNIFTY: 1..5000}")
        return {k.upper(): x for k, x in v.items()}


class SweepIn(ResearchIn):
    version: str = Field("EMA_ORB_C", pattern=r"^EMA_ORB_[BC]$")


@api.post("/api/v1/backtest/compare")
async def backtest_compare(body: ResearchIn):
    """The four strategy versions on each index and combined, with costs, realistic fills and a
    50 / 25 / 25 chronological train / validation / test split."""
    try:
        return await run_in_threadpool(engine.backtest_compare, body.days, body.symbols, body.assumed_premium,
                                       body.option_slippage_pct, body.stop_slippage_r)
    except EngineError as e:
        raise HTTPException(409, str(e))


@api.post("/api/v1/backtest/sweep")
async def backtest_sweep(body: SweepIn):
    """Targets 1R..3R x stop methods for the hybrid, chosen on train, confirmed on validation, test shown for
    the chosen setting only."""
    try:
        return await run_in_threadpool(engine.backtest_sweep, body.days, body.symbols, body.version,
                                       body.assumed_premium, body.option_slippage_pct, body.stop_slippage_r)
    except EngineError as e:
        raise HTTPException(409, str(e))


# ---------------------------------------------------------------- intelligence, Replay and the Accuracy Lab

@api.get("/api/v1/intel")
async def intel_view():
    """The live intelligence of every index: pre-market, timeframes, order flow, OI, the current decision."""
    return research.finite(dict(engine.intel))


class ReplayIn(BaseModel):
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    symbols: List[str] = Field(default_factory=lambda: ["NIFTY"])
    strategies: Optional[List[str]] = None
    speed: int = Field(5, ge=0, le=600)
    lots: int = Field(0, ge=0, le=3)                                    # 0 = the bot decides

    @field_validator("symbols")
    @classmethod
    def known_symbols(cls, v):
        v = [s.upper() for s in v]
        if not v or any(s not in INDICES for s in v):
            raise ValueError("symbols must be a non-empty subset of NIFTY, SENSEX, BANKNIFTY")
        return v

    @field_validator("strategies")
    @classmethod
    def known_strats(cls, v):
        if v is not None and any(k not in STRATEGIES for k in v):
            raise ValueError("unknown strategy in %s" % v)
        return v


class ReplayControl(BaseModel):
    action: str = Field(..., pattern=r"^(pause|resume|step|speed|stop)$")
    speed: Optional[int] = Field(None, ge=0, le=600)


@api.post("/api/v1/replay/start")
async def replay_start(body: ReplayIn):
    """Replays body.date minute by minute (Angel One data only), simulated paper trades kept apart from live ones."""
    if body.date >= smart.now_ist().date().isoformat():
        raise HTTPException(422, "replay a past trading day (today's session is the live one)")
    engine.replay.start(body.date, body.symbols, body.strategies, body.speed, body.lots)
    return engine.replay.state(False)


@api.post("/api/v1/replay/control")
async def replay_control(body: ReplayControl):
    return research.finite(engine.replay.control(body.action, body.speed))


@api.get("/api/v1/replay/state")
async def replay_state(bars: bool = True):
    return research.finite(engine.replay.state(bars))


class LabIn(BaseModel):
    days: int = Field(20, ge=3, le=250)
    lots: List[int] = Field(default_factory=lambda: [0, 1, 2, 3])       # 0 = the bot decides
    symbols: List[str] = Field(default_factory=lambda: ["NIFTY", "BANKNIFTY", "SENSEX"])
    optimize: bool = False
    end: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @field_validator("symbols")
    @classmethod
    def known_symbols(cls, v):
        v = [s.upper() for s in v]
        if not v or any(s not in INDICES for s in v):
            raise ValueError("symbols must be a non-empty subset of NIFTY, SENSEX, BANKNIFTY")
        return v


@api.post("/api/v1/lab/start")
async def lab_start(body: LabIn):
    """Every enabled strategy replayed over the last N trading days: accuracy per strategy; optimize=true also runs
    the SMART / points-lock grid (chosen on the first 60 % of the days, reported on the rest)."""
    try:
        if not body.lots or any(n not in (0, 1, 2, 3) for n in body.lots):
            raise HTTPException(422, "lots: 0 (the bot decides), 1, 2 or 3")
        engine.lab.start(body.days, body.symbols, body.optimize, body.end, body.lots)
    except smart.SmartError as e:
        raise HTTPException(409, str(e))
    return engine.lab.job


@api.get("/api/v1/lab")
async def lab_status():
    return research.finite(engine.lab.job)


@api.get("/api/v1/account")
async def account():
    """The paper account: capital + every closed trade's net P&L (balance), the premium in open trades, free cash,
    and the lot settings."""
    cfg = smart.load_config(config.TRADER_DIR)
    from app import lots as lotsmod
    out = await run_in_threadpool(engine.account, cfg)
    return dict(out, max_lots=lotsmod.user_max(cfg), lot_mode=lotsmod.mode(cfg))


@api.get("/api/v1/lab/benchmark")
async def lab_benchmark():
    """The one-year Angel One replay the shipped defaults were chosen on (app/benchmark.json)."""
    got = smart.read_json(os.path.join(os.path.dirname(__file__), "benchmark.json"))
    if got is None:
        raise HTTPException(404, "no benchmark file")
    return got


@api.post("/api/v1/lab/apply")
async def lab_apply():
    """Saves each strategy's setting the optimizer chose (on the train days, with a profit) to its settings."""
    res = (engine.lab.job or {}).get("result") or {}
    chosen = (res.get("optimizer") or {}).get("chosen")
    if not chosen:
        raise HTTPException(409, "no optimizer result with a chosen setting")
    return await post_settings(SettingsIn(strategies=chosen))
