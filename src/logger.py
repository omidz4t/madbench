"""Console and optional append-only ASCII journal logging (stdlib only)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
import sys


def get_logger(name: str = "madbench", verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        fmt = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    return logger


def append_ascii_journal(
    journal_path: Path,
    category: str,
    title: str,
    body: str,
) -> None:
    """Append a pure 7-bit ASCII entry with separators to a benchmark journal file."""
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_body = "".join(ch for ch in body if ch in ("\t", "\n", "\r") or 32 <= ord(ch) <= 126)
    clean_title = "".join(ch for ch in title if 32 <= ord(ch) <= 126)
    clean_cat = "".join(ch for ch in category if 32 <= ord(ch) <= 126)

    block = (
        "=" * 80
        + "\n"
        + f"[{ts}] [{clean_cat}] {clean_title}\n"
        + "-" * 80
        + "\n"
        + clean_body.rstrip("\n")
        + "\n\n"
    )
    with journal_path.open("a", encoding="ascii", errors="ignore") as f:
        f.write(block)
