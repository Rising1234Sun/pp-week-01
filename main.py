"""Sandbox entrypoint for predicted-predictions-week-01."""

from __future__ import annotations

import os
from pathlib import Path
import sys


def copy_bind_receipt() -> int:
    bot_root = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_root = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src_file = bot_root / "PREDICTED.json"
    dst_file = out_root / "PREDICTED.json"

    if not src_file.is_file():
        print(f"Missing bind receipt file: {src_file}", file=sys.stderr)
        return 1

    out_root.mkdir(parents=True, exist_ok=True)
    payload = src_file.read_bytes()
    dst_file.write_bytes(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(copy_bind_receipt())
