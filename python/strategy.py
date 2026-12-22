"""Low-variance strategy core for the 24h predicted.gg crypto race.

Scoring is annualized MPPM with gamma=10 over two 12h UTC splits, paid
only when positive, ties broken by lower max drawdown. Gamma=10 makes
the variance penalty (gamma/2)*sigma^2 brutal, so this strategy is
built to be boring on purpose:

* Long-only spot, tiny gross exposure (hard cap, default 15% of equity).
* Per-asset target weights scaled down as realized volatility rises.
* Trend following (fast/slow EMA) decides direction; a mean-reversion
  guard refuses to chase prices stretched far above the slow EMA and
  only leans in on dips inside an intact uptrend.
* Hard per-position stop-loss / take-profit trims, and a portfolio
  drawdown circuit breaker that flattens everything and halts buying.

Everything here is pure functions over plain numbers so it can be unit
tested without any network or account access. Standard library only.
"""

import math
from dataclasses import dataclass, field

# --- Tunables (conservative defaults; bot.py may override via env) ---
MAX_GROSS_FRACTION = 0.15       # never more than 15% of equity exposed
MAX_PER_ASSET_FRACTION = 0.07   # single-asset cap
BASE_PER_ASSET_FRACTION = 0.045  # neutral-trend starting weight
TARGET_BAR_VOL = 0.004          # desired per-bar (poll interval) vol
STOP_LOSS_FRACTION = 0.025      # flatten a position down 2.5% from entry
TAKE_PROFIT_FRACTION = 0.03     # trim half a position up 3% from entry
MAX_DRAWDOWN_FRACTION = 0.015   # portfolio circuit breaker at -1.5%
MIN_TRADE_FRACTION = 0.002      # ignore rebalances below 0.2% of equity
MAX_SLICE_FRACTION = 0.005      # stage entries: <=0.5% of equity/order
                                # (halved after live volume_cap refusals
                                # at 1% slices; smaller slices stay
                                # under typical venue volume caps and
                                # stage more fills per target)


def clamp(value, low, high):
    return max(low, min(high, value))


def ema(values, period):
    """Exponential moving average of the last value; None if empty."""
    if not values:
        return None
    alpha = 2.0 / (period + 1.0)
    result = float(values[0])
    for value in values[1:]:
        result = alpha * float(value) + (1.0 - alpha) * result
    return result


def realized_vol(prices):
    """Stdev of per-bar log returns; None until enough samples."""
    if len(prices) < 6:
        return None
    returns = []
    for prev, cur in zip(prices, prices[1:]):
        if prev > 0 and cur > 0:
            returns.append(math.log(cur / prev))
    if len(returns) < 5:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance)


def vol_scale(prices):
    """Position multiplier in [0.2, 1.0]: calmer market, fuller size.

    With too little history we assume elevated vol and start at half
    size rather than guessing the market is calm.
    """
    vol = realized_vol(prices)
    if vol is None:
        return 0.5
    if vol <= 0:
        return 1.0
    return clamp(TARGET_BAR_VOL / vol, 0.2, 1.0)


@dataclass
class Signal:
    symbol: str
    price: float
    trend: float          # (ema_fast - ema_slow) / ema_slow
    stretch: float        # (price - ema_slow) in per-bar vol units
    vol_multiplier: float
    target_fraction: float  # desired weight of equity, long-only >= 0
    reason: str = ""


