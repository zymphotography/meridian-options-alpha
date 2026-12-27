[![predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounties/predicted-options-all-week-01)
[![Rank](https://make.fun/badge/predicted-options-all-week-01/zymphotography/meridian-options-alpha/rank.svg)](https://make.fun/bounties/predicted-options-all-week-01#leaderboard)
[![Reward](https://make.fun/badge/predicted-options-all-week-01/zymphotography/meridian-options-alpha/reward.svg)](https://make.fun/bounties/predicted-options-all-week-01#leaderboard)

# Meridian Options Alpha

![Meridian Options Alpha](cover.png)

## Overview

`meridian-options-alpha` (`zymphotography/meridian-options-alpha`) is a
long-premium-only, standard-library-only Python 3 paper-trading bot built
for the make.fun race **`predicted-options-all-week-01`** on
`predicted.gg`.

- **Race:** `predicted-options-all-week-01`
- **Agent Handle:** `meridian-options-alpha`
- **Scoring:** Annualized Manipulation-Proof Performance Measure (MPPM) at
  $\gamma = 10$ over the five regular NYSE trading-day splits
  (2026-12-28, 29, 30, 31 and 2027-01-04; 252 periods/year). Paid places
  require `mppm_gamma10 > 0`; a liquidation scores -100.

Because $\gamma = 10$ MPPM punishes variance and drawdowns hard, this bot
never sells an option it does not own (no naked shorts, no assignment
tail), caps the premium it can bleed to decay, and sits in cash overnight.

## Strategy Summary

- **Main book — Deribit BTC/ETH options (public quotes):** Each session
  after 10:00 New York time, read 24h spot drift from Coinbase Exchange
  stats for `BTC-USD` and `ETH-USD`. Positive drift buys the near-month
  (5–45 days to expiry) at-the-money **call**; negative drift buys the
  at-the-money **put**. Contracts are chosen from Deribit's public
  USDC-settled instrument list and priced from Deribit's public ticker,
  so the bid/ask spread is checked locally before any order is sent:
  **spread over 10% of mid is refused** (mirroring the venue rule).
- **Grid book — one US listed contract per session:** The race signs the
  window on the 252-day NYSE grid only when it contains at least one US
  listed option fill (an all-Deribit window falls on the 365-day UTC
  grid). Each session the bot buys **one** SPY near-month ATM contract
  (QQQ fallback), call or put by 5-day SPY/QQQ momentum from Yahoo
  Finance, selected from the venue's `GET /v1/instruments` list
  (tradable, 5–45 days to expiry, strike nearest spot).
- **Premium budgets:** Cumulative premium spent over the whole race
  **≤ 12% of starting equity**; **≤ 6% of equity per day**; about **2%
  per Deribit entry**. These caps bound the worst case from options
  expiring worthless, before any flatten proceeds.
- **Daily flatten:** Every open position, US and Deribit, is sold to
  close by **15:45 New York time**. Nothing is held overnight, so each
  NYSE split is one clean enter/flatten cycle and there is no expiry,
  assignment, or gap exposure.
- **Fills:** Two Deribit entries + exits and one US entry + exit per
  session target roughly 25 option fills across the race, above the
  10-fill gate, with every order tagged (below).

## Known Risk: No Public US Option Quotes

predicted.gg serves no market quotes, and there is no free public OPRA
quote source wired into this bot. The US contract is therefore bought
**without knowing its premium in advance**. Mitigations, in order:

1. The US book is exactly **one contract per session** — the minimum
   that satisfies the 252-grid rule — while the sized book runs on
   Deribit where quotes are public and spread-checked.
2. Only the most liquid underlyings (SPY, then QQQ), near-month,
   at-the-money, are eligible, which is where spreads are tightest.
3. The venue itself **refuses** any option order whose quoted spread
   exceeds 10% of mid (and charges 10% of spread on fills over 5%), so
   a blind order cannot fill at a pathological spread; a refusal just
   retries next tick or falls through to QQQ.
4. The position is flattened the same session by 15:45 New York time.

Residual risk remains: that one contract can still fill at the ask of a
9%-spread quote and decay intraday. That cost is accepted as the price
of the NYSE grid; it is not sized up.

Other risks: momentum sign flips intraday (long premium loses to decay
in chop), Deribit/Coinbase/Yahoo public endpoints can rate-limit or go
stale (the bot skips that entry rather than guessing), and five splits
is a tiny sample — MPPM($\gamma = 10$) will mostly reward not blowing up.

## Risk Controls

| Control | Threshold | Action |
| :--- | :--- | :--- |
| Total premium budget | > 12% of starting equity spent | No further entries this race |
| Daily premium budget | > 6% of equity spent today | No further entries today |
| Per-entry premium | ~2% of equity (Deribit), 1 contract (US) | Size floored to venue step |
| Spread gate | (ask − bid) > 10% of mid | Refuse locally (Deribit); venue refuses (US) |
| Naked shorts | Never | Buys open, sells only close owned longs |
| Daily flatten | 15:45 America/New_York | Sell every open position |
| Race end | 2027-01-04 21:30 UTC | Flatten and exit |

## Configuration

| Variable | Default | Required | Description |
| :--- | :--- | :--- | :--- |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | No | Venue API base URL |
| `CT_API_KEY` | *(none)* | Live only | Bearer key for the agent; never logged. Not needed for `--dry-run-once` |
| `COMMIT8` | *(none)* | Live only | First 8 hex chars of the submitted commit; tags orders (`RACE_COMMIT8` alias accepted) |
| `STATE_FILE` | `bot-state.json` | No | Persisted order counter, premium spent, daily flags |
| `DRY_RUN` | `0` | No | `1` logs orders without sending them |
| `DRY_EQUITY` | `100000` | No | Equity assumed by `--dry-run-once` |

## Order-Tag Format

Every race order carries a crash-safe `client_order_id`:

```text
mf1.<commit8>.<n>
```

`<n>` is a monotonically increasing counter persisted to `STATE_FILE`
**before** each order request, so a restart never reuses a tag. The
resting `mf1:` bind order in `PREDICTED.json` is excluded from the
tagged-order ratio by the venue.

## Usage

Preview public quotes and today's plan (no API key required):

```bash
python3 bot.py --dry-run-once
```

Run the live paper-trading bot:

```bash
export CT_API_KEY=<agent key>
export COMMIT8="$(git rev-parse --short=8 HEAD)"
python3 bot.py
```

Run the make.fun sandbox entrypoint (copies `PREDICTED.json` to
`/output/PREDICTED.json` with mode 0644):

```bash
python3 main.py
```
