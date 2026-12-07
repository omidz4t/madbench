"""CLI handler for listing and running benchmark scenarios strictly sequentially."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Callable

from src.logger import append_ascii_journal, get_logger
from src.scenarios import (
    ScenarioContext,
    format_metrics_ascii,
    get_scenario,
    list_scenarios,
    run_sequential_scenarios,
)
from src.settings import BIN_DIR, LOGS_DIR, Settings
from src.state import BenchmarkState, RunRecord, utc_now_iso
from src.utils.ssh import SSHClient

log = get_logger("madbench.handlers.bench")


def _make_ssh(host: str, settings: Settings, key_path: str = "") -> SSHClient:
    return SSHClient(host=host, user="root", key_path=key_path or settings.ssh_private_key_path or None)


def register_bench_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_bench = subparsers.add_parser("bench", help="List or run benchmark scenarios strictly sequentially")
    p_bench.add_argument("scenario", nargs="?", default="", help="Scenario name to execute")
    p_bench.add_argument("--list", action="store_true", help="List available benchmark scenarios")
    p_bench.add_argument("--target", default="all", choices=["all", "madmail", "chatmail"], help="Target role(s)")
    p_bench.add_argument("--domain", default="", help="Optional explicit target domain (bypasses state lookup)")
    p_bench.add_argument(
        "--relay-ping-bin",
        default=str(BIN_DIR / "relay-ping"),
        help="Path to relay-ping binary (default: madbench/data/bin/relay-ping)",
    )
    p_bench.add_argument("--remote-sender", action="store_true", help="Execute relay-ping on provisioned sender node via SSH")
    p_bench.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_bench.add_argument("--count", type=int, default=5, help="Iterations for ping scenario")
    p_bench.add_argument("--workers", type=int, default=4, help="Concurrent workers")
    p_bench.add_argument("--messages-per-worker", type=int, default=5, help="Messages per worker")
    p_bench.add_argument("--timeout", type=int, default=30, help="Per-message delivery timeout in seconds")
    p_bench.add_argument("--local-ip-prefix", default="", help="Optional Cloud VLAN source IP prefix (e.g. 10.100.128)")
    p_bench.add_argument("--steps", default="100,250,500", help="Comma-separated steps for idle-scale")
    p_bench.add_argument("--hold-sec", type=float, default=5.0, help="Hold duration per step for idle-scale")
    p_bench.add_argument("--users", type=int, default=20, help="Concurrent user count for realistic-chat")
    p_bench.add_argument("--rate", type=float, default=2.0, help="Target message rate (msg/s) for realistic-chat/soak")
    p_bench.add_argument("--duration", default="15s", help="Run duration (e.g. 15s, 5m, 1h) for realistic-chat/soak")
    p_bench.add_argument("--profile", default="lan", choices=["lan", "wan"], help="Network profile (lan|wan)")
    p_bench.add_argument("--canaries", type=int, default=2, help="Canary account count for realistic-chat")
    p_bench.add_argument("--start-rps", type=int, default=2, help="Starting RPS for ramp-load")
    p_bench.add_argument("--max-rps", type=int, default=10, help="Max RPS for ramp-load")
    p_bench.add_argument("--step-sec", type=int, default=5, help="Seconds per step for ramp-load")
    p_bench.add_argument("--group-size", type=int, default=10, help="Members per group for group scenarios")
    p_bench.add_argument("--groups", type=int, default=1, help="Number of groups for group-chat")
    p_bench.add_argument("--messages", type=int, default=5, help="Messages per group for group-chat")
    p_bench.add_argument("--payload-bytes", type=int, default=1024, help="Message payload size in bytes")
    p_bench.add_argument("--media-bytes", type=int, default=262144, help="Media payload size for group-media-storm")
    p_bench.add_argument("--bg-1to1-rps", type=int, default=2, help="Background 1:1 RPS for group-media-storm")
    p_bench.add_argument("--senders", type=int, default=6, help="Simultaneous senders for group-reply-cascade")
    p_bench.add_argument("--window-sec", type=float, default=3.0, help="Burst window seconds for group-reply-cascade")
    p_bench.add_argument("--local-members", type=int, default=10, help="Local group members for group-federated")
    p_bench.add_argument("--remote-members", type=int, default=10, help="Remote group members for group-federated")
    p_bench.add_argument("--remote-fail-pct", type=float, default=0.0, help="Simulated remote MX fail pct for group-federated")
    p_bench.add_argument("--sizes", default="15,50,100", help="Comma-separated RCPT sizes for group-rcpt-limit")
    p_bench.add_argument("--test-over-quota", action="store_true", help="Include over-quota recipient probe for group-rcpt-limit")
    p_bench.add_argument("--cooldown", type=float, default=10.0, help="Cooldown seconds between sequential targets")
    p_bench.add_argument("--output", default="", help="Optional JSON output file path")
    p_bench.set_defaults(handler=handle_bench)


def handle_bench(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    if args.list or not args.scenario:
        for name, desc in list_scenarios():
            print(f"{name:18s} {desc}")
        return 0

    scenario = get_scenario(args.scenario)
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))

    sender_ssh: SSHClient | None = None
    if args.remote_sender:
        sender = state.get("sender")
        if sender is None:
            raise RuntimeError("--remote-sender requested, but no 'sender' server is tracked in state")
        sender_ssh = ssh_factory(sender.ipv4, settings, args.ssh_key)

    params = {
        "count": args.count,
        "workers": args.workers,
        "messages_per_worker": args.messages_per_worker,
        "timeout": args.timeout,
        "local_ip_prefix": args.local_ip_prefix,
        "steps": args.steps,
        "hold_sec": args.hold_sec,
        "users": args.users,
        "rate": args.rate,
        "duration": args.duration,
        "profile": args.profile,
        "canaries": args.canaries,
        "start_rps": args.start_rps,
        "max_rps": args.max_rps,
        "step_sec": args.step_sec,
        "group_size": args.group_size,
        "groups": args.groups,
        "messages": args.messages,
        "payload_bytes": args.payload_bytes,
        "media_bytes": args.media_bytes,
        "bg_1to1_rps": args.bg_1to1_rps,
        "senders": args.senders,
        "window_sec": args.window_sec,
        "local_members": args.local_members,
        "remote_members": args.remote_members,
        "remote_fail_pct": args.remote_fail_pct,
        "sizes": args.sizes,
        "test_over_quota": args.test_over_quota,
    }

    contexts: list[ScenarioContext] = []
    if args.domain:
        contexts.append(
            ScenarioContext(
                target_role=args.target if args.target != "all" else "custom",
                target_domain=args.domain,
                sender_ssh=sender_ssh,
                relay_ping_bin=args.relay_ping_bin,
                params=params,
            )
        )
    else:
        roles = ["madmail", "chatmail"] if args.target == "all" else [args.target]
        for role in roles:
            rec = state.get(role)
            if rec is None:
                raise RuntimeError(f"Target '{role}' not found in state ({state.path}); pass --domain or provision first")
            contexts.append(
                ScenarioContext(
                    target_role=role,
                    target_domain=rec.domain,
                    target_ipv4=rec.ipv4,
                    vlan_ip=rec.vlan_ip,
                    sender_ssh=sender_ssh,
                    relay_ping_bin=args.relay_ping_bin,
                    params=params,
                )
            )

    run_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{run_ts}_{scenario.name}"
    logs_root = Path(settings.logs_dir) if settings.logs_dir else LOGS_DIR
    run_dir = logs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    journal_path = run_dir / "run.log"
    debug_log_path = run_dir / "debug.log"
    started_at = utc_now_iso()

    for ctx in contexts:
        ctx.output_dir = run_dir
        ctx.journal_path = journal_path

    # Mirror all Python logger events into run_dir/debug.log for this run
    root_logger = logging.getLogger("madbench")
    file_handler = logging.FileHandler(debug_log_path, encoding="utf-8")
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    )
    root_logger.addHandler(file_handler)

    try:
        state.start_progress(
            "scenario",
            total_steps=len(contexts),
            run_id=run_id,
            step=f"starting {scenario.name}",
        )
        config_lines = [
            f"run_id         : {run_id}",
            f"scenario       : {scenario.name} ({scenario.description})",
            f"targets        : {', '.join(f'{c.target_role}={c.target_domain}' for c in contexts)}",
            f"remote_sender  : {args.remote_sender}",
            f"relay_ping_bin : {args.relay_ping_bin}",
            f"cooldown_sec   : {args.cooldown}",
            f"params         : {json.dumps(params, sort_keys=True)}",
            f"vlan           : label={state.vlan.label or '-'} iface={state.vlan.iface} mtu={state.vlan.mtu} "
            f"netem_delay_ms={state.vlan.netem_delay_ms} jitter_ms={state.vlan.netem_jitter_ms} loss_pct={state.vlan.netem_loss_pct}",
        ]
        for c in contexts:
            rec = state.get(c.target_role)
            if rec is not None:
                config_lines.append(
                    f"server[{rec.role}] : id={rec.instance_id} type={rec.instance_type} image={rec.image} "
                    f"region={rec.region} ipv4={rec.ipv4} vlan={rec.vlan_ip or '-'} sha256={rec.binary_sha256 or '-'}"
                )
        append_ascii_journal(journal_path, "CONFIG", f"START {run_id}", "\n".join(config_lines))

        output_file = Path(args.output) if args.output else (run_dir / "summary.json")
        results = run_sequential_scenarios(
            scenario,
            contexts,
            cooldown_sec=args.cooldown,
            output_file=output_file,
            on_progress=lambda step, done: state.update_progress(step, completed_steps=done),
        )

        for res in results:
            body_lines = [
                f"status       : {'PASS' if res.ok else 'FAIL'}",
                f"duration_sec : {res.duration_sec}",
            ]
            if res.error:
                body_lines.append(f"error        : {res.error}")
            body_lines.append("")
            body_lines.append(format_metrics_ascii(res.metrics))
            append_ascii_journal(
                journal_path,
                "RESULT",
                f"{res.target_role} ({res.target_domain})",
                "\n".join(body_lines),
            )

        all_ok = all(r.ok for r in results)
        state.add_run(
            RunRecord(
                run_id=run_id,
                scenario=scenario.name,
                targets=[c.target_role for c in contexts],
                ok=all_ok,
                output_path=str(output_file),
                started_at=started_at,
                finished_at=utc_now_iso(),
            )
        )
        summary_lines = [
            f"overall_ok   : {all_ok}",
            f"summary_json : {output_file}",
            f"debug_log    : {debug_log_path}",
            "",
            "Targets:",
            *[
                f"  - {r.target_role:<10} ({r.target_domain}): {'PASS' if r.ok else 'FAIL'} in {r.duration_sec:.3f}s"
                for r in results
            ],
        ]
        append_ascii_journal(journal_path, "FINISH", f"END {run_id}", "\n".join(summary_lines))
        state.finish_progress(
            ok=all_ok,
            step=f"finished {scenario.name} ({sum(1 for r in results if r.ok)}/{len(results)} ok)",
            error="; ".join(r.error for r in results if r.error),
        )
    except Exception as exc:
        state.finish_progress(ok=False, step=f"failed {scenario.name}", error=str(exc))
        raise
    finally:
        root_logger.removeHandler(file_handler)
        file_handler.close()

    print(
        json.dumps(
            {
                "run_id": run_id,
                "log_dir": str(run_dir),
                "run_log": str(journal_path),
                "debug_log": str(debug_log_path),
                "summary_file": str(output_file),
                "scenario": scenario.name,
                "results": [r.to_dict() for r in results],
            },
            indent=2,
        )
    )
    return 0 if all_ok else 1
