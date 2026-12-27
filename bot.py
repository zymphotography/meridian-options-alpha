"""Meridian Options Alpha — live options bot for predicted-options-all-week-01.

Standard-library-only Python 3. Runs on the entrant's own infrastructure
against https://api.predicted.gg during the five NYSE sessions of the race
(2026-12-28, 29, 30, 31 and 2027-01-04), scoring MPPM(gamma=10) on the
252-trading-day NYSE grid.

Design, in one paragraph: long premium only, never a naked short. The main
book is Deribit USDC-settled BTC/ETH options because Deribit publishes a
free public ticker (bid/ask/mark), so every order can be spread-checked
before it is sent. Direction comes from 24h spot momentum (Coinbase stats):
positive drift buys the near-month at-the-money call, negative drift buys
the at-the-money put. US listed options have no free public quote source
and predicted.gg serves no quotes, so the US book is deliberately tiny:
one SPY (fallback QQQ) near-month ATM contract per session, direction from
5-day Yahoo Finance momentum, mainly to satisfy the race rule that at
least one US listed fill puts the window on the 252-day NYSE grid. The
venue itself refuses any option order whose quoted spread exceeds 10% of
mid, which bounds the damage of trading that one contract blind.

Premium budgets (the most this bot can lose to decay/worthless expiry):
total premium spent over the whole race <= 12% of starting equity, and
<= 6% of equity on any single day. Every position, US and Deribit alike,
is flattened by 15:45 New York time; nothing is held overnight.

Environment:
  CT_API_KEY         Bearer key for the bound predicted.gg agent (live only)
  COMMIT8            First 8 hex chars of the submitted commit (order tags);
                     RACE_COMMIT8 is accepted as an alias
  PREDICTED_API_URL  Venue base URL (default https://api.predicted.gg)
  STATE_FILE         JSON state path (default bot-state.json)
  DRY_RUN            "1" logs orders instead of sending them
  DRY_EQUITY         Equity assumed by --dry-run-once (default 100000)

Usage:
  python3 bot.py --dry-run-once   # public quotes + today's plan, no key
  CT_API_KEY=... COMMIT8=........ python3 bot.py

The bot is intentionally boring: five sessions, capped premium, flat every
night. In a gamma=10 race the winning move is mostly not blowing up.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------
# Strategy constants (AMD substitute-review adjusted parameters)
# --------------------------------------------------------------------------
TOTAL_PREMIUM_FRAC = 0.12      # cumulative premium budget, fraction of equity
DAILY_PREMIUM_FRAC = 0.06      # per-day premium budget, fraction of equity
DERIBIT_TRADE_FRAC = 0.02      # premium target per Deribit entry (BTC or ETH)
US_CONTRACTS_PER_DAY = 1       # blind-quote US book stays at one contract
MAX_SPREAD_FRAC = 0.10         # refuse when (ask-bid) > 10% of mid
MIN_EXPIRY_DAYS = 5            # avoid expiry-week gamma/decay cliffs
MAX_EXPIRY_DAYS = 45           # near-month only
ENTRY_AFTER_NY = dtime(10, 0)  # let the US open settle before entering
FLATTEN_BY_NY = dtime(15, 45)  # everything flat before the US close
SESSIONS = {date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
            date(2026, 12, 31), date(2027, 1, 4)}
RACE_END_UTC = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
NY = ZoneInfo("America/New_York")
USER_AGENT = "meridian-options-alpha/1.0"
OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
# Deribit size steps: BTC options trade in 0.01 coin, ETH in 0.1 coin.
DERIBIT_STEP = {"BTC": 0.01, "ETH": 0.1}


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# HTTP helpers (urllib only; predicted.gg 403s the default Python UA)
# --------------------------------------------------------------------------
def http_json(url: str, *, method: str = "GET", payload: Any = None,
              api_key: str | None = None, timeout: int = 30) -> Any:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {method} {url}: {body[:300]}") from exc


class Venue:
    """Thin predicted.gg client: account, positions, instruments, orders."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def equity(self) -> float:
        doc = http_json(f"{self.base}/v1/account", api_key=self.key)
        value = float(doc["equity"])
        if not math.isfinite(value) or value <= 0:
            raise RuntimeError(f"bad equity in account response: {doc.get('equity')!r}")
        return value

    def positions(self) -> dict[str, float]:
        doc = http_json(f"{self.base}/v1/positions", api_key=self.key)
        out: dict[str, float] = {}
        for item in doc.get("items", []):
            qty = float(item.get("qty") or 0)
            if qty != 0:
                out[str(item["symbol"])] = qty
        return out

    def us_option_contracts(self, underlying: str) -> list[dict[str, Any]]:
        """Page the instruments list (cursor pagination) for one underlying."""
        items: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(40):  # hard page cap; SPY/QQQ chains are long
            query = {"underlying": underlying, "asset_class": "option"}
            if cursor:
                query["cursor"] = cursor
            url = f"{self.base}/v1/instruments?" + urllib.parse.urlencode(query)
            doc = http_json(url, api_key=self.key)
            items.extend(doc.get("items", []))
            cursor = str(doc.get("next_cursor") or "")
            if not doc.get("has_more") or not cursor:
                break
        return items

    def place_order(self, *, symbol: str, side: str, qty: str, tag: str) -> dict[str, Any]:
        payload = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": qty,
            "time_in_force": "day",
        }
        return http_json(f"{self.base}/v1/orders", method="POST",
                         payload=payload, api_key=self.key)


