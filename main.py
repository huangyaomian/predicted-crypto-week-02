#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

The prediction file is produced ahead of time and committed alongside
this script. At scoring time the sandbox only needs that file delivered
unchanged, so this entrypoint performs a plain byte-for-byte copy and
nothing else: no network access, no recomputation, no secrets.
"""

import os
import shutil
import sys
from pathlib import Path

FILENAME = "PREDICTED.json"


def candidate_sources():
    """Yield possible locations of the prediction file, in priority order."""
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        yield Path(bot_dir) / FILENAME
    yield Path("/bot") / FILENAME
    yield Path(__file__).resolve().parent / FILENAME


def locate_source():
    """Return the first existing candidate path, or None if none exist."""
    for candidate in candidate_sources():
        if candidate.is_file():
            return candidate
    return None


def main():
    source = locate_source()
    if source is None:
        searched = ", ".join(str(path) for path in candidate_sources())
        print(
            f"error: {FILENAME} not found (searched: {searched})",
            file=sys.stderr,
        )
        return 1

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    destination = output_dir / FILENAME

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    except OSError as exc:
        print(f"error: could not copy {source} to {destination}: {exc}",
              file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
