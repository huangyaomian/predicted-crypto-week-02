"""Sandbox entrypoint for predicted-crypto-week-02 (Quiet Basis Crypto).

The grading sandbox is offline and secret-free: its only job is to hand the
bind-by-receipt file to the scorer byte-for-byte.  Live paper trading runs
outside the sandbox (python/bot.py) on the operator's own cron; nothing in
this file trades, reads a key, or touches the network.

Source lookup order:
  1. $MAKEFUN_BOT_DIR/PREDICTED.json   (explicit override, used in tests)
  2. /bot/PREDICTED.json               (where the sandbox mounts the repo)
  3. PREDICTED.json beside this file   (running from a plain checkout)

Destination: $MAKEFUN_OUTPUT_DIR/PREDICTED.json, default /output/PREDICTED.json.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def find_source() -> Path | None:
    candidates: list[Path] = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if bot_dir:
        candidates.append(Path(bot_dir) / "PREDICTED.json")
    candidates.append(Path("/bot/PREDICTED.json"))
    candidates.append(Path(__file__).resolve().parent / "PREDICTED.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def main() -> int:
    source = find_source()
    if source is None:
        print("PREDICTED.json not found in /bot or beside main.py", file=sys.stderr)
        return 1
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output")
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"could not copy {source} to {output_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
