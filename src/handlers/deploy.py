"""CLI handlers for deploying Madmail/Chatmail Relay and updating the Madmail binary."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable

from src.deployer.chatmail import ChatmailDeployConfig, deploy_chatmail
from src.deployer.madmail import MadmailDeployConfig, deploy_madmail, update_madmail_binary
from src.deployer.relay_ping import (
    DEFAULT_RELAY_PING_OUT,
    DEFAULT_RELAY_PING_SRC,
    build_relay_ping,
    deploy_relay_ping,
)
from src.logger import get_logger
from src.providers.cloudflare import CloudflareProvider
from src.settings import Settings
from src.state import ArtifactRecord, BenchmarkState, utc_now_iso
from src.utils.ssh import SSHClient

log = get_logger("madbench.handlers.deploy")


def _make_cloudflare(settings: Settings) -> CloudflareProvider:
    return CloudflareProvider(
        api_token=settings.cloudflare_api_token,
        auth_email=settings.cloudflare_email,
        auth_key=settings.cloudflare_api_key,
    )


def _make_ssh(host: str, settings: Settings, key_path: str = "") -> SSHClient:
    return SSHClient(host=host, user="root", key_path=key_path or settings.ssh_private_key_path or None)


def register_deploy_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_dep = subparsers.add_parser("deploy", help="Deploy Madmail and/or Chatmail Relay onto provisioned servers")
    p_dep.add_argument("target", choices=["madmail", "chatmail", "all"], help="Which server stack to deploy")
    p_dep.add_argument("--acme-email", default="", help="ACME email for Let's Encrypt certificates")
    p_dep.add_argument("--madmail-binary", default="", help="Path to a specific local madmail binary file to deploy")
    p_dep.add_argument(
        "--update-bin",
        action="store_true",
        help="Only replace the running madmail binary in-place (requires --madmail-binary)",
    )
    p_dep.add_argument("--target-bin", default="", help="Remote binary path override when using --update-bin")
    p_dep.add_argument("--no-backup", action="store_true", help="Skip saving .bak copy when updating binary")
    p_dep.add_argument("--chatmail-max-spm", type=int, default=None, help="Optional chatmail max_user_send_per_minute")
    p_dep.add_argument("--chatmail-burst", type=int, default=None, help="Optional chatmail max_user_send_burst_size")
    p_dep.add_argument("--skip-dns", action="store_true", help="Skip Cloudflare DNS sync before deployment")
    p_dep.add_argument("--skip-wait-ssh", action="store_true", help="Do not wait for SSH readiness")
    p_dep.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_dep.set_defaults(handler=handle_deploy)

    p_upd = subparsers.add_parser(
        "update-madmail",
        help="Upload a local madmail binary and hot-swap it in-place on the server",
    )
    p_upd.add_argument("--binary", required=True, help="Path to the local madmail binary file")
    p_upd.add_argument("--host", default="", help="Optional server IP/host (defaults to tracked madmail server)")
    p_upd.add_argument("--domain", default="", help="Optional domain for post-update /new health probe")
    p_upd.add_argument("--target-bin", default="", help="Remote binary path override (auto-detected from systemd if omitted)")
    p_upd.add_argument("--no-backup", action="store_true", help="Do not keep a .bak backup of the previous binary")
    p_upd.add_argument("--skip-wait-ssh", action="store_true", help="Do not wait for SSH readiness")
    p_upd.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_upd.add_argument("--json", dest="as_json", action="store_true", help="Output JSON result")
    p_upd.set_defaults(handler=handle_update_madmail)

    p_rp = subparsers.add_parser(
        "build-relay-ping",
        help="Build madbench/tools/relay-ping (and optionally upload to the sender node)",
    )
    p_rp.add_argument("--source-dir", default=str(DEFAULT_RELAY_PING_SRC), help="Path to relay-ping Go module")
    p_rp.add_argument("--output", default=str(DEFAULT_RELAY_PING_OUT), help="Output binary path")
    p_rp.add_argument("--goos", default="linux", help="Target GOOS (default: linux)")
    p_rp.add_argument("--goarch", default="amd64", help="Target GOARCH (default: amd64)")
    p_rp.add_argument("--native", action="store_true", help="Build for current host OS/arch instead of cross-compiling")
    p_rp.add_argument("--test", action="store_true", help="Run `go test ./...` before building")
    p_rp.add_argument("--upload-sender", action="store_true", help="Upload built binary to tracked sender node via SSH")
    p_rp.add_argument("--host", default="", help="Optional explicit host IP to upload the built binary to")
    p_rp.add_argument("--remote-path", default="/usr/local/bin/relay-ping", help="Remote path when uploading")
    p_rp.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_rp.add_argument("--json", dest="as_json", action="store_true", help="Output JSON result")
    p_rp.set_defaults(handler=handle_build_relay_ping)

    p_un = subparsers.add_parser(
        "uninstall",
        help="Stop and uninstall Madmail and/or Chatmail Relay services on provisioned servers",
    )
    p_un.add_argument("target", choices=["madmail", "chatmail", "all"], help="Which server stack to uninstall")
    p_un.add_argument("--purge", action="store_true", help="Also remove binaries, configs, and data directories")
    p_un.add_argument("--skip-wait-ssh", action="store_true", help="Do not wait for SSH readiness")
    p_un.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_un.set_defaults(handler=handle_uninstall)


def handle_deploy(
    args: argparse.Namespace,
    settings: Settings,
    *,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    has_cf = bool(settings.cloudflare_api_token or (settings.cloudflare_email and settings.cloudflare_api_key))
    cf = None if args.skip_dns else (cf_factory(settings) if has_cf else None)
    acme_email = args.acme_email or settings.acme_email

    if args.update_bin and not args.madmail_binary:
        raise ValueError("--update-bin requires --madmail-binary <path>")

    targets = ["madmail", "chatmail"] if args.target == "all" else [args.target]
    for role in targets:
        rec = state.get(role)
        if rec is None:
            raise RuntimeError(f"Target '{role}' is not provisioned in state ({state.path})")
        if not rec.domain:
            raise RuntimeError(f"Target '{role}' has no domain configured in state")

        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key)
        if not args.skip_wait_ssh:
            log.info("Waiting for SSH on %s (%s)...", role, rec.ipv4)
            ssh.wait_ready()

        if role == "madmail":
            if args.update_bin:
                log.info("Updating Madmail binary on %s (%s)...", rec.domain, rec.ipv4)
                upd = update_madmail_binary(
                    ssh,
                    args.madmail_binary,
                    domain=rec.domain,
                    target_binary=args.target_bin,
                    backup=not args.no_backup,
                )
                rec.binary_path = upd.binary_path
                rec.binary_sha256 = upd.sha256
                rec.deployed_at = utc_now_iso()
                state.put(rec)
                log.info(
                    "Madmail binary updated on %s (%s, sha256=%s)",
                    rec.domain,
                    upd.binary_path,
                    upd.sha256 or "unknown",
                )
            else:
                cfg = MadmailDeployConfig(
                    domain=rec.domain,
                    acme_email=acme_email,
                    local_binary_path=args.madmail_binary,
                )
                log.info("Deploying Madmail on %s (%s)...", rec.domain, rec.ipv4)
                res = deploy_madmail(
                    ssh,
                    cfg,
                    cf_provider=cf,
                    zone_id=settings.cloudflare_zone_id,
                    ipv4=rec.ipv4,
                )
                if res.dns_record_ids:
                    rec.dns_record_ids = res.dns_record_ids
                    state.put(rec)
                log.info("Madmail deployed and verified on %s", rec.domain)
        elif role == "chatmail":
            cfg = ChatmailDeployConfig(
                domain=rec.domain,
                acme_email=acme_email,
                max_user_send_per_minute=args.chatmail_max_spm,
                max_user_send_burst_size=args.chatmail_burst,
            )
            log.info("Deploying Chatmail Relay on %s (%s)...", rec.domain, rec.ipv4)
            res = deploy_chatmail(
                ssh,
                cfg,
                cf_provider=cf,
                zone_id=settings.cloudflare_zone_id,
                ipv4=rec.ipv4,
            )
            if res.dns_record_ids:
                rec.dns_record_ids = res.dns_record_ids
                state.put(rec)
            log.info("Chatmail Relay deployed and verified on %s", rec.domain)

    return 0


def handle_update_madmail(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    host = args.host
    domain = args.domain
    if not host:
        state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
        rec = state.get("madmail")
        if rec is None:
            raise RuntimeError(
                f"No 'madmail' server found in state ({state.path}); pass --host <ip> or provision first"
            )
        host = rec.ipv4
        if not domain:
            domain = rec.domain

    ssh = ssh_factory(host, settings, args.ssh_key)
    if not args.skip_wait_ssh:
        log.info("Waiting for SSH on %s...", host)
        ssh.wait_ready()

    log.info("Uploading and hot-swapping Madmail binary '%s' on %s...", args.binary, host)
    res = update_madmail_binary(
        ssh,
        args.binary,
        domain=domain,
        target_binary=args.target_bin,
        backup=not args.no_backup,
    )

    if args.as_json:
        print(
            json.dumps(
                {
                    "host": host,
                    "domain": res.domain,
                    "binary_path": res.binary_path,
                    "sha256": res.sha256,
                    "service_active": res.service_active,
                    "probe_ok": res.probe_ok,
                },
                indent=2,
            )
        )
    else:
        log.info(
            "Updated Madmail binary on %s -> %s (sha256=%s)",
            host,
            res.binary_path,
            res.sha256 or "unknown",
        )
    return 0


def handle_build_relay_ping(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    log.info(
        "Building relay-ping from %s -> %s (%s/%s)",
        args.source_dir,
        args.output,
        "native" if args.native else args.goos,
        "native" if args.native else args.goarch,
    )
    res = build_relay_ping(
        source_dir=args.source_dir,
        output_path=args.output,
        goos=args.goos,
        goarch=args.goarch,
        native=args.native,
        run_tests=args.test,
    )
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    state.put_artifact(
        ArtifactRecord(
            name="relay-ping",
            local_path=res.binary_path,
            sha256=res.sha256,
            goos=res.goos,
            goarch=res.goarch,
        )
    )

    uploaded_to = ""
    if args.upload_sender or args.host:
        host = args.host
        if not host:
            state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
            sender = state.get("sender")
            if sender is None:
                raise RuntimeError(
                    f"--upload-sender requested, but no 'sender' server is tracked in state ({state.path})"
                )
            host = sender.ipv4
        ssh = ssh_factory(host, settings, args.ssh_key)
        deploy_relay_ping(ssh, res.binary_path, remote_path=args.remote_path)
        uploaded_to = f"{host}:{args.remote_path}"
        log.info("Uploaded relay-ping to %s", uploaded_to)

    if args.as_json:
        print(
            json.dumps(
                {
                    "binary_path": res.binary_path,
                    "goos": res.goos,
                    "goarch": res.goarch,
                    "sha256": res.sha256,
                    "tests_ran": res.tests_ran,
                    "uploaded_to": uploaded_to,
                },
                indent=2,
            )
        )
    else:
        log.info("Built relay-ping at %s (sha256=%s)", res.binary_path, res.sha256)
    return 0


def handle_uninstall(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    targets = ["madmail", "chatmail"] if args.target == "all" else [args.target]

    for role in targets:
        rec = state.get(role)
        if rec is None:
            raise RuntimeError(f"Target '{role}' is not provisioned in state ({state.path})")
        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key)
        if not args.skip_wait_ssh:
            ssh.wait_ready()

        if role == "madmail":
            lines = [
                "set -euo pipefail",
                "systemctl disable --now madmail 2>/dev/null || true",
            ]
            if args.purge:
                lines.extend(
                    [
                        "rm -f /usr/local/bin/madmail /usr/local/bin/madmail.bak /etc/systemd/system/madmail.service",
                        "rm -rf /etc/madmail /var/lib/madmail",
                        "systemctl daemon-reload",
                    ]
                )
        else:
            lines = [
                "set -euo pipefail",
                "systemctl disable --now postfix dovecot nginx 2>/dev/null || true",
            ]
            if args.purge:
                lines.append("rm -rf /opt/chatmail-relay")

        ssh.run_script("\n".join(lines) + "\n", timeout=120.0, check=True)
        log.info("Uninstalled %s on %s (purge=%s)", role, rec.ipv4, args.purge)

    return 0
