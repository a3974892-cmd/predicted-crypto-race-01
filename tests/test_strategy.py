"""Stdlib unit tests: signal, sizing, nonce, tagging, risk exits.

Run: python3 -m unittest discover -s tests -v
"""

import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        # 2.2%-of-equity target at a 0.5% slice cap needs >=5
        # polls/fills, helping reach the race's >=10 window-fill
        # requirement while staying under venue volume caps.
        self.assertEqual(strategy.MAX_SLICE_FRACTION, 0.005)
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
        self.assertGreaterEqual(len(slices), 5)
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


def volume_cap_error(max_qty=0.4914941):
    """The live refusal shape: HTTP 422 order_refused / volume_cap."""
    body = {"error": "order_refused",
            "details": {"reason": "volume_cap", "max_qty": max_qty}}
    return bot.HttpError(
        "POST https://api.predicted.gg/v1/orders -> HTTP 422: "
        + json.dumps(body),
        status=422, body_text=json.dumps(body), body=body)


class VolumeCapTests(unittest.TestCase):
    """Mocked-http tests: no network, no key. Regression for the live
    run where an ETH volume_cap refusal aborted the whole cycle and
    SOL was never attempted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            "BOT_STATE_FILE": str(Path(self.tmp.name) / "state.json"),
            "BOT_COMMIT8": "deadbeef",
        })
        self.env.start()
        os.environ.pop("RACE_END_ISO", None)
        self.state = bot.load_state()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_parse_volume_cap_shapes(self):
        self.assertEqual(bot.parse_volume_cap(volume_cap_error()),
                         0.4914941)
        # Parsed body dict and legacy message-embedded body both parse.
        self.assertEqual(bot.parse_volume_cap(
            {"details": {"reason": "volume_cap", "max_qty": "0.25"}}),
            0.25)
        self.assertEqual(bot.parse_volume_cap(RuntimeError(
            'HTTP 422: {"reason": "volume_cap", "max_qty": 1.5}')), 1.5)
        # Other refusals / missing or bad max_qty do not.
        self.assertIsNone(bot.parse_volume_cap(bot.HttpError(
            "HTTP 422: insufficient_funds", status=422,
            body={"error": "order_refused",
                  "details": {"reason": "insufficient_funds",
                              "max_qty": 1.0}})))
        self.assertIsNone(bot.parse_volume_cap(volume_cap_error(0)))
        self.assertIsNone(bot.parse_volume_cap(RuntimeError("boom")))

    def test_shrink_retry_once_with_new_tag(self):
        calls = []

        def fake_http(method, url, api_key=None, payload=None, retries=3):
            calls.append(dict(payload))
            if len(calls) == 1:
                raise volume_cap_error()
            return {"order": {"status": "filled"}}

        price = 1465.0  # 0.4914941 ETH ~= $720 at the live refusal
        with mock.patch.object(bot, "http_json", fake_http):
            result = bot.place_order(
                self.state, "key", "ETH-USD", "buy", notional=1000.0,
                reason="test", live=True, price=price)
        self.assertIsNotNone(result)
        self.assertEqual(len(calls), 2)
        expected = math.floor(0.9 * 0.4914941 * price * 100.0) / 100.0
        self.assertEqual(calls[0]["notional"], "1000.00")
        self.assertEqual(calls[1]["notional"], "{:.2f}".format(expected))
        self.assertLess(float(calls[1]["notional"]), 0.4914941 * price)
        # Retry carries a NEW tag and the sequence was persisted.
        self.assertEqual(calls[0]["client_order_id"], "mf1.deadbeef.1")
        self.assertEqual(calls[1]["client_order_id"], "mf1.deadbeef.2")
        self.assertEqual(bot.load_state()["seq"], 2)
        self.assertEqual(self.state["orders_placed"], 1)

    def test_still_refused_after_shrink_logs_and_continues(self):
        calls = []

        def fake_http(method, url, api_key=None, payload=None, retries=3):
            calls.append(dict(payload))
            raise volume_cap_error()

        with mock.patch.object(bot, "http_json", fake_http):
            result = bot.place_order(
                self.state, "key", "ETH-USD", "buy", notional=1000.0,
                reason="test", live=True, price=1465.0)
        self.assertIsNone(result)          # no raise: cycle continues
        self.assertEqual(len(calls), 2)    # exactly one shrink retry
        self.assertEqual(self.state.get("orders_placed", 0), 0)

    def test_other_refusal_is_isolated_without_retry(self):
        calls = []

        def fake_http(method, url, api_key=None, payload=None, retries=3):
            calls.append(dict(payload))
            raise bot.HttpError("HTTP 422: insufficient_funds",
                                status=422, body_text="insufficient_funds")

        with mock.patch.object(bot, "http_json", fake_http):
            result = bot.place_order(
                self.state, "key", "ETH-USD", "buy", notional=1000.0,
                reason="test", live=True, price=1465.0)
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)

    def run_mocked_cycle(self, eth_always_refused=False):
        """BTC fills, ETH hits volume_cap, SOL must still be attempted."""
        prices = {"BTC-USD": 90000.0, "ETH-USD": 1465.0, "SOL-USD": 200.0}
        posts = []

        def fake_http(method, url, api_key=None, payload=None, retries=3):
            if url.endswith("/v1/account"):
                return {"equity": 200000.0}   # 0.5% slice = $1000
            if url.endswith("/v1/positions"):
                return {"items": []}
            posts.append(dict(payload))
            if payload["symbol"] == "ETH-USD" and (
                    eth_always_refused
                    or payload["notional"] == "1000.00"):
                raise volume_cap_error()
            return {"order": {"status": "filled"}}

        with mock.patch.object(bot, "http_json", fake_http), \
                mock.patch.object(bot, "fetch_price",
                                  lambda s: prices[s]):
            bot.run_cycle(self.state, "key",
                          ["BTC-USD", "ETH-USD", "SOL-USD"], live=True)
        return posts

    def test_cycle_isolation_eth_refusal_sol_still_attempted(self):
        posts = self.run_mocked_cycle()
        self.assertEqual([p["symbol"] for p in posts],
                         ["BTC-USD", "ETH-USD", "ETH-USD", "SOL-USD"])
        self.assertEqual([p["notional"] for p in posts],
                         ["1000.00", "1000.00", "648.03", "1000.00"])
        self.assertEqual([p["client_order_id"] for p in posts],
                         ["mf1.deadbeef.{}".format(n) for n in (1, 2, 3, 4)])
        self.assertEqual(self.state["orders_placed"], 3)
        self.assertEqual(set(self.state["entries"]),
                         {"BTC-USD", "ETH-USD", "SOL-USD"})

    def test_cycle_isolation_eth_retry_refused_sol_still_attempted(self):
        posts = self.run_mocked_cycle(eth_always_refused=True)
        self.assertEqual([p["symbol"] for p in posts],
                         ["BTC-USD", "ETH-USD", "ETH-USD", "SOL-USD"])
        self.assertEqual(self.state["orders_placed"], 2)
        # Refused ETH buy must not anchor an entry; SOL still bought.
        self.assertEqual(set(self.state["entries"]),
                         {"BTC-USD", "SOL-USD"})


if __name__ == "__main__":
    unittest.main()
