"""Pure strategy functions for the low-variance crypto paper-trading bot.

All functions in this module are pure and free of I/O so they can be
deterministically unit-tested.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Mapping, Sequence

SYMBOLS: tuple[str, ...] = ("BTC-USD", "ETH-USD", "SOL-USD")

TOTAL_EXPOSURE_CAP: float = 0.15
PER_ASSET_CAP: float = 0.07
FLOOR_WEIGHT: float = 0.04
MAX_SLICE_WEIGHT: float = 0.001
MIN_ORDER_NOTIONAL: float = 100.0

FAST_EMA_SPAN: int = 12
SLOW_EMA_SPAN: int = 48
STRETCH_THRESHOLD: float = 0.015
STRETCH_TRIM_FACTOR: float = 0.50
REF_VOL_5M: float = 0.0035

STOP_LOSS_PCT: float = -0.025
TAKE_PROFIT_PCT: float = 0.030
DRAWDOWN_BREAKER_PCT: float = 0.015

FLATTEN_DEADLINE_UTC: datetime = datetime(2026, 12, 23, 11, 30, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class OrderDecision:
    symbol: str
    side: str  # "buy" or "sell"
    notional: float
    qty: float
    reason: str
    new_tp_taken: bool = False


def compute_ema(closes: Sequence[float], span: int) -> float:
    """Compute Exponential Moving Average over chronological closes (oldest first)."""
    if not closes:
        raise ValueError("closes must not be empty")
    if span <= 1:
        return float(closes[-1])
    alpha = 2.0 / (span + 1.0)
    ema_val = float(closes[0])
    for price in closes[1:]:
        ema_val = alpha * float(price) + (1.0 - alpha) * ema_val
    return ema_val


def compute_realized_vol(closes: Sequence[float], window: int = 24) -> float:
    """Compute sample standard deviation of 5-minute log returns over recent closes."""
    if len(closes) < 2:
        return 0.0
    tail = closes[-(window + 1) :] if len(closes) > window + 1 else closes
    returns: list[float] = []
    for prev_p, cur_p in zip(tail[:-1], tail[1:]):
        if prev_p > 0.0 and cur_p > 0.0:
            returns.append(math.log(cur_p / prev_p))
    if not returns:
        return 0.0
    if len(returns) == 1:
        return abs(returns[0])
    mean_ret = sum(returns) / len(returns)
    var = sum((r - mean_ret) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(max(0.0, var))


def compute_asset_raw_weight(
    closes: Sequence[float],
    fast_span: int = FAST_EMA_SPAN,
    slow_span: int = SLOW_EMA_SPAN,
    floor_weight: float = FLOOR_WEIGHT,
    per_asset_cap: float = PER_ASSET_CAP,
    stretch_threshold: float = STRETCH_THRESHOLD,
    stretch_trim_factor: float = STRETCH_TRIM_FACTOR,
    ref_vol: float = REF_VOL_5M,
) -> float:
    """Compute single-asset target weight before portfolio-wide cap normalization.

    - Uptrend (fast EMA > slow EMA) scales weight from floor_weight up toward per_asset_cap.
    - Downtrend keeps a small non-zero floor_weight (~4%) so sliced adjustments continue.
    - Mean-reversion guard trims weight when price is stretched far above slow EMA.
    - Volatility scaling shrinks weight when recent realized vol exceeds reference vol.
    """
    if not closes or closes[-1] <= 0.0:
        return 0.0

    fast_ema = compute_ema(closes, fast_span)
    slow_ema = compute_ema(closes, slow_span)
    if slow_ema <= 0.0:
        return 0.0

    trend_diff = (fast_ema - slow_ema) / slow_ema
    if trend_diff <= 0.0:
        base_weight = floor_weight
    else:
        # Full trend boost reached at +0.6% EMA spread on 5m bars
        strength = min(1.0, trend_diff / 0.006)
        base_weight = floor_weight + strength * (per_asset_cap - floor_weight)

    # Volatility scaling: higher realized vol -> smaller target weight
    vol = compute_realized_vol(closes)
    if vol > ref_vol and vol > 0.0:
        vol_scale = max(0.35, min(1.0, ref_vol / vol))
    elif vol > 0.0:
        # Mild boost in very calm regimes, still bounded by per_asset_cap later
        vol_scale = min(1.15, max(1.0, ref_vol / max(vol, ref_vol * 0.5)))
    else:
        vol_scale = 1.0

    weight = base_weight * vol_scale
    if trend_diff <= 0.0:
        # Ensure downtrend floor remains positive but scaled if vol is extreme
        weight = max(floor_weight * 0.5, min(per_asset_cap, weight))

    # Mean-reversion guard: if current close is stretched well above slow EMA, trim target
    last_close = float(closes[-1])
    stretch = (last_close - slow_ema) / slow_ema
    if stretch > stretch_threshold:
        excess = stretch - stretch_threshold
        trim = max(0.25, stretch_trim_factor * (1.0 - min(0.8, excess / stretch_threshold)))
        weight *= trim

    return max(0.0, min(per_asset_cap, weight))


def compute_target_weights(
    closes_by_symbol: Mapping[str, Sequence[float]],
    total_cap: float = TOTAL_EXPOSURE_CAP,
    per_asset_cap: float = PER_ASSET_CAP,
    floor_weight: float = FLOOR_WEIGHT,
    stretch_threshold: float = STRETCH_THRESHOLD,
    ref_vol: float = REF_VOL_5M,
) -> dict[str, float]:
    """Compute portfolio target weights across symbols respecting per-asset and total caps."""
    raw: dict[str, float] = {}
    for sym, closes in closes_by_symbol.items():
        w = compute_asset_raw_weight(
            closes,
            floor_weight=floor_weight,
            per_asset_cap=per_asset_cap,
            stretch_threshold=stretch_threshold,
            ref_vol=ref_vol,
        )
        raw[sym] = min(per_asset_cap, max(0.0, w))

    total_raw = sum(raw.values())
    if total_raw > total_cap and total_raw > 0.0:
        scale = total_cap / total_raw
        return {sym: w * scale for sym, w in raw.items()}
    return raw


def check_drawdown_breaker(
    equity: float,
    peak_equity: float,
    max_drawdown_pct: float = DRAWDOWN_BREAKER_PCT,
) -> tuple[bool, float]:
    """Return (breaker_triggered, updated_peak_equity).

    Triggers when equity falls >= max_drawdown_pct (1.5%) below peak_equity.
    """
    updated_peak = max(float(peak_equity), float(equity))
    if updated_peak <= 0.0:
        return False, updated_peak
    drawdown = (updated_peak - float(equity)) / updated_peak
    return drawdown >= max_drawdown_pct - 1e-12, updated_peak


def is_past_flatten_deadline(
    now_utc: datetime,
    deadline_utc: datetime = FLATTEN_DEADLINE_UTC,
) -> bool:
    """Return True if now_utc is at or after the flatten deadline (2026-12-23T11:30Z)."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)
    return now_utc >= deadline_utc


