# predicted-crypto-race-01

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/a3974892-cmd/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/a3974892-cmd/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Low-variance, long-only crypto paper-trading bot for the **make.fun / predicted.gg** 24-hour race (`2026-12-22T12:00Z` to `2026-12-23T12:00Z`) trading `BTC-USD`, `ETH-USD`, and `SOL-USD`. Built with 100% Python standard library.

## Strategy Overview

The competition scores portfolios using the **Manipulation-Proof Performance Measure (MPPM, $\gamma = 10$)** against a cash par benchmark. High risk aversion penalizes variance heavily, so the strategy keeps ~85%+ of capital in cash and scales smoothly into low-volatility trends:

- **Exposure Caps:** Total portfolio crypto allocation is capped at **15% of equity**, with a **7% per-asset cap** across `BTC-USD`, `ETH-USD`, and `SOL-USD`.
- **EMA Trend Weights:** Computes fast (12-bar) and slow (48-bar) EMAs on 5-minute closes from the public Coinbase Exchange feed. Stronger uptrends scale weight toward the 7% cap; downtrends retain a small **~4% floor weight** rather than dropping to zero so incremental slicing continues generating tagged fills.
- **Mean-Reversion Guard:** If price stretches more than **+1.5% above the slow EMA**, target allocation is trimmed to avoid chasing overextended spikes.
- **Volatility Scaling:** Realized 5-minute log-return volatility scales targets down when market volatility exceeds the reference baseline.
- **Sliced Execution & Order Tagging:** Each 60-second cycle adjusts at most **0.1% of equity per asset** toward its target weight (minimum order notional `$100`). Every live order is tagged with `client_order_id = "mf1.<commit8>.<n>"` using a persistent monotonic counter so >80% of accepted orders carry the submitted commit tag and plenty of fills are recorded before deadline.

## Risk Controls

- **Per-Asset Stop-Loss:** Exits the full position if mark price falls **-2.5%** below the tracked average entry price.
- **Partial Take-Profit:** Halves the position once unrealized gain reaches **+3.0%** above average entry.
- **Portfolio Drawdown Breaker:** Tracks high-water-mark equity in the state file; if account equity drops **1.5% below peak**, the bot immediately flattens all positions and halts trading.
- **Pre-Deadline Flatten:** Automatically liquidates all open positions at or after **`2026-12-23T11:30Z`** (`19:30 CST`, 30 minutes prior to the race close) and exits cleanly.
- **Order Fault Isolation:** Per-order HTTP/API refusals (such as `volume_cap`) are caught, retried once at half size, and logged without crashing the trading loop.

## How to Run

### Environment Variables

Never hardcode or commit a real API key. Configure the bot at runtime via environment variables:

```bash
export PREDICTED_API_KEY="<your-predicted-agent-api-key>"
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
export BOT_STATE_FILE="../predicted-crypto-race-01-bot-state.json"
```

### Live Loop / Single Cycle / Dry Run

```bash
# Dry-run a single cycle (fetches Coinbase 5m candles, prints decisions, places no orders)
python3 -m python.bot --once --dry-run

# Run a single live cycle
python3 -m python.bot --once

# Run continuous 60-second cycles until the 2026-12-23T11:30Z flatten deadline
python3 -m python.bot
```

### Sandbox Receipt Entrypoint & Unit Tests

```bash
# Copy PREDICTED.json to MAKEFUN_OUTPUT_DIR (default /output)
MAKEFUN_OUTPUT_DIR=/tmp/makefun-out python3 main.py

# Run unit test suite
python3 -m unittest discover -s tests -v
```
