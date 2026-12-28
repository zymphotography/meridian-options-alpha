"""Live paper-trading bot for the predicted.gg make.fun race `predicted-options-all-week-01`.

Design overview
---------------
This bot trades a strictly long-only options book (never naked short) sized for
MPPM (gamma=10) across the five scheduled sessions from 2026-12-28 through
2027-01-04, flattening all risk before the close each day with zero overnight
carry:

- Main crypto book: Deribit USDC near-month ATM BTC and ETH options, with
  directional bias derived from 24-hour Coinbase spot drift (positive -> call,
  negative -> put) and filtered by public Deribit ticker spread quality.
- US listed book: 2 near-month ATM SPY contracts per session (falling back to
  QQQ) guided by 5-day Yahoo Finance momentum, ensuring US-listed activity on
  the 252-day NYSE grid while respecting the venue's 10%-of-mid spread guard.
- Risk controls: cumulative gross premium capped at 20% of starting equity,
  daily gross premium capped at 5%, 2% target premium per Deribit entry,
  entries restricted to after 10:00 America/New_York, and full flatten by
  15:45 America/New_York (race concludes 2027-01-04 21:30 UTC).

Round 1 established the foundation (constants, UTC logging, HTTP JSON
transport, and the predicted.gg venue client). Round 2 added public
market-data readers (Coinbase, Yahoo Finance, Deribit), contract selection and
ranking, spread filtering, and step-aware quantity formatting. Round 3 added
persistent JSON state management with atomic saves, client order tagging,
order dispatch handling, and premium budget accounting. Round 4 added Deribit
and US option entry workflows and position flattening. Rounds 5 and 6 add
HTTP transport hardening (requests-first with urllib gzip fallback, GET
retries), the session tick scheduler, dry-run-once diagnostics, and the live
CLI loop. Round 7 hardens US option selection and pagination from real venue
API behavior (do not filter on tradable outside market hours; require not
close_only and active status when present; limit=100 pagination with >45 DTE
early-stop and per-underlying daily chain caching).
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import gzip
import http.client
import json
import math
import os
from pathlib import Path
import sys
import time as time_module
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

try:
    import requests as _requests
except ImportError:
    _requests = None

# Risk and sizing budgets
TOTAL_PREMIUM_BUDGET_FRAC: float = 0.20
DAILY_PREMIUM_BUDGET_FRAC: float = 0.05
DERIBIT_TRADE_PREMIUM_FRAC: float = 0.02
US_CONTRACTS_PER_DAY: int = 2
MAX_SPREAD_FRAC: float = 0.10
MAX_ABS_SPREAD: float = 0.10

# Public market-data endpoints
COINBASE_STATS_URL_TEMPLATE: str = "https://api.exchange.coinbase.com/products/{product_id}/stats"
YAHOO_CHART_URL_TEMPLATE: str = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=10d&interval=1d"
)
DERIBIT_PUBLIC_BASE_URL: str = "https://www.deribit.com/api/v2/public"

# Contract selection bounds
MIN_EXPIRY_DAYS: int = 5
MAX_EXPIRY_DAYS: int = 45
DERIBIT_QTY_STEPS: dict[str, float] = {
    "BTC": 0.01,
    "ETH": 0.1,
}

# Schedule and timezone constants
NY_TZ: ZoneInfo = ZoneInfo("America/New_York")
ENTRY_AFTER_NY: time = time(10, 0)
FLATTEN_BY_NY: time = time(15, 45)
SESSION_DATES: tuple[date, ...] = (
    date(2026, 12, 28),
    date(2026, 12, 29),
    date(2026, 12, 30),
    date(2026, 12, 31),
    date(2027, 1, 4),
)
RACE_END_UTC: datetime = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)

# Transport and runtime constants
USER_AGENT: str = "meridian-options-alpha/1.0"
DEFAULT_API_URL: str = "https://api.predicted.gg"
DEFAULT_STATE_FILE: str = "bot-state.json"
DEFAULT_DRY_EQUITY: float = 100000.0
POLL_INTERVAL_SECONDS: int = 120
HTTP_TIMEOUT_SECONDS: int = 30
GET_RETRY_ATTEMPTS: int = 4
US_INSTRUMENTS_PAGE_LIMIT: int = 100
MAX_INSTRUMENT_PAGES: int = 40
ERROR_BODY_PREFIX_LEN: int = 400


def log(message: str) -> None:
    """Write a UTC-timestamped log line to stdout."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {message}", flush=True)


def _format_order_qty(qty: float | int | str) -> str:
    """Validate and format a positive finite order quantity as a plain decimal string."""
    if isinstance(qty, bool):
        raise ValueError(f"Invalid order quantity: {qty!r}")
    try:
        numeric = float(qty)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid order quantity: {qty!r}") from exc
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"Order quantity must be finite and positive, got {qty!r}")

    if isinstance(qty, int):
        return str(qty)
    if isinstance(qty, str):
        cleaned = qty.strip()
        if cleaned and "e" not in cleaned.lower():
            return cleaned
    formatted = f"{numeric:.8f}".rstrip("0").rstrip(".")
    return formatted if formatted else "0"


