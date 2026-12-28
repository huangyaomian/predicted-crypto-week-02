"""Quiet Basis Crypto — spot-only mean-reversion ladder for predicted-crypto-week-02.

Live bot for the make.fun race on predicted.gg (2026-12-28T21:54Z to
2027-01-04T21:54Z).  Spot coins only (BTC-USD / ETH-USD / SOL-USD / XRP-USD),
paid in full: no leverage, no shorting, sells never exceed the quantity held.

Idea, in one paragraph: the race scores MPPM(gamma=10), whose variance penalty
is roughly 5 * sigma^2, so the bot is built to be quiet.  It does not chase
trends.  Each coin has an anchor — half its 48-hour EMA, half its 48-hour
VWAP, both from Kraken hourly candles (predicted.gg serves no quotes) — and a
z-score of the current price against that anchor, scaled by recent hourly
return volatility.  Only when price falls well below the anchor does the bot
buy, in at most three spaced ladder rungs per coin; when price reverts toward
the anchor it sells in stages.  Gross exposure is capped at 25% of equity,
one coin at 8%, one order at 5% (the platform allows 25% per order; this bot
stays far inside it).  Cash is the default state and scores a par 0.

Transport: every HTTP call is a curl subprocess (no urllib).  GETs retry,
order POSTs are single-shot and reconciled on the next tick.  The API key is
handed to curl through a stdin config file, so it never appears in argv, in
logs, in the state file, or in this repo.  Every order is tagged
client_order_id = "mf1.<RACE_COMMIT8>.<n>" with n monotonic, floored at the
epoch, and persisted to the state file before the POST is sent.

Modes:
  ONCE=1     run a single tick and exit (cron mode)
  DRY_RUN=1  synthetic candles, no network, no key: print the would-be orders
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "quiet-basis-crypto/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
SPOT_RE = re.compile(r"^[A-Z0-9]+-USD$")
DEFAULT_SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD"]
DEFAULT_DEADLINE_ISO = "2027-01-04T21:54:00Z"

# --- strategy constants -------------------------------------------------------
EMA_SPAN_H = 48            # anchor EMA span, hourly candles
VWAP_WINDOW_H = 48         # anchor VWAP window, hours
Z_RUNGS = (-1.0, -1.75, -2.5)        # z at/below which rung 1/2/3 unlocks
RUNG_FRACS = (0.020, 0.025, 0.035)   # equity fraction per rung (sum = 8%)
MAX_RUNGS = 3
RUNG_MIN_GAP_SEC = 6 * 3600          # minimum time between rungs of one coin
RUNG_MIN_DROP = 0.008                # ... and price at least 0.8% below last rung
TRIM_Z = -0.30             # z back near anchor: sell half, once
EXIT_Z = 0.25              # z through anchor: sell the rest
MAX_DAILY_VOL = 0.07       # realised daily vol above 7%: no new buys
GROSS_CAP = 0.25           # gross spot exposure cap, fraction of equity
SYMBOL_CAP = 0.08          # per-coin cap
ORDER_CAP = 0.05           # per-order cap (platform limit is 0.25)
MIN_ORDER_USD = 100.0
STOP_LOSS = 0.04           # per-position stop, -4% from entry
DAILY_LOSS = 0.005         # UTC-day loss -0.5%: stop buying, trim half
DD_HALVE = 0.02            # drawdown -2%: halve exposure
DD_FLATTEN = 0.035         # drawdown -3.5%: flatten, halt 24h
HALT_SEC = 24 * 3600
FILLS_TARGET = 16          # accepted-order target (race gate is 10 fills)
TOPUP_USD = 600.0          # round-trip size used to top up fills late
TOPUP_WINDOW_H = 48.0      # top-ups only inside the last 48h
TOPUP_BUY_MIN_H = 2.0      # ... and the buy leg only while >2h remain
WINDDOWN_H = 6.0           # no new strategy buys inside the last 6h
FLATTEN_MIN = 30.0         # fully flat by deadline - 30min
QTY_DECIMALS = 6


# --- small helpers ------------------------------------------------------------
def parse_iso(text: str) -> datetime:
    cleaned = text.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def floor_qty(qty: float) -> str:
    scale = 10 ** QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


# --- signal -------------------------------------------------------------------
@dataclass
class Signal:
    symbol: str
    price: float
    anchor: float
    ema48: float
    vwap48: float
    z: float
    daily_vol: float


def compute_signal(symbol: str, closes: list[float], vwaps: list[float],
                   volumes: list[float], price: float) -> Signal | None:
    """Anchor = mean(EMA48, VWAP48); z = log(price/anchor) / deviation scale.

    The deviation scale is the hourly-return stdev over the last 48h scaled by
    sqrt(12) — roughly how far price normally wanders from a two-day anchor —
    floored so a dead-quiet tape cannot manufacture huge z-scores.
    """
    if price <= 0 or len(closes) < VWAP_WINDOW_H:
        return None
    ema48 = ema(closes[-168:], EMA_SPAN_H)
    tail_v = vwaps[-VWAP_WINDOW_H:]
    tail_vol = volumes[-VWAP_WINDOW_H:]
    vol_sum = sum(tail_vol)
    if vol_sum > 0 and len(tail_v) == VWAP_WINDOW_H:
        vwap48 = sum(v * q for v, q in zip(tail_v, tail_vol)) / vol_sum
    else:
        vwap48 = sum(closes[-VWAP_WINDOW_H:]) / VWAP_WINDOW_H
    anchor = 0.5 * ema48 + 0.5 * vwap48
    if anchor <= 0:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - VWAP_WINDOW_H + 1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]
    hourly_sigma = stdev(rets)
    daily_vol = hourly_sigma * math.sqrt(24.0)
    scale = max(hourly_sigma * math.sqrt(12.0), 0.004)
    z = math.log(price / anchor) / scale
    return Signal(symbol, price, anchor, ema48, vwap48, z, daily_vol)


def desired_rungs(z: float) -> int:
    n = 0
    for threshold in Z_RUNGS:
        if z <= threshold:
            n += 1
    return n


# --- state --------------------------------------------------------------------
def fresh_state(now_ts: float) -> dict[str, Any]:
    return {
        "seq": int(now_ts),          # epoch floor: never reuse a client_order_id
        "accepted_total": 0,
        "peak_equity": 0.0,
        "day": "",
        "day_start_equity": 0.0,
        "daily_trim_day": "",
        "dd_halved": False,
        "halt_until": 0.0,
        "symbols": {},               # sym -> {rungs,last_buy_ts,last_buy_px,entry_px,trimmed}
        "topup_pending": {},         # sym -> estimated qty awaiting its sell leg
    }


def load_state(path: Path, now_ts: float) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            base = fresh_state(now_ts)
            base.update({k: v for k, v in data.items() if k in base})
            base["seq"] = max(int(base["seq"]), int(now_ts))
            return base
    except (OSError, ValueError):
        pass
    return fresh_state(now_ts)


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


def sym_state(state: dict[str, Any], symbol: str) -> dict[str, Any]:
    return state["symbols"].setdefault(symbol, {
        "rungs": 0, "last_buy_ts": 0.0, "last_buy_px": 0.0,
        "entry_px": 0.0, "trimmed": False,
    })


# --- positions / account parsing ----------------------------------------------
@dataclass
class Position:
    qty: float = 0.0
    qty_text: str = "0"
    avg_cost: float = 0.0


def parse_account(doc: dict[str, Any]) -> float:
    for key in ("equity", "portfolio_value", "account_value", "net_liquidation", "cash"):
        try:
            val = float(doc.get(key) or 0.0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val > 0:
            return val
    return 0.0


def parse_positions(doc: dict[str, Any]) -> dict[str, Position]:
    items = doc.get("items") or doc.get("positions") or []
    out: dict[str, Position] = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("symbol"):
            continue
        sym = str(item["symbol"])
        try:
            qty = float(item.get("qty") or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        avg = 0.0
        for key in ("avg_cost", "average_price", "avg_entry_price", "entry_price"):
            try:
                avg = float(item.get(key) or 0.0)
            except (TypeError, ValueError):
                avg = 0.0
            if avg > 0:
                break
        if avg <= 0 and qty > 0:
            try:
                basis = float(item.get("cost_basis") or 0.0)
                if basis > 0:
                    avg = basis / qty
            except (TypeError, ValueError):
                pass
        out[sym] = Position(qty=qty, qty_text=str(item.get("qty") or "0"), avg_cost=avg)
    return out


# --- decision engine ----------------------------------------------------------
@dataclass
class Intent:
    symbol: str
    side: str                 # "buy" | "sell"
    notional: float = 0.0     # buys
    qty: float = 0.0          # sells (already capped at held quantity)
    qty_text: str = ""        # sells: exact text to send
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def _sell_intent(symbol: str, pos: Position, fraction: float, reason: str,
                 meta: dict[str, Any] | None = None) -> Intent | None:
    if pos.qty <= 0 or fraction <= 0:
        return None
    if fraction >= 0.999:
        return Intent(symbol, "sell", qty=pos.qty, qty_text=pos.qty_text,
                      reason=reason, meta=meta or {})
    qty = pos.qty * fraction
    text = floor_qty(qty)
    if float(text) <= 0:
        return None
    return Intent(symbol, "sell", qty=float(text), qty_text=text,
                  reason=reason, meta=meta or {})


def decide(now: datetime, deadline: datetime, equity: float,
           positions: dict[str, Position], signals: dict[str, Signal],
           state: dict[str, Any]) -> list[Intent]:
    """Pure-ish decision step: reads state, returns intents, mutates nothing.

    State changes land in apply_intent() only after an order is accepted, so a
    refused POST never burns a ladder rung or a risk flag.
    """
    if equity <= 0 or now >= deadline:
        return []
    hours_left = (deadline - now).total_seconds() / 3600.0
    now_ts = now.timestamp()

    def price_of(sym: str) -> float:
        sig = signals.get(sym)
        if sig:
            return sig.price
        pos = positions.get(sym)
        return pos.avg_cost if pos else 0.0

    held = {s: p for s, p in positions.items() if p.qty > 0}
    gross = sum(p.qty * price_of(s) for s, p in held.items())

    # Book-keeping views (not persisted here): day roll + peak.
    day = now.strftime("%Y-%m-%d")
    day_start = state["day_start_equity"] if state["day"] == day else equity
    peak = max(state["peak_equity"], equity)
    drawdown = (peak - equity) / peak if peak > 0 else 0.0
    daily_loss_hit = day_start > 0 and equity <= day_start * (1.0 - DAILY_LOSS)
    halted = now_ts < float(state.get("halt_until") or 0.0)

    # 1) Hard flatten: drawdown floor, or the final 30 minutes.
    if drawdown >= DD_FLATTEN or hours_left * 60.0 <= FLATTEN_MIN:
        reason = "dd-flatten" if drawdown >= DD_FLATTEN else "final-flatten"
        meta = {"halt": drawdown >= DD_FLATTEN}
        return [i for s, p in sorted(held.items())
                if (i := _sell_intent(s, p, 1.0, reason, dict(meta)))]

    intents: list[Intent] = []
    sold: set[str] = set()

    # 2) Top-up sell legs first: close yesterday's round trips promptly.
    for sym, est_qty in sorted(state.get("topup_pending", {}).items()):
        pos = held.get(sym)
        if not pos:
            continue
        qty = min(pos.qty, float(est_qty))
        if qty <= 0:
            continue
        full = qty >= pos.qty * 0.999
        text = pos.qty_text if full else floor_qty(qty)
        if float(text) <= 0:
            continue
        intents.append(Intent(sym, "sell", qty=float(text), qty_text=text,
                              reason="topup-sell", meta={"topup_sell": True}))
        sold.add(sym)

    # 3) Risk trims: drawdown halve (once until recovered), daily-loss trim.
    trim_fraction = 0.0
    trim_reason = ""
    trim_meta: dict[str, Any] = {}
    if drawdown >= DD_HALVE and not state.get("dd_halved"):
        trim_fraction, trim_reason, trim_meta = 0.5, "dd-halve", {"dd_halved": True}
    elif daily_loss_hit and state.get("daily_trim_day") != day:
        trim_fraction, trim_reason = 0.5, "daily-loss-trim"
        trim_meta = {"daily_trim_day": day}
    if trim_fraction:
        for sym, pos in sorted(held.items()):
            if sym in sold:
                continue
            intent = _sell_intent(sym, pos, trim_fraction, trim_reason, dict(trim_meta))
            if intent:
                intents.append(intent)
                sold.add(sym)
        return intents  # no buys on a risk-trim tick

    # 4) Wind-down ladder inside the last 6h: staged fractional sells.
    if hours_left <= WINDDOWN_H:
        fraction = 0.5 if hours_left <= 3.0 else 1.0 / 3.0
        for sym, pos in sorted(held.items()):
            if sym in sold:
                continue
            if pos.qty * price_of(sym) < MIN_ORDER_USD and hours_left > 1.0:
                continue  # leave dust for the final flatten
            intent = _sell_intent(sym, pos, fraction, "winddown")
            if intent:
                intents.append(intent)
                sold.add(sym)
        # Strategy buys are done; only fill top-ups may still run (below).

    # 5) Per-coin exits: stop-loss, then mean-reversion staged sells.
    if hours_left > WINDDOWN_H:
        for sym, pos in sorted(held.items()):
            if sym in sold:
                continue
            sig = signals.get(sym)
            if not sig:
                continue
            ss = state["symbols"].get(sym, {})
            entry = pos.avg_cost or float(ss.get("entry_px") or 0.0)
            if entry > 0 and sig.price <= entry * (1.0 - STOP_LOSS):
                intent = _sell_intent(sym, pos, 1.0, "stop-loss", {"reset": True})
            elif sig.z >= EXIT_Z:
                intent = _sell_intent(sym, pos, 1.0, "reverted-exit", {"reset": True})
            elif sig.z >= TRIM_Z and not ss.get("trimmed"):
                intent = _sell_intent(sym, pos, 0.5, "reverted-trim", {"trimmed": True})
            else:
                intent = None
            if intent:
                intents.append(intent)
                sold.add(sym)

    buys_blocked = halted or daily_loss_hit or drawdown >= DD_HALVE

    # 6) Ladder buys: z below a rung threshold, spaced in time and price.
    if not buys_blocked and hours_left > WINDDOWN_H:
        for sym in sorted(signals):
            sig = signals[sym]
            if sym in sold or sig.daily_vol > MAX_DAILY_VOL:
                continue
            ss = state["symbols"].get(sym, {})
            rungs = int(ss.get("rungs") or 0)
            if rungs >= MAX_RUNGS or desired_rungs(sig.z) <= rungs:
                continue
            if rungs > 0:
                if now_ts - float(ss.get("last_buy_ts") or 0.0) < RUNG_MIN_GAP_SEC:
                    continue
                last_px = float(ss.get("last_buy_px") or 0.0)
                if last_px > 0 and sig.price > last_px * (1.0 - RUNG_MIN_DROP):
                    continue
            pos_value = held.get(sym, Position()).qty * sig.price
            notional = min(
                equity * RUNG_FRACS[rungs],
                equity * ORDER_CAP,
                equity * SYMBOL_CAP - pos_value,
                equity * GROSS_CAP - gross,
            )
            if notional < MIN_ORDER_USD:
                continue
            intents.append(Intent(
                sym, "buy", notional=round(notional, 2),
                reason=f"ladder-rung-{rungs + 1} z={sig.z:.2f}",
                meta={"rung": rungs + 1, "price": sig.price}))
            gross += notional

    # 7) Fill top-ups: small round trips if the fills gate looks short.
    #    Buy leg only while >2h remain; its sell leg runs next tick (step 2),
    #    and the final flatten is the backstop.
    if (not buys_blocked and not state.get("topup_pending")
            and TOPUP_BUY_MIN_H < hours_left <= TOPUP_WINDOW_H):
        deficit = FILLS_TARGET - int(state.get("accepted_total") or 0)
        if deficit > 0:
            legs = min(4, math.ceil(deficit / 2))
            for sym in DEFAULT_SYMBOLS:
                if legs <= 0:
                    break
                sig = signals.get(sym)
                if not sig or sym in sold:
                    continue
                if gross + TOPUP_USD > equity * GROSS_CAP + TOPUP_USD:
                    continue  # only top up when roughly inside the gross cap
                intents.append(Intent(
                    sym, "buy", notional=TOPUP_USD, reason="topup-buy",
                    meta={"topup_buy": True, "price": sig.price}))
                gross += TOPUP_USD
                legs -= 1
    return intents


def apply_intent(state: dict[str, Any], intent: Intent, now: datetime) -> None:
    """Record an accepted order into state (called only on acceptance)."""
    state["accepted_total"] = int(state.get("accepted_total") or 0) + 1
    meta = intent.meta
    ss = sym_state(state, intent.symbol)
    if meta.get("halt"):
        state["halt_until"] = now.timestamp() + HALT_SEC
    if meta.get("dd_halved"):
        state["dd_halved"] = True
    if meta.get("daily_trim_day"):
        state["daily_trim_day"] = meta["daily_trim_day"]
    if meta.get("topup_buy"):
        price = float(meta.get("price") or 0.0)
        if price > 0:
            state["topup_pending"][intent.symbol] = intent.notional / price
    if meta.get("topup_sell"):
        state["topup_pending"].pop(intent.symbol, None)
    if "rung" in meta:
        price = float(meta.get("price") or 0.0)
        old_rungs = int(ss.get("rungs") or 0)
        if price > 0:
            # Notional-weighted entry across rungs (approximation for the stop;
            # the venue's avg_cost wins whenever it is reported).
            prev_notional = sum(RUNG_FRACS[:old_rungs])
            new_notional = RUNG_FRACS[old_rungs] if old_rungs < len(RUNG_FRACS) else 0.0
            if ss.get("entry_px") and prev_notional > 0:
                ss["entry_px"] = ((ss["entry_px"] * prev_notional + price * new_notional)
                                  / (prev_notional + new_notional))
            else:
                ss["entry_px"] = price
        ss["rungs"] = int(meta["rung"])
        ss["last_buy_ts"] = now.timestamp()
        ss["last_buy_px"] = price
        ss["trimmed"] = False
    if meta.get("trimmed"):
        ss["trimmed"] = True
    if meta.get("reset"):
        ss.update({"rungs": 0, "entry_px": 0.0, "trimmed": False,
                   "last_buy_ts": 0.0, "last_buy_px": 0.0})


def sync_bookkeeping(state: dict[str, Any], now: datetime, equity: float,
                     positions: dict[str, Position]) -> None:
    """Day roll, peak tracking, and ladder reset for coins no longer held."""
    day = now.strftime("%Y-%m-%d")
    if state["day"] != day:
        state["day"] = day
        state["day_start_equity"] = equity
    state["peak_equity"] = max(float(state.get("peak_equity") or 0.0), equity)
    if state["peak_equity"] > 0 and equity >= state["peak_equity"] * (1.0 - DD_HALVE / 2):
        state["dd_halved"] = False
    for sym, ss in state["symbols"].items():
        held_qty = positions.get(sym, Position()).qty
        if held_qty <= 0 and sym not in state.get("topup_pending", {}):
            ss.update({"rungs": 0, "entry_px": 0.0, "trimmed": False})
    for sym in list(state.get("topup_pending", {})):
        if positions.get(sym, Position()).qty <= 0:
            state["topup_pending"].pop(sym, None)


# --- curl transport -----------------------------------------------------------
Runner = Callable[..., subprocess.CompletedProcess]


def curl_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None,
              api_key: str = "", retries: int = 0, timeout: int = 30,
              runner: Runner = subprocess.run,
              sleep: Callable[[float], None] = time.sleep) -> Any:
    """One HTTP call via curl.  The key travels in a stdin config, never argv.

    GETs may retry (retries>0); order POSTs are always called with retries=0 —
    a timed-out POST may already have landed, so it is reconciled next tick
    instead of being resent.
    """
    argv = ["curl", "-sS", "--max-time", str(timeout),
            "-H", "Accept: application/json",
            "-H", f"User-Agent: {USER_AGENT}",
            "-w", "\n%{http_code}"]
    config = ""
    if api_key:
        # curl reads this config from stdin (-K -); the secret stays out of argv.
        config = f'header = "Authorization: Bearer {api_key}"\n'
        argv += ["-K", "-"]
    if method == "POST":
        argv += ["-X", "POST", "-H", "Content-Type: application/json",
                 "--data-binary", json.dumps(payload or {})]
    argv.append(url)

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        if attempt:
            sleep(min(2.0 ** attempt, 8.0))
        try:
            proc = runner(argv, input=config, capture_output=True, text=True,
                          timeout=timeout + 10)
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = RuntimeError(f"curl failed for {method} {url}: {exc}")
            continue
        body, _, code_text = (proc.stdout or "").rpartition("\n")
        try:
            code = int(code_text.strip())
        except ValueError:
            code = 0
        if proc.returncode != 0 or code == 0:
            last_err = RuntimeError(
                f"curl rc={proc.returncode} {method} {url}: {(proc.stderr or '')[:200]}")
            continue
        if code >= 400:
            last_err = RuntimeError(f"HTTP {code} {method} {url}: {body[:300]}")
            if code < 500:
                break  # client errors do not heal by retrying
            continue
        try:
            return json.loads(body)
        except ValueError as exc:
            last_err = RuntimeError(f"bad JSON from {method} {url}: {exc}")
    raise last_err or RuntimeError(f"curl failed for {method} {url}")


def build_order(intent: Intent, commit8: str, n: int) -> dict[str, Any]:
    order: dict[str, Any] = {
        "client_order_id": f"mf1.{commit8}.{n}",
        "symbol": intent.symbol,
        "asset_class": ASSET_CLASS,
        "side": intent.side,
        "type": "market",
        "time_in_force": TIME_IN_FORCE,
    }
    if intent.side == "buy":
        order["notional"] = f"{intent.notional:.2f}"
    else:
        order["qty"] = intent.qty_text
    return order


# --- Kraken public prices -----------------------------------------------------
def kraken_pair(symbol: str) -> str:
    return symbol.replace("-", "")  # BTC-USD -> BTCUSD (with assetVersion=1)


def fetch_signals(symbols: list[str], runner: Runner = subprocess.run) -> dict[str, Signal]:
    """Hourly candles per coin (anchor/z/vol) + one ticker call (live mid)."""
    mids: dict[str, float] = {}
    query = ",".join(s.replace("-", "/") for s in symbols)
    doc = curl_json(f"https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={query}",
                    retries=2, runner=runner)
    result = doc.get("result") or {}
    for sym in symbols:
        ticker = result.get(sym.replace("-", "/"))
        if ticker:
            ask, bid = float(ticker["a"][0]), float(ticker["b"][0])
            if ask > 0 and bid > 0:
                mids[sym] = (ask + bid) / 2.0
    signals: dict[str, Signal] = {}
    for sym in symbols:
        doc = curl_json(
            f"https://api.kraken.com/0/public/OHLC?pair={kraken_pair(sym)}"
            "&interval=60&assetVersion=1", retries=2, runner=runner)
        result = doc.get("result") or {}
        candles = next((v for k, v in result.items() if k != "last"), [])
        closes = [float(c[4]) for c in candles]
        vwaps = [float(c[5]) for c in candles]
        volumes = [float(c[6]) for c in candles]
        price = mids.get(sym) or (closes[-1] if closes else 0.0)
        sig = compute_signal(sym, closes, vwaps, volumes, price)
        if sig:
            signals[sym] = sig
    return signals


# --- tick ---------------------------------------------------------------------
@dataclass
class Config:
    base_url: str = "https://api.predicted.gg"
    api_key: str = ""
    commit8: str = "00000000"
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    state_path: Path = Path("bot-state.json")
    deadline: datetime = field(default_factory=lambda: parse_iso(DEFAULT_DEADLINE_ISO))
    dry_run: bool = False


def run_tick(cfg: Config, now: datetime | None = None,
             runner: Runner = subprocess.run) -> list[Intent]:
    now = now or datetime.now(timezone.utc)
    if now >= cfg.deadline:
        print(f"[{now.isoformat()}] past deadline {cfg.deadline.isoformat()}: no orders")
        return []

    if cfg.dry_run:
        equity, positions, signals = synthetic_market(now)
        state = fresh_state(now.timestamp())
        sync_bookkeeping(state, now, equity, positions)
        intents = decide(now, cfg.deadline, equity, positions, signals, state)
        for sig in signals.values():
            print(f"dry-run {sig.symbol} px={sig.price:.2f} anchor={sig.anchor:.2f} "
                  f"z={sig.z:.2f} daily_vol={sig.daily_vol:.2%}")
        for intent in intents:
            order = build_order(intent, cfg.commit8, int(now.timestamp()))
            print(f"dry-run would {intent.side} {intent.symbol} "
                  f"{order.get('notional') or order.get('qty')} ({intent.reason})")
        print(f"dry-run done: {len(intents)} would-be orders, equity={equity:.2f}")
        return intents

    # Reconcile first, decide second — every tick, no exceptions.
    account = curl_json(f"{cfg.base_url}/v1/account", api_key=cfg.api_key,
                        retries=2, runner=runner)
    equity = parse_account(account)
    if equity <= 0:
        raise RuntimeError("account equity unavailable or non-positive")
    pos_doc = curl_json(f"{cfg.base_url}/v1/positions", api_key=cfg.api_key,
                        retries=2, runner=runner)
    positions = parse_positions(pos_doc)

    state = load_state(cfg.state_path, now.timestamp())
    sync_bookkeeping(state, now, equity, positions)
    save_state(cfg.state_path, state)

    signals = fetch_signals(cfg.symbols, runner=runner)
    intents = decide(now, cfg.deadline, equity, positions, signals, state)
    held_value = sum(p.qty * (signals[s].price if s in signals else p.avg_cost)
                     for s, p in positions.items() if p.qty > 0)
    print(f"[{now.isoformat()}] equity={equity:.2f} gross={held_value:.2f} "
          f"accepted_total={state['accepted_total']} intents={len(intents)}")

    placed: list[Intent] = []
    for intent in intents:
        state["seq"] = max(int(state["seq"]) + 1, int(now.timestamp()))
        n = state["seq"]
        save_state(cfg.state_path, state)  # persist seq BEFORE the POST
        order = build_order(intent, cfg.commit8, n)
        try:
            resp = curl_json(f"{cfg.base_url}/v1/orders", method="POST",
                             payload=order, api_key=cfg.api_key,
                             retries=0, runner=runner)  # single-shot, never resent
        except RuntimeError as exc:
            print(f"order refused {order['client_order_id']} {intent.side} "
                  f"{intent.symbol}: {exc}", file=sys.stderr)
            continue
        accepted = resp.get("order") if isinstance(resp, dict) else None
        status = (accepted or {}).get("status", "accepted")
        apply_intent(state, intent, now)
        save_state(cfg.state_path, state)
        placed.append(intent)
        print(f"{intent.side} {intent.symbol} "
              f"{order.get('notional') or order.get('qty')} "
              f"id={order['client_order_id']} status={status} ({intent.reason})")
    return placed


def synthetic_market(now: datetime) -> tuple[float, dict[str, Position], dict[str, Signal]]:
    """Deterministic offline market for DRY_RUN: BTC/ETH dipped, SOL/XRP calm."""
    specs = {  # symbol: (base price, dip fraction over the last 12h)
        "BTC-USD": (100_000.0, 0.035),
        "ETH-USD": (3_500.0, 0.045),
        "SOL-USD": (180.0, 0.004),
        "XRP-USD": (2.4, 0.002),
    }
    signals: dict[str, Signal] = {}
    for idx, (sym, (base, dip)) in enumerate(specs.items()):
        closes, vwaps, volumes = [], [], []
        for h in range(200):
            wiggle = 1.0 + 0.006 * math.sin(h / 3.0 + idx)
            slide = 1.0 - dip * max(0, h - 188) / 12.0
            close = base * wiggle * slide
            closes.append(close)
            vwaps.append(close)
            volumes.append(100.0 + (h % 7))
        sig = compute_signal(sym, closes, vwaps, volumes, closes[-1])
        if sig:
            signals[sym] = sig
    return 100_000.0, {}, signals


def config_from_env() -> Config:
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not dry_run and not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex chars of the submitted commit")
    api_key = (os.environ.get("CT_API_KEY", "").strip()
               or os.environ.get("PREDICTED_API_KEY", "").strip())
    if not dry_run and not api_key:
        raise RuntimeError("CT_API_KEY is required (never commit it)")
    symbols = [s.strip().upper() for s in
               os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_SYMBOLS)).split(",")
               if s.strip()]
    bad = [s for s in symbols if not SPOT_RE.match(s)]
    if bad:
        raise RuntimeError(f"spot symbols only (<BASE>-USD); refusing: {bad}")
    return Config(
        base_url=(os.environ.get("PREDICTED_API_URL", "").strip()
                  or os.environ.get("CT_API_URL", "").strip()
                  or "https://api.predicted.gg").rstrip("/"),
        api_key=api_key,
        commit8=commit8 or "00000000",
        symbols=symbols,
        state_path=Path(os.environ.get("BOT_STATE_PATH", "bot-state.json")),
        deadline=parse_iso(os.environ.get("RACE_DEADLINE_ISO", DEFAULT_DEADLINE_ISO)),
        dry_run=dry_run,
    )


def main() -> int:
    cfg = config_from_env()
    once = os.environ.get("ONCE", "") == "1" or cfg.dry_run
    poll_sec = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "1800")))
    print(f"Quiet Basis Crypto starting (symbols={','.join(cfg.symbols)} "
          f"commit8={cfg.commit8} deadline={cfg.deadline.isoformat()} "
          f"dry_run={cfg.dry_run} once={once})")
    while True:
        try:
            run_tick(cfg)
        except Exception as exc:  # keep the loop alive; cron sees the log line
            print(f"tick error: {exc}", file=sys.stderr)
            if once:
                return 1
        if once:
            return 0
        time.sleep(poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
