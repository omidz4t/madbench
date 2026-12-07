#!/usr/bin/env python3
"""madbench - Pure-Python CLI for provisioning, deploying, and benchmarking mail relays."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Ensure madbench/ is on sys.path whether invoked as script or module
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.handlers import register_all_handlers  # noqa: E402
from src.logger import get_logger  # noqa: E402
from src.settings import DEFAULT_ENV_PATH, load_settings  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="madbench",
        description="Provision, deploy, and benchmark Madmail and Chatmail Relay servers.",
    )
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_PATH),
        help="Path to .env configuration file",
    )
    parser.add_argument(
        "--state-file",
        default="",
        help="Override path to local JSON infrastructure state file",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_all_handlers(subparsers)
    return parser


_SCENARIO_SUBCMDS = {"list", "describe", "preflight", "run", "start", "-h", "--help"}


def _normalize_argv(argv: list[str]) -> list[str]:
    """Allow ergonomic `madbench scenario <name|suite|full> start [...]`."""
    out = list(argv)
    for idx, tok in enumerate(out):
        if tok == "scenario" and idx + 2 < len(out):
            maybe_name = out[idx + 1]
            maybe_action = out[idx + 2]
            if maybe_name not in _SCENARIO_SUBCMDS and maybe_action == "start":
                out[idx + 1], out[idx + 2] = maybe_action, maybe_name
            break
    return out


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_normalize_argv(raw_argv))
    settings = load_settings(env_path=Path(args.env_file))
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return int(handler(args, settings))
    except Exception as exc:
        log = get_logger("madbench")
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