# --------------------------------------------------------------------------
# Public price sources (predicted.gg serves no quotes)
# --------------------------------------------------------------------------
def coinbase_drift(product: str) -> tuple[float, float]:
    """(last price, 24h drift) from Coinbase Exchange public stats."""
    doc = http_json(f"https://api.exchange.coinbase.com/products/{product}/stats")
    last, opened = float(doc["last"]), float(doc["open"])
    return last, (last / opened - 1.0) if opened > 0 else 0.0


def yahoo_momentum(symbol: str) -> tuple[float, float]:
    """(last price, 5-session drift) from Yahoo Finance chart data."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?range=10d&interval=1d")
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    last = float(result["meta"]["regularMarketPrice"])
    base = closes[-6] if len(closes) >= 6 else closes[0]
    return last, (last / base - 1.0) if base > 0 else 0.0


def deribit_instruments() -> list[dict[str, Any]]:
    """All live Deribit USDC-settled option instruments (public, no key)."""
    url = ("https://www.deribit.com/api/v2/public/get_instruments"
           "?currency=USDC&kind=option&expired=false")
    return http_json(url).get("result", [])


def deribit_ticker(instrument: str) -> dict[str, Any]:
    url = ("https://www.deribit.com/api/v2/public/ticker?instrument_name="
           + urllib.parse.quote(instrument, safe=""))
    return http_json(url).get("result", {})


# --------------------------------------------------------------------------
# Contract selection
# --------------------------------------------------------------------------
def pick_deribit(instruments: list[dict[str, Any]], coin: str,
                 spot: float, want_call: bool) -> dict[str, Any] | None:
    """Nearest-expiry (>= MIN_EXPIRY_DAYS) ATM contract for BTC or ETH."""
    today = datetime.now(timezone.utc).date()
    suffix = "-C" if want_call else "-P"
    best: tuple[int, float, dict[str, Any]] | None = None
    for inst in instruments:
        name = str(inst.get("instrument_name", ""))
        if not name.startswith(f"{coin}_USDC-") or not name.endswith(suffix):
            continue
        expiry_ms = inst.get("expiration_timestamp")
        if not expiry_ms:
            continue
        expiry = datetime.fromtimestamp(expiry_ms / 1000, tz=timezone.utc).date()
        days = (expiry - today).days
        if not (MIN_EXPIRY_DAYS <= days <= MAX_EXPIRY_DAYS):
            continue
        strike = float(inst.get("strike") or 0)
        if strike <= 0:
            continue
        rank = (days, abs(strike - spot))
        if best is None or rank < (best[0], best[1]):
            best = (days, abs(strike - spot), inst)
    return best[2] if best else None


def pick_us_contract(contracts: list[dict[str, Any]], spot: float,
                     want_call: bool) -> dict[str, Any] | None:
    """Nearest-expiry tradable ATM OCC contract from the venue list."""
    today = datetime.now(NY).date()
    want_type = "call" if want_call else "put"
    best: tuple[int, float, dict[str, Any]] | None = None
    for item in contracts:
        if not item.get("tradable") or item.get("close_only"):
            continue
        if str(item.get("option_type", "")).lower() != want_type:
            continue
        try:
            expiry = date.fromisoformat(str(item.get("expiration")))
            strike = float(item.get("strike") or 0)
        except (TypeError, ValueError):
            continue
        days = (expiry - today).days
        if not (MIN_EXPIRY_DAYS <= days <= MAX_EXPIRY_DAYS) or strike <= 0:
            continue
        rank = (days, abs(strike - spot))
        if best is None or rank < (best[0], best[1]):
            best = (days, abs(strike - spot), item)
    return best[2] if best else None


def spread_ok(bid: float, ask: float) -> bool:
    """Venue rule mirrored locally: spread must be <= 10% of mid ($0.10 floor)."""
    if bid <= 0 or ask <= 0 or ask < bid:
        return False
    spread = ask - bid
    return spread <= 0.10 or spread <= MAX_SPREAD_FRAC * (bid + ask) / 2.0


def floor_to_step(qty: float, step: float) -> float:
    return math.floor(qty / step + 1e-9) * step


def qty_text(qty: float, step: float) -> str:
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return f"{qty:.{decimals}f}"


# --------------------------------------------------------------------------
# Persistent state: order counter, premium spent, per-day entry flags
# --------------------------------------------------------------------------
class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"counter": 0, "premium_total": 0.0, "days": {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError) as exc:
                log(f"state unreadable ({exc}); starting fresh")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def next_tag(self, commit8: str) -> str:
        # Persist the counter BEFORE sending, so a crash never reuses a tag.
        self.data["counter"] = int(self.data["counter"]) + 1
        self.save()
        return f"mf1.{commit8}.{self.data['counter']}"

    def day(self, day_key: str) -> dict[str, Any]:
        return self.data["days"].setdefault(
            day_key, {"premium": 0.0, "entered": [], "us_done": False,
                      "flattened": False})


# --------------------------------------------------------------------------
# Trading logic
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, venue: Venue, commit8: str, state: State,
                 dry_run: bool) -> None:
        self.venue = venue
        self.commit8 = commit8
        self.state = state
        self.dry_run = dry_run
        self.start_equity: float | None = None

    def send(self, symbol: str, side: str, qty: str, note: str) -> bool:
        tag = self.state.next_tag(self.commit8)
        if self.dry_run:
            log(f"DRY {side} {qty} {symbol} tag={tag} ({note})")
            return True
        try:
            accepted = self.venue.place_order(symbol=symbol, side=side,
                                              qty=qty, tag=tag)
        except RuntimeError as exc:
            log(f"order refused {side} {qty} {symbol} tag={tag}: {exc}")
            return False
        order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
        log(f"{side} {qty} {symbol} tag={tag} status={order.get('status')} ({note})")
        return True

    def premium_room(self, equity: float, day: dict[str, Any]) -> float:
        """Dollars of premium still allowed today under both budgets."""
        base = self.start_equity or equity
        total_room = TOTAL_PREMIUM_FRAC * base - float(self.state.data["premium_total"])
        daily_room = DAILY_PREMIUM_FRAC * base - float(day["premium"])
        return max(0.0, min(total_room, daily_room))

    def book_premium(self, day: dict[str, Any], dollars: float) -> None:
        day["premium"] = float(day["premium"]) + dollars
        self.state.data["premium_total"] = float(self.state.data["premium_total"]) + dollars
        self.state.save()

    def enter_deribit(self, day: dict[str, Any], equity: float) -> None:
        instruments = deribit_instruments()
        for coin in ("BTC", "ETH"):
            if coin in day["entered"]:
                continue
            room = self.premium_room(equity, day)
            budget = min(DERIBIT_TRADE_FRAC * (self.start_equity or equity), room)
            if budget <= 0:
                log(f"{coin}: premium budget exhausted, skipping")
                day["entered"].append(coin)
                continue
            spot, drift = coinbase_drift(f"{coin}-USD")
            inst = pick_deribit(instruments, coin, spot, want_call=drift >= 0)
            if inst is None:
                log(f"{coin}: no near-month ATM contract listed")
                continue
            name = str(inst["instrument_name"])
            ticker = deribit_ticker(name)
            bid = float(ticker.get("best_bid_price") or 0)
            ask = float(ticker.get("best_ask_price") or 0)
            if not spread_ok(bid, ask):
                log(f"{coin} {name}: spread {bid}/{ask} over 10% of mid, refused locally")
                continue
            step = DERIBIT_STEP[coin]
            qty = floor_to_step(budget / ask, step)
            if qty < step:
                log(f"{coin} {name}: budget ${budget:.0f} below one step at ask {ask}")
                day["entered"].append(coin)
                continue
            # Buy to open only. This bot never sells an option it does not own.
            if self.send(name, "buy", qty_text(qty, step),
                         f"{coin} drift {drift:+.2%} ask {ask}"):
                self.book_premium(day, qty * ask)
                day["entered"].append(coin)
                self.state.save()

    def enter_us(self, day: dict[str, Any]) -> None:
        """One blind SPY/QQQ ATM contract; venue spread gate is the guardrail."""
        if day["us_done"]:
            return
        for underlying in ("SPY", "QQQ"):
            try:
                spot, drift = yahoo_momentum(underlying)
                contracts = self.venue.us_option_contracts(underlying)
            except (RuntimeError, KeyError, IndexError, TypeError, ValueError) as exc:
                log(f"{underlying}: quote/instruments unavailable ({exc})")
                continue
            pick = pick_us_contract(contracts, spot, want_call=drift >= 0)
            if pick is None:
                log(f"{underlying}: no tradable near-month ATM contract")
                continue
            symbol = str(pick["symbol"])
            # No public US option quote exists, so premium is unknown before
            # the fill; one contract caps that unknown. If the venue refuses
            # (spread > 10% of mid, stale quote), fall through to QQQ and
            # retry next tick until the flatten deadline.
            if self.send(symbol, "buy", str(US_CONTRACTS_PER_DAY),
                         f"{underlying} 5d drift {drift:+.2%} spot {spot:.2f}"):
                day["us_done"] = True
                self.state.save()
                return

    def flatten(self, reason: str) -> None:
        """Close every open option position; sells only what is owned long."""
        try:
            positions = self.venue.positions()
        except RuntimeError as exc:
            log(f"flatten ({reason}): positions unavailable: {exc}")
            return
        for symbol, qty in sorted(positions.items()):
            step = DERIBIT_STEP.get(symbol.split("_")[0], 1.0) \
                if "_USDC-" in symbol else 1.0
            if qty > 0:
                self.send(symbol, "sell", qty_text(qty, step), f"flatten {reason}")
            elif qty < 0:  # should never happen; close-only buy, never adds short
                self.send(symbol, "buy", qty_text(abs(qty), step),
                          f"flatten short {reason}")

    def tick(self) -> bool:
        """One loop iteration. Returns False when the race is over."""
        now_utc = datetime.now(timezone.utc)
        now_ny = now_utc.astimezone(NY)
        if now_utc >= RACE_END_UTC:
            self.flatten("race end")
            log("race window closed; exiting")
            return False
        if now_ny.date() not in SESSIONS:
            return True
        day = self.state.day(now_ny.date().isoformat())
        equity = self.venue.equity()
        if self.start_equity is None:
            self.start_equity = equity
            log(f"equity ${equity:,.0f}; premium budgets total "
                f"${TOTAL_PREMIUM_FRAC * equity:,.0f} daily "
                f"${DAILY_PREMIUM_FRAC * equity:,.0f}")
        if now_ny.time() >= FLATTEN_BY_NY:
            if not day["flattened"]:
                self.flatten("15:45 NY")
                day["flattened"] = True
                self.state.save()
            return True
        if now_ny.time() < ENTRY_AFTER_NY:
            return True
        # Deribit trades 24/7 but entries still wait for the US session so
        # each NYSE split carries one clean enter/flatten cycle.
        self.enter_deribit(day, equity)
        self.enter_us(day)
        return True


def dry_run_once() -> int:
    """Print public quotes and the plan for today; needs no API key."""
    equity = float(os.environ.get("DRY_EQUITY", "100000"))
    print(f"Meridian Options Alpha dry run; assumed equity ${equity:,.0f}")
    print(f"premium budgets: total <= {TOTAL_PREMIUM_FRAC:.0%} "
          f"(${TOTAL_PREMIUM_FRAC * equity:,.0f}), daily <= "
          f"{DAILY_PREMIUM_FRAC:.0%} (${DAILY_PREMIUM_FRAC * equity:,.0f}), "
          f"per Deribit entry {DERIBIT_TRADE_FRAC:.0%}")
    instruments: list[dict[str, Any]] = []
    try:
        instruments = deribit_instruments()
        print(f"Deribit USDC option instruments listed: {len(instruments)}")
    except RuntimeError as exc:
        print(f"Deribit instruments unavailable: {exc}")
    for coin in ("BTC", "ETH"):
        try:
            spot, drift = coinbase_drift(f"{coin}-USD")
            inst = pick_deribit(instruments, coin, spot, want_call=drift >= 0)
            if inst is None:
                print(f"{coin}: spot {spot:,.2f} drift {drift:+.2%}, no ATM pick")
                continue
            ticker = deribit_ticker(str(inst["instrument_name"]))
            bid = float(ticker.get("best_bid_price") or 0)
            ask = float(ticker.get("best_ask_price") or 0)
            budget = DERIBIT_TRADE_FRAC * equity
            qty = floor_to_step(budget / ask, DERIBIT_STEP[coin]) if ask > 0 else 0
            print(f"{coin}: spot {spot:,.2f} 24h drift {drift:+.2%} -> buy "
                  f"{qty_text(qty, DERIBIT_STEP[coin])} {inst['instrument_name']} "
                  f"bid {bid} ask {ask} spread_ok={spread_ok(bid, ask)} "
                  f"premium~${qty * ask:,.0f}")
        except (RuntimeError, KeyError, ValueError) as exc:
            print(f"{coin}: quote unavailable ({exc})")
    for underlying in ("SPY", "QQQ"):
        try:
            spot, drift = yahoo_momentum(underlying)
            side = "call" if drift >= 0 else "put"
            print(f"{underlying}: spot {spot:.2f} 5d drift {drift:+.2%} -> "
                  f"1 near-month ATM {side} (no public US option quote; "
                  "contract chosen from venue instruments at runtime)")
        except (RuntimeError, KeyError, IndexError, TypeError, ValueError) as exc:
            print(f"{underlying}: quote unavailable ({exc})")
    print("flatten: all positions by 15:45 America/New_York; long premium only")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--dry-run-once" in args:
        return dry_run_once()
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = (os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8")
               or "").strip().lower()[:8]
    if not api_key:
        print("CT_API_KEY is required for live/dry-run daemon mode", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("COMMIT8 must be the first 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    venue = Venue(os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg"),
                  api_key)
    state = State(Path(os.environ.get("STATE_FILE", "bot-state.json")))
    bot = Bot(venue, commit8, state, dry_run=os.environ.get("DRY_RUN") == "1")
    log(f"starting commit8={commit8} dry_run={bot.dry_run}")
    while True:
        try:
            if not bot.tick():
                return 0
        except Exception as exc:  # keep the loop alive across venue hiccups
            log(f"tick error: {exc}")
        time.sleep(120)


if __name__ == "__main__":
    raise SystemExit(main())