def evaluate_stop_or_tp(
    qty: float,
    mark_price: float,
    avg_entry_price: float,
    tp_taken: bool = False,
    stop_loss_pct: float = STOP_LOSS_PCT,
    take_profit_pct: float = TAKE_PROFIT_PCT,
    min_notional: float = MIN_ORDER_NOTIONAL,
) -> tuple[str | None, float, bool]:
    """Check per-asset stop-loss (-2.5%) and take-profit (+3% halve position).

    Returns (action, sell_qty, new_tp_taken) where action is "stop_loss", "take_profit", or None.
    """
    if qty <= 0.0 or mark_price <= 0.0 or avg_entry_price <= 0.0:
        return None, 0.0, tp_taken

    pnl_pct = (mark_price - avg_entry_price) / avg_entry_price
    pos_notional = qty * mark_price

    if pnl_pct <= stop_loss_pct:
        if pos_notional < min_notional:
            return None, 0.0, tp_taken
        return "stop_loss", qty, False

    if pnl_pct >= take_profit_pct and not tp_taken:
        half_qty = qty * 0.5
        if half_qty * mark_price >= min_notional:
            return "take_profit", half_qty, True
        elif pos_notional >= min_notional:
            return "take_profit", qty, True

    return None, 0.0, tp_taken


