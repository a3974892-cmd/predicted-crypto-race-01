"""Stdlib unit tests: signal, sizing, nonce, tagging, risk exits.

Run: python3 -m unittest discover -s tests -v
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import bind
import bot
import strategy


def rising(n=60, start=100.0, step=0.001):
    return [start * (1 + step) ** i for i in range(n)]


def falling(n=60, start=100.0, step=0.001):
    return [start * (1 - step) ** i for i in range(n)]


class SignalTests(unittest.TestCase):
    def test_uptrend_gets_more_than_downtrend(self):
        up = strategy.signal_for("BTC-USD", rising())
        down = strategy.signal_for("BTC-USD", falling())
        self.assertGreater(up.target_fraction, down.target_fraction)
        self.assertGreaterEqual(down.target_fraction, 0.0)

    def test_weight_never_exceeds_per_asset_cap(self):
        for series in (rising(step=0.01), falling(step=0.01),
                       [100.0] * 60, [100.0, 101.0]):
            signal = strategy.signal_for("ETH-USD", series)
            self.assertLessEqual(signal.target_fraction,
                                 strategy.MAX_PER_ASSET_FRACTION)
            self.assertGreaterEqual(signal.target_fraction, 0.0)

    def test_stretched_price_is_not_chased(self):
        calm = rising(step=0.0005)
        spiked = calm[:-1] + [calm[-1] * 1.08]
        self.assertLess(
            strategy.signal_for("SOL-USD", spiked).target_fraction,
            strategy.signal_for("SOL-USD", calm).target_fraction)

    def test_high_volatility_shrinks_size(self):
        calm = [100.0 + (0.01 if i % 2 else -0.01) for i in range(60)]
        wild = [100.0 + (3.0 if i % 2 else -3.0) for i in range(60)]
        self.assertLess(strategy.vol_scale(wild),
                        strategy.vol_scale(calm))
        self.assertEqual(strategy.vol_scale([100.0, 101.0]), 0.5)

    def test_gross_cap_scales_down(self):
        signals = [strategy.signal_for(s, rising(step=0.005))
                   for s in ("BTC-USD", "ETH-USD", "SOL-USD")]
        strategy.cap_gross(signals)
        self.assertLessEqual(
            sum(s.target_fraction for s in signals),
            strategy.MAX_GROSS_FRACTION + 1e-9)


class SizingTests(unittest.TestCase):
    def test_orders_are_sliced_and_long_only(self):
        signal = strategy.signal_for("BTC-USD", rising())
        signal.target_fraction = strategy.MAX_PER_ASSET_FRACTION
        orders = strategy.plan_orders([signal], 10000.0, {})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].side, "buy")
        self.assertLessEqual(orders[0].notional,
                             strategy.MAX_SLICE_FRACTION * 10000.0)

    def test_small_target_stages_into_at_least_three_slices(self):
        # 2.2%-of-equity target at a 1% slice cap needs >=3 polls/fills,
        # helping reach the race's >=10 window-fill requirement.
        self.assertEqual(strategy.MAX_SLICE_FRACTION, 0.01)
        self.assertEqual(strategy.MIN_TRADE_FRACTION, 0.002)
        signal = strategy.signal_for("BTC-USD", rising())
        signal.target_fraction = 0.022
        equity = 10000.0
        held = 0.0
        slices = []
        for _ in range(10):
            orders = strategy.plan_orders(
                [signal], equity, {"BTC-USD": held})
            if not orders:
                break
            self.assertEqual(orders[0].side, "buy")
            self.assertLessEqual(
                orders[0].notional,
                strategy.MAX_SLICE_FRACTION * equity)
            slices.append(orders[0].notional)
            held += orders[0].notional
        self.assertGreaterEqual(len(slices), 3)
        self.assertAlmostEqual(held, 0.022 * equity)

    def test_dust_rebalance_skipped(self):
        signal = strategy.signal_for("BTC-USD", rising())
        signal.target_fraction = 0.05
        orders = strategy.plan_orders([signal], 1000.0,
                                      {"BTC-USD": 49.0})
        self.assertEqual(orders, [])

    def test_sell_never_exceeds_holdings(self):
        signal = strategy.signal_for("BTC-USD", falling())
        signal.target_fraction = 0.0
        orders = strategy.plan_orders([signal], 1000.0,
                                      {"BTC-USD": 30.0})
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].side, "sell")
        self.assertLessEqual(orders[0].notional, 30.0)

    def test_zero_equity_no_orders(self):
        signal = strategy.signal_for("BTC-USD", rising())
        self.assertEqual(strategy.plan_orders([signal], 0.0, {}), [])


class RiskTests(unittest.TestCase):
    def test_stop_and_take_profit(self):
        self.assertEqual(strategy.position_exit(100.0, 97.0), "stop")
        self.assertEqual(strategy.position_exit(100.0, 104.0),
                         "take_profit")
        self.assertIsNone(strategy.position_exit(100.0, 100.5))
        self.assertIsNone(strategy.position_exit(None, 100.0))

    def test_circuit_breaker(self):
        self.assertTrue(strategy.circuit_breaker(984.0, 1000.0))
        self.assertFalse(strategy.circuit_breaker(995.0, 1000.0))
        self.assertFalse(strategy.circuit_breaker(1000.0, None))


class BindTests(unittest.TestCase):
    def test_nonce_format_and_determinism(self):
        nonce = bind.bind_nonce("predicted-crypto-race-01", "acct", "agent")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(nonce, bind.bind_nonce(
            "predicted-crypto-race-01", "acct", "agent"))
        self.assertNotEqual(nonce, bind.bind_nonce(
            "predicted-crypto-race-01", "acct", "other"))


class HttpHeaderTests(unittest.TestCase):
    """Cloudflare 403/1010 regression: every urllib request must carry
    an explicit User-Agent (never python-urllib's default) + Accept."""

    def assert_headers(self, request):
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers.get("user-agent"),
                         "predicted-crypto-race-01/1.0")
        self.assertNotIn("python-urllib", headers["user-agent"])
        self.assertEqual(headers.get("accept"), "application/json")

    def test_bot_requests_carry_headers(self):
        # predicted.gg call with key, and Coinbase price fetch without.
        self.assert_headers(bot.build_request(
            "GET", "https://api.predicted.gg/v1/account", "secret"))
        self.assert_headers(bot.build_request(
            "GET", bot.COINBASE.format("BTC-USD")))
        self.assert_headers(bot.build_request(
            "POST", "https://api.predicted.gg/v1/orders", "secret",
            {"symbol": "BTC-USD"}))

    def test_bind_request_carries_headers(self):
        self.assert_headers(bind.build_request(
            "https://api.predicted.gg", {"symbol": "BTC-USD"}, "secret"))


class TaggingTests(unittest.TestCase):
    def test_tags_increment_and_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["BOT_STATE_FILE"] = str(Path(tmp) / "state.json")
            os.environ["BOT_COMMIT8"] = "deadbeef"
            try:
                state = bot.load_state()
                first = bot.next_tag(state)
                second = bot.next_tag(bot.load_state())
            finally:
                del os.environ["BOT_STATE_FILE"]
                del os.environ["BOT_COMMIT8"]
        self.assertEqual(first, "mf1.deadbeef.1")
        self.assertEqual(second, "mf1.deadbeef.2")
        self.assertTrue(re.fullmatch(r"mf1\.[0-9a-f]{8}\.\d+", second))


if __name__ == "__main__":
    unittest.main()
