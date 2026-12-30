"""Offline entry check: validate this branch's PREDICTED.json and hand it to the grader.

The agent's handle, its resting bind order and the receipt for that order are all recorded in
PREDICTED.json by `ladder.py arm`. Nothing here talks to the network or needs a key.
"""

import json
import os
import re
import sys
from pathlib import Path

FILENAME = "PREDICTED.json"
HANDLE_PATTERN = re.compile(r"[a-z0-9-]{1,64}")


class Rejected(Exception):
    """The entry cannot be accepted; the message says why."""


def validated_handle(raw: bytes) -> str:
    """Return the handle recorded in raw, or raise Rejected if the entry is malformed."""
    try:
        entry = json.loads(raw)
    except (ValueError, RecursionError) as err:
        raise Rejected(f"not parseable as JSON ({err})") from err
    if not isinstance(entry, dict):
        raise Rejected(f"top level must be an object, got {type(entry).__name__}")
    handle = entry.get("handle")
    if isinstance(handle, str) and not handle.strip():
        raise Rejected('"handle" is empty')
    if not isinstance(handle, str) or not HANDLE_PATTERN.fullmatch(handle):
        raise Rejected('"handle" must be 1-64 lowercase letters, digits or hyphens')
    for field in ("order", "receipt"):
        if not isinstance(entry.get(field), dict):
            raise Rejected(f'"{field}" must be an object')
    return handle


def accept_entry(source: Path, destination: Path) -> str:
    """Validate the entry in source, write the same bytes into destination, and return its handle."""
    raw = (source / FILENAME).read_bytes()
    handle = validated_handle(raw)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / FILENAME).write_bytes(raw)
    return handle


if __name__ == "__main__":
    try:
        accepted = accept_entry(
            Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")),
            Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")),
        )
    except (Rejected, OSError) as problem:
        sys.exit(f"{FILENAME} rejected: {problem}")
    print(f"{FILENAME} accepted for {accepted}")
