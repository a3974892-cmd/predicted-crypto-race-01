#!/usr/bin/env python3
"""Live paper-trading loop, API client, Coinbase candle feed, and state persistence."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

from python.strategy import (
    OrderDecision,
    SYMBOLS,
    is_past_flatten_deadline,
    plan_cycle_orders,
)

PREDICTED_BASE_URL = "https://api.predicted.gg"
COINBASE_BASE_URL = "https://api.exchange.coinbase.com"
CYCLE_SECONDS = 300

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_FILE = REPO_ROOT.parent / "predicted-crypto-race-01-bot-state.json"


def log_info(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} {msg}", flush=True)


def resolve_commit8() -> str:
    env_val = os.environ.get("RACE_COMMIT8", "").strip()
    if env_val:
        return env_val[:8]
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=str(REPO_ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out:
            return out[:8]
    except Exception:
        pass
    return "00000000"


def format_client_order_id(commit8: str, counter: int) -> str:
    clean_commit = (commit8 or "00000000").strip()[:8]
    return f"mf1.{clean_commit}.{counter}"


def load_state(state_path: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "order_counter": 0,
        "peak_equity": 0.0,
        "breaker_latched": False,
        "entry_prices": {},
        "tp_taken": {},
    }
    if not state_path.is_file():
        return default_state
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_state
        default_state.update(raw)
        return default_state
    except Exception as exc:
        log_info(f"WARN failed to read state file {state_path}: {exc}")
        return default_state


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp_path.replace(state_path)


class PredictedClient:
    """HTTP client for predicted.gg paper trading API using stdlib urllib."""

    def __init__(
        self,
        api_key: str,
        base_url: str = PREDICTED_BASE_URL,
        timeout: float = 60.0,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "predicted-crypto-race-01/1.0",
        }
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = resp.read().decode("utf-8")
            return json.loads(payload) if payload else {}

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/v1/account")

    def get_positions(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/v1/positions")
        items = res.get("items", [])
        return items if isinstance(items, list) else []

    def submit_order(
        self,
        client_order_id: str,
        symbol: str,
        side: str,
        notional: float | None = None,
        qty: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if side == "buy":
            if notional is None:
                raise ValueError("buy order requires notional")
            body["notional"] = f"{notional:.2f}"
        elif side == "sell":
            if qty is None:
                raise ValueError("sell order requires qty")
            body["qty"] = f"{qty:.6f}".rstrip("0").rstrip(".") or "0"
        else:
            raise ValueError(f"unsupported side: {side}")
        return self._request("POST", "/v1/orders", body=body)


def fetch_coinbase_closes(
    symbol: str,
    granularity: int = 300,
    timeout: float = 10.0,
) -> list[float]:
    """Fetch 5m candles from public Coinbase API and return chronological closes (oldest first)."""
    url = f"{COINBASE_BASE_URL}/products/{symbol}/candles?granularity={granularity}"
    headers = {
        "Accept": "application/json",
        "User-Agent": "predicted-crypto-race-01/1.0",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not isinstance(rows, list):
        return []
    # Coinbase returns [[time, low, high, open, close, volume], ...] newest first
    valid_rows = [
        r for r in rows if isinstance(r, list) and len(r) >= 5 and r[4] is not None
    ]
    valid_rows.sort(key=lambda r: float(r[0]))
    return [float(r[4]) for r in valid_rows]


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if reason is not None and "timed out" in str(reason).lower():
            return True
    return "timed out" in str(exc).lower()


def execute_order_with_retry(
    client: PredictedClient,
    decision: OrderDecision,
    commit8: str,
    state: dict[str, Any],
    state_path: Path,
) -> dict[str, Any] | None:
    """Place an order, isolating errors.

    - On a timeout (not an HTTP refusal), retry once with the SAME client_order_id
      and same size (idempotent) so a late-accepted order is not duplicated and
      the tag counter is not burned.
    - On an HTTP refusal or rejected status, retry once at half size with a new counter.
    """
    scale = 1.0
    need_new_counter = True
    coid = ""

    for attempt in (1, 2):
        notional = round(decision.notional * scale, 2)
        qty = decision.qty * scale

        if need_new_counter:
            state["order_counter"] = int(state.get("order_counter", 0)) + 1
            save_state(state_path, state)
            coid = format_client_order_id(commit8, state["order_counter"])

        try:
            resp = client.submit_order(
                client_order_id=coid,
                symbol=decision.symbol,
                side=decision.side,
                notional=notional if decision.side == "buy" else None,
                qty=qty if decision.side == "sell" else None,
            )
            status = str(resp.get("status", "unknown"))
            if status in ("rejected", "refused", "canceled", "cancelled"):
                log_info(
                    f"WARN order {coid} {decision.symbol} {decision.side} "
                    f"status={status} attempt={attempt}"
                )
                if attempt == 1:
                    scale = 0.5
                    need_new_counter = True
                    continue
                return None
            log_info(
                f"ORDER_OK {coid} {decision.symbol} {decision.side} "
                f"notional={notional:.2f} qty={qty:.6f} reason={decision.reason} status={status}"
            )
            return resp
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            log_info(
                f"WARN HTTP {exc.code} on order {coid} ({decision.symbol} {decision.side} "
                f"attempt={attempt}): {err_body}"
            )
            scale = 0.5
            need_new_counter = True
        except Exception as exc:
            if _is_timeout_error(exc):
                log_info(
                    f"WARN timeout on order {coid} ({decision.symbol} {decision.side} "
                    f"attempt={attempt}): {exc}; retrying idempotently with same client_order_id"
                )
                need_new_counter = False
            else:
                log_info(
                    f"WARN error on order {coid} ({decision.symbol} {decision.side} "
                    f"attempt={attempt}): {exc}"
                )
                scale = 0.5
                need_new_counter = True
    return None


def update_entry_tracking(
    state: dict[str, Any],
    symbol: str,
    prev_qty: float,
    mark_price: float,
    decision: OrderDecision,
) -> None:
    entry_prices = state.setdefault("entry_prices", {})
    tp_taken = state.setdefault("tp_taken", {})

    if decision.side == "buy":
        old_entry = float(entry_prices.get(symbol, mark_price))
        old_cost = max(0.0, prev_qty) * old_entry
        new_qty = max(0.0, prev_qty) + decision.qty
        if new_qty > 0.0:
            entry_prices[symbol] = (old_cost + decision.qty * mark_price) / new_qty
        else:
            entry_prices[symbol] = mark_price
        if prev_qty <= 0.0:
            tp_taken[symbol] = False
    elif decision.side == "sell":
        remaining_qty = max(0.0, prev_qty - decision.qty)
        if remaining_qty <= 1e-9 or decision.reason in (
            "stop_loss",
            "flatten_deadline",
            "drawdown_breaker",
        ):
            entry_prices.pop(symbol, None)
            tp_taken[symbol] = False
        elif decision.reason == "take_profit":
            tp_taken[symbol] = True


def run_single_cycle(
    client: PredictedClient | None,
    state_path: Path,
    commit8: str,
    dry_run: bool = False,
    now_utc: datetime | None = None,
) -> bool:
    """Execute one trading cycle. Returns True if bot should exit loop afterwards."""
    now = now_utc or datetime.now(timezone.utc)
    state = load_state(state_path)

    closes_by_symbol: dict[str, list[float]] = {}
    for sym in SYMBOLS:
        try:
            closes = fetch_coinbase_closes(sym)
            if closes:
                closes_by_symbol[sym] = closes
        except Exception as exc:
            log_info(f"WARN failed fetching Coinbase candles for {sym}: {exc}")

    equity = 100_000.0
    positions_map: dict[str, tuple[float, float]] = {}

    if client is not None:
        try:
            acct = client.get_account()
            equity = float(acct.get("equity") or acct.get("cash") or equity)
            raw_positions = client.get_positions()
            for item in raw_positions:
                sym = str(item.get("symbol", ""))
                if sym in SYMBOLS:
                    qty = float(item.get("qty") or 0.0)
                    mark = float(
                        item.get("mark_price")
                        or (closes_by_symbol.get(sym, [0.0])[-1] if sym in closes_by_symbol else 0.0)
                    )
                    positions_map[sym] = (qty, mark)
                    if qty > 0.0 and sym not in state.get("entry_prices", {}):
                        avg_entry = float(item.get("avg_entry_price") or mark)
                        if avg_entry > 0.0:
                            state.setdefault("entry_prices", {})[sym] = avg_entry
        except Exception as exc:
            log_info(f"WARN failed fetching account/positions: {exc}")
            if not dry_run:
                return False

    for sym in SYMBOLS:
        if sym not in positions_map:
            fallback_mark = closes_by_symbol[sym][-1] if sym in closes_by_symbol else 0.0
            positions_map[sym] = (0.0, fallback_mark)

    decisions, breaker_active, updated_peak = plan_cycle_orders(
        now_utc=now,
        equity=equity,
        peak_equity=float(state.get("peak_equity", 0.0)),
        positions=positions_map,
        closes_by_symbol=closes_by_symbol,
        entry_prices=state.get("entry_prices", {}),
        tp_taken_by_symbol=state.get("tp_taken", {}),
        breaker_latched=bool(state.get("breaker_latched", False)),
    )

    state["peak_equity"] = updated_peak
    state["breaker_latched"] = breaker_active
    save_state(state_path, state)

    log_info(
        f"CYCLE equity={equity:.2f} peak={updated_peak:.2f} "
        f"breaker={breaker_active} decisions={len(decisions)} dry_run={dry_run}"
    )

    preview_counter = int(state.get("order_counter", 0))
    for dec in decisions:
        preview_counter += 1
        preview_coid = format_client_order_id(commit8, preview_counter)
        if dry_run or client is None:
            log_info(
                f"DRY_RUN {preview_coid} {dec.symbol} {dec.side} "
                f"notional={dec.notional:.2f} qty={dec.qty:.6f} reason={dec.reason}"
            )
            continue

        prev_qty, mark_price = positions_map.get(dec.symbol, (0.0, 0.0))
        resp = execute_order_with_retry(client, dec, commit8, state, state_path)
        if resp is not None:
            update_entry_tracking(state, dec.symbol, prev_qty, mark_price, dec)
            save_state(state_path, state)

    if is_past_flatten_deadline(now):
        log_info("FLATTEN_DEADLINE reached (2026-12-23T11:30Z). Exiting bot.")
        return True
    if breaker_active:
        log_info("DRAWDOWN_BREAKER active. Positions flattened; stopping trading.")
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="predicted.gg crypto race trading bot")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and print order decisions without submitting orders",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=CYCLE_SECONDS,
        help="Cycle interval in seconds (default: 300)",
    )
    args = parser.parse_args(argv)

    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        log_info("ERROR PREDICTED_API_KEY environment variable is required unless --dry-run is set")
        return 1

    state_path = Path(os.environ.get("BOT_STATE_FILE", str(DEFAULT_STATE_FILE)))
    commit8 = resolve_commit8()
    client = PredictedClient(api_key) if api_key else None

    log_info(
        f"START bot commit8={commit8} state_file={state_path} "
        f"once={args.once} dry_run={args.dry_run}"
    )

    while True:
        should_stop = run_single_cycle(
            client=client,
            state_path=state_path,
            commit8=commit8,
            dry_run=args.dry_run,
        )
        if args.once or should_stop:
            break
        time.sleep(max(1, args.interval))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
