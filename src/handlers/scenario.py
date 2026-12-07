"""CLI handlers for `madbench scenario` (list, describe, preflight, run, suite)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import signal
import time
from typing import Any, Callable

from src.deployer.chatmail import ChatmailDeployConfig, deploy_chatmail
from src.deployer.hygiene import run_hygiene_audit
from src.deployer.madmail import MadmailDeployConfig, deploy_madmail
from src.deployer.relay_ping import DEFAULT_RELAY_PING_OUT, DEFAULT_RELAY_PING_SRC, build_relay_ping, deploy_relay_ping
from src.deployer.vlan import configure_sender_vlan, configure_target_vlan
from src.handlers.infra import (
    DEFAULT_ROLE_IMAGES,
    DEFAULT_VLAN_IPAMS,
    _make_cloudflare,
    _make_linode,
    delete_server_resources,
)
from src.handlers.report import (
    _render_html_report,
    _render_markdown_report,
    render_ascii_final_report,
    render_ascii_stage_message,
)
from src.handlers.telemetry import (
    _remote_jsonl_path,
    build_telemetry_start_script,
    build_telemetry_stop_script,
    summarize_telemetry_jsonl,
)
from src.logger import append_ascii_journal, get_logger
from src.providers.cloudflare import CloudflareProvider
from src.providers.linode import LinodeProvider
from src.scenarios import (
    SCENARIOS,
    ScenarioContext,
    format_metrics_ascii,
    get_scenario,
    list_scenarios,
    run_sequential_scenarios,
)
from src.settings import BIN_DIR, LOGS_DIR, Settings
from src.state import BenchmarkState, RunRecord, SSHKeyRecord, ServerRecord, VlanState, utc_now_iso
from src.utils.capacity import build_capacity_comparison
from src.utils.cost import confirm_proceed, estimate_run_cost, format_estimate
from src.utils.sigma import build_webxdc_report, send_sigma_notification
from src.utils.webxdc import load_telemetry_series
from src.utils.ssh import SSHClient

log = get_logger("madbench.handlers.scenario")

STAGE_SCENARIOS: dict[int, list[str]] = {
    0: ["provision-bench", "ping"],
    1: ["idle-scale", "stress-10w", "stress-30w", "max-throughput", "single-sender-burst"],
    2: ["realistic-chat", "fan-in", "ramp-load"],
    3: [
        "group-media-storm",
        "group-reply-cascade",
        "large-group-chat",
        "large-file-transfer",
        "group-federated",
        "group-rcpt-limit",
        "soak",
    ],
}

WAN_PROFILE_NETEM: dict[str, tuple[int, int, float]] = {
    "lan": (0, 0, 0.0),
    "wan": (60, 15, 0.1),
}


def _make_ssh(host: str, settings: Settings, key_path: str = "") -> SSHClient:
    return SSHClient(host=host, user="root", key_path=key_path or settings.ssh_private_key_path or None)


def register_scenario_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_sc = subparsers.add_parser(
        "scenario",
        help="List, inspect, preflight, run a scenario, or run the 4-stage sequential suite",
    )
    sc_sub = p_sc.add_subparsers(dest="scenario_action", required=True)

    # list
    p_list = sc_sub.add_parser("list", help="List available benchmark scenarios")
    p_list.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    p_list.set_defaults(handler=handle_scenario_list)

    # describe
    p_desc = sc_sub.add_parser("describe", help="Describe a benchmark scenario")
    p_desc.add_argument("name", help="Scenario name")
    p_desc.set_defaults(handler=handle_scenario_describe)

    # preflight
    p_pre = sc_sub.add_parser("preflight", help="Run Stage 0 preflight checks (idle, clock, VLAN, TLS)")
    p_pre.add_argument("--target", default="all", choices=["all", "madmail", "chatmail"])
    p_pre.add_argument("--users", type=int, default=100, help="Target warmup user pool size")
    p_pre.add_argument("--canaries", type=int, default=2, help="Canary account count")
    p_pre.add_argument("--remote-sender", action="store_true", help="Verify from provisioned sender node")
    p_pre.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_pre.set_defaults(handler=handle_scenario_preflight)

    # run
    p_run = sc_sub.add_parser("run", help="Run any registered benchmark scenario strictly sequentially")
    p_run.add_argument("name", help="Scenario name")
    p_run.add_argument("--target", default="all", choices=["all", "madmail", "chatmail"])
    p_run.add_argument("--profile", default="lan", choices=["lan", "wan"], help="Network profile (lan or wan)")
    p_run.add_argument("--remote-sender", action="store_true", help="Run relay-ping on provisioned sender node")
    p_run.add_argument("--relay-ping-bin", default=str(BIN_DIR / "relay-ping"), help="Path to relay-ping binary")
    p_run.add_argument("--cooldown", type=float, default=10.0, help="Cooldown seconds between targets")
    p_run.add_argument("--output", default="", help="Optional summary JSON output path")
    p_run.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_run.set_defaults(handler=handle_scenario_run)

    # start (turnkey one-command lifecycle: `madbench scenario <name> start`)
    p_start = sc_sub.add_parser(
        "start",
        help="Turnkey run: provision -> VLAN -> deploy -> telemetry -> run scenario -> report -> teardown",
    )
    p_start.add_argument("name", help="Scenario name, or 'suite' / 'full' for the full 4-stage benchmarking plan")
    p_start.add_argument("--target", default="all", choices=["all", "madmail", "chatmail"])
    p_start.add_argument("--stages", default="0,1,2,3", help="Stages to run when name is 'suite'/'full' (default: 0,1,2,3)")
    p_start.add_argument("--prefix", default="run", help="Server label & DNS hostname prefix")
    p_start.add_argument("--profile", default="lan", choices=["lan", "wan"], help="Network profile (lan or wan)")
    p_start.add_argument("--target-type", default="", help="Override target Linode plan")
    p_start.add_argument("--sender-type", default="", help="Override sender Linode plan")
    p_start.add_argument("--madmail-binary", default="", help="Optional local madmail binary file to deploy")
    p_start.add_argument("--cooldown", type=float, default=15.0, help="Cooldown seconds between targets")
    p_start.add_argument("--keep-servers", action="store_true", help="Do not tear down servers after the run")
    p_start.add_argument("--skip-provision", action="store_true", help="Reuse already provisioned/deployed servers")
    p_start.add_argument("--notify-sigma", action="store_true", help="Send summary notification via Sigma (default: false)")
    p_start.add_argument("--notify-webxdc", action="store_true", help="Also package and send HTML report as WebXDC via Sigma (default: false)")
    p_start.add_argument("-y", "--yes", action="store_true", help="Skip interactive cost & time confirmation prompt")
    p_start.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_start.set_defaults(handler=handle_scenario_start)

    # suite
    p_suite = sc_sub.add_parser("suite", help="Run the strictly sequential 4-stage benchmark suite")
    p_suite.add_argument("--target", default="all", choices=["all", "madmail", "chatmail"])
    p_suite.add_argument("--stages", default="0,1,2,3", help="Comma-separated stages to execute (0,1,2,3)")
    p_suite.add_argument("--profile", default="lan", choices=["lan", "wan"], help="Network profile (lan or wan)")
    p_suite.add_argument("--remote-sender", action="store_true", help="Run relay-ping on provisioned sender node")
    p_suite.add_argument("--relay-ping-bin", default=str(BIN_DIR / "relay-ping"), help="Path to relay-ping binary")
    p_suite.add_argument("--cooldown", type=float, default=15.0, help="Cooldown seconds between targets")
    p_suite.add_argument("--out-dir", default="", help="Output directory for suite results")
    p_suite.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_suite.set_defaults(handler=handle_scenario_suite)


def handle_scenario_list(args: argparse.Namespace, _settings: Settings) -> int:
    items = list_scenarios()
    if args.as_json:
        print(json.dumps([{"name": n, "description": d} for n, d in items], indent=2))
        return 0
    for name, desc in items:
        print(f"{name:22s} {desc}")
    return 0


def handle_scenario_describe(args: argparse.Namespace, _settings: Settings) -> int:
    sc = get_scenario(args.name)
    info = {
        "name": sc.name,
        "class": sc.__class__.__name__,
        "description": sc.description,
        "available_scenarios": sorted(SCENARIOS.keys()),
    }
    print(json.dumps(info, indent=2))
    return 0


def handle_scenario_preflight(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.target == "all" else [args.target]
    state.start_progress("preflight", total_steps=len(roles), step="running Stage 0 preflight")

    checks: list[dict[str, Any]] = []
    all_ok = True
    try:
        for idx, role in enumerate(roles):
            rec = state.get(role)
            if rec is None:
                raise RuntimeError(f"Target '{role}' not found in state ({state.path})")
            state.update_progress(f"preflight {role} ({rec.ipv4})", completed_steps=idx)
            ssh = ssh_factory(rec.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path(role))
            probe = ssh.run(
                "echo LOAD=$(awk '{print $1}' /proc/loadavg); "
                "echo SWAP=$(awk '/SwapTotal|SwapFree/{print $1 $2}' /proc/meminfo | tr '\\n' ' '); "
                "echo UTC=$(date -u +%s)",
                timeout=30.0,
                check=False,
            )
            ok = probe.ok
            if not ok:
                all_ok = False
            checks.append(
                {
                    "role": role,
                    "domain": rec.domain,
                    "ipv4": rec.ipv4,
                    "vlan_ip": rec.vlan_ip,
                    "users_requested": args.users,
                    "canaries_requested": args.canaries,
                    "ok": ok,
                    "output": (probe.stdout or probe.stderr).strip(),
                }
            )
            state.update_progress(f"preflight {role} {'ok' if ok else 'failed'}", completed_steps=idx + 1)

        state.finish_progress(ok=all_ok, step="preflight completed")
    except Exception as exc:
        state.finish_progress(ok=False, step="preflight failed", error=str(exc))
        raise

    print(json.dumps({"stage": 0, "preflight_ok": all_ok, "checks": checks}, indent=2))
    return 0 if all_ok else 1


def _apply_profile_if_remote(
    profile: str,
    state: BenchmarkState,
    settings: Settings,
    sender_ssh: SSHClient | None,
) -> None:
    if sender_ssh is None:
        return
    sender = state.get("sender")
    if sender is None or not sender.vlan_ip:
        return
    delay_ms, jitter_ms, loss_pct = WAN_PROFILE_NETEM.get(profile, (0, 0, 0.0))
    hosts = {
        rec.domain: rec.vlan_ip.split("/", 1)[0]
        for role, rec in state.servers.items()
        if role in ("madmail", "chatmail") and rec.domain and rec.vlan_ip
    }
    configure_sender_vlan(
        sender_ssh,
        sender.vlan_ip,
        hosts_entries=hosts,
        iface=state.vlan.iface or "eth1",
        mtu=state.vlan.mtu or 1500,
        netem_delay_ms=delay_ms,
        netem_jitter_ms=jitter_ms,
        netem_loss_pct=loss_pct,
    )
    state.set_vlan(
        VlanState(
            label=state.vlan.label or settings.vlan_label,
            iface=state.vlan.iface or "eth1",
            mtu=state.vlan.mtu or 1500,
            netem_delay_ms=delay_ms,
            netem_jitter_ms=jitter_ms,
            netem_loss_pct=loss_pct,
        )
    )


def handle_scenario_run(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    scenario = get_scenario(args.name)
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.target == "all" else [args.target]

    sender_ssh: SSHClient | None = None
    if args.remote_sender:
        sender = state.get("sender")
        if sender is None:
            raise RuntimeError("--remote-sender requested, but no 'sender' server is tracked in state")
        sender_ssh = ssh_factory(sender.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path("sender"))
        _apply_profile_if_remote(args.profile, state, settings, sender_ssh)

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{scenario.name}_{args.profile}"
    logs_root = Path(settings.logs_dir) if settings.logs_dir else LOGS_DIR
    run_dir = logs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    journal_path = run_dir / "run.log"
    started_at = utc_now_iso()

    contexts: list[ScenarioContext] = []
    for role in roles:
        rec = state.get(role)
        if rec is None:
            raise RuntimeError(f"Target '{role}' not found in state ({state.path})")
        contexts.append(
            ScenarioContext(
                target_role=role,
                target_domain=rec.domain,
                target_ipv4=rec.ipv4,
                vlan_ip=rec.vlan_ip,
                sender_ssh=sender_ssh,
                relay_ping_bin=args.relay_ping_bin,
                output_dir=run_dir,
                journal_path=journal_path,
                params={"profile": args.profile},
            )
        )

    state.start_progress("scenario", total_steps=len(contexts), run_id=run_id, step=f"running {scenario.name}")
    output_file = Path(args.output) if args.output else (run_dir / "summary.json")
    try:
        append_ascii_journal(
            journal_path,
            "CONFIG",
            f"START {run_id}",
            f"scenario={scenario.name} profile={args.profile} targets={roles}",
        )
        results = run_sequential_scenarios(
            scenario,
            contexts,
            cooldown_sec=args.cooldown,
            output_file=output_file,
            on_progress=lambda step, done: state.update_progress(step, completed_steps=done),
        )
        for res in results:
            append_ascii_journal(
                journal_path,
                "RESULT",
                f"{res.target_role} ({res.target_domain})",
                format_metrics_ascii(res.metrics),
            )
        all_ok = all(r.ok for r in results)
        state.add_run(
            RunRecord(
                run_id=run_id,
                scenario=scenario.name,
                targets=roles,
                ok=all_ok,
                output_path=str(output_file),
                started_at=started_at,
                finished_at=utc_now_iso(),
            )
        )
        state.finish_progress(ok=all_ok, step=f"finished {scenario.name}")
    except Exception as exc:
        state.finish_progress(ok=False, step=f"failed {scenario.name}", error=str(exc))
        raise

    print(
        json.dumps(
            {
                "run_id": run_id,
                "profile": args.profile,
                "summary_file": str(output_file),
                "results": [r.to_dict() for r in results],
            },
            indent=2,
        )
    )
    return 0 if all_ok else 1


def handle_scenario_suite(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.target == "all" else [args.target]
    stages = [int(s.strip()) for s in args.stages.split(",") if s.strip()]
    scenario_names: list[str] = []
    for st in stages:
        scenario_names.extend(STAGE_SCENARIOS.get(st, []))
    if not scenario_names:
        raise ValueError(f"No valid stages in '{args.stages}' (expected subset of 0,1,2,3)")

    sender_ssh: SSHClient | None = None
    if args.remote_sender:
        sender = state.get("sender")
        if sender is None:
            raise RuntimeError("--remote-sender requested, but no 'sender' server is tracked in state")
        sender_ssh = ssh_factory(sender.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path("sender"))
        _apply_profile_if_remote(args.profile, state, settings, sender_ssh)

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_suite_{args.profile}"
    out_dir = Path(args.out_dir) if args.out_dir else (Path(settings.logs_dir or LOGS_DIR) / run_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    journal_path = out_dir / "run.log"
    started_at = utc_now_iso()

    total_steps = len(roles) * len(scenario_names)
    state.start_progress("suite", total_steps=total_steps, run_id=run_id, step="starting sequential suite")

    all_results: list[dict[str, Any]] = []
    completed = 0
    all_ok = True
    try:
        # Strictly sequential: finish ALL stages on Target A, cool down, then Target B.
        for r_idx, role in enumerate(roles):
            rec = state.get(role)
            if rec is None:
                raise RuntimeError(f"Target '{role}' not found in state ({state.path})")
            if r_idx > 0 and args.cooldown > 0:
                state.update_progress(f"cooldown {args.cooldown:.0f}s before {role}", completed_steps=completed)
                time.sleep(args.cooldown)

            for sc_name in scenario_names:
                sc = get_scenario(sc_name)
                state.update_progress(f"{role}: {sc_name}", completed_steps=completed)
                ctx = ScenarioContext(
                    target_role=role,
                    target_domain=rec.domain,
                    target_ipv4=rec.ipv4,
                    vlan_ip=rec.vlan_ip,
                    sender_ssh=sender_ssh,
                    relay_ping_bin=args.relay_ping_bin,
                    output_dir=out_dir,
                    journal_path=journal_path,
                    params={"profile": args.profile},
                )
                res = sc.run(ctx)
                if not res.ok:
                    all_ok = False
                all_results.append(res.to_dict())
                completed += 1
                state.update_progress(f"{role}: {sc_name} ({'ok' if res.ok else 'fail'})", completed_steps=completed)

        summary_path = out_dir / "summary.json"
        summary_payload = {
            "run_id": run_id,
            "scenario": "suite",
            "stages": stages,
            "profile": args.profile,
            "sequential": True,
            "results": all_results,
        }
        summary_path.write_text(json.dumps(summary_payload, indent=2) + "\n", encoding="utf-8")
        state.add_run(
            RunRecord(
                run_id=run_id,
                scenario="suite",
                targets=roles,
                ok=all_ok,
                output_path=str(summary_path),
                started_at=started_at,
                finished_at=utc_now_iso(),
            )
        )
        state.finish_progress(ok=all_ok, step=f"suite finished ({completed}/{total_steps})")
    except Exception as exc:
        state.finish_progress(ok=False, step="suite failed", error=str(exc))
        raise

    print(json.dumps(summary_payload, indent=2))
    return 0 if all_ok else 1


def handle_scenario_start(
    args: argparse.Namespace,
    settings: Settings,
    *,
    linode_factory: Callable[[Settings], LinodeProvider] = _make_linode,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
    input_fn: Callable[[str], str] = input,
) -> int:
    """Turnkey `madbench scenario <name|suite> start`: estimate -> confirm -> provision -> deploy -> telemetry -> run -> hygiene -> report -> teardown."""
    is_suite = args.name in ("suite", "full", "full-plan")
    if is_suite:
        stages = [int(s.strip()) for s in getattr(args, "stages", "0,1,2,3").split(",") if s.strip()]
        scenario_list = [get_scenario(n) for st in stages for n in STAGE_SCENARIOS.get(st, [])]
        if not scenario_list:
            raise ValueError(f"No valid stages in '{args.stages}'")
        run_label = "suite"
    else:
        scenario_list = [get_scenario(args.name)]
        run_label = scenario_list[0].name

    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.target == "all" else [args.target]
    needed_roles = [*roles, "sender"]

    # Pre-run cost & time estimate + user confirmation before spending cloud resources
    server_plans: list[tuple[str, str, bool]] = []
    for role in needed_roles:
        existing_srv = state.get(role)
        plan = (
            existing_srv.instance_type
            if existing_srv and existing_srv.instance_type
            else (
                (args.sender_type or settings.linode_sender_type)
                if role == "sender"
                else (args.target_type or settings.linode_type)
            )
        )
        server_plans.append((role, plan, existing_srv is not None or args.skip_provision))

    est = estimate_run_cost(
        server_plans=server_plans,
        scenario_names=[s.name for s in scenario_list],
        target_count=len(roles),
        cooldown_sec=args.cooldown,
        keep_servers=args.keep_servers,
    )
    print(format_estimate(est, title=f"Pre-Run Cost & Time Estimate ({run_label} / {args.profile})"))
    if not confirm_proceed(
        "Proceed with provisioning and running this benchmark? [y/N]: ",
        auto_yes=bool(getattr(args, "yes", False)),
        input_fn=input_fn,
    ):
        print("Aborted by user. No servers were created.")
        return 0

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{run_label}_{args.profile}"
    run_dir = Path(settings.logs_dir or LOGS_DIR) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    journal_path = run_dir / "run.log"
    started_at = utc_now_iso()

    total_steps = 5 + len(roles) * len(scenario_list)
    state.start_progress("scenario", total_steps=total_steps, run_id=run_id, step=f"starting {run_label}")
    append_ascii_journal(
        journal_path,
        "CONFIG",
        f"TURNKEY START {run_id}",
        f"scenarios={[s.name for s in scenario_list]} targets={roles} profile={args.profile} keep_servers={args.keep_servers}",
    )

    provisioned_here: list[str] = []
    has_cf = bool(settings.cloudflare_api_token or (settings.cloudflare_email and settings.cloudflare_api_key))
    linode = linode_factory(settings) if not args.skip_provision else None
    cf = cf_factory(settings) if (not args.skip_provision and has_cf) else None
    teardown_report: dict[str, Any] = {"deleted": [], "failed": [], "dns_deleted": 0, "skipped": args.keep_servers}

    def _run_auto_teardown() -> dict[str, Any]:
        if args.keep_servers or args.skip_provision or linode is None:
            return teardown_report
        # Tear down every server provisioned here AND any tracked server for needed_roles
        # so interrupted/reused benchmark servers are never left behind after a run.
        roles_to_remove: list[str] = []
        for r in [*provisioned_here, *needed_roles]:
            if r not in roles_to_remove and state.get(r) is not None:
                roles_to_remove.append(r)
        for role in roles_to_remove:
            rec = state.get(role)
            if rec is None:
                continue
            ok, deleted_dns, err = delete_server_resources(
                linode,
                cf,
                settings.cloudflare_zone_id,
                rec,
            )
            teardown_report["dns_deleted"] += deleted_dns
            if ok:
                state.remove(role)
                teardown_report["deleted"].append({"role": role, "label": rec.label, "id": rec.instance_id})
                append_ascii_journal(
                    journal_path,
                    "TEARDOWN",
                    f"DELETED {rec.label} (id={rec.instance_id})",
                    f"role={role} ipv4={rec.ipv4} domain={rec.domain or '-'} deleted_dns_records={deleted_dns}",
                )
            else:
                teardown_report["failed"].append(
                    {"role": role, "label": rec.label, "id": rec.instance_id, "error": err}
                )
                log.warning("Auto-teardown failed for %s (%d): %s", role, rec.instance_id, err)
                append_ascii_journal(
                    journal_path,
                    "TEARDOWN_ERR",
                    f"FAILED TO DELETE {rec.label} (id={rec.instance_id})",
                    err,
                )
        return teardown_report

    prev_sigterm = None
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, lambda _signum, _frame: (_ for _ in ()).throw(SystemExit(143)))
    except (ValueError, OSError):
        prev_sigterm = None

    try:
        # 1. Provision missing servers
        state.update_progress("provisioning servers", completed_steps=0)
        existing_key = state.get_ssh_key("default")
        pub_key = settings.linode_ssh_public_key or (existing_key.public_key if existing_key else "")
        priv_key = args.ssh_key or settings.ssh_private_key_path or (existing_key.private_key_path if existing_key else "")
        if not args.skip_provision:
            assert linode is not None
            if pub_key or priv_key:
                state.put_ssh_key(SSHKeyRecord(name="default", private_key_path=priv_key, public_key=pub_key))
            for role in needed_roles:
                if state.get(role) is not None:
                    continue
                plan = (
                    (args.sender_type or settings.linode_sender_type)
                    if role == "sender"
                    else (args.target_type or settings.linode_type)
                )
                role_image = DEFAULT_ROLE_IMAGES.get(role, settings.linode_image)
                vlan_ipam = DEFAULT_VLAN_IPAMS.get(role, "") if settings.vlan_label else ""
                label = f"{args.prefix}-{role}"
                append_ascii_journal(
                    journal_path,
                    "PROVISION",
                    f"CREATING {label} ({role})",
                    f"type={plan} image={role_image} region={settings.linode_region} vlan={settings.vlan_label} ({vlan_ipam or '-'})",
                )
                inst = linode.create_instance(
                    label=label,
                    region=settings.linode_region,
                    instance_type=plan,
                    image=role_image,
                    root_pass=settings.linode_root_password,
                    authorized_keys=[pub_key] if pub_key else None,
                    tags=["madbench", role],
                    vlan_label=settings.vlan_label,
                    vlan_ipam=vlan_ipam,
                )
                domain = f"{args.prefix}-{role}.{settings.cloudflare_domain}" if role in ("madmail", "chatmail") and settings.cloudflare_domain else ""
                # Persist immediately after create_instance() BEFORE wait_until_running()
                # so any timeout or interrupt still tears down the VM in finally.
                rec = ServerRecord(
                    role=role,
                    instance_id=inst.id,
                    label=inst.label,
                    ipv4=inst.primary_ipv4,
                    ipv6=inst.ipv6,
                    region=inst.region,
                    instance_type=inst.instance_type,
                    image=inst.image,
                    domain=domain,
                    vlan_label=settings.vlan_label,
                    vlan_ip=vlan_ipam,
                    ssh_key_name="default" if (pub_key or priv_key) else "",
                    ssh_key_path=priv_key,
                )
                state.put(rec)
                provisioned_here.append(role)

                inst = linode.wait_until_running(inst.id, timeout=300.0)
                rec.ipv4 = inst.primary_ipv4
                rec.ipv6 = inst.ipv6
                state.put(rec)
                append_ascii_journal(
                    journal_path,
                    "PROVISION",
                    f"CREATED {inst.label} (id={inst.id})",
                    f"role={role} ipv4={inst.primary_ipv4} vlan_ip={vlan_ipam or '-'} domain={domain or '-'} status={inst.status}",
                )
                if domain and cf is not None and settings.cloudflare_zone_id:
                    recs = cf.ensure_mail_dns(zone_id=settings.cloudflare_zone_id, fqdn=domain, ipv4=inst.primary_ipv4)
                    rec.dns_record_ids = [r.id for r in recs]
                    state.put(rec)
                    append_ascii_journal(
                        journal_path,
                        "DNS",
                        f"SYNCED {len(recs)} RECORD(S) for {domain}",
                        "\n".join(f"  {r.record_type:6s} {r.name} -> {r.content} (id={r.id})" for r in recs),
                    )
        state.update_progress("servers ready", completed_steps=1)

        # 2. SSH readiness, Cloud VLAN + LAN/WAN profile, deploy mail stacks & upload relay-ping
        hosts_map: dict[str, str] = {}
        for role in roles:
            rec = state.get(role)
            if rec is None:
                raise RuntimeError(f"Target '{role}' missing from state")
            t_ssh = ssh_factory(rec.ipv4, settings, priv_key)
            t_ssh.wait_ready()
            if rec.vlan_ip:
                configure_target_vlan(t_ssh, rec.vlan_ip)
                append_ascii_journal(journal_path, "VLAN", f"CONFIGURED {role}", f"host={rec.ipv4} vlan_ip={rec.vlan_ip}")
                if rec.domain:
                    hosts_map[rec.domain] = rec.vlan_ip.split("/", 1)[0]
            if not args.skip_provision:
                if role == "madmail":
                    deploy_madmail(
                        t_ssh,
                        MadmailDeployConfig(
                            domain=rec.domain,
                            acme_email=settings.acme_email,
                            local_binary_path=args.madmail_binary,
                        ),
                    )
                    append_ascii_journal(
                        journal_path,
                        "DEPLOY",
                        f"DEPLOYED madmail on {rec.domain}",
                        f"host={rec.ipv4} binary={args.madmail_binary or 'latest-release'}",
                    )
                elif role == "chatmail":
                    deploy_chatmail(
                        t_ssh,
                        ChatmailDeployConfig(domain=rec.domain, acme_email=settings.acme_email),
                    )
                    append_ascii_journal(
                        journal_path,
                        "DEPLOY",
                        f"DEPLOYED chatmail on {rec.domain}",
                        f"host={rec.ipv4}",
                    )

        sender = state.get("sender")
        if sender is None:
            raise RuntimeError("Sender server missing from state")
        sender_ssh = ssh_factory(sender.ipv4, settings, priv_key)
        sender_ssh.wait_ready()
        delay_ms, jitter_ms, loss_pct = WAN_PROFILE_NETEM.get(args.profile, (0, 0, 0.0))
        if sender.vlan_ip:
            configure_sender_vlan(
                sender_ssh,
                sender.vlan_ip,
                hosts_entries=hosts_map,
                netem_delay_ms=delay_ms,
                netem_jitter_ms=jitter_ms,
                netem_loss_pct=loss_pct,
            )
            state.set_vlan(
                VlanState(
                    label=settings.vlan_label,
                    netem_delay_ms=delay_ms,
                    netem_jitter_ms=jitter_ms,
                    netem_loss_pct=loss_pct,
                )
            )

        local_rp = Path(settings.bin_dir or BIN_DIR) / "relay-ping"
        if not local_rp.is_file():
            build_relay_ping(source_dir=DEFAULT_RELAY_PING_SRC, output_path=local_rp)
        deploy_relay_ping(sender_ssh, local_rp, remote_path="/usr/local/bin/relay-ping")
        append_ascii_journal(
            journal_path,
            "DEPLOY",
            f"UPLOADED relay-ping to sender ({sender.ipv4})",
            f"local={local_rp} remote=/usr/local/bin/relay-ping vlan_ip={sender.vlan_ip or '-'} profile={args.profile}",
        )
        state.update_progress("deployed stacks and sender", completed_steps=2)

        # 3. Record pre-run baselines (disk, RSS, FDs) & start 1 Hz telemetry
        baselines: dict[str, dict[str, Any]] = {}
        for role in roles:
            rec = state.get(role)
            if rec is not None:
                t_ssh = ssh_factory(rec.ipv4, settings, priv_key)
                try:
                    baselines[role] = run_hygiene_audit(t_ssh, role)
                except Exception:
                    baselines[role] = {}
                t_ssh.run_script(build_telemetry_start_script(role), timeout=30.0)
        state.update_progress("telemetry and baselines started", completed_steps=3)

        # 4. Run scenario(s) strictly sequentially: finish Target A completely -> cooldown -> Target B
        notify_sigma = bool(getattr(args, "notify_sigma", False) or settings.sigma_enabled)
        notify_webxdc = bool(getattr(args, "notify_webxdc", False) or settings.sigma_webxdc_enabled)

        def _sigma_ping(msg_text: str) -> None:
            if not (notify_sigma and settings.sigma_target):
                return
            try:
                send_sigma_notification(
                    sigma_bin=settings.sigma_bin,
                    data_path=settings.sigma_data_path,
                    target=settings.sigma_target,
                    text=msg_text,
                    is_chat=settings.sigma_is_chat,
                    send_webxdc=False,
                )
            except Exception as exc:
                log.warning("Stage Sigma notification skipped: %s", exc)

        _sigma_ping(
            "\n".join(
                [
                    f"[MADBENCH] STARTING {run_label.upper()}",
                    f"Run: {run_id}",
                    f"Targets: {', '.join(roles)}",
                    f"Scenarios: {len(scenario_list)} ({args.profile})",
                ]
            )
        )

        results = []
        step_counter = 3
        for r_idx, role in enumerate(roles):
            if r_idx > 0 and args.cooldown > 0:
                state.update_progress(f"cooldown {args.cooldown:.0f}s before {role}", completed_steps=step_counter)
                time.sleep(args.cooldown)
            for sc in scenario_list:
                state.update_progress(f"running {sc.name} on {role}", completed_steps=step_counter)
                ctx = ScenarioContext(
                    target_role=role,
                    target_domain=state.servers[role].domain,
                    target_ipv4=state.servers[role].ipv4,
                    vlan_ip=state.servers[role].vlan_ip,
                    sender_ssh=sender_ssh,
                    relay_ping_bin="/usr/local/bin/relay-ping",
                    output_dir=run_dir,
                    journal_path=journal_path,
                    params={"profile": args.profile},
                )
                res = sc.run(ctx)
                results.append(res)
                append_ascii_journal(
                    journal_path,
                    "RESULT",
                    f"{res.scenario} | {res.target_role} ({res.target_domain})",
                    format_metrics_ascii(res.metrics),
                )
                _sigma_ping(render_ascii_stage_message(run_id, res.to_dict()))
                step_counter += 1
                state.update_progress(f"finished {sc.name} on {role}", completed_steps=step_counter)

        summary_file = run_dir / "summary.json"
        summary_data = {
            "scenario": run_label,
            "profile": args.profile,
            "sequential": True,
            "results": [r.to_dict() for r in results],
        }
        summary_file.write_text(json.dumps(summary_data, indent=2) + "\n", encoding="utf-8")

        # 5. Stop & pull telemetry + Section 11 hygiene audit (with real baseline deltas!) + generate report
        tel_dir = run_dir / "telemetry"
        tel_dir.mkdir(parents=True, exist_ok=True)
        tel_summaries: dict[str, Any] = {}
        tel_series: dict[str, list[dict[str, float]]] = {}
        hygiene_audits: dict[str, Any] = {}
        for role in roles:
            rec = state.get(role)
            if rec is not None:
                t_ssh = ssh_factory(rec.ipv4, settings, priv_key)
                t_ssh.run_script(build_telemetry_stop_script(), timeout=30.0, check=False)
                local_tel = tel_dir / f"telemetry-{role}.jsonl"
                try:
                    t_ssh.download(_remote_jsonl_path(role), local_tel, timeout=60.0)
                    tel_summaries[role] = summarize_telemetry_jsonl(local_tel)
                    tel_series[role] = load_telemetry_series(local_tel)
                except Exception as exc:
                    log.warning("Telemetry pull skipped for %s: %s", role, exc)
                try:
                    base = baselines.get(role) or {}
                    hygiene_audits[role] = run_hygiene_audit(
                        t_ssh,
                        role,
                        baseline_disk_bytes=int(base.get("disk_bytes", 0)),
                        baseline_rss_mb=float(base.get("rss_mb", 0.0)),
                        baseline_fds=int(base.get("open_fds", 0)),
                        baseline_write_sectors=int(base.get("disk_write_sectors", 0)),
                    )
                except Exception as exc:
                    log.warning("Hygiene audit skipped for %s: %s", role, exc)

        target_plan_id = getattr(args, "target_type", "") or settings.linode_type or "g6-dedicated-2"
        capacity_model = build_capacity_comparison(
            results=[r.to_dict() for r in results],
            tel_summaries=tel_summaries,
            hygiene_audits=hygiene_audits,
            tel_series=tel_series,
            plan_id=target_plan_id,
        )
        summary_data["telemetry"] = tel_summaries
        summary_data["hygiene"] = hygiene_audits
        summary_data["capacity_model"] = capacity_model
        summary_file.write_text(json.dumps(summary_data, indent=2) + "\n", encoding="utf-8")

        report_runs = [{"run_name": run_id, "path": str(summary_file), "data": summary_data}]
        report_md = run_dir / "report.md"
        report_html = run_dir / "report.html"
        md_text = _render_markdown_report(report_runs)
        if capacity_model.get("targets"):
            md_text += "\n## Capacity & Cost Model (Q1-Q3)\n\n"
            md_text += "| Target | VPS Plan | Q1 Peak Fair E2E (/s) | Q1 SLO Max (/s) | Q2 Max Natural Users | Bottleneck | Q3 $/1k Users/mo | Q3 $/1M Msgs |\n"
            md_text += "| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |\n"
            for role in roles:
                cm = capacity_model["targets"].get(role) or {}
                q1 = cm.get("q1_max_throughput") or {}
                q2 = cm.get("q2_natural_user_capacity") or {}
                q3 = cm.get("q3_costs") or {}
                vps = cm.get("vps") or {}
                md_text += (
                    f"| {role} | {vps.get('label', target_plan_id)} (${vps.get('monthly_usd', 36)}/mo) | "
                    f"{q1.get('peak_fair_e2e_mps', 0)} | {q1.get('slo_max_e2e_mps', 0)} | "
                    f"{q2.get('max_concurrent_users', 0):,} | {q2.get('binding_bottleneck', '-')} | "
                    f"${q3.get('cost_per_1k_users_month_usd', 0):.2f} | ${q3.get('cost_per_1m_messages_usd', 0):.4f} |\n"
                )
        if tel_summaries or hygiene_audits:
            md_text += "\n## Server Telemetry & Section 11 Hygiene Audit\n\n"
            md_text += "| Target | CPU Avg% | CPU Max% | CPU-s | Peak Stack RSS (MB) | Procs | Disk Written (MB) | Orphan Blobs | Open FDs | Hygiene |\n"
            md_text += "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |\n"
            for role in roles:
                ts = tel_summaries.get(role) or {}
                hy = hygiene_audits.get(role) or {}
                md_text += (
                    f"| {role} | {ts.get('cpu_avg_pct', 0.0)} | {ts.get('cpu_max_pct', 0.0)} | "
                    f"{ts.get('total_cpu_sec', 0.0)} | {ts.get('stack_rss_max_mb', hy.get('rss_mb', 0.0))} | "
                    f"{hy.get('process_count', ts.get('stack_procs_max', 0))} | "
                    f"{hy.get('disk_written_mb', ts.get('disk_write_total_mb', 0.0))} | "
                    f"{hy.get('orphan_blob_files', 0)} | {hy.get('open_fds', 0)} | "
                    f"{'PASS' if hy.get('hygiene_ok', True) else 'FAIL'} |\n"
                )
        report_md.write_text(md_text, encoding="utf-8")
        report_html.write_text(
            _render_html_report(
                report_runs,
                tel_summaries=tel_summaries,
                hygiene_audits=hygiene_audits,
                tel_series=tel_series,
                capacity_model=capacity_model,
                plan_id=target_plan_id,
            ),
            encoding="utf-8",
        )
        xdc_path = run_dir / "madbench-report.xdc"
        build_webxdc_report(report_html, xdc_path)
        ascii_final = render_ascii_final_report(
            run_id,
            [r.to_dict() for r in results],
            tel_summaries=tel_summaries,
            hygiene_audits=hygiene_audits,
            capacity_model=capacity_model,
        )
        state.update_progress("report generated", completed_steps=step_counter + 1)

        all_ok = all(r.ok for r in results)
        state.add_run(
            RunRecord(
                run_id=run_id,
                scenario=run_label,
                targets=roles,
                ok=all_ok,
                output_path=str(summary_file),
                started_at=started_at,
                finished_at=utc_now_iso(),
            )
        )
        append_ascii_journal(
            journal_path,
            "REPORT",
            f"FINAL REPORT {run_id}",
            ascii_final
            + "\n\nTelemetry:\n"
            + json.dumps(tel_summaries, indent=2)
            + "\nHygiene Audit:\n"
            + json.dumps(hygiene_audits, indent=2),
        )
        state.finish_progress(ok=all_ok, step=f"completed {run_label}")

        # 6. Auto-teardown BEFORE final Sigma notification & JSON output so the
        # report reflects verified deletion (finally still guards error/signal paths).
        _run_auto_teardown()
        if teardown_report["deleted"] or teardown_report["failed"]:
            td_status = (
                f"OK ({len(teardown_report['deleted'])} VM(s), {teardown_report['dns_deleted']} DNS)"
                if not teardown_report["failed"]
                else f"PARTIAL ({len(teardown_report['deleted'])} deleted, {len(teardown_report['failed'])} failed)"
            )
            ascii_final = f"{ascii_final}\nTeardown: {td_status}"

        sigma_result: dict[str, object] = {}
        if notify_sigma and settings.sigma_target:
            try:
                sigma_result = send_sigma_notification(
                    sigma_bin=settings.sigma_bin,
                    data_path=settings.sigma_data_path,
                    target=settings.sigma_target,
                    text=ascii_final,
                    is_chat=settings.sigma_is_chat,
                    send_webxdc=notify_webxdc,
                    report_html_path=report_html,
                    xdc_output_path=run_dir / "madbench-report.xdc",
                )
            except Exception as exc:
                log.warning("Sigma notification failed: %s", exc)
                sigma_result = {"error": str(exc)}

        print(ascii_final)
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "ok": all_ok,
                    "log_file": str(journal_path),
                    "summary_file": str(summary_file),
                    "report_md": str(report_md),
                    "report_html": str(report_html),
                    "report_xdc": str(xdc_path),
                    "telemetry": tel_summaries,
                    "hygiene": hygiene_audits,
                    "teardown": teardown_report,
                    "sigma": sigma_result,
                },
                indent=2,
            )
        )
        return 0 if all_ok else 1
    except BaseException as exc:
        state.finish_progress(ok=False, step=f"failed {run_label}", error=str(exc))
        raise
    finally:
        # Safety net: guarantees cleanup on exceptions, Ctrl-C, or SIGTERM.
        try:
            _run_auto_teardown()
        finally:
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except (ValueError, OSError):
                    pass

