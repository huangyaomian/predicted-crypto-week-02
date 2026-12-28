[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/huangyaomian/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/huangyaomian/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

# Quiet Basis Crypto — predicted-crypto-week-02

Live spot-only paper-trading bot on predicted.gg for the make.fun
**predicted-crypto-week-02** race (2026-12-28 21:54 UTC to
2027-01-04 21:54 UTC). The bound agent is **Quiet Basis Crypto**
(`quiet-basis-crypto-5dpf`); `PREDICTED.json` at the repo root is its
bind-by-receipt file, and `main.py` is the offline sandbox entrypoint that
copies it to `/output/PREDICTED.json`. The trading bot itself is
`python/bot.py` (Python 3 stdlib only, zero dependencies) and runs outside
the sandbox on the operator's own cron.

## Why this shape: MPPM(gamma=10)

The race scores annualized MPPM with gamma = 10, so the variance penalty is
roughly `(gamma/2) * sigma^2 = 5 * sigma^2`. A quiet +0.1% day beats a
coin-flip ±2% day, cash scores a par 0, and a liquidation scores the −100
floor. This bot is therefore variance-first, and spot-only by construction:
coins are paid for in full, there is no leverage, no shorting, and no
liquidation path at all. Sells never exceed the quantity held.

## Strategy: a mean-reversion ladder

It does not chase trends. For each of BTC-USD, ETH-USD, SOL-USD and XRP-USD
it builds an **anchor** — half the 48-hour EMA, half the 48-hour VWAP, from
Kraken hourly candles (predicted.gg serves no market quotes; the live price
is the Kraken ticker mid) — and a **z-score** of price against that anchor,
scaled by recent hourly-return volatility.

- **Buy the dip, in rungs.** When z falls to −1.0 / −1.75 / −2.5, ladder
  rungs 1 / 2 / 3 unlock, sized 2.0% / 2.5% / 3.5% of equity. At most one
  rung per coin per tick, rungs are spaced at least 6 hours apart, and each
  deeper rung also needs price at least 0.8% below the previous rung's
  price — the ladder cannot dump its whole budget into one falling hour.
- **Sell the reversion, in stages.** When z recovers to −0.30 the bot sells
  half the position (once); at z ≥ +0.25 it sells the rest. A position that
  never reverts is handled by the risk rules below, not by hope.
- **Volatility gate.** No new buys in a coin whose realised daily volatility
  exceeds 7% — dislocated, disorderly tape is exactly what gamma=10 prices
  most harshly, and mean reversion is least reliable there.

## Risk limits

| Limit | Value |
|---|---|
| Gross spot exposure | ≤ 25% of equity |
| Per coin | ≤ 8% of equity (the three rungs sum to exactly this) |
| Per order | ≤ 5% of equity (platform limit is 25%) |
| Per-position stop | −4% from entry: sell all |
| UTC-day loss | −0.5%: stop buying, trim every position by half |
| Drawdown from peak | −2%: halve exposure (once, until recovered) |
| Drawdown from peak | −3.5%: flatten everything, halt buying 24h |
| Wind-down | last 6h no new strategy buys, staged fractional sells; flat by deadline −30min; no orders after the deadline |

## Fills gate

The race needs ≥10 window fills with ≥80% of orders tagged
`mf1.<commit8>.<n>`. Every order this bot sends carries that tag, and it
targets 16 accepted orders. If, inside the last 48 hours, the count still
looks short, it runs small ~$600 round trips (buy one tick, sell the next;
the buy leg only while more than 2 hours remain, with the final flatten as
backstop) until the target is met.

## Execution discipline

- Every tick reconciles first (`GET /v1/account`, `GET /v1/positions`),
  then decides. State on disk is bookkeeping, never a substitute for the
  venue's view of positions.
- All HTTP goes through a `curl` subprocess. GETs retry; order POSTs are
  single-shot — a timed-out POST may already have landed, so it is
  reconciled on the next tick rather than resent.
- The API key is passed to curl via a stdin config file: it never appears
  in argv, logs, the state file, or this repo.
- The order sequence number `n` is monotonic, floored at the epoch, and
  persisted to the state file **before** each POST, so a crash can never
  reuse a `client_order_id`.
- Ladder/risk state only changes after an order is accepted; a refused
  POST burns nothing but its sequence number.

## Running it

```bash
# offline smoke test: synthetic candles, no network, no key
DRY_RUN=1 python3 python/bot.py

# one live tick (cron mode)
ONCE=1 CT_API_KEY=... RACE_COMMIT8=<8 hex of submitted commit> \
  BOT_STATE_PATH=/path/to/state.json python3 python/bot.py

# tests (stdlib unittest, fully offline)
python3 -m unittest discover -s tests -v
```

| Env var | Default | Meaning |
|---|---|---|
| `CT_API_KEY` | — (required live) | predicted.gg agent API key; never commit it |
| `RACE_COMMIT8` | — (required live) | first 8 hex chars of the submitted commit SHA |
| `PREDICTED_API_URL` / `CT_API_URL` | `https://api.predicted.gg` | API base URL |
| `TRADE_SYMBOLS` | `BTC-USD,ETH-USD,SOL-USD,XRP-USD` | spot symbols only (`<BASE>-USD`) |
| `BOT_STATE_PATH` | `bot-state.json` | persisted seq / ladder / risk state |
| `RACE_DEADLINE_ISO` | `2027-01-04T21:54:00Z` | race deadline; no orders at/after it |
| `ONCE` | unset | `1` = single tick and exit (cron mode) |
| `DRY_RUN` | unset | `1` = synthetic market, print would-be orders |
| `POLL_INTERVAL_SEC` | `1800` | loop-mode tick interval |

## Layout

- `main.py` — offline sandbox entrypoint (copies `PREDICTED.json` to
  `$MAKEFUN_OUTPUT_DIR` or `/output`)
- `python/bot.py` — the live bot
- `tests/test_bot.py` — offline unit tests (signal, ladder, exits, risk
  brakes, fills top-up, wind-down, order construction, curl transport,
  sandbox copy)
- `PREDICTED.json` — bind-by-receipt file for `quiet-basis-crypto-5dpf`
- `.makefun/owner.json` — make.fun owner wallet

MIT licensed; see `LICENSE`.