def _decode_maybe_gzip(raw_bytes: bytes, content_encoding: str | None) -> str:
    """Decompress gzip payload bytes when indicated by header or gzip magic bytes."""
    encoding = (content_encoding or "").lower()
    is_gzip = "gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b"
    if is_gzip and raw_bytes:
        raw_bytes = gzip.decompress(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def _http_once_requests(
    verb: str,
    url: str,
    req_headers: dict[str, str],
    data: bytes | None,
    timeout: int,
) -> tuple[int, str]:
    """Execute a single HTTP request via requests."""
    assert _requests is not None
    resp = _requests.request(
        method=verb,
        url=url,
        headers=req_headers,
        data=data,
        timeout=timeout,
    )
    return int(resp.status_code), resp.content.decode("utf-8", errors="replace")


def _http_once_urllib(
    verb: str,
    url: str,
    req_headers: dict[str, str],
    data: bytes | None,
    timeout: int,
) -> tuple[int, str]:
    """Execute a single HTTP request via stdlib urllib with gzip decompression."""
    request = urllib.request.Request(
        url=url,
        data=data,
        headers=req_headers,
        method=verb,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw_bytes = response.read()
            encoding = response.headers.get("Content-Encoding") if response.headers else None
            return int(getattr(response, "status", 200)), _decode_maybe_gzip(raw_bytes, encoding)
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            err_bytes = exc.read()
            encoding = exc.headers.get("Content-Encoding") if exc.headers else None
            body_text = _decode_maybe_gzip(err_bytes, encoding)
        except Exception:
            body_text = ""
        return int(exc.code), body_text


def http_json(
    method: str,
    url: str,
    *,
    api_key: str | None = None,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> Any:
    """Perform an HTTP request expecting JSON, preferring requests with urllib fallback.

    Forces Accept-Encoding: gzip (never br), decompresses gzip in the urllib fallback,
    retries GET requests up to 4 times on transient failures, and converts HTTP errors
    into RuntimeError with status code, method, URL, and response body prefix.
    """
    verb = method.upper()
    req_headers: dict[str, str] = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": USER_AGENT,
    }
    if api_key:
        req_headers["Authorization"] = f"Bearer {api_key}"

    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    if headers:
        req_headers.update(headers)
    # Never request Brotli; strip any case-variant Accept-Encoding and force gzip only.
    for existing_key in [k for k in req_headers if k.lower() == "accept-encoding"]:
        del req_headers[existing_key]
    req_headers["Accept-Encoding"] = "gzip"

    max_attempts = (1 + GET_RETRY_ATTEMPTS) if verb == "GET" else 1
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            if _requests is not None:
                status_code, body_text = _http_once_requests(
                    verb, url, req_headers, data, timeout
                )
            else:
                status_code, body_text = _http_once_urllib(
                    verb, url, req_headers, data, timeout
                )

            if status_code >= 400:
                err = RuntimeError(
                    f"HTTP {status_code} {verb} {url}: {body_text[:ERROR_BODY_PREFIX_LEN]}"
                )
                retryable_status = verb == "GET" and (status_code == 429 or status_code >= 500)
                if retryable_status and attempt < max_attempts:
                    last_error = err
                    time_module.sleep(min(2.0, 0.4 * attempt))
                    continue
                raise err

            if not body_text.strip():
                return {}
            return json.loads(body_text)

        except RuntimeError:
            raise
        except (
            OSError,
            ValueError,
            gzip.BadGzipFile,
            http.client.HTTPException,
            urllib.error.URLError,
            Exception,
        ) as exc:
            is_req_exc = _requests is not None and isinstance(
                exc, _requests.exceptions.RequestException
            )
            is_retryable_exc = is_req_exc or isinstance(
                exc,
                (
                    OSError,
                    ValueError,
                    gzip.BadGzipFile,
                    http.client.HTTPException,
                    urllib.error.URLError,
                ),
            )
            if verb == "GET" and is_retryable_exc and attempt < max_attempts:
                last_error = exc
                time_module.sleep(min(2.0, 0.4 * attempt))
                continue
            if is_req_exc or isinstance(
                exc,
                (
                    OSError,
                    gzip.BadGzipFile,
                    urllib.error.URLError,
                    http.client.HTTPException,
                ),
            ):
                raise RuntimeError(f"HTTP transport error {verb} {url}: {exc}") from exc
            raise

    assert last_error is not None
    raise RuntimeError(f"HTTP GET failed after {max_attempts} attempts {url}: {last_error}") from last_error


class PredictedVenueClient:
    """Minimal REST client for the predicted.gg paper-trading venue."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._us_option_chain_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            filtered = {k: v for k, v in query.items() if v is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"
        return http_json(
            method,
            url,
            api_key=self.api_key,
            payload=payload,
            timeout=self.timeout,
        )

    def get_equity(self) -> float:
        """Fetch account equity from GET /v1/account and verify it is finite and positive."""
        data = self._request("GET", "/v1/account")
        if not isinstance(data, dict) or "equity" not in data:
            raise ValueError(f"Missing 'equity' field in /v1/account response: {data!r}")
        raw_equity = data["equity"]
        try:
            equity = float(raw_equity)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Non-numeric equity in /v1/account response: {raw_equity!r}") from exc
        if not math.isfinite(equity) or equity <= 0.0:
            raise ValueError(f"Account equity must be finite and positive, got {raw_equity!r}")
        return equity

    def get_positions(self) -> dict[str, float]:
        """Fetch open positions from GET /v1/positions as a symbol -> nonzero qty map."""
        data = self._request("GET", "/v1/positions")
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected /v1/positions response shape: {data!r}")
        items = data.get("items")
        if items is None:
            return {}
        if not isinstance(items, list):
            raise ValueError(f"Expected list for /v1/positions 'items', got {type(items).__name__}")

        positions: dict[str, float] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol", "")).strip()
            if not symbol:
                continue
            raw_qty = item.get("qty", item.get("quantity", 0.0))
            try:
                qty = float(raw_qty)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Non-numeric qty for position {symbol}: {raw_qty!r}") from exc
            if not math.isfinite(qty):
                raise ValueError(f"Non-finite qty for position {symbol}: {raw_qty!r}")
            updated = positions.get(symbol, 0.0) + qty
            if updated == 0.0:
                positions.pop(symbol, None)
            else:
                positions[symbol] = updated
        return positions

    def get_us_option_contracts(
        self,
        underlying: str,
        *,
        limit: int = US_INSTRUMENTS_PAGE_LIMIT,
        max_pages: int = MAX_INSTRUMENT_PAGES,
        today_ny: date | None = None,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """List US option contracts via cursor-paginated GET /v1/instruments (limit=100).

        Early-stops once a page's minimum expiration exceeds today_ny + 45 days and
        caches the fetched chain per underlying per NY calendar day in memory.
        """
        clean_underlying = underlying.strip().upper()
        ref_date = today_ny if today_ny is not None else datetime.now(NY_TZ).date()
        day_iso = ref_date.isoformat()
        cache_key = (clean_underlying, day_iso)

        if use_cache and cache_key in self._us_option_chain_cache:
            return list(self._us_option_chain_cache[cache_key])

        max_exp_date = ref_date + timedelta(days=MAX_EXPIRY_DAYS)
        contracts: list[dict[str, Any]] = []
        cursor: str | None = None

        for _ in range(max_pages):
            params: dict[str, Any] = {
                "underlying": clean_underlying,
                "asset_class": "option",
                "limit": limit,
            }
            if cursor:
                params["cursor"] = cursor

            data = self._request("GET", "/v1/instruments", query=params)
            if not isinstance(data, dict):
                raise ValueError(f"Unexpected /v1/instruments response shape: {data!r}")

            items = data.get("items") or []
            if not isinstance(items, list):
                raise ValueError(
                    f"Expected list for /v1/instruments 'items', got {type(items).__name__}"
                )

            dict_items = [item for item in items if isinstance(item, dict)]
            page_exp_dates: list[date] = []
            for item in dict_items:
                contracts.append(item)
                raw_exp = item.get("expiration")
                if raw_exp:
                    try:
                        page_exp_dates.append(date.fromisoformat(str(raw_exp).strip()[:10]))
                    except ValueError:
                        pass

            # Pages are expiry-ordered; stop once every contract on this page exceeds today + 45d.
            if (
                dict_items
                and len(page_exp_dates) == len(dict_items)
                and min(page_exp_dates) > max_exp_date
            ):
                break

            has_more = bool(data.get("has_more"))
            next_cursor = data.get("next_cursor")
            if not has_more or not next_cursor:
                break
            next_cursor_str = str(next_cursor)
            if next_cursor_str == cursor:
                break
            cursor = next_cursor_str

        if use_cache and contracts:
            # Evict stale calendar days to bound cache size across multi-day runs.
            for stale_key in [k for k in self._us_option_chain_cache if k[1] != day_iso]:
                del self._us_option_chain_cache[stale_key]
            self._us_option_chain_cache[cache_key] = list(contracts)

        return contracts

    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: float | int | str,
        client_order_id: str | None = None,
        time_in_force: str = "day",
    ) -> dict[str, Any]:
        """Submit a market option order via POST /v1/orders."""
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise ValueError("Order symbol must be non-empty")

        clean_side = side.strip().lower()
        if clean_side not in {"buy", "sell"}:
            raise ValueError(f"Order side must be 'buy' or 'sell', got {side!r}")

        order_id = (client_order_id or f"moa-{uuid.uuid4().hex[:16]}").strip()
        if not order_id:
            raise ValueError("client_order_id must be non-empty")

        payload = {
            "client_order_id": order_id,
            "symbol": clean_symbol,
            "asset_class": "option",
            "side": clean_side,
            "type": "market",
            "qty": _format_order_qty(qty),
            "time_in_force": time_in_force,
        }
        result = self._request("POST", "/v1/orders", payload=payload)
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected /v1/orders response shape: {result!r}")
        return result


def _parse_positive_float(value: Any, *, field_name: str) -> float:
    """Convert value to a finite positive float or raise ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Non-numeric {field_name}: {value!r}") from exc
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"{field_name} must be finite and positive, got {value!r}")
    return num


def _to_decimal(value: float | int | str, *, field_name: str) -> Decimal:
    """Parse a finite numeric value into Decimal."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: {value!r}")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"Non-numeric {field_name}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return dec


def _normalize_option_direction(direction: str) -> str:
    """Normalize option direction text to 'call' or 'put'."""
    norm = direction.strip().lower()
    if norm in {"call", "c"}:
        return "call"
    if norm in {"put", "p"}:
        return "put"
    raise ValueError(f"Option direction must be 'call' or 'put', got {direction!r}")


def direction_from_drift(drift: float) -> str:
    """Map directional drift to 'call' (non-negative) or 'put' (negative)."""
    if not math.isfinite(drift):
        raise ValueError(f"Drift must be finite, got {drift!r}")
    return "call" if drift >= 0.0 else "put"


def fetch_coinbase_stats(
    product_id: str,
    *,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> tuple[float, float]:
    """Fetch 24h Coinbase Exchange stats for product_id (e.g. BTC-USD, ETH-USD).

    Returns (last_price, drift) where drift = last / open - 1.
    """
    clean_product = product_id.strip().upper()
    if not clean_product:
        raise ValueError("Coinbase product_id must be non-empty")
    url = COINBASE_STATS_URL_TEMPLATE.format(
        product_id=urllib.parse.quote(clean_product, safe="")
    )
    data = http_json("GET", url, timeout=timeout)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Coinbase stats payload for {clean_product}: {data!r}")

    last_price = _parse_positive_float(data.get("last"), field_name=f"{clean_product} last")
    open_price = _parse_positive_float(data.get("open"), field_name=f"{clean_product} open")
    drift = (last_price / open_price) - 1.0
    return last_price, drift


def fetch_yahoo_momentum(
    symbol: str,
    *,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> tuple[float, float]:
    """Fetch Yahoo Finance 10d/1d chart for symbol.

    Returns (regular_market_price, drift) where drift compares regularMarketPrice
    against the close 6 valid entries back (falling back to the earliest close).
    """
    clean_symbol = symbol.strip().upper()
    if not clean_symbol:
        raise ValueError("Yahoo symbol must be non-empty")
    url = YAHOO_CHART_URL_TEMPLATE.format(
        symbol=urllib.parse.quote(clean_symbol, safe="")
    )
    data = http_json("GET", url, timeout=timeout)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Yahoo chart payload for {clean_symbol}: {data!r}")

    chart = data.get("chart")
    results = chart.get("result") if isinstance(chart, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise ValueError(f"Missing Yahoo chart result for {clean_symbol}: {data!r}")

    entry = results[0]
    meta = entry.get("meta")
    if not isinstance(meta, dict):
        raise ValueError(f"Missing Yahoo chart meta for {clean_symbol}")
    spot = _parse_positive_float(
        meta.get("regularMarketPrice"),
        field_name=f"{clean_symbol} regularMarketPrice",
    )

    indicators = entry.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    raw_closes = (
        quotes[0].get("close")
        if isinstance(quotes, list) and quotes and isinstance(quotes[0], dict)
        else None
    )
    if not isinstance(raw_closes, list):
        raise ValueError(f"Missing Yahoo close series for {clean_symbol}")

    valid_closes: list[float] = []
    for raw_close in raw_closes:
        if raw_close is None or isinstance(raw_close, bool):
            continue
        try:
            close_val = float(raw_close)
        except (TypeError, ValueError):
            continue
        if math.isfinite(close_val) and close_val > 0.0:
            valid_closes.append(close_val)

    if not valid_closes:
        raise ValueError(f"No valid close prices in Yahoo chart for {clean_symbol}")

    ref_close = valid_closes[-6] if len(valid_closes) >= 6 else valid_closes[0]
    drift = (spot / ref_close) - 1.0
    return spot, drift


def fetch_deribit_usdc_options(
    *,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Fetch active non-expired Deribit USDC option instruments."""
    query = urllib.parse.urlencode(
        {"currency": "USDC", "kind": "option", "expired": "false"}
    )
    url = f"{DERIBIT_PUBLIC_BASE_URL}/get_instruments?{query}"
    data = http_json("GET", url, timeout=timeout)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Deribit get_instruments response: {data!r}")
    result = data.get("result")
    if not isinstance(result, list):
        raise ValueError(f"Expected list for Deribit get_instruments result: {data!r}")
    return [item for item in result if isinstance(item, dict)]


def fetch_deribit_ticker(
    instrument_name: str,
    *,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Fetch public Deribit ticker details for a single instrument."""
    clean_name = instrument_name.strip()
    if not clean_name:
        raise ValueError("Deribit instrument_name must be non-empty")
    query = urllib.parse.urlencode({"instrument_name": clean_name})
    url = f"{DERIBIT_PUBLIC_BASE_URL}/ticker?{query}"
    data = http_json("GET", url, timeout=timeout)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected Deribit ticker response for {clean_name}: {data!r}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"Expected dict for Deribit ticker result ({clean_name}): {data!r}")
    return result


def rank_deribit_options(
    instruments: list[dict[str, Any]],
    coin: str,
    spot: float,
    direction: str,
    *,
    today_utc: date | None = None,
) -> list[dict[str, Any]]:
    """Filter and rank Deribit USDC options by nearest expiry then strike proximity to spot."""
    spot_val = _parse_positive_float(spot, field_name="spot")
    opt_dir = _normalize_option_direction(direction)
    clean_coin = coin.strip().upper()
    if not clean_coin:
        raise ValueError("Coin symbol must be non-empty")

    prefix = f"{clean_coin}_USDC-"
    suffix = "-C" if opt_dir == "call" else "-P"
    ref_date = today_utc if today_utc is not None else datetime.now(timezone.utc).date()

    ranked: list[tuple[tuple[int, float, float, str], dict[str, Any]]] = []
    for inst in instruments:
        if not isinstance(inst, dict):
            continue
        if inst.get("is_active") is False:
            continue
        name = str(inst.get("instrument_name", "")).strip()
        if not (name.startswith(prefix) and name.endswith(suffix)):
            continue

        raw_exp = inst.get("expiration_timestamp")
        if raw_exp is None or isinstance(raw_exp, bool):
            continue
        try:
            exp_num = float(raw_exp)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(exp_num) or exp_num <= 0.0:
            continue
        exp_seconds = exp_num / 1000.0 if exp_num >= 1e11 else exp_num
        try:
            exp_date = datetime.fromtimestamp(exp_seconds, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            continue

        dte = (exp_date - ref_date).days
        if not (MIN_EXPIRY_DAYS <= dte <= MAX_EXPIRY_DAYS):
            continue

        raw_strike = inst.get("strike")
        if raw_strike is None or isinstance(raw_strike, bool):
            continue
        try:
            strike = float(raw_strike)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(strike) or strike <= 0.0:
            continue

        rank_key = (dte, abs(strike - spot_val), strike, name)
        ranked.append((rank_key, inst))

    ranked.sort(key=lambda pair: pair[0])
    return [inst for _, inst in ranked]


def pick_deribit_option(
    instruments: list[dict[str, Any]],
    coin: str,
    spot: float,
    direction: str,
    *,
    today_utc: date | None = None,
) -> dict[str, Any] | None:
    """Return the highest-ranked Deribit USDC option matching selection bounds."""
    candidates = rank_deribit_options(
        instruments,
        coin,
        spot,
        direction,
        today_utc=today_utc,
    )
    return candidates[0] if candidates else None


def rank_us_options(
    contracts: list[dict[str, Any]],
    spot: float,
    direction: str,
    *,
    today_ny: date | None = None,
) -> list[dict[str, Any]]:
    """Filter and rank US listed options by nearest expiry then strike proximity to spot."""
    spot_val = _parse_positive_float(spot, field_name="spot")
    opt_dir = _normalize_option_direction(direction)
    ref_date = today_ny if today_ny is not None else datetime.now(NY_TZ).date()

    ranked: list[tuple[tuple[int, float, float, str], dict[str, Any]]] = []
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        if bool(contract.get("close_only", False)):
            continue

        # Venue marks US options tradable=False outside market hours; filter on status if present.
        raw_status = contract.get("status")
        if raw_status is not None and str(raw_status).strip().lower() != "active":
            continue

        ctype = str(contract.get("option_type", "")).strip().lower()
        if ctype != opt_dir:
            continue

        raw_exp = contract.get("expiration")
        if not raw_exp:
            continue
        try:
            exp_date = date.fromisoformat(str(raw_exp).strip()[:10])
        except ValueError:
            continue

        dte = (exp_date - ref_date).days
        if not (MIN_EXPIRY_DAYS <= dte <= MAX_EXPIRY_DAYS):
            continue

        raw_strike = contract.get("strike")
        if raw_strike is None or isinstance(raw_strike, bool):
            continue
        try:
            strike = float(raw_strike)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(strike) or strike <= 0.0:
            continue

        symbol = str(contract.get("symbol", "")).strip()
        rank_key = (dte, abs(strike - spot_val), strike, symbol)
        ranked.append((rank_key, contract))

    ranked.sort(key=lambda pair: pair[0])
    return [contract for _, contract in ranked]


def pick_us_option(
    contracts: list[dict[str, Any]],
    spot: float,
    direction: str,
    *,
    today_ny: date | None = None,
) -> dict[str, Any] | None:
    """Return the highest-ranked active US option matching selection bounds."""
    candidates = rank_us_options(
        contracts,
        spot,
        direction,
        today_ny=today_ny,
    )
    return candidates[0] if candidates else None


pick_us_contract = pick_us_option


def is_spread_ok(
    bid: Any,
    ask: Any,
    *,
    max_spread_frac: float = MAX_SPREAD_FRAC,
    max_abs_spread: float = MAX_ABS_SPREAD,
) -> bool:
    """Return True when bid/ask are positive, ask >= bid, and spread <= 0.10 or <= 10% mid."""
    if isinstance(bid, bool) or isinstance(ask, bool):
        return False
    try:
        bid_val = float(bid)
        ask_val = float(ask)
    except (TypeError, ValueError):
        return False

    if not (math.isfinite(bid_val) and math.isfinite(ask_val)):
        return False
    if bid_val <= 0.0 or ask_val <= 0.0 or ask_val < bid_val:
        return False

    spread = ask_val - bid_val
    mid = 0.5 * (bid_val + ask_val)
    eps = 1e-12
    return (spread <= max_abs_spread + eps) or (spread <= max_spread_frac * mid + eps)


def step_decimals(step: float | int | str) -> int:
    """Determine the number of fractional decimal places implied by a quantity step."""
    step_dec = _to_decimal(step, field_name="step")
    if step_dec <= 0:
        raise ValueError(f"Step must be positive, got {step!r}")
    exp = step_dec.normalize().as_tuple().exponent
    return max(0, -exp) if isinstance(exp, int) else 0


def floor_qty_to_step(qty: float | int | str, step: float | int | str) -> float:
    """Floor a non-negative quantity down to an exact multiple of step."""
    qty_dec = _to_decimal(qty, field_name="qty")
    step_dec = _to_decimal(step, field_name="step")
    if step_dec <= 0:
        raise ValueError(f"Step must be positive, got {step!r}")
    if qty_dec <= 0:
        return 0.0
    units = (qty_dec / step_dec).to_integral_value(rounding=ROUND_FLOOR)
    return float(units * step_dec)


def format_qty_for_step(qty: float | int | str, step: float | int | str) -> str:
    """Floor qty to step and format with fixed decimals from step, never scientific notation."""
    qty_dec = _to_decimal(qty, field_name="qty")
    step_dec = _to_decimal(step, field_name="step")
    if step_dec <= 0:
        raise ValueError(f"Step must be positive, got {step!r}")
    decimals = step_decimals(step_dec)
    if qty_dec <= 0:
        floored_dec = Decimal(0)
    else:
        units = (qty_dec / step_dec).to_integral_value(rounding=ROUND_FLOOR)
        floored_dec = units * step_dec
    return f"{floored_dec:.{decimals}f}"


REFUSED_ORDER_STATUSES: frozenset[str] = frozenset(
    {"rejected", "cancelled", "canceled", "expired", "failed"}
)


def _normalize_day_key(day_key: str | date) -> str:
    """Convert a date or date string into an ISO day key."""
    if isinstance(day_key, datetime):
        return day_key.date().isoformat()
    if isinstance(day_key, date):
        return day_key.isoformat()
    cleaned = str(day_key).strip()
    if not cleaned:
        raise ValueError("day_key must be non-empty")
    return cleaned


def _coerce_nonneg_float(value: Any, default: float = 0.0) -> float:
    """Tolerantly coerce a value into a finite non-negative float."""
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def _coerce_nonneg_int(value: Any, default: int = 0) -> int:
    """Tolerantly coerce a value into a non-negative integer."""
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return num if num >= 0 else default


def _default_day_record() -> dict[str, Any]:
    """Return a fresh per-session state record."""
    return {
        "premium": 0.0,
        "entered": [],
        "us_done": False,
        "flattened": False,
    }


def _sanitize_day_record(raw: Any) -> dict[str, Any]:
    """Tolerantly normalize a loaded per-session state record."""
    record = _default_day_record()
    if not isinstance(raw, dict):
        return record
    record["premium"] = _coerce_nonneg_float(raw.get("premium"), 0.0)
    raw_entered = raw.get("entered")
    if isinstance(raw_entered, list):
        record["entered"] = [str(item) for item in raw_entered if item is not None]
    record["us_done"] = bool(raw.get("us_done", False))
    record["flattened"] = bool(raw.get("flattened", False))
    return record


class BotState:
    """Persistent JSON state store with tolerant loading and atomic saves."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.counter: int = 0
        self.premium_total: float = 0.0
        self.days: dict[str, dict[str, Any]] = {}
        self.start_equity: float | None = None
        self.load()

    def load(self) -> None:
        """Load state from disk, falling back cleanly to defaults if missing or corrupt."""
        self.counter = 0
        self.premium_total = 0.0
        self.days = {}
        self.start_equity = None

        if not self.path.exists():
            return
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            if not raw_text.strip():
                return
            loaded = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            log(f"State load warning ({self.path}): {exc}; using default state")
            return

        if not isinstance(loaded, dict):
            log(f"State load warning ({self.path}): root JSON is not an object; using defaults")
            return

        self.counter = _coerce_nonneg_int(loaded.get("counter"), 0)
        self.premium_total = _coerce_nonneg_float(loaded.get("premium_total"), 0.0)
        raw_start_eq = loaded.get("start_equity")
        if raw_start_eq is not None:
            coerced_eq = _coerce_nonneg_float(raw_start_eq, 0.0)
            self.start_equity = coerced_eq if coerced_eq > 0.0 else None
        raw_days = loaded.get("days")
        if isinstance(raw_days, dict):
            for key, val in raw_days.items():
                key_str = str(key).strip()
                if key_str:
                    self.days[key_str] = _sanitize_day_record(val)

    def to_dict(self) -> dict[str, Any]:
        """Serialize current state into a plain JSON-ready dictionary."""
        out: dict[str, Any] = {
            "counter": self.counter,
            "premium_total": self.premium_total,
            "days": {key: _sanitize_day_record(val) for key, val in self.days.items()},
        }
        if self.start_equity is not None:
            out["start_equity"] = self.start_equity
        return out

    def set_start_equity(self, equity: float) -> None:
        """Persist starting equity once determined so restarts retain original budget base."""
        self.start_equity = _parse_positive_float(equity, field_name="start_equity")
        self.save()

    def save(self) -> None:
        """Atomically persist state JSON via temporary file write and os.replace."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        tmp_path = self.path.parent / (
            f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        try:
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

    def day_record(self, day_key: str | date) -> dict[str, Any]:
        """Return (creating if absent) the mutable record for day_key."""
        key = _normalize_day_key(day_key)
        existing = self.days.get(key)
        if not isinstance(existing, dict):
            existing = _default_day_record()
            self.days[key] = existing
        else:
            existing.setdefault("premium", 0.0)
            if not isinstance(existing.get("entered"), list):
                existing["entered"] = []
            existing.setdefault("us_done", False)
            existing.setdefault("flattened", False)
        return existing

    def next_tag(self, commit8: str) -> str:
        """Increment order counter, persist state immediately, and return mf1.<commit8>.<counter>."""
        clean_commit = (commit8 or "unknown").strip()[:8] or "unknown"
        self.counter += 1
        self.save()
        return f"mf1.{clean_commit}.{self.counter}"

    def book_premium(self, day_key: str | date, amount: float) -> None:
        """Add gross premium to both the day record and cumulative total, then persist."""
        if isinstance(amount, bool):
            raise ValueError(f"Invalid premium amount: {amount!r}")
        try:
            delta = float(amount)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Non-numeric premium amount: {amount!r}") from exc
        if not math.isfinite(delta) or delta < 0.0:
            raise ValueError(f"Premium amount must be finite and non-negative, got {amount!r}")

        record = self.day_record(day_key)
        record["premium"] = _coerce_nonneg_float(record.get("premium"), 0.0) + delta
        self.premium_total = _coerce_nonneg_float(self.premium_total, 0.0) + delta
        self.save()


def _extract_order_status(order: Any) -> str:
    """Extract lowercase status string from a venue order response."""
    if not isinstance(order, dict):
        return ""
    raw_status = order.get("status")
    if raw_status is None and isinstance(order.get("order"), dict):
        raw_status = order["order"].get("status")
    return str(raw_status or "").strip().lower()


class OptionsBot:
    """Execution controller managing state, order dispatch, and premium budgets."""

    def __init__(
        self,
        venue: PredictedVenueClient,
        commit8: str,
        state: BotState,
        dry_run: bool = False,
        start_equity: float | None = None,
    ) -> None:
        self.venue = venue
        self.commit8 = (commit8 or "unknown").strip()[:8] or "unknown"
        self.state = state
        self.dry_run = bool(dry_run)
        self.start_equity: float | None = (
            _parse_positive_float(start_equity, field_name="start_equity")
            if start_equity is not None
            else None
        )

    def send_order(
        self,
        symbol: str,
        side: str,
        qty: float | int | str,
        *,
        time_in_force: str = "day",
    ) -> bool:
        """Allocate and persist client_order_id first, then submit (or dry-run) an option order."""
        tag = self.state.next_tag(self.commit8)
        if self.dry_run:
            log(
                f"[DRY-RUN] order tag={tag} side={side} qty={qty} "
                f"symbol={symbol} tif={time_in_force}"
            )
            return True

        try:
            order = self.venue.place_order(
                symbol=symbol,
                side=side,
                qty=qty,
                client_order_id=tag,
                time_in_force=time_in_force,
            )
        except RuntimeError as exc:
            log(f"Order refused tag={tag} side={side} qty={qty} symbol={symbol}: {exc}")
            return False

        status = _extract_order_status(order)
        if status in REFUSED_ORDER_STATUSES:
            log(f"Order refused tag={tag} side={side} qty={qty} symbol={symbol} status={status}")
            return False

        log(
            f"Order accepted tag={tag} side={side} qty={qty} "
            f"symbol={symbol} status={status or 'ok'}"
        )
        return True

    def premium_room(self, day_key: str | date, equity: float | None = None) -> float:
        """Return remaining gross premium room for day_key, floored at 0.0."""
        if self.start_equity is not None:
            base = self.start_equity
        else:
            base = _parse_positive_float(equity, field_name="equity")

        total_left = (TOTAL_PREMIUM_BUDGET_FRAC * base) - self.state.premium_total
        day_spent = _coerce_nonneg_float(self.state.day_record(day_key).get("premium"), 0.0)
        daily_left = (DAILY_PREMIUM_BUDGET_FRAC * base) - day_spent
        return max(0.0, min(total_left, daily_left))

    def book_premium(self, day_key: str | date, amount: float) -> None:
        """Record spent gross premium in both day and cumulative state totals and persist."""
        self.state.book_premium(day_key, amount)

    def _mark_coin_entered(self, day_key: str | date, coin: str) -> None:
        """Mark a Deribit underlying coin as entered for day_key and persist state."""
        record = self.state.day_record(day_key)
        entered = record.setdefault("entered", [])
        if coin not in entered:
            entered.append(coin)
        self.state.save()

    def enter_deribit(
        self,
        day_key: str | date,
        equity: float,
        *,
        today_utc: date | None = None,
    ) -> None:
        """Attempt long-only Deribit USDC ATM option entries for BTC then ETH."""
        base = (
            self.start_equity
            if self.start_equity is not None
            else _parse_positive_float(equity, field_name="equity")
        )
        record = self.state.day_record(day_key)
        coins = ("BTC", "ETH")
        if all(coin in record["entered"] for coin in coins):
            return

        try:
            instruments = fetch_deribit_usdc_options()
        except Exception as exc:
            log(f"Deribit instruments fetch failed: {exc}")
            return

        for coin in coins:
            if coin in record["entered"]:
                continue

            room = self.premium_room(day_key, equity)
            budget = min(DERIBIT_TRADE_PREMIUM_FRAC * base, room)
            if budget <= 0.0:
                log(f"Deribit {coin}: no premium budget remaining (room={room:.4f}); marking entered")
                self._mark_coin_entered(day_key, coin)
                continue

            product_id = f"{coin}-USD"
            try:
                spot, drift = fetch_coinbase_stats(product_id)
            except Exception as exc:
                log(f"Deribit {coin}: Coinbase stats failed ({product_id}): {exc}")
                continue

            direction = direction_from_drift(drift)
            contract = pick_deribit_option(
                instruments,
                coin,
                spot,
                direction,
                today_utc=today_utc,
            )
            if contract is None:
                log(f"Deribit {coin}: no eligible {direction} contract found for spot={spot:.2f}")
                continue

            symbol = str(contract.get("instrument_name", "")).strip()
            if not symbol:
                continue

            try:
                ticker = fetch_deribit_ticker(symbol)
            except Exception as exc:
                log(f"Deribit {coin}: ticker fetch failed for {symbol}: {exc}")
                continue

            bid = ticker.get("best_bid_price")
            ask = ticker.get("best_ask_price")
            if not is_spread_ok(bid, ask):
                log(
                    f"Deribit {coin}: spread check refused locally for {symbol} "
                    f"(bid={bid!r}, ask={ask!r}); will retry"
                )
                continue

            ask_price = float(ask)
            step = DERIBIT_QTY_STEPS[coin]
            raw_qty = _to_decimal(budget, field_name="budget") / _to_decimal(
                ask_price, field_name="ask"
            )
            qty = floor_qty_to_step(str(raw_qty), step)
            if qty + 1e-12 < step:
                log(
                    f"Deribit {coin}: floored qty={qty} below step={step} "
                    f"(budget={budget:.4f}, ask={ask_price:.4f}); marking entered"
                )
                self._mark_coin_entered(day_key, coin)
                continue

            qty_text = format_qty_for_step(qty, step)
            log(
                f"Deribit {coin}: entering long {direction} {symbol} qty={qty_text} "
                f"spot={spot:.2f} drift={drift:+.4%} ask={ask_price:.4f}"
            )
            if self.send_order(symbol, "buy", qty_text):
                self.book_premium(day_key, qty * ask_price)
                self._mark_coin_entered(day_key, coin)

    def enter_us(
        self,
        day_key: str | date,
        *,
        today_ny: date | None = None,
    ) -> bool:
        """Attempt long-only US ATM option entry of 2 contracts (SPY then QQQ fallback)."""
        record = self.state.day_record(day_key)
        if record.get("us_done"):
            return True

        qty_text = format_qty_for_step(US_CONTRACTS_PER_DAY, 1)
        for underlying in ("SPY", "QQQ"):
            try:
                spot, drift = fetch_yahoo_momentum(underlying)
            except Exception as exc:
                log(f"US {underlying}: Yahoo momentum fetch failed: {exc}")
                continue

            try:
                contracts = self.venue.get_us_option_contracts(
                    underlying,
                    today_ny=today_ny,
                )
            except Exception as exc:
                log(f"US {underlying}: venue instruments fetch failed: {exc}")
                continue

            direction = direction_from_drift(drift)
            contract = pick_us_option(
                contracts,
                spot,
                direction,
                today_ny=today_ny,
            )
            if contract is None:
                log(f"US {underlying}: no eligible {direction} contract found for spot={spot:.2f}")
                continue

            symbol = str(contract.get("symbol", "")).strip()
            if not symbol:
                continue

            log(
                f"US {underlying}: entering long {direction} {symbol} qty={qty_text} "
                f"spot={spot:.2f} drift={drift:+.4%}"
            )
            if self.send_order(symbol, "buy", qty_text):
                record["us_done"] = True
                self.state.save()
                return True

        return False

    def flatten(self, day_key: str | date | None = None) -> bool:
        """Close all open venue positions and verify positions are empty before marking flattened."""
        try:
            positions = self.venue.get_positions()
        except Exception as exc:
            log(f"Flatten: failed to fetch positions: {exc}")
            return False

        if not positions:
            if day_key is not None:
                record = self.state.day_record(day_key)
                if not record.get("flattened"):
                    record["flattened"] = True
                    self.state.save()
            log("Flatten: no open positions")
            return True

        all_ok = True
        for symbol, qty in sorted(positions.items()):
            if not math.isfinite(qty) or qty == 0.0:
                continue

            side = "sell" if qty > 0.0 else "buy"
            abs_qty = abs(qty)
            step = symbol_qty_step(symbol)
            close_qty = floor_qty_to_step(abs_qty, step)
            if close_qty + 1e-12 < step:
                log(
                    f"Flatten: skipping {symbol} residual qty={qty} smaller than step={step}"
                )
                continue

            qty_text = format_qty_for_step(close_qty, step)
            log(f"Flatten: closing {symbol} pos={qty} via {side} qty={qty_text}")
            if not self.send_order(symbol, side, qty_text):
                all_ok = False

        if self.dry_run:
            if all_ok and day_key is not None:
                record = self.state.day_record(day_key)
                if not record.get("flattened"):
                    record["flattened"] = True
                    self.state.save()
            return all_ok

        # Re-fetch positions to verify full flatten before marking flattened.
        try:
            remaining = self.venue.get_positions()
        except Exception as exc:
            log(f"Flatten incomplete: failed to re-fetch positions ({exc}); will retry next tick")
            return False

        if remaining:
            log(f"Flatten incomplete: remaining open positions={remaining}; will retry next tick")
            return False

        if day_key is not None:
            record = self.state.day_record(day_key)
            if not record.get("flattened"):
                record["flattened"] = True
                self.state.save()
        log("Flatten verified complete: zero open positions")
        return True

    def tick(self, now_utc: datetime | None = None) -> bool:
        """Execute one scheduled cycle. Returns False when race end is reached."""
        now = (
            now_utc.astimezone(timezone.utc)
            if now_utc is not None
            else datetime.now(timezone.utc)
        )
        now_ny = now.astimezone(NY_TZ)
        today_ny = now_ny.date()
        ny_time = now_ny.time()

        if now >= RACE_END_UTC:
            log(f"Race end reached ({RACE_END_UTC.isoformat()}); flattening and stopping")
            self.flatten(today_ny if today_ny in SESSION_DATES else None)
            return False

        if today_ny not in SESSION_DATES:
            return True

        day_key = today_ny.isoformat()
        record = self.state.day_record(day_key)

        equity: float | None = None
        try:
            equity = self.venue.get_equity()
        except Exception as exc:
            log(f"Equity fetch failed on {day_key}: {exc}")

        if self.start_equity is None:
            if self.state.start_equity is not None:
                self.start_equity = self.state.start_equity
            elif equity is not None:
                self.start_equity = equity
                self.state.set_start_equity(equity)
            if self.start_equity is not None:
                log(
                    f"Starting equity={self.start_equity:.2f} | "
                    f"budgets total={TOTAL_PREMIUM_BUDGET_FRAC * self.start_equity:.2f} (20%) "
                    f"daily={DAILY_PREMIUM_BUDGET_FRAC * self.start_equity:.2f} (5%) "
                    f"deribit_trade={DERIBIT_TRADE_PREMIUM_FRAC * self.start_equity:.2f} (2%)"
                )

        if ny_time >= FLATTEN_BY_NY:
            if not record.get("flattened"):
                self.flatten(day_key)
            return True

        if ny_time < ENTRY_AFTER_NY:
            return True

        if record.get("flattened"):
            return True

        # US entry runs FIRST in its own try block so Deribit/Coinbase issues never block NYSE grid.
        try:
            self.enter_us(day_key, today_ny=today_ny)
        except Exception as exc:
            log(f"US entry unhandled error on {day_key}: {exc}")

        # Deribit entry runs SECOND in its own isolated try block.
        try:
            effective_equity = equity if equity is not None else self.start_equity
            if effective_equity is None:
                log(f"Deribit entry skipped on {day_key}: equity unavailable")
            else:
                self.enter_deribit(day_key, effective_equity, today_utc=now.date())
        except Exception as exc:
            log(f"Deribit entry unhandled error on {day_key}: {exc}")

        return True


def symbol_qty_step(symbol: str) -> float:
    """Return Deribit coin step for _USDC- option symbols, else 1.0 for US options."""
    clean = symbol.strip().upper()
    if "_USDC-" in clean:
        coin_prefix = clean.split("_USDC-", 1)[0]
        return DERIBIT_QTY_STEPS.get(coin_prefix, 0.01)
    return 1.0


def _is_valid_commit8(value: str) -> bool:
    """Return True if value is strictly 8 hexadecimal characters."""
    return len(value) == 8 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def run_dry_run_once() -> int:
    """Fetch public market data and print planned entries/budgets with no key or orders."""
    raw_eq = os.environ.get("DRY_EQUITY", str(DEFAULT_DRY_EQUITY)).strip()
    try:
        dry_equity = _parse_positive_float(raw_eq, field_name="DRY_EQUITY")
    except ValueError as exc:
        log(f"Invalid DRY_EQUITY ({raw_eq!r}): {exc}")
        return 1

    total_budget = TOTAL_PREMIUM_BUDGET_FRAC * dry_equity
    daily_budget = DAILY_PREMIUM_BUDGET_FRAC * dry_equity
    trade_budget = DERIBIT_TRADE_PREMIUM_FRAC * dry_equity

    log(
        f"DRY-RUN-ONCE equity={dry_equity:.2f} | "
        f"total_cap={total_budget:.2f} (20%) daily_cap={daily_budget:.2f} (5%) "
        f"deribit_trade={trade_budget:.2f} (2%) us_contracts={US_CONTRACTS_PER_DAY}"
    )

    instruments: list[dict[str, Any]] = []
    try:
        instruments = fetch_deribit_usdc_options()
        log(f"Deribit USDC option instruments count: {len(instruments)}")
    except Exception as exc:
        log(f"Deribit instruments fetch failed: {exc}")

    for coin in ("BTC", "ETH"):
        product_id = f"{coin}-USD"
        try:
            spot, drift = fetch_coinbase_stats(product_id)
        except Exception as exc:
            log(f"Deribit {coin}: Coinbase stats failed ({product_id}): {exc}")
            continue

        direction = direction_from_drift(drift)
        picked = pick_deribit_option(instruments, coin, spot, direction)
        if picked is None:
            log(
                f"Deribit {coin}: spot={spot:.2f} drift={drift:+.4%} "
                f"dir={direction} pick=NONE"
            )
            continue

        symbol = str(picked.get("instrument_name", "")).strip()
        try:
            ticker = fetch_deribit_ticker(symbol)
            bid = ticker.get("best_bid_price")
            ask = ticker.get("best_ask_price")
        except Exception as exc:
            log(
                f"Deribit {coin}: spot={spot:.2f} drift={drift:+.4%} "
                f"pick={symbol} ticker_error={exc}"
            )
            continue

        spread_ok = is_spread_ok(bid, ask)
        qty_text = "0"
        est_premium = 0.0
        if spread_ok and ask is not None:
            ask_val = float(ask)
            step = DERIBIT_QTY_STEPS[coin]
            qty = floor_qty_to_step(trade_budget / ask_val, step)
            qty_text = format_qty_for_step(qty, step)
            est_premium = qty * ask_val

        log(
            f"Deribit {coin}: spot={spot:.2f} drift={drift:+.4%} pick={symbol} "
            f"bid={bid!r} ask={ask!r} spread_ok={spread_ok} qty={qty_text} "
            f"est_premium={est_premium:.2f}"
        )

    for underlying in ("SPY", "QQQ"):
        try:
            spot, drift = fetch_yahoo_momentum(underlying)
            direction = direction_from_drift(drift)
            log(
                f"US {underlying}: spot={spot:.2f} drift={drift:+.4%} "
                f"side=buy {US_CONTRACTS_PER_DAY} ATM {direction} "
                f"(no public US quote; venue enforces <=10% mid spread)"
            )
        except Exception as exc:
            log(f"US {underlying}: Yahoo momentum fetch failed: {exc}")

    log(
        "Flatten note: live mode flattens all open positions at/after 15:45 America/New_York "
        "(retried until venue positions are empty) and at race end 2027-01-04 21:30 UTC; "
        "dry-run-once requires no API key and sends no orders."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for dry-run-once or live paper-trading loop."""
    parser = argparse.ArgumentParser(
        description="Live paper-trading options bot for predicted-options-all-week-01."
    )
    parser.add_argument(
        "--dry-run-once",
        action="store_true",
        help="Inspect public feeds, contract picks, and budgets without API key or orders.",
    )
    args = parser.parse_args(argv)

    if args.dry_run_once:
        return run_dry_run_once()

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("Error: CT_API_KEY environment variable is required.", file=sys.stderr)
        return 2

    commit8 = (
        os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8") or ""
    ).strip()
    if not _is_valid_commit8(commit8):
        print(
            "Error: COMMIT8 or RACE_COMMIT8 must be set to exactly 8 hexadecimal characters.",
            file=sys.stderr,
        )
        return 2
    commit8 = commit8.lower()

    api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL
    state_file = os.environ.get("STATE_FILE", DEFAULT_STATE_FILE).strip() or DEFAULT_STATE_FILE
    dry_run = os.environ.get("DRY_RUN", "").strip() == "1"

    venue = PredictedVenueClient(api_url, api_key)
    state = BotState(state_file)
    bot = OptionsBot(venue=venue, commit8=commit8, state=state, dry_run=dry_run)

    log(
        f"Starting meridian-options-alpha bot commit8={commit8} "
        f"api_url={api_url} state_file={state_file} dry_run={dry_run} "
        f"transport={'requests' if _requests is not None else 'urllib'}"
    )

    while True:
        try:
            keep_running = bot.tick()
            if not keep_running:
                log("Race complete; exiting loop cleanly")
                return 0
        except KeyboardInterrupt:
            log("Received interrupt; exiting")
            return 0
        except Exception as exc:
            log(f"Unhandled exception in tick loop: {exc}")

        try:
            time_module.sleep(POLL_INTERVAL_SECONDS)
        except KeyboardInterrupt:
            log("Received interrupt during sleep; exiting")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