def compute_slice_order(
    symbol: str,
    equity: float,
    current_qty: float,
    mark_price: float,
    target_weight: float,
    max_slice_weight: float = MAX_SLICE_WEIGHT,
    min_notional: float = MIN_ORDER_NOTIONAL,
) -> OrderDecision | None:
    """Compute a single sliced order moving at most max_slice_weight (0.1%) of equity toward target."""
    if equity <= 0.0 or mark_price <= 0.0:
        return None

    current_notional = max(0.0, current_qty) * mark_price
    target_notional = max(0.0, target_weight) * equity
    delta_notional = target_notional - current_notional
    max_slice_notional = max_slice_weight * equity

    if abs(delta_notional) < min_notional:
        return None

    slice_notional = min(abs(delta_notional), max_slice_notional)
    if slice_notional < min_notional:
        return None

    if delta_notional > 0.0:
        buy_qty = slice_notional / mark_price
        return OrderDecision(
            symbol=symbol,
            side="buy",
            notional=round(slice_notional, 2),
            qty=buy_qty,
            reason="slice_buy",
        )

    sell_notional = min(slice_notional, current_notional)
    if sell_notional < min_notional:
        return None
    sell_qty = min(current_qty, sell_notional / mark_price)
    if sell_qty <= 0.0:
        return None
    return OrderDecision(
        symbol=symbol,
        side="sell",
        notional=round(sell_qty * mark_price, 2),
        qty=sell_qty,
        reason="slice_sell",
    )


def plan_cycle_orders(
    now_utc: datetime,
    equity: float,
    peak_equity: float,
    positions: Mapping[str, tuple[float, float]],  # symbol -> (qty, mark_price)
    closes_by_symbol: Mapping[str, Sequence[float]],
    entry_prices: Mapping[str, float],
    tp_taken_by_symbol: Mapping[str, bool] | None = None,
    breaker_latched: bool = False,
    min_notional: float = MIN_ORDER_NOTIONAL,
) -> tuple[list[OrderDecision], bool, float]:
    """Plan all orders for one 60-second cycle.

    Returns (decisions, breaker_active, updated_peak_equity).
    """
    tp_flags = dict(tp_taken_by_symbol or {})
    triggered, updated_peak = check_drawdown_breaker(equity, peak_equity)
    breaker_active = bool(breaker_latched or triggered)
    past_deadline = is_past_flatten_deadline(now_utc)

    decisions: list[OrderDecision] = []

    if past_deadline or breaker_active:
        reason = "flatten_deadline" if past_deadline else "drawdown_breaker"
        for sym in SYMBOLS:
            qty, mark_price = positions.get(sym, (0.0, 0.0))
            if mark_price <= 0.0 and sym in closes_by_symbol and closes_by_symbol[sym]:
                mark_price = float(closes_by_symbol[sym][-1])
            notional = qty * mark_price
            if qty > 0.0 and notional >= min_notional:
                decisions.append(
                    OrderDecision(
                        symbol=sym,
                        side="sell",
                        notional=round(notional, 2),
                        qty=qty,
                        reason=reason,
                        new_tp_taken=False,
                    )
                )
        return decisions, breaker_active, updated_peak

    target_weights = compute_target_weights(closes_by_symbol)

    for sym in SYMBOLS:
        qty, mark_price = positions.get(sym, (0.0, 0.0))
        if mark_price <= 0.0 and sym in closes_by_symbol and closes_by_symbol[sym]:
            mark_price = float(closes_by_symbol[sym][-1])
        if mark_price <= 0.0:
            continue

        avg_entry = float(entry_prices.get(sym, 0.0))
        tp_done = bool(tp_flags.get(sym, False))

        action, sell_qty, new_tp = evaluate_stop_or_tp(
            qty=qty,
            mark_price=mark_price,
            avg_entry_price=avg_entry,
            tp_taken=tp_done,
            min_notional=min_notional,
        )
        if action is not None and sell_qty > 0.0:
            decisions.append(
                OrderDecision(
                    symbol=sym,
                    side="sell",
                    notional=round(sell_qty * mark_price, 2),
                    qty=sell_qty,
                    reason=action,
                    new_tp_taken=new_tp,
                )
            )
            continue

        target_w = target_weights.get(sym, 0.0)
        slice_order = compute_slice_order(
            symbol=sym,
            equity=equity,
            current_qty=qty,
            mark_price=mark_price,
            target_weight=target_w,
            min_notional=min_notional,
        )
        if slice_order is not None:
            decisions.append(slice_order)

    return decisions, breaker_active, updated_peak
