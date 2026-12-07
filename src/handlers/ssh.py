"""CLI handlers for SSH access, remote exec, SCP file transfer, and SSH health checks."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
from typing import Callable

from src.logger import get_logger
from src.settings import Settings
from src.state import BenchmarkState
from src.utils.ssh import SSHClient

log = get_logger("madbench.handlers.ssh")


def _resolve_target(
    target: str,
    state: BenchmarkState,
    settings: Settings,
    *,
    user_override: str = "",
    port_override: int | None = None,
    key_override: str = "",
) -> tuple[str, str, int, str]:
    srv = state.resolve_server(target)
    if srv is not None:
        host = srv.ipv4
        user = user_override or srv.ssh_user or "root"
        port = port_override if port_override is not None else (srv.ssh_port or 22)
        key_path = key_override or state.resolve_ssh_key_path(target) or settings.ssh_private_key_path
        return host, user, port, key_path
    host = target
    user = user_override or "root"
    port = port_override if port_override is not None else 22
    key_path = key_override or state.resolve_ssh_key_path() or settings.ssh_private_key_path
    return host, user, port, key_path


def _make_ssh(host: str, user: str, port: int, key_path: str) -> SSHClient:
    return SSHClient(host=host, user=user, port=port, key_path=key_path or None)


def register_ssh_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_ssh = subparsers.add_parser(
        "ssh",
        help="SSH into a server, run remote commands, transfer files, or check SSH readiness",
    )
    p_ssh.add_argument(
        "args",
        nargs="+",
        help="<target> | exec <target> <cmd...> | upload <target> <local> <remote> | download <target> <remote> <local> | check [<target>]",
    )
    p_ssh.add_argument("--user", default="", help="Override SSH username (default: root)")
    p_ssh.add_argument("--port", type=int, default=None, help="Override SSH port (default: 22)")
    p_ssh.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_ssh.add_argument("--timeout", type=float, default=120.0, help="Command or check timeout in seconds")
    p_ssh.set_defaults(handler=handle_ssh)


def handle_ssh(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, str, int, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    tokens: list[str] = list(args.args)
    action = tokens[0]

    if action == "check":
        targets = [tokens[1]] if len(tokens) > 1 else sorted(state.servers.keys())
        if not targets:
            raise RuntimeError("No servers in state to check; pass `madbench ssh check <target>`")
        all_ok = True
        for tgt in targets:
            host, user, port, key_path = _resolve_target(
                tgt,
                state,
                settings,
                user_override=args.user,
                port_override=args.port,
                key_override=args.ssh_key,
            )
            client = ssh_factory(host, user, port, key_path)
            try:
                client.wait_ready(timeout=args.timeout, poll_interval=2.0)
                print(f"OK   {tgt:16s} ({user}@{host}:{port})")
            except Exception as exc:
                all_ok = False
                print(f"FAIL {tgt:16s} ({user}@{host}:{port}): {exc}")
        return 0 if all_ok else 1

    if action == "exec":
        if len(tokens) < 3:
            raise ValueError("Usage: madbench ssh exec <target> <command...>")
        tgt = tokens[1]
        remote_cmd = " ".join(tokens[2:])
        host, user, port, key_path = _resolve_target(
            tgt,
            state,
            settings,
            user_override=args.user,
            port_override=args.port,
            key_override=args.ssh_key,
        )
        client = ssh_factory(host, user, port, key_path)
        res = client.run(remote_cmd, timeout=args.timeout, check=False)
        if res.stdout:
            print(res.stdout, end="")
        if res.stderr:
            print(res.stderr, end="")
        return res.returncode

    if action == "upload":
        if len(tokens) != 4:
            raise ValueError("Usage: madbench ssh upload <target> <local-path> <remote-path>")
        tgt, local_path, remote_path = tokens[1], tokens[2], tokens[3]
        host, user, port, key_path = _resolve_target(
            tgt,
            state,
            settings,
            user_override=args.user,
            port_override=args.port,
            key_override=args.ssh_key,
        )
        client = ssh_factory(host, user, port, key_path)
        client.upload(local_path, remote_path, timeout=args.timeout)
        log.info("Uploaded %s -> %s@%s:%s", local_path, user, host, remote_path)
        return 0

    if action == "download":
        if len(tokens) != 4:
            raise ValueError("Usage: madbench ssh download <target> <remote-path> <local-path>")
        tgt, remote_path, local_path = tokens[1], tokens[2], tokens[3]
        host, user, port, key_path = _resolve_target(
            tgt,
            state,
            settings,
            user_override=args.user,
            port_override=args.port,
            key_override=args.ssh_key,
        )
        client = ssh_factory(host, user, port, key_path)
        client.download(remote_path, local_path, timeout=args.timeout)
        log.info("Downloaded %s@%s:%s -> %s", user, host, remote_path, local_path)
        return 0

    # Default: interactive `madbench ssh <target>`
    tgt = tokens[0]
    extra = tokens[1:]
    host, user, port, key_path = _resolve_target(
        tgt,
        state,
        settings,
        user_override=args.user,
        port_override=args.port,
        key_override=args.ssh_key,
    )
    argv = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-p", str(port)]
    if key_path:
        argv.extend(["-i", key_path])
    argv.append(f"{user}@{host}")
    argv.extend(extra)
    return subprocess.run(argv, check=False).returncode
