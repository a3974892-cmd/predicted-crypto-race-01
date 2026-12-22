#!/usr/bin/env python3
"""Live trading bot for predicted-crypto-race-01 (runs OUTSIDE sandbox).

Trades a deliberately low-variance, long-only spot strategy on
predicted.gg (see strategy.py for why: MPPM gamma=10 punishes variance
far more than it rewards return). Standard library only.

Safety defaults:
  * Dry-run unless LIVE=1 is set. Dry-run still fetches real prices and
    (when a key is present) real account/position state, and logs the
    exact orders it would place.
  * Every race order is tagged client_order_id=mf1.<commit8>.<n> with a
    sequence number persisted to the state file BEFORE the order is
    sent, so a crash can never reuse a tag.
  * Per-order error isolation: one refused/failed order is logged and
    skipped, never aborting the remaining orders in the cycle. A
    volume_cap refusal is retried once at 90% of the venue's max_qty
    (new tag), then likewise logged and skipped if still refused.
  * Portfolio drawdown circuit breaker flattens and halts buying.
  * Optional RACE_END_ISO: flatten everything shortly before the end.

Environment:
  CT_API_KEY          predicted.gg API key (Bearer). Never committed.
  PREDICTED_API_URL   API base (default https://api.predicted.gg);
                      CT_API_URL accepted as an alias.
  LIVE=1              actually place orders (default: dry-run).
  BOT_COMMIT8         8-hex commit prefix for order tags; defaults to
                      `git rev-parse HEAD` in the repo, else 00000000.
  BOT_STATE_FILE      state path (default ~/.predicted-race-state.json).
  SYMBOLS             comma list, default BTC-USD,ETH-USD,SOL-USD.
  POLL_SECONDS        loop interval, default 600.
  RACE_END_ISO        e.g. 2026-12-24T12:00:00Z; flatten 30m before.
  FLATTEN=1           sell everything and exit.

Usage: python3 python/bot.py [--once] [--dry-run] [--flatten]
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import strategy

API_BASE = (os.environ.get("PREDICTED_API_URL")
            or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
COINBASE = "https://api.exchange.coinbase.com/products/{}/ticker"
# Cloudflare in front of api.predicted.gg rejects the default
# python-urllib User-Agent with HTTP 403 / error 1010; an explicit
# UA (verified live: 401 unauthenticated instead of 403) passes.
USER_AGENT = "predicted-crypto-race-01/1.0"
ACCEPT = "application/json"
DEFAULT_SYMBOLS = "BTC-USD,ETH-USD,SOL-USD"
HISTORY_CAP = 240          # price samples kept per symbol
FLATTEN_BEFORE_END = timedelta(minutes=30)
COOLDOWN_SECONDS = 2 * 3600  # after a stop-loss, sit out that symbol


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("[{}] {}".format(stamp, message), flush=True)


# ---------------------------------------------------------------- HTTP
class HttpError(RuntimeError):
    """HTTP failure carrying status + parsed body for refusal parsing."""

    def __init__(self, message, status=None, body_text="", body=None):
        super().__init__(message)
        self.status = status
        self.body_text = body_text
        self.body = body


def _find_max_qty(node):
    """Recursively find a max_qty/maxQty value in a parsed error body."""
    if isinstance(node, dict):
        for key in ("max_qty", "maxQty"):
            if key in node:
                try:
                    return float(node[key])
                except (TypeError, ValueError):
                    return None
        for value in node.values():
            found = _find_max_qty(value)
            if found is not None:
                return found
    elif isinstance(node, (list, tuple)):
        for value in node:
            found = _find_max_qty(value)
            if found is not None:
                return found
    return None


def parse_volume_cap(error):
    """Return details.max_qty if `error` is a volume_cap refusal.

    Accepts an HttpError, a parsed body dict, or any exception whose
    message embeds the refusal body (older RuntimeError shape). The
    venue answers HTTP 422 order_refused with a volume_cap reason and
    the largest quantity it would accept; returns None for anything
    else (other refusals, missing/non-positive max_qty).
    """
    body = getattr(error, "body", None)
    if isinstance(error, dict):
        body = error
    text = getattr(error, "body_text", "") or str(error)
    combined = text
    if body is not None:
        combined += " " + json.dumps(body)
    if "volume_cap" not in combined:
        return None
    max_qty = _find_max_qty(body)
    if max_qty is None:
        match = re.search(
            r'"?max_qty"?\s*[:=]\s*"?([0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?)',
            combined)
        if match:
            try:
                max_qty = float(match.group(1))
            except ValueError:
                max_qty = None
    if max_qty is None or not math.isfinite(max_qty) or max_qty <= 0:
        return None
    return max_qty


def build_request(method, url, api_key=None, payload=None):
    """Request with explicit UA/Accept (see USER_AGENT note above).

    Used for every call: predicted.gg account/positions/orders and
    the Coinbase public price fetch alike.
    """
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", ACCEPT)
    request.add_header("User-Agent", USER_AGENT)
    if api_key:
        request.add_header("Authorization", "Bearer " + api_key)
    return request


def http_json(method, url, api_key=None, payload=None, retries=3):
    """JSON request with backoff. POSTs retry with the SAME payload, so
    the client_order_id is identical and the venue can dedupe."""
    last_error = None
    for attempt in range(retries):
        request = build_request(method, url, api_key, payload)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:2000]
            try:
                parsed = json.loads(detail)
            except ValueError:
                parsed = None
            last_error = HttpError(
                "{} {} -> HTTP {}: {}".format(method, url, error.code, detail),
                status=error.code, body_text=detail, body=parsed)
            if error.code < 500 and error.code != 429:
                raise last_error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            last_error = RuntimeError(
                "{} {} failed: {}".format(method, url, error))
        if attempt < retries - 1:
            time.sleep(2 ** attempt * 2)
    raise last_error


def fetch_price(symbol):
    """Spot price from Coinbase public ticker (predicted serves none)."""
    data = http_json("GET", COINBASE.format(symbol))
    return float(data["price"])


# ---------------------------------------------------------------- state
def state_path():
    return Path(os.environ.get(
        "BOT_STATE_FILE",
        str(Path.home() / ".predicted-race-state.json")))


def load_state():
    path = state_path()
    if path.is_file():
        try:
            return json.loads(path.read_text())
        except (ValueError, OSError):
            log("state file unreadable, starting fresh: {}".format(path))
    return {"seq": 0, "history": {}, "entries": {}, "cooldowns": {},
            "peak_equity": None, "halted": False, "orders_placed": 0}


def save_state(state):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


def commit8():
    value = os.environ.get("BOT_COMMIT8", "").strip().lower()
    if len(value) == 8 and all(c in "0123456789abcdef" for c in value):
        return value
    try:
        repo = Path(__file__).resolve().parent.parent
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10)
        head = out.stdout.strip().lower()
        if out.returncode == 0 and len(head) >= 8:
            return head[:8]
    except (OSError, subprocess.SubprocessError):
        pass
    return "00000000"


def next_tag(state):
    """Allocate the next mf1.<commit8>.<n> tag and persist it first."""
    state["seq"] = int(state.get("seq", 0)) + 1
    save_state(state)
    return "mf1.{}.{}".format(commit8(), state["seq"])


# ---------------------------------------------------------------- account
def parse_equity(account):
    """Best-effort equity extraction across plausible field names."""
    if not isinstance(account, dict):
        return None
    for key in ("equity", "total_equity", "account_value", "balance",
                "cash", "buying_power", "available_cash"):
        value = account.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
        if isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                continue
            if number > 0:
                return number
    nested = account.get("account")
    if isinstance(nested, dict):
        return parse_equity(nested)
    return None


def fetch_positions(api_key):
    """Return {symbol: {qty, mark_price, value}} for crypto holdings."""
    data = http_json("GET", API_BASE + "/v1/positions", api_key)
    items = data.get("items", []) if isinstance(data, dict) else []
    positions = {}
    for item in items:
        try:
            qty = float(item.get("qty", 0))
            mark = float(item.get("mark_price", 0))
        except (TypeError, ValueError):
            continue
        if qty != 0:
            positions[item.get("symbol")] = {
                "qty": qty, "mark_price": mark, "value": qty * mark}
    return positions


def _send_order(state, api_key, symbol, side, notional=None, qty=None,
                reason="", live=False):
    """One order attempt with a fresh persisted tag; raises on failure."""
    tag = next_tag(state)
    payload = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if qty is not None:
        payload["qty"] = "{:.8f}".format(qty).rstrip("0").rstrip(".")
    else:
        payload["notional"] = "{:.2f}".format(notional)
    size = payload.get("qty") or ("$" + payload["notional"])
    if not live:
        log("DRY-RUN {} {} {} tag={} ({})".format(side, size, symbol, tag,
                                                  reason))
        return {"dry_run": True, "client_order_id": tag}
    result = http_json("POST", API_BASE + "/v1/orders", api_key, payload)
    state["orders_placed"] = int(state.get("orders_placed", 0)) + 1
    save_state(state)
    log("ORDER {} {} {} tag={} ({}) -> {}".format(
        side, size, symbol, tag, reason,
        json.dumps(result.get("order", result))[:200]))
    return result


def place_order(state, api_key, symbol, side, notional=None, qty=None,
                reason="", live=False, price=None):
    """Place one order with per-order error isolation.

    Returns the venue result (or a dry-run marker) on success and None
    on any refusal/failure, logging and continuing instead of raising,
    so one bad order never aborts the rest of the cycle. A volume_cap
    refusal (HTTP 422 order_refused with details.max_qty) is retried
    exactly once, shrunk to 90% of max_qty * price as a notional order
    under a NEW persisted mf1.<commit8>.<n> tag; if that is refused
    too, it is logged and skipped like any other failure.
    """
    try:
        return _send_order(state, api_key, symbol, side,
                           notional=notional, qty=qty, reason=reason,
                           live=live)
    except Exception as error:
        max_qty = parse_volume_cap(error) if live else None
        if max_qty is not None and price and price > 0:
            # Floor to cents so rounding can never push back over cap.
            shrunk = math.floor(0.9 * max_qty * price * 100.0) / 100.0
            original = notional if notional is not None else (
                qty * price if qty is not None else None)
            if shrunk > 0 and (original is None or shrunk < original):
                log("VOLUME_CAP {} {}: max_qty={} price={:.2f}; retrying "
                    "once at ${:.2f} (90% of cap)".format(
                        side, symbol, max_qty, price, shrunk))
                try:
                    return _send_order(
                        state, api_key, symbol, side, notional=shrunk,
                        qty=None,
                        reason=(reason + "; volume-cap shrink retry")
                        .strip("; "),
                        live=live)
                except Exception as retry_error:
                    log("ORDER FAILED {} {} after volume-cap shrink "
                        "retry, continuing: {}".format(
                            side, symbol, retry_error))
                    return None
            log("VOLUME_CAP {} {}: max_qty={} but shrunk ${:.2f} is not "
                "below the original order; not retrying".format(
                    side, symbol, max_qty, shrunk))
        log("ORDER FAILED {} {} ({}), continuing: {}".format(
            side, symbol, reason, error))
        return None


def flatten_all(state, api_key, positions, live, reason):
    for symbol, pos in sorted(positions.items()):
        if pos["qty"] > 0:
            try:
                placed = place_order(
                    state, api_key, symbol, "sell", qty=pos["qty"],
                    reason=reason, live=live,
                    price=pos.get("mark_price") or None)
            except Exception as error:  # isolation: keep flattening rest
                log("flatten {} failed, continuing: {}".format(symbol,
                                                               error))
                placed = None
            if placed is not None:
                state.get("entries", {}).pop(symbol, None)
    save_state(state)


# ---------------------------------------------------------------- cycle
def run_cycle(state, api_key, symbols, live):
    now = time.time()

    prices = {}
    for symbol in symbols:
        try:
            prices[symbol] = fetch_price(symbol)
        except Exception as error:  # keep trading the symbols we have
            log("price fetch failed for {}: {}".format(symbol, error))
    if not prices:
        log("no prices available, skipping cycle")
        return
    history = state.setdefault("history", {})
    for symbol, price in prices.items():
        series = history.setdefault(symbol, [])
        series.append(price)
        del series[:-HISTORY_CAP]

    equity = None
    positions = {}
    if api_key:
        account = http_json("GET", API_BASE + "/v1/account", api_key)
        equity = parse_equity(account)
        positions = fetch_positions(api_key)
    if equity is None:
        # Dry-run without a key/account: assume a notional bankroll so
        # the sizing logic still demonstrates itself honestly.
        equity = float(os.environ.get("ASSUMED_EQUITY", "1000"))
        log("no account equity available; assuming ${:.2f}".format(equity))

    peak = state.get("peak_equity")
    if peak is None or equity > peak:
        state["peak_equity"] = peak = equity

    # Flatten near race end, whatever the signals say.
    race_end = os.environ.get("RACE_END_ISO", "").strip()
    if race_end:
        try:
            end = datetime.fromisoformat(race_end.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) >= end - FLATTEN_BEFORE_END:
                log("within 30m of race end: flattening")
                flatten_all(state, api_key, positions, live, "race end")
                save_state(state)
                return
        except ValueError:
            log("ignoring unparseable RACE_END_ISO={!r}".format(race_end))

    # Portfolio circuit breaker: protect the drawdown tiebreak.
    if strategy.circuit_breaker(equity, peak):
        if not state.get("halted"):
            log("CIRCUIT BREAKER: equity {:.2f} vs peak {:.2f}; "
                "flattening and halting buys".format(equity, peak))
            flatten_all(state, api_key, positions, live, "circuit breaker")
            state["halted"] = True
        save_state(state)
        return

    current_values = {s: p["value"] for s, p in positions.items()}
    entries = state.setdefault("entries", {})
    cooldowns = state.setdefault("cooldowns", {})

    # Per-position exits before any new buying. Each exit is isolated:
    # a refusal is logged and the remaining exits/orders still run.
    exited = set()
    for symbol, pos in sorted(positions.items()):
        mark = prices.get(symbol) or pos["mark_price"]
        action = strategy.position_exit(entries.get(symbol), mark)
        if action == "stop" and pos["qty"] > 0:
            try:
                placed = place_order(
                    state, api_key, symbol, "sell", qty=pos["qty"],
                    reason="stop-loss", live=live, price=mark or None)
            except Exception as error:
                log("stop-loss {} failed, continuing: {}".format(symbol,
                                                                 error))
                placed = None
            # Even if the sell was refused, do not buy more this cycle.
            cooldowns[symbol] = now + COOLDOWN_SECONDS
            exited.add(symbol)
            if placed is not None:
                entries.pop(symbol, None)
                current_values[symbol] = 0.0
        elif action == "take_profit" and pos["qty"] > 0:
            try:
                placed = place_order(
                    state, api_key, symbol, "sell", qty=pos["qty"] / 2.0,
                    reason="take-profit trim", live=live,
                    price=mark or None)
            except Exception as error:
                log("take-profit {} failed, continuing: {}".format(
                    symbol, error))
                placed = None
            if placed is not None:
                current_values[symbol] = pos["value"] / 2.0

    signals = []
    for symbol in symbols:
        if symbol not in prices or symbol in exited:
            continue
        signal = strategy.signal_for(symbol, history[symbol])
        if cooldowns.get(symbol, 0) > now:
            signal.target_fraction = 0.0
            signal.reason += "; stop-loss cooldown"
        signals.append(signal)
        log("{} price={:.2f} trend={:+.4f} stretch={:+.2f} "
            "volx={:.2f} target={:.1%} ({})".format(
                symbol, signal.price, signal.trend, signal.stretch,
                signal.vol_multiplier, signal.target_fraction,
                signal.reason))
    strategy.cap_gross(signals)

    for order in strategy.plan_orders(signals, equity, current_values):
        qty = None
        if order.side == "sell" and order.symbol in positions:
            mark = prices.get(order.symbol) or \
                positions[order.symbol]["mark_price"]
            if mark > 0:
                qty = min(positions[order.symbol]["qty"],
                          order.notional / mark)
        try:
            placed = place_order(
                state, api_key, order.symbol, order.side,
                notional=None if qty else order.notional, qty=qty,
                reason=order.reason, live=live,
                price=prices.get(order.symbol))
        except Exception as error:  # isolation: remaining orders run
            log("order {} {} failed, continuing: {}".format(
                order.side, order.symbol, error))
            placed = None
        if placed is not None and order.side == "buy":
            # Track a simple entry anchor for stop/take-profit checks;
            # refresh toward the latest buy price. Only on success: a
            # refused buy must not anchor exits for a position we
            # do not hold.
            entries[order.symbol] = prices[order.symbol]
    save_state(state)
    log("cycle done: equity={:.2f} peak={:.2f} orders_placed={} "
        "mode={}".format(equity, peak, state.get("orders_placed", 0),
                         "LIVE" if live else "dry-run"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="force dry-run even if LIVE=1")
    parser.add_argument("--flatten", action="store_true",
                        help="sell all positions and exit")
    args = parser.parse_args(argv)

    live = os.environ.get("LIVE") == "1" and not args.dry_run
    api_key = os.environ.get("CT_API_KEY", "").strip() or None
    symbols = [s.strip() for s in
               os.environ.get("SYMBOLS", DEFAULT_SYMBOLS).split(",")
               if s.strip()]
    state = load_state()

    if live and not api_key:
        log("LIVE=1 but CT_API_KEY is not set; refusing to trade")
        return 2
    log("starting: mode={} symbols={} api={} tag-prefix=mf1.{}.".format(
        "LIVE" if live else "dry-run", ",".join(symbols), API_BASE,
        commit8()))

    if args.flatten or os.environ.get("FLATTEN") == "1":
        if not api_key:
            log("flatten needs CT_API_KEY")
            return 2
        flatten_all(state, api_key, fetch_positions(api_key), live,
                    "manual flatten")
        return 0

    poll = max(60, int(os.environ.get("POLL_SECONDS", "600")))
    while True:
        try:
            run_cycle(state, api_key, symbols, live)
        except Exception as error:
            log("cycle error (will retry next poll): {}".format(error))
        if args.once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
