"""Unit tests for python/strategy.py and main.py receipt copy."""

from __future__ import annotations

from datetime import datetime, timezone
import io
from pathlib import Path
import socket
import tempfile
import unittest
import urllib.error

import main as entrypoint
from python.bot import PredictedClient, execute_order_with_retry, format_client_order_id
from python.strategy import (
    DRAWDOWN_BREAKER_PCT,
    FLATTEN_DEADLINE_UTC,
    FLOOR_WEIGHT,
    MAX_SLICE_WEIGHT,
    MIN_ORDER_NOTIONAL,
    OrderDecision,
    PER_ASSET_CAP,
    SYMBOLS,
    TOTAL_EXPOSURE_CAP,
    check_drawdown_breaker,
    compute_asset_raw_weight,
    compute_ema,
    compute_realized_vol,
    compute_slice_order,
    compute_target_weights,
    evaluate_stop_or_tp,
    is_past_flatten_deadline,
    plan_cycle_orders,
)


class TestStrategy(unittest.TestCase):
    def test_ema_and_realized_vol(self) -> None:
        closes = [100.0 + i * 0.5 for i in range(60)]
        fast = compute_ema(closes, 12)
        slow = compute_ema(closes, 48)
        self.assertGreater(fast, slow)
        vol = compute_realized_vol(closes)
        self.assertGreater(vol, 0.0)
        self.assertLess(vol, 0.01)

    def test_per_asset_and_total_exposure_caps(self) -> None:
        # Strong steady uptrend across all 3 symbols
        uptrend = [100.0 * (1.0015**i) for i in range(60)]
        closes_by_symbol = {sym: uptrend for sym in SYMBOLS}
        weights = compute_target_weights(closes_by_symbol)
        for sym, w in weights.items():
            self.assertLessEqual(w, PER_ASSET_CAP + 1e-9, f"{sym} exceeded per-asset cap")
            self.assertGreater(w, 0.0)
        self.assertLessEqual(sum(weights.values()), TOTAL_EXPOSURE_CAP + 1e-9)

    def test_downtrend_keeps_positive_floor_weight(self) -> None:
        self.assertAlmostEqual(FLOOR_WEIGHT, 0.04)
        self.assertAlmostEqual(PER_ASSET_CAP, 0.07)
        self.assertAlmostEqual(TOTAL_EXPOSURE_CAP, 0.15)
        downtrend = [100.0 * (0.999**i) for i in range(60)]
        w = compute_asset_raw_weight(downtrend)
        self.assertGreaterEqual(w, FLOOR_WEIGHT * 0.5)
        self.assertLessEqual(w, PER_ASSET_CAP)

        # Flat/downtrend with zero vol yields exact 4% floor per asset (12% total across 3 assets)
        flat = [100.0] * 60
        weights = compute_target_weights({sym: flat for sym in SYMBOLS})
        for sym, target_w in weights.items():
            self.assertAlmostEqual(target_w, 0.04, msg=f"{sym} floor weight should be 0.04")
        self.assertAlmostEqual(sum(weights.values()), 0.12)

    def test_mean_reversion_guard_trims_stretched_price(self) -> None:
        steady_up = [100.0 * (1.0008**i) for i in range(59)]
        normal_closes = steady_up + [steady_up[-1] * 1.0008]
        stretched_closes = steady_up + [steady_up[-1] * 1.04]  # +4% spike above trend

        w_normal = compute_asset_raw_weight(normal_closes)
        w_stretched = compute_asset_raw_weight(stretched_closes)
        self.assertLess(w_stretched, w_normal)

    def test_volatility_scaling_reduces_weight_in_high_vol(self) -> None:
        low_vol = [100.0 * (1.0008**i) for i in range(60)]
        high_vol = [
            100.0 * (1.0008**i) * (1.012 if i % 2 == 0 else 0.988)
            for i in range(60)
        ]
        # Ensure last few bars keep fast > slow EMA
        high_vol[-1] = high_vol[-2] * 1.005
        w_low = compute_asset_raw_weight(low_vol)
        w_high = compute_asset_raw_weight(high_vol)
        self.assertLess(w_high, w_low)

    def test_slice_sizing_caps_at_tenth_percent_and_skips_dust(self) -> None:
        equity = 100_000.0
        # Target 5% ($5,000), current 0 -> slice should be capped at 0.1% ($100)
        order = compute_slice_order(
            symbol="BTC-USD",
            equity=equity,
            current_qty=0.0,
            mark_price=50_000.0,
            target_weight=0.05,
        )
        self.assertIsNotNone(order)
        assert order is not None
        self.assertEqual(order.side, "buy")
        self.assertAlmostEqual(order.notional, equity * MAX_SLICE_WEIGHT)
        self.assertAlmostEqual(order.qty, 100.0 / 50_000.0)

        # Dust difference ($50 < $100 min notional) should be skipped
        dust_order = compute_slice_order(
            symbol="BTC-USD",
            equity=equity,
            current_qty=0.099,  # $4,950 notional vs $5,000 target -> $50 delta
            mark_price=50_000.0,
            target_weight=0.05,
        )
        self.assertIsNone(dust_order)
        self.assertGreaterEqual(MIN_ORDER_NOTIONAL, 100.0)

    def test_stop_loss_and_take_profit(self) -> None:
        # Stop-loss at -2.5%
        action, sell_qty, tp_flag = evaluate_stop_or_tp(
            qty=1.0,
            mark_price=974.0,  # -2.6% below 1000
            avg_entry_price=1000.0,
            tp_taken=False,
        )
        self.assertEqual(action, "stop_loss")
        self.assertAlmostEqual(sell_qty, 1.0)
        self.assertFalse(tp_flag)

        # Take-profit at +3.0%: halves position
        action_tp, sell_qty_tp, tp_flag_tp = evaluate_stop_or_tp(
            qty=1.0,
            mark_price=1035.0,  # +3.5% above 1000
            avg_entry_price=1000.0,
            tp_taken=False,
        )
        self.assertEqual(action_tp, "take_profit")
        self.assertAlmostEqual(sell_qty_tp, 0.5)
        self.assertTrue(tp_flag_tp)

        # Once tp_taken is True, does not repeatedly halve
        action_repeat, _, _ = evaluate_stop_or_tp(
            qty=0.5,
            mark_price=1040.0,
            avg_entry_price=1000.0,
            tp_taken=True,
        )
        self.assertIsNone(action_repeat)

    def test_drawdown_breaker(self) -> None:
        triggered_ok, peak_ok = check_drawdown_breaker(99_000.0, 100_000.0)
        self.assertFalse(triggered_ok)
        self.assertAlmostEqual(peak_ok, 100_000.0)

        # 1.6% drop >= 1.5% threshold
        triggered_bad, _ = check_drawdown_breaker(98_400.0, 100_000.0)
        self.assertTrue(triggered_bad)
        self.assertAlmostEqual(DRAWDOWN_BREAKER_PCT, 0.015)

        now = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
        decisions, breaker_active, _ = plan_cycle_orders(
            now_utc=now,
            equity=98_400.0,
            peak_equity=100_000.0,
            positions={"BTC-USD": (0.02, 50_000.0), "ETH-USD": (0.0, 3_000.0), "SOL-USD": (0.0, 150.0)},
            closes_by_symbol={"BTC-USD": [50_000.0] * 50},
            entry_prices={"BTC-USD": 50_000.0},
        )
        self.assertTrue(breaker_active)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].side, "sell")
        self.assertEqual(decisions[0].reason, "drawdown_breaker")
        self.assertAlmostEqual(decisions[0].qty, 0.02)

    def test_flatten_deadline(self) -> None:
        before = datetime(2026, 12, 23, 11, 29, 59, tzinfo=timezone.utc)
        at_deadline = datetime(2026, 12, 23, 11, 30, 0, tzinfo=timezone.utc)
        self.assertFalse(is_past_flatten_deadline(before))
        self.assertTrue(is_past_flatten_deadline(at_deadline))
        self.assertEqual(FLATTEN_DEADLINE_UTC, at_deadline)

        decisions, _, _ = plan_cycle_orders(
            now_utc=at_deadline,
            equity=100_500.0,
            peak_equity=100_500.0,
            positions={"BTC-USD": (0.01, 50_000.0), "ETH-USD": (0.2, 3_000.0), "SOL-USD": (0.0, 150.0)},
            closes_by_symbol={},
            entry_prices={"BTC-USD": 49_000.0, "ETH-USD": 2_950.0},
        )
        self.assertEqual(len(decisions), 2)
        for dec in decisions:
            self.assertEqual(dec.side, "sell")
            self.assertEqual(dec.reason, "flatten_deadline")

    def test_client_order_id_tag_format(self) -> None:
        tag = format_client_order_id("a1b2c3d4e5f6", 17)
        self.assertEqual(tag, "mf1.a1b2c3d4.17")

    def test_client_default_timeout_and_retry_semantics(self) -> None:
        client = PredictedClient("dummy-key")
        self.assertEqual(client.timeout, 60.0)

        dec = OrderDecision(
            symbol="BTC-USD",
            side="buy",
            notional=500.0,
            qty=0.01,
            reason="slice_buy",
        )

        # 1. Timeout on attempt 1 -> retries with SAME client_order_id and full notional
        calls_timeout: list[tuple[str, float | None]] = []

        class TimeoutThenOkClient(PredictedClient):
            def submit_order(
                self,
                client_order_id: str,
                symbol: str,
                side: str,
                notional: float | None = None,
                qty: float | None = None,
            ) -> dict[str, str]:
                calls_timeout.append((client_order_id, notional))
                if len(calls_timeout) == 1:
                    raise urllib.error.URLError(socket.timeout("read timed out"))
                return {"status": "accepted", "client_order_id": client_order_id}

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state = {"order_counter": 5}
            resp = execute_order_with_retry(
                TimeoutThenOkClient("k"), dec, "deadbeef", state, state_path
            )
            self.assertIsNotNone(resp)
            self.assertEqual(state["order_counter"], 6)
            self.assertEqual(
                calls_timeout,
                [("mf1.deadbeef.6", 500.0), ("mf1.deadbeef.6", 500.0)],
            )

        # 2. HTTP refusal on attempt 1 -> retries at half size with a NEW counter
        calls_refused: list[tuple[str, float | None]] = []

        class RefusedThenOkClient(PredictedClient):
            def submit_order(
                self,
                client_order_id: str,
                symbol: str,
                side: str,
                notional: float | None = None,
                qty: float | None = None,
            ) -> dict[str, str]:
                calls_refused.append((client_order_id, notional))
                if len(calls_refused) == 1:
                    raise urllib.error.HTTPError(
                        url="https://api.predicted.gg/v1/orders",
                        code=422,
                        msg="Unprocessable Entity",
                        hdrs=None,  # type: ignore[arg-type]
                        fp=io.BytesIO(b'{"error":"volume_cap"}'),
                    )
                return {"status": "accepted", "client_order_id": client_order_id}

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state = {"order_counter": 10}
            resp = execute_order_with_retry(
                RefusedThenOkClient("k"), dec, "deadbeef", state, state_path
            )
            self.assertIsNotNone(resp)
            self.assertEqual(state["order_counter"], 12)
            self.assertEqual(
                calls_refused,
                [("mf1.deadbeef.11", 500.0), ("mf1.deadbeef.12", 250.0)],
            )

    def test_main_copies_predicted_json_byte_identical(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        src = repo_root / "PREDICTED.json"
        with tempfile.TemporaryDirectory() as tmpdir:
            dst = entrypoint.copy_predicted_receipt(tmpdir)
            self.assertTrue(dst.is_file())
            self.assertEqual(src.read_bytes(), dst.read_bytes())


if __name__ == "__main__":
    unittest.main()
