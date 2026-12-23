"""Helpers for the timestamp files in the state directory."""

from __future__ import annotations

from pathlib import Path


def read_timestamp(path: Path) -> float | None:
    """Read a Unix timestamp from a state file. None if missing, unreadable or malformed."""
    try:
        return float(path.read_text().strip())
    except (OSError, ValueError):
        return None


def mark_since(path: Path, timestamp: int) -> None:
    """Record when a condition began, keeping the earlier time if already set.

    The file holds 0 while the condition does not apply.
    """
    if not read_timestamp(path):
        path.write_text(str(timestamp))
