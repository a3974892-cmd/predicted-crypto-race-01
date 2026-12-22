#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-race-01.

The make.fun sandbox is offline and carries no secrets, so this program
does exactly one deterministic thing: copy the committed PREDICTED.json
bind receipt to the output directory. The live trading bot lives in
python/bot.py and runs outside the sandbox on the entrant's machine.
"""

import os
import shutil
import sys
from pathlib import Path


def find_receipt():
    """Locate PREDICTED.json: bot dir env, then script dir, then cwd."""
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        candidates.append(Path(bot_dir) / "PREDICTED.json")
    candidates.append(Path(__file__).resolve().parent / "PREDICTED.json")
    candidates.append(Path.cwd() / "PREDICTED.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def main():
    receipt = find_receipt()
    if receipt is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    # Byte-for-byte copy: repeated runs produce identical output.
    shutil.copyfile(receipt, destination)
    print("copied {} -> {}".format(receipt, destination))
    return 0


if __name__ == "__main__":
    sys.exit(main())
