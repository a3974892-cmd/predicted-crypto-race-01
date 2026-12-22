#!/usr/bin/env python3
"""Bind this repo to a predicted.gg agent for predicted-crypto-race-01.

Places one far-below-touch resting limit order (buy 0.0001 BTC-USD at
$1, GTC, crypto) whose client_order_id is the make.fun bind nonce, then
writes ../PREDICTED.json as {handle, order, receipt} for the sandbox
entrypoint to copy. The order is priced to never fill; it exists only
as cryptographic-ish proof that this repo and that agent belong to the
same entrant.

Environment (never commit any of these values):
  CT_API_KEY              predicted.gg API key (Bearer)
  MAKEFUN_ACCOUNT_ID      make.fun account id
  PREDICTED_AGENT_ID      predicted.gg agent id
  PREDICTED_AGENT_HANDLE  predicted.gg agent handle
  PREDICTED_API_URL       API base (default https://api.predicted.gg)
  BOUNTY_SLUG             default predicted-crypto-race-01

Usage: python3 python/bind.py [--dry-run]
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SLUG = "predicted-crypto-race-01"
# Cloudflare in front of api.predicted.gg rejects the default
# python-urllib User-Agent with HTTP 403 / error 1010; an explicit
# UA (verified live: 401 unauthenticated instead of 403) passes.
USER_AGENT = "predicted-crypto-race-01/1.0"
ACCEPT = "application/json"


def build_request(api_base, payload, api_key):
    """Bind-order POST with explicit UA/Accept headers."""
    request = urllib.request.Request(
        api_base + "/v1/orders",
        data=json.dumps(payload).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", ACCEPT)
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Authorization", "Bearer " + api_key)
    return request


def bind_nonce(slug, makefun_account_id, agent_id):
    """mf1: + first 40 chars of lowercase unpadded base32(sha256(...))."""
    material = "makefun predicted bind v1\n{}\n{}\n{}".format(
        slug, makefun_account_id, agent_id)
    digest = hashlib.sha256(material.encode()).digest()
    encoded = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + encoded[:40]


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        print("missing required env var: {}".format(name), file=sys.stderr)
        sys.exit(2)
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print the nonce and payload, place nothing")
    args = parser.parse_args(argv)

    slug = os.environ.get("BOUNTY_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    nonce = bind_nonce(slug, account_id, agent_id)

    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    if args.dry_run:
        print(json.dumps({"handle": handle, "nonce": nonce,
                          "payload": payload}, indent=2))
        return 0

    api_key = required_env("CT_API_KEY")
    api_base = (os.environ.get("PREDICTED_API_URL")
                or os.environ.get("CT_API_URL")
                or "https://api.predicted.gg").rstrip("/")
    request = build_request(api_base, payload, api_key)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:500]
        print("bind order failed: HTTP {} {}".format(error.code, detail),
              file=sys.stderr)
        return 1

    receipt_path = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    document = {
        "handle": handle,
        "order": result.get("order", {}),
        "receipt": result.get("receipt", {}),
    }
    receipt_path.write_text(json.dumps(document, indent=2) + "\n")
    print("bound handle={} nonce={} -> {}".format(handle, nonce,
                                                  receipt_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
