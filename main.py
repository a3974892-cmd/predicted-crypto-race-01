#!/usr/bin/env python3
"""Sandbox entrypoint for make.fun competition.

Copies PREDICTED.json from beside this script (or /bot/PREDICTED.json)
to MAKEFUN_OUTPUT_DIR (or /output) as PREDICTED.json byte-for-byte.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def copy_predicted_receipt(output_dir: str | Path | None = None) -> Path:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "PREDICTED.json",
        Path("/bot/PREDICTED.json"),
    ]
    src: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            src = candidate
            break
    if src is None:
        raise FileNotFoundError(
            f"PREDICTED.json not found in {[str(c) for c in candidates]}"
        )

    target_dir = Path(
        output_dir
        if output_dir is not None
        else os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    dst = target_dir / "PREDICTED.json"
    shutil.copyfile(src, dst)
    return dst


def main() -> int:
    dst = copy_predicted_receipt()
    print(f"Wrote {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