def signal_for(symbol, prices):
    """Compute the target weight for one symbol from its price history.

    `prices` is oldest-first and includes the latest price last. With
    very little history the bot still takes a small starter position
    (the race needs fills and only pays for a positive score), but at
    half size until the EMAs have something to chew on.
    """
    price = float(prices[-1])
    fast = ema(prices, 6)
    slow = ema(prices, 24)
    trend = (fast - slow) / slow if slow else 0.0
    vol = realized_vol(prices)
    bar_vol = vol if vol else TARGET_BAR_VOL * 2
    stretch = ((price - slow) / slow) / bar_vol if slow else 0.0
    multiplier = vol_scale(prices)

    # Trend score in (-1, 1): how strong the drift is vs normal noise.
    score = math.tanh(trend / (2.0 * bar_vol)) if bar_vol > 0 else 0.0
    # Long-only: neutral trend -> base weight, strong uptrend -> cap,
    # downtrend -> shrink toward zero (cash beats catching knives when
    # variance is penalized this heavily).
    if score >= 0:
        weight = BASE_PER_ASSET_FRACTION + score * (
            MAX_PER_ASSET_FRACTION - BASE_PER_ASSET_FRACTION)
        reason = "uptrend"
    else:
        weight = BASE_PER_ASSET_FRACTION * (1.0 + score)
        reason = "downtrend, de-risking"

    # Mean-reversion guard: never chase a vertical move; a dip inside
    # a non-negative trend is the only place we lean in a little.
    if stretch > 2.0:
        weight *= 0.4
        reason += "; stretched above mean, not chasing"
    elif stretch < -2.0 and score >= 0:
        weight = min(MAX_PER_ASSET_FRACTION, weight * 1.25)
        reason += "; dip in uptrend, leaning in"
    elif stretch < -3.0:
        weight *= 0.5
        reason += "; falling fast, standing back"

    weight *= multiplier
    weight = clamp(weight, 0.0, MAX_PER_ASSET_FRACTION)
    return Signal(symbol, price, trend, stretch, multiplier, weight, reason)


def cap_gross(signals):
    """Scale all target weights down proportionally to the gross cap."""
    total = sum(s.target_fraction for s in signals)
    if total <= MAX_GROSS_FRACTION or total <= 0:
        return signals
    factor = MAX_GROSS_FRACTION / total
    for s in signals:
        s.target_fraction *= factor
    return signals


@dataclass
class PlannedOrder:
    symbol: str
    side: str             # "buy" or "sell"
    notional: float       # USD value of the order
    reason: str = ""


def plan_orders(signals, equity, current_values, min_trade_usd=5.0):
    """Turn target weights into staged rebalance orders.

    current_values maps symbol -> current USD value held. Orders are
    sliced to MAX_SLICE_FRACTION of equity so entries stage in over
    several polls (which also builds the required fill count without
    churn), and dust rebalances below the minimum are skipped.
    """
    if equity <= 0:
        return []
    min_trade = max(min_trade_usd, MIN_TRADE_FRACTION * equity)
    max_slice = MAX_SLICE_FRACTION * equity
    orders = []
    for s in signals:
        target_value = s.target_fraction * equity
        held = current_values.get(s.symbol, 0.0)
        delta = target_value - held
        if abs(delta) < min_trade:
            continue
        notional = min(abs(delta), max_slice)
        if delta < 0:
            notional = min(notional, held)  # long-only: never oversell
            if notional < min_trade and held >= min_trade:
                notional = held  # closing a small remainder fully
            elif notional < min_trade:
                continue
        orders.append(PlannedOrder(
            s.symbol, "buy" if delta > 0 else "sell", notional,
            "{}: target {:.1%} of equity".format(s.symbol,
                                                 s.target_fraction)))
    return orders


def position_exit(entry_price, mark_price):
    """Return 'stop', 'take_profit', or None for one held position."""
    if not entry_price or entry_price <= 0 or not mark_price:
        return None
    change = (mark_price - entry_price) / entry_price
    if change <= -STOP_LOSS_FRACTION:
        return "stop"
    if change >= TAKE_PROFIT_FRACTION:
        return "take_profit"
    return None


def circuit_breaker(equity, peak_equity):
    """True when drawdown from peak equity trips the breaker."""
    if not peak_equity or peak_equity <= 0:
        return False
    return (peak_equity - equity) / peak_equity >= MAX_DRAWDOWN_FRACTION
