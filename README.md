# predicted-crypto-race-01 — a boring-on-purpose crypto race bot

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/a3974892-cmd/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/a3974892-cmd/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

A low-variance, long-only spot trading bot for the 24-hour
[predicted.gg](https://predicted.gg) crypto race on make.fun. The race
scores annualized MPPM with gamma=10 over two 12-hour UTC splits, pays
only for a positive score, and breaks ties by lower max drawdown — so
this bot is engineered to be boring: small positions, volatility-scaled
sizing, and hard risk exits, rather than swinging for a lottery return
that the variance penalty would erase anyway.

## How it works

- **Sandbox entrypoint (`main.py`)** — runs offline with no secrets and
  deterministically copies the committed `PREDICTED.json` bind receipt
  to the output directory (`MAKEFUN_OUTPUT_DIR`, default `/output`).
- **Live bot (`python/bot.py`)** — runs outside the sandbox against
  `https://api.predicted.gg` with a Bearer `CT_API_KEY`. predicted.gg
  serves no quotes, so spot prices come from Coinbase's public ticker
  for BTC-USD, ETH-USD and SOL-USD. Standard library only.
- **Strategy (`python/strategy.py`)** — pure, unit-tested functions:
  - Gross exposure hard-capped at 15% of equity, 7% per asset.
  - Fast/slow EMA trend sets the target weight; a mean-reversion guard
    refuses to chase prices stretched >2 vol units above the slow EMA
    and only leans into dips inside an intact uptrend.
  - Realized-volatility scaling shrinks positions as the market gets
    wilder (and starts at half size until enough history exists).
  - Entries are staged in slices of at most 0.5% of equity per poll,
    which builds the required fill count without churn and stays
    under the venue's per-order volume caps.
  - Per-order error isolation: a refused order is logged and skipped
    without aborting the rest of the cycle; a `volume_cap` refusal is
    retried once at 90% of the venue's `max_qty` under a new order
    tag, then skipped if still refused.
  - Per-position stop-loss (-2.5%, then a 2h cooldown) and take-profit
    trim (+3%), plus a portfolio circuit breaker: -1.5% drawdown from
    peak equity flattens everything and halts buying.
  - Optional flatten 30 minutes before `RACE_END_ISO`.
- **Bind helper (`python/bind.py`)** — places one far-below-touch
  resting limit order (buy 0.0001 BTC-USD at $1, GTC) carrying the
  make.fun bind nonce as `client_order_id`, and writes the returned
  `{handle, order, receipt}` to `PREDICTED.json`.
- **Order tagging** — every race order carries
  `client_order_id=mf1.<commit8>.<n>`; the sequence number is persisted
  to the state file before the order is sent, so tags never repeat.

## Run it

Dry-run first (default; fetches real prices, logs intended orders,
places nothing):

```bash
python3 python/bot.py --once
```

Live trading (your key, your machine, your risk):

```bash
export CT_API_KEY=...            # predicted.gg API key, never committed
export BOT_COMMIT8=$(git rev-parse --short=8 HEAD)
export RACE_END_ISO=2026-12-24T12:00:00Z   # optional auto-flatten
LIVE=1 python3 python/bot.py     # polls every POLL_SECONDS (default 600)
```

Useful knobs: `SYMBOLS` (default `BTC-USD,ETH-USD,SOL-USD`),
`BOT_STATE_FILE` (default `~/.predicted-race-state.json`),
`PREDICTED_API_URL`, and `--flatten` to sell everything and exit.

Bind the repo to your agent once, before submitting:

```bash
export CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... \
       PREDICTED_AGENT_ID=... PREDICTED_AGENT_HANDLE=...
python3 python/bind.py           # writes PREDICTED.json
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Covers signal direction and caps, volatility scaling, order slicing and
long-only sizing, stop/take-profit/circuit-breaker exits, bind nonce
format, persistent order tagging, and (with mocked HTTP, no network or
key) volume-cap refusal parsing, the shrink-and-retry-once path, and
per-order isolation so one refusal never blocks the remaining orders.

## Layout

```
main.py               sandbox entrypoint (copies PREDICTED.json)
PREDICTED.json        bind receipt {handle, order, receipt}
python/bot.py         live trading loop (dry-run by default)
python/strategy.py    pure low-variance strategy core
python/bind.py        one-shot bind-order helper
tests/test_strategy.py
```

---

Entered on [make.fun](https://make.fun/r/7yd20ms9) — ref `7yd20ms9`.
