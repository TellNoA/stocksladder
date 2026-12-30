"""What make.fun runs in its sandbox: check PREDICTED.json and pass it on to the scorer.

`ladder.py arm` wrote that file on this branch. The trading happens elsewhere, so this needs no network and no key.
"""

import json
import os
from pathlib import Path
import string
import sys

RECEIPT = "PREDICTED.json"
HANDLE_CHARACTERS = frozenset(string.ascii_lowercase + string.digits + "-")


def find_fault(entry: object) -> str | None:
    """Say what is wrong with a parsed PREDICTED.json, or return None if it is fine."""
    if not isinstance(entry, dict):
        return "the top level is not an object"
    handle = entry.get("handle")
    if not isinstance(handle, str):
        return "handle is missing or not a string"
    if not 1 <= len(handle) <= 64:
        return f"handle has {len(handle)} characters instead of 1 to 64"
    if not HANDLE_CHARACTERS.issuperset(handle):
        return "handle has characters other than lowercase letters, digits and hyphens"
    for part in ("order", "receipt"):
        if not isinstance(entry.get(part), dict):
            return f"{part} is missing or not an object"
    return None


def main() -> int:
    """Copy the receipt byte for byte if it is sound; return the exit code."""
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        content = (bot_dir / RECEIPT).read_bytes()
        entry = json.loads(content)
        fault = find_fault(entry)
        if fault is None:
            os.makedirs(output_dir, exist_ok=True)
            (output_dir / RECEIPT).write_bytes(content)
    except OSError as error:
        fault = str(error)
    except (ValueError, RecursionError) as error:
        fault = f"not valid JSON: {error}"
    if fault is not None:
        print(f"{RECEIPT} rejected: {fault}", file=sys.stderr)
        return 1
    print(f"{RECEIPT} accepted for {entry['handle']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
