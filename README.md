# Meridian Options Alpha

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/zymphotography/meridian-options-alpha/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/zymphotography/meridian-options-alpha/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)](https://make.fun/races/predicted-options-all-week-01)

![Meridian Options Alpha](cover.png)

## Overview

`meridian-options-alpha` is a lightweight Python 3 live paper-trading bot built for the `predicted.gg` / `make.fun` race **`predicted-options-all-week-01`** (scored under MPPM with $\gamma = 10$). It runs on the Python 3 standard library (preferring `requests` when installed on the host and falling back cleanly to `urllib` with explicit `Accept-Encoding: gzip` handling and `GET` retries) and maintains strict intraday, long-premium-only option exposure with zero overnight carry.

## Strategy

The bot trades two strictly long-only option books across the five scheduled race sessions (**2026-12-28**, **2026-12-29**, **2026-12-30**, **2026-12-31**, and **2027-01-04**, ending **2027-01-04 21:30 UTC**):

1. **US Listed Book (Runs First — Isolated Exception Path):**
   - Trades **2 near-month ATM contracts per session** on **`SPY`**, falling back to **`QQQ`** if `SPY` is unavailable or refused.
   - Directional bias comes from 5-day Yahoo Finance daily chart momentum (`range=10d`, `interval=1d`, comparing `regularMarketPrice` against the valid close 6 entries back, falling back to the earliest close): non-negative drift buys calls, negative drift buys puts.
   - Selects active (when `status` is present), non-`close_only` contracts expiring in **5 to 45 days** from the current New York date, ranked by nearest expiration then closest strike to spot (does not gate on `tradable`, since the venue sets `tradable=False` outside market hours).
   - Paginates `/v1/instruments` with `limit=100` and cursor, early-stopping once a full page's minimum expiration exceeds `today + 45` days, and caches the fetched chain per underlying per NY calendar day.
   - Executed before Deribit in an isolated `try` block so crypto API hiccups never prevent securing the US-listed fill required for the 252-day NYSE evaluation grid.

2. **Main Crypto Book (Deribit USDC Options):**
   - Trades near-month ATM **`BTC`** and **`ETH`** USDC-settled options on Deribit (`BTC_USDC-...`, `ETH_USDC-...`), selecting calls or puts from Coinbase Exchange 24-hour spot drift (`last / open - 1`).
   - Filters expirations to **5 to 45 days** (UTC), ranking by nearest expiration then strike proximity to spot.
   - Verifies public Deribit ticker `best_bid_price` and `best_ask_price` locally before sending: quotes must be positive with `ask >= bid` and `spread <= 0.10` or `spread <= 10%` of mid. Wide quotes are skipped without marking the coin entered so the next 120-second tick retries.
   - Quantities are floored down to Deribit contract steps (`BTC`: `0.01`, `ETH`: `0.1`) using `Decimal` arithmetic and formatted with fixed step decimals (never scientific notation).

3. **Session Timing & Intraday Flatten:**
   - **No entries before 10:00 `America/New_York`.**
   - **Flatten all positions at or after 15:45 `America/New_York`:** submits `sell` orders for positive positions and `buy` orders strictly to close any negative positions, then re-fetches `/v1/positions`. A session is marked `flattened` **only** when the re-fetched position map is empty; otherwise the bot logs an incomplete flatten and retries on every subsequent tick.
   - **No overnight positions** and **never naked short**.
   - At **2027-01-04 21:30 UTC** (race end), the bot flattens all positions and exits cleanly.

## Premium Budgets & Sizing

All budgets anchor to starting account equity captured on the first session tick (persisted in state across restarts):

- **Cumulative gross premium cap:** `20%` of starting equity across the full 5-session race.
- **Daily gross premium cap:** `5%` of starting equity per session.
- **Per-trade Deribit target:** `2%` of starting equity per coin (`BTC` + `ETH` $\le 4\%$ per session $\le 5\%$ daily cap, totaling $\le 20\%$ across all 5 sessions so later sessions are never stranded).
- **US listed sizing:** exactly **2 contracts** per session (`SPY`, falling back to `QQQ`).

## Known Risk: No Public US Option Quotes

There is no free public real-time NBBO option quote feed for `SPY`/`QQQ` used by this bot. As a result, US option entries cannot pre-filter bid/ask spread locally before order submission. Instead, the bot relies on the `predicted.gg` venue's built-in **10%-of-mid spread guard**: if the venue rejects or refuses a `SPY` contract for a wide spread (or returns a bad order status), the bot logs the refusal, immediately falls through to `QQQ`, and retries on the next 120-second tick without setting `us_done`.

## Risk Controls Summary

| Control | Parameter / Rule | Behavior |
| --- | --- | --- |
| Exposure direction | Long premium only | Never opens naked short positions; `buy` only on entries, `sell` only to close longs (floored to step) |
| Cumulative gross premium | `20%` of starting equity | `min(20% * base - premium_total, 5% * base - day_premium)` floored at `0` |
| Daily gross premium | `5%` of starting equity | Prevents single-session over-allocation |
| Deribit entry budget | `2%` of starting equity | Per coin (`BTC`, `ETH`); keeps 5 sessions $\times$ 4% within the 20% race cap |
| US listed entry | `2` contracts (`SPY` $\rightarrow$ `QQQ`) | Executed first in isolated error handling to protect the 252-day NYSE grid |
| Contract DTE window | `5` to `45` calendar days | Avoids 0DTE gamma pin risk and illiquid far-dated contracts |
| Spread filter | `<= 0.10` or `<= 10%` of mid | Checked locally via Deribit ticker; venue-enforced on US options |
| Session window | `10:00` – `15:45` `America/New_York` | No pre-open entries; mandatory flatten at/after `15:45` NY with empty-position verification |
| Race cutoff | `2027-01-04 21:30 UTC` | Flattens all open positions and exits cleanly |
| Order failure handling | Refused HTTP / bad statuses | `rejected`, `cancelled`, `canceled`, `expired`, `failed` return `False` without booking premium |
| HTTP transport hardening | `requests` + `urllib` gzip fallback | Forces `Accept-Encoding: gzip` (never `br`), retries `GET` up to 4 times, paginates US options with `limit=100`, >45 DTE early-stop, and daily per-underlying chain cache |

## Environment Configuration

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `CT_API_KEY` | Live / `DRY_RUN=1` | — | Bearer API token for `predicted.gg` (not needed for `--dry-run-once`) |
| `COMMIT8` or `RACE_COMMIT8` | Live / `DRY_RUN=1` | — | Exactly 8 hexadecimal characters embedded in every `client_order_id` |
| `PREDICTED_API_URL` | No | `https://api.predicted.gg` | Base URL for the venue REST API |
| `STATE_FILE` | No | `bot-state.json` | Path to the atomically persisted JSON state file |
| `DRY_RUN` | No | `0` | Set to `1` to run the live loop while logging simulated orders instead of posting to `/v1/orders` |
| `DRY_EQUITY` | No | `100000` | Simulated starting equity used by `--dry-run-once` |

## Client Order Tag Format

Every order allocates a monotonically increasing `client_order_id` in the format:

```text
mf1.<commit8>.<counter>
```

The counter is incremented and **atomically persisted to `STATE_FILE` before any order request is transmitted**, ensuring unique idempotency tags even if a process crashes mid-request.

## Usage

### 1. Public Dry-Run Inspection (No API Key, No Orders)

```bash
DRY_EQUITY=100000 python bot.py --dry-run-once
```

Fetches live public Deribit, Coinbase, and Yahoo Finance data and prints budgets, Deribit USDC option count, BTC/ETH picks with bid/ask/spread/estimated premium, SPY/QQQ momentum direction, and flatten rules.

### 2. Simulated Loop (`DRY_RUN=1`)

```bash
export CT_API_KEY="your-api-key"
export COMMIT8="a1b2c3d4"
export DRY_RUN=1
python bot.py
```

### 3. Live Paper-Trading Loop

```bash
export CT_API_KEY="your-api-key"
export COMMIT8="a1b2c3d4"
export STATE_FILE="bot-state.json"
python bot.py
```

Polls every `120` seconds, catches transient tick errors without crashing, and exits cleanly after flattening at `2027-01-04 21:30 UTC`.

### 4. Sandbox Artifact Entrypoint (`main.py`)

```bash
python main.py
```

Copies `PREDICTED.json` (searched next to `main.py` first, then the current working directory) byte-for-byte to `/output/PREDICTED.json` atomically with mode `0644`, exiting non-zero if `PREDICTED.json` is missing.
