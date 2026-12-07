"""CLI handlers for infrastructure lifecycle: provision, status, dns, vlan, teardown."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Callable

from src.deployer.relay_ping import DEFAULT_RELAY_PING_SRC, build_relay_ping
from src.deployer.vlan import configure_sender_vlan, configure_target_vlan
from src.logger import get_logger
from src.providers.cloudflare import CloudflareProvider
from src.providers.linode import LinodeProvider
from src.settings import BASE_DIR, BIN_DIR, DATA_DIR, KEYS_DIR, LOGS_DIR, Settings
from src.state import ArtifactRecord, BenchmarkState, SSHKeyRecord, ServerRecord, VlanState
from src.utils.cost import confirm_proceed, estimate_run_cost, format_estimate
from src.utils.sigma import download_and_verify_sigma
from src.utils.ssh import SSHClient

log = get_logger("madbench.handlers.infra")

DEFAULT_VLAN_IPAMS: dict[str, str] = {
    "madmail": "10.100.0.1/16",
    "chatmail": "10.100.0.2/16",
    "sender": "10.100.255.254/16",
}

DEFAULT_ROLE_IMAGES: dict[str, str] = {
    "madmail": "linode/debian13",
    "chatmail": "linode/debian12",
    "sender": "linode/debian12",
}


def _make_linode(settings: Settings) -> LinodeProvider:
    return LinodeProvider(api_token=settings.linode_api_token)


def _make_cloudflare(settings: Settings) -> CloudflareProvider:
    return CloudflareProvider(
        api_token=settings.cloudflare_api_token,
        auth_email=settings.cloudflare_email,
        auth_key=settings.cloudflare_api_key,
    )


def _make_ssh(host: str, settings: Settings, key_path: str = "") -> SSHClient:
    return SSHClient(host=host, user="root", key_path=key_path or settings.ssh_private_key_path or None)


def _load_state(args: argparse.Namespace, settings: Settings) -> BenchmarkState:
    state_path = Path(getattr(args, "state_file", "") or settings.state_file)
    return BenchmarkState(state_path)


def register_infra_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # init
    p_init = subparsers.add_parser(
        "init",
        help="Initialize data dirs, state.json, SSH key in data/keys/, and build relay-ping into data/bin/",
    )
    p_init.add_argument("--ssh-key", default="", help="Use an existing SSH private key instead of generating one")
    p_init.add_argument(
        "--no-generate-ssh-key",
        action="store_true",
        help="Skip generating a new SSH keypair under data/keys/",
    )
    p_init.add_argument("--skip-build", action="store_true", help="Skip building tools/relay-ping into data/bin/")
    p_init.add_argument("--skip-sigma", action="store_true", help="Skip downloading and verifying Sigma into data/bin/")
    p_init.add_argument("--test-relay-ping", action="store_true", help="Run `go test ./...` when building relay-ping")
    p_init.add_argument("--goos", default="linux", help="Target GOOS for relay-ping build (default: linux)")
    p_init.add_argument("--goarch", default="amd64", help="Target GOARCH for relay-ping build (default: amd64)")
    p_init.add_argument("--native", action="store_true", help="Build relay-ping for current host OS/arch")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing generated keypair if present")
    p_init.set_defaults(handler=handle_init)

    # provision
    p_prov = subparsers.add_parser("provision", help="Provision Linode servers and base Cloudflare DNS")
    p_prov.add_argument(
        "--roles",
        default="madmail,chatmail,sender",
        help="Comma-separated roles to provision (madmail,chatmail,sender)",
    )
    p_prov.add_argument("--prefix", default="bench", help="Hostname and label prefix")
    p_prov.add_argument("--region", default="", help="Override Linode region")
    p_prov.add_argument("--target-type", default="", help="Override target Linode plan (default: LINODE_TYPE)")
    p_prov.add_argument("--sender-type", default="", help="Override sender Linode plan (default: LINODE_SENDER_TYPE)")
    p_prov.add_argument("--image", default="", help="Override Linode image (default: linode/debian12)")
    p_prov.add_argument("--vlan-label", default="", help="Cloud VLAN label (empty disables VLAN)")
    p_prov.add_argument("--no-vlan", action="store_true", help="Provision without Cloud VLAN interface")
    p_prov.add_argument("--skip-dns", action="store_true", help="Skip Cloudflare A record creation")
    p_prov.add_argument("-y", "--yes", action="store_true", help="Skip interactive cost confirmation prompt")
    p_prov.add_argument("--wait-timeout", type=float, default=300.0, help="Seconds to wait for running status")
    p_prov.set_defaults(handler=handle_provision)

    # status
    p_stat = subparsers.add_parser("status", help="Show provisioned servers from state (and optionally live Linode API)")
    p_stat.add_argument("--live", action="store_true", help="Query live status from Linode API")
    p_stat.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    p_stat.set_defaults(handler=handle_status)

    # dns
    p_dns = subparsers.add_parser("dns", help="Manage Cloudflare DNS records for benchmark targets")
    p_dns.add_argument("action", choices=["list", "sync", "delete"], help="DNS action to perform")
    p_dns.add_argument("--role", default="all", choices=["all", "madmail", "chatmail"], help="Target role")
    p_dns.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    p_dns.set_defaults(handler=handle_dns)

    # vlan
    p_vlan = subparsers.add_parser("vlan", help="Configure Cloud VLAN (eth1), AnyIP, /etc/hosts, and optional netem")
    p_vlan.add_argument("--iface", default="eth1", help="VLAN interface name on servers (default: eth1)")
    p_vlan.add_argument("--mtu", type=int, default=1500, help="VLAN interface MTU (default: 1500)")
    p_vlan.add_argument("--netem-delay-ms", type=int, default=0, help="Optional WAN delay in ms on sender eth1")
    p_vlan.add_argument("--netem-jitter-ms", type=int, default=0, help="Optional WAN jitter in ms on sender eth1")
    p_vlan.add_argument("--netem-loss-pct", type=float, default=0.0, help="Optional WAN packet loss percent")
    p_vlan.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_vlan.set_defaults(handler=handle_vlan)

    # teardown
    p_down = subparsers.add_parser("teardown", help="Delete provisioned Linode instances and tracked Cloudflare DNS")
    p_down.add_argument(
        "--roles",
        default="madmail,chatmail,sender",
        help="Comma-separated roles to tear down",
    )
    p_down.add_argument("--keep-dns", action="store_true", help="Do not delete Cloudflare DNS records")
    p_down.add_argument(
        "--sweep",
        action="store_true",
        help="Also delete any live Linode instances tagged 'madbench' (even if absent from state.json)",
    )
    p_down.add_argument(
        "--prefix",
        default="",
        help="With --sweep, also delete live instances named <prefix>-madmail|chatmail|sender",
    )
    p_down.set_defaults(handler=handle_teardown)

    # remove (single server by role, label, ip, domain, or instance id)
    p_rm = subparsers.add_parser(
        "remove",
        help="Remove a specific server (by role, label, IP, domain, or instance ID) and its DNS records",
    )
    p_rm.add_argument("target", help="Target role, label, IP, domain, or Linode instance ID")
    p_rm.add_argument("--keep-dns", action="store_true", help="Do not delete Cloudflare DNS records")
    p_rm.add_argument("--state-only", action="store_true", help="Remove from local state without calling Linode/Cloudflare")
    p_rm.set_defaults(handler=handle_remove)


def handle_init(
    args: argparse.Namespace,
    settings: Settings,
) -> int:
    data_dir = Path(settings.data_dir) if settings.data_dir else DATA_DIR
    bin_dir = Path(settings.bin_dir) if settings.bin_dir else BIN_DIR
    logs_dir = Path(settings.logs_dir) if settings.logs_dir else LOGS_DIR
    keys_dir = Path(settings.keys_dir) if settings.keys_dir else KEYS_DIR

    for d in (data_dir, bin_dir, logs_dir, keys_dir):
        d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(keys_dir, 0o700)
    except OSError:
        pass

    state = _load_state(args, settings)
    total_steps = 2 + (0 if args.skip_build else 1) + (0 if getattr(args, "skip_sigma", False) else 1)
    state.start_progress("init", total_steps=total_steps, step="initializing data directories")

    try:
        env_path = Path(getattr(args, "env_file", "") or (BASE_DIR / ".env"))
        example_path = BASE_DIR / ".env.example"
        if not env_path.is_file() and example_path.is_file():
            shutil.copyfile(example_path, env_path)
            try:
                os.chmod(env_path, 0o600)
            except OSError:
                pass
            log.info("Created %s from %s", env_path, example_path)
        state.update_progress("configured directories", completed_steps=1)

        if args.ssh_key:
            priv_path = Path(args.ssh_key).expanduser().resolve()
            if not priv_path.is_file():
                raise FileNotFoundError(f"SSH private key not found: {priv_path}")
            pub_path = priv_path.with_suffix(priv_path.suffix + ".pub")
            pub_text = pub_path.read_text(encoding="utf-8").strip() if pub_path.is_file() else ""
            fp = ""
            if pub_path.is_file() and shutil.which("ssh-keygen"):
                proc = subprocess.run(
                    ["ssh-keygen", "-lf", str(pub_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    fp = proc.stdout.strip()
            state.put_ssh_key(
                SSHKeyRecord(
                    name="default",
                    private_key_path=str(priv_path),
                    public_key_path=str(pub_path) if pub_path.is_file() else "",
                    public_key=pub_text,
                    fingerprint=fp,
                )
            )
            log.info("Recorded existing SSH key %s in state", priv_path)
        elif not args.no_generate_ssh_key:
            priv_path = keys_dir / "madbench_ed25519"
            pub_path = keys_dir / "madbench_ed25519.pub"
            if priv_path.exists() and args.force:
                priv_path.unlink()
                if pub_path.exists():
                    pub_path.unlink()
            if not priv_path.exists():
                keygen = shutil.which("ssh-keygen")
                if not keygen:
                    raise RuntimeError("ssh-keygen not found on PATH; pass --ssh-key or --no-generate-ssh-key")
                proc = subprocess.run(
                    [keygen, "-t", "ed25519", "-N", "", "-C", "madbench", "-f", str(priv_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"ssh-keygen failed: {(proc.stderr or proc.stdout).strip()}")
                try:
                    os.chmod(priv_path, 0o600)
                except OSError:
                    pass
                log.info("Generated SSH keypair at %s", priv_path)
            else:
                log.info("Using existing SSH keypair at %s (pass --force to regenerate)", priv_path)

            pub_text = pub_path.read_text(encoding="utf-8").strip() if pub_path.is_file() else ""
            fp = ""
            if pub_path.is_file() and shutil.which("ssh-keygen"):
                proc = subprocess.run(
                    ["ssh-keygen", "-lf", str(pub_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0:
                    fp = proc.stdout.strip()
            state.put_ssh_key(
                SSHKeyRecord(
                    name="default",
                    private_key_path=str(priv_path),
                    public_key_path=str(pub_path),
                    public_key=pub_text,
                    fingerprint=fp,
                )
            )
        state.update_progress("SSH key ready", completed_steps=2)

        if not args.skip_build:
            out_bin = bin_dir / "relay-ping"
            log.info("Building relay-ping -> %s...", out_bin)
            built = build_relay_ping(
                source_dir=DEFAULT_RELAY_PING_SRC,
                output_path=out_bin,
                goos=args.goos,
                goarch=args.goarch,
                native=args.native,
                run_tests=args.test_relay_ping,
            )
            state.put_artifact(
                ArtifactRecord(
                    name="relay-ping",
                    local_path=built.binary_path,
                    sha256=built.sha256,
                    goos=built.goos,
                    goarch=built.goarch,
                )
            )
            log.info("Built relay-ping at %s (sha256=%s)", built.binary_path, built.sha256)
            state.update_progress("relay-ping built", completed_steps=3)

        if not getattr(args, "skip_sigma", False):
            sigma_dest = Path(settings.sigma_bin) if settings.sigma_bin else (bin_dir / "sigma")
            if not sigma_dest.is_absolute():
                sigma_dest = BASE_DIR / sigma_dest
            log.info("Ensuring verified Sigma binary at %s...", sigma_dest)
            sres = download_and_verify_sigma(
                sigma_dest,
                force=args.force,
            )
            state.put_artifact(
                ArtifactRecord(
                    name="sigma",
                    local_path=sres.binary_path,
                    sha256=sres.sha256,
                    goos="linux",
                    goarch="amd64",
                )
            )
            log.info(
                "Sigma binary ready at %s (sha256=%s, downloaded=%s)",
                sres.binary_path,
                sres.sha256,
                sres.downloaded,
            )

        state.finish_progress(ok=True, step="initialized")
        return 0
    except Exception as exc:
        state.finish_progress(ok=False, step="init failed", error=str(exc))
        raise


def handle_provision(
    args: argparse.Namespace,
    settings: Settings,
    *,
    linode_factory: Callable[[Settings], LinodeProvider] = _make_linode,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
    input_fn: Callable[[str], str] = input,
) -> int:
    roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    valid_roles = {"madmail", "chatmail", "sender"}
    for role in roles:
        if role not in valid_roles:
            raise ValueError(f"Invalid role '{role}'. Must be one of: {', '.join(sorted(valid_roles))}")

    state = _load_state(args, settings)
    plan_items: list[tuple[str, str, bool]] = []
    for role in roles:
        plan = (
            (args.sender_type or settings.linode_sender_type)
            if role == "sender"
            else (args.target_type or settings.linode_type)
        )
        plan_items.append((role, plan, state.get(role) is not None))

    if any(not existing for _, _, existing in plan_items):
        est = estimate_run_cost(server_plans=plan_items, keep_servers=True)
        print(format_estimate(est, title="Provisioning Cost Estimate"))
        if not confirm_proceed(
            "Proceed with creating these Linode instances? [y/N]: ",
            auto_yes=bool(getattr(args, "yes", False)),
            input_fn=input_fn,
        ):
            print("Aborted by user. No servers were created.")
            return 0

    linode = linode_factory(settings)
    cf = None if args.skip_dns else cf_factory(settings)

    region = args.region or settings.linode_region
    image = args.image or settings.linode_image
    vlan_label = "" if args.no_vlan else (args.vlan_label or settings.vlan_label)

    existing_key = state.get_ssh_key("default")
    pub_key = settings.linode_ssh_public_key or (existing_key.public_key if existing_key else "")
    priv_key_path = settings.ssh_private_key_path or (existing_key.private_key_path if existing_key else "")
    auth_keys = [pub_key] if pub_key else None

    ssh_key_name = ""
    if pub_key or priv_key_path:
        ssh_key_name = "default"
        if existing_key is None or (settings.linode_ssh_public_key and existing_key.public_key != settings.linode_ssh_public_key):
            state.put_ssh_key(
                SSHKeyRecord(
                    name=ssh_key_name,
                    private_key_path=priv_key_path,
                    public_key=pub_key,
                )
            )

    for role in roles:
        if state.get(role) is not None:
            log.info("Role '%s' already tracked in state (skipping creation)", role)
            continue

        plan = (
            (args.sender_type or settings.linode_sender_type)
            if role == "sender"
            else (args.target_type or settings.linode_type)
        )
        role_image = args.image or DEFAULT_ROLE_IMAGES.get(role, image)
        label = f"{args.prefix}-{role}"
        vlan_ipam = DEFAULT_VLAN_IPAMS.get(role, "") if vlan_label else ""

        log.info("Creating Linode '%s' (role=%s, type=%s, image=%s, region=%s)", label, role, plan, role_image, region)
        inst = linode.create_instance(
            label=label,
            region=region,
            instance_type=plan,
            image=role_image,
            root_pass=settings.linode_root_password,
            authorized_keys=auth_keys,
            tags=["madbench", role],
            vlan_label=vlan_label,
            vlan_ipam=vlan_ipam,
        )
        domain = ""
        if role in ("madmail", "chatmail") and settings.cloudflare_domain:
            domain = f"{args.prefix}-{role}.{settings.cloudflare_domain}"

        # Persist immediately right after create_instance() so a timeout or
        # interrupt during wait_until_running() still leaves the VM tracked for teardown.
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
            vlan_label=vlan_label,
            vlan_ip=vlan_ipam,
            ssh_key_name=ssh_key_name,
            ssh_key_path=priv_key_path,
            dns_record_ids=[],
        )
        state.put(rec)

        inst = linode.wait_until_running(inst.id, timeout=args.wait_timeout)
        log.info("Instance %d (%s) running at %s", inst.id, inst.label, inst.primary_ipv4)
        rec.ipv4 = inst.primary_ipv4
        rec.ipv6 = inst.ipv6
        state.put(rec)

        if domain and cf is not None and settings.cloudflare_zone_id:
            records = cf.ensure_mail_dns(
                zone_id=settings.cloudflare_zone_id,
                fqdn=domain,
                ipv4=inst.primary_ipv4,
                include_mta_sts=True,
            )
            rec.dns_record_ids = [r.id for r in records]
            state.put(rec)
            log.info("Synced %d Cloudflare DNS record(s) for %s", len(rec.dns_record_ids), domain)

    return 0


def handle_status(
    args: argparse.Namespace,
    settings: Settings,
    *,
    linode_factory: Callable[[Settings], LinodeProvider] = _make_linode,
) -> int:
    state = _load_state(args, settings)
    linode = linode_factory(settings) if args.live else None

    rows: list[dict[str, object]] = []
    for role, rec in sorted(state.servers.items()):
        live_status = "tracked"
        if linode is not None:
            try:
                live_status = linode.get_instance(rec.instance_id).status
            except Exception as exc:
                live_status = f"error: {exc}"
        rows.append(
            {
                "role": role,
                "instance_id": rec.instance_id,
                "label": rec.label,
                "ipv4": rec.ipv4,
                "vlan_ip": rec.vlan_ip,
                "domain": rec.domain,
                "status": live_status,
            }
        )

    if args.as_json:
        print(json.dumps({"servers": rows}, indent=2))
        return 0

    if not rows:
        print("No servers tracked in state.")
        return 0

    for row in rows:
        print(
            f"{row['role']:10s} id={row['instance_id']} ip={row['ipv4']:15s} "
            f"vlan={str(row['vlan_ip'] or '-'):16s} domain={row['domain'] or '-'} status={row['status']}"
        )
    return 0


def handle_dns(
    args: argparse.Namespace,
    settings: Settings,
    *,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
) -> int:
    if not settings.cloudflare_zone_id:
        raise ValueError("CLOUDFLARE_ZONE_ID is required for DNS operations")
    cf = cf_factory(settings)
    state = _load_state(args, settings)

    if args.action == "list":
        records = cf.list_dns_records(settings.cloudflare_zone_id)
        if args.as_json:
            print(
                json.dumps(
                    [
                        {
                            "id": r.id,
                            "type": r.record_type,
                            "name": r.name,
                            "content": r.content,
                            "proxied": r.proxied,
                        }
                        for r in records
                    ],
                    indent=2,
                )
            )
        else:
            for r in records:
                print(f"{r.record_type:6s} {r.name:40s} -> {r.content} (id={r.id})")
        return 0

    target_roles = ["madmail", "chatmail"] if args.role == "all" else [args.role]
    for role in target_roles:
        rec = state.get(role)
        if rec is None:
            log.warning("Role '%s' not found in state", role)
            continue

        if args.action == "sync":
            if not rec.domain:
                raise ValueError(f"Server '{role}' has no domain recorded in state")
            created = cf.ensure_mail_dns(
                zone_id=settings.cloudflare_zone_id,
                fqdn=rec.domain,
                ipv4=rec.ipv4,
                include_mta_sts=True,
            )
            rec.dns_record_ids = [r.id for r in created]
            state.put(rec)
            log.info("Synced %d DNS record(s) for %s (%s)", len(created), role, rec.domain)
        elif args.action == "delete":
            for rec_id in list(rec.dns_record_ids):
                cf.delete_dns_record(settings.cloudflare_zone_id, rec_id)
            rec.dns_record_ids = []
            state.put(rec)
            log.info("Deleted tracked DNS records for %s", role)

    return 0


def handle_vlan(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = _load_state(args, settings)
    hosts_entries: dict[str, str] = {}

    for role in ("madmail", "chatmail"):
        rec = state.get(role)
        if rec is None or not rec.vlan_ip:
            continue
        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key)
        configure_target_vlan(ssh, rec.vlan_ip, iface=args.iface, mtu=args.mtu)
        log.info("Configured VLAN %s on %s (%s)", rec.vlan_ip, role, rec.ipv4)
        if rec.domain:
            hosts_entries[rec.domain] = rec.vlan_ip.split("/", 1)[0]

    sender = state.get("sender")
    if sender is not None and sender.vlan_ip:
        ssh = ssh_factory(sender.ipv4, settings, args.ssh_key)
        configure_sender_vlan(
            ssh,
            sender.vlan_ip,
            hosts_entries=hosts_entries,
            iface=args.iface,
            mtu=args.mtu,
            netem_delay_ms=args.netem_delay_ms,
            netem_jitter_ms=args.netem_jitter_ms,
            netem_loss_pct=args.netem_loss_pct,
        )
        log.info("Configured sender VLAN %s on %s", sender.vlan_ip, sender.ipv4)

    state.set_vlan(
        VlanState(
            label=settings.vlan_label,
            iface=args.iface,
            mtu=args.mtu,
            netem_delay_ms=args.netem_delay_ms,
            netem_jitter_ms=args.netem_jitter_ms,
            netem_loss_pct=args.netem_loss_pct,
        )
    )
    return 0


def _is_not_found_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return " 404" in msg or "status 404" in msg or "not found" in msg or "http 404" in msg


def delete_server_resources(
    linode: LinodeProvider,
    cf: CloudflareProvider | None,
    zone_id: str,
    rec: ServerRecord,
    *,
    retries: int = 3,
    retry_delay_sec: float = 2.0,
) -> tuple[bool, int, str]:
    """Delete a server's Cloudflare DNS records (tracked + domain sweep) and Linode VM with retries."""
    deleted_dns = 0
    seen_dns_ids: set[str] = set()
    if cf is not None and zone_id:
        for rec_id in list(rec.dns_record_ids):
            if rec_id in seen_dns_ids:
                continue
            seen_dns_ids.add(rec_id)
            try:
                cf.delete_dns_record(zone_id, rec_id)
                deleted_dns += 1
            except Exception as exc:
                if not _is_not_found_error(exc):
                    log.warning("Failed to delete DNS record %s: %s", rec_id, exc)
        # Sweep any untracked DNS records belonging to rec.domain (e.g. DKIM/DMARC or partial sync).
        if rec.domain and hasattr(cf, "list_dns_records"):
            domain_lc = rec.domain.lower().rstrip(".")
            try:
                for dns_rec in cf.list_dns_records(zone_id):
                    if dns_rec.id in seen_dns_ids:
                        continue
                    rname = dns_rec.name.lower().rstrip(".")
                    if rname == domain_lc or rname.endswith(f".{domain_lc}"):
                        seen_dns_ids.add(dns_rec.id)
                        try:
                            cf.delete_dns_record(zone_id, dns_rec.id)
                            deleted_dns += 1
                        except Exception as exc:
                            if not _is_not_found_error(exc):
                                log.warning(
                                    "Failed to delete swept DNS record %s (%s): %s",
                                    dns_rec.name,
                                    dns_rec.id,
                                    exc,
                                )
            except Exception as exc:
                log.warning("DNS sweep skipped for %s: %s", rec.domain, exc)

    last_err = ""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            linode.delete_instance(rec.instance_id)
            return True, deleted_dns, ""
        except Exception as exc:
            if _is_not_found_error(exc):
                return True, deleted_dns, ""
            last_err = str(exc)
            log.warning(
                "Delete attempt %d/%d failed for %s (%d): %s",
                attempt + 1,
                attempts,
                rec.label,
                rec.instance_id,
                exc,
            )
            if attempt + 1 < attempts and retry_delay_sec > 0:
                time.sleep(retry_delay_sec * (attempt + 1))
    return False, deleted_dns, last_err


def handle_teardown(
    args: argparse.Namespace,
    settings: Settings,
    *,
    linode_factory: Callable[[Settings], LinodeProvider] = _make_linode,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
) -> int:
    roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    linode = linode_factory(settings)
    has_cf = bool(settings.cloudflare_api_token or (settings.cloudflare_email and settings.cloudflare_api_key))
    cf = None if args.keep_dns else (cf_factory(settings) if has_cf else None)
    state = _load_state(args, settings)
    active_roles = [r for r in roles if state.get(r) is not None]
    sweep = bool(getattr(args, "sweep", False))
    prefix = str(getattr(args, "prefix", "") or "").strip()
    state.start_progress("teardown", total_steps=max(1, len(active_roles)), step="starting cleanup")

    done = 0
    failed_deletes: list[str] = []
    deleted_ids: set[int] = set()
    try:
        for role in roles:
            rec = state.get(role)
            if rec is None:
                log.info("Role '%s' not in state; skipping", role)
                continue

            state.update_progress(f"cleaning up {role} ({rec.label})", completed_steps=done)
            log.info("Deleting Linode instance %d (%s)", rec.instance_id, rec.label)
            ok, deleted_dns, err = delete_server_resources(
                linode,
                cf,
                settings.cloudflare_zone_id,
                rec,
            )
            if ok:
                deleted_ids.add(rec.instance_id)
                state.remove(role)
                done += 1
                state.update_progress(
                    f"removed {role} ({rec.label}, dns={deleted_dns})",
                    completed_steps=done,
                )
            else:
                failed_deletes.append(f"{role} ({rec.label}, id={rec.instance_id}): {err}")

        # Optional live sweep of orphaned madbench-tagged (or matching-prefix) Linodes
        if hasattr(linode, "list_instances"):
            try:
                live_instances = linode.list_instances()
            except Exception as exc:
                log.warning("Could not list live Linode instances after teardown: %s", exc)
                live_instances = []

            prefix_labels = (
                {f"{prefix}-{r}" for r in ("madmail", "chatmail", "sender")} if prefix else set()
            )
            orphans = [
                inst
                for inst in live_instances
                if inst.id not in deleted_ids
                and ("madbench" in (inst.tags or []) or inst.label in prefix_labels)
            ]
            if sweep:
                for inst in orphans:
                    domain = ""
                    if settings.cloudflare_domain and (
                        inst.label.endswith("-madmail") or inst.label.endswith("-chatmail")
                    ):
                        domain = f"{inst.label}.{settings.cloudflare_domain}"
                    synth = ServerRecord(
                        role="orphan",
                        instance_id=inst.id,
                        label=inst.label,
                        ipv4=inst.primary_ipv4,
                        domain=domain,
                    )
                    log.info("Sweeping orphaned Linode instance %d (%s)", inst.id, inst.label)
                    ok, deleted_dns, err = delete_server_resources(
                        linode,
                        cf,
                        settings.cloudflare_zone_id,
                        synth,
                    )
                    if ok:
                        deleted_ids.add(inst.id)
                        done += 1
                        log.info("Swept %s (id=%d, dns=%d)", inst.label, inst.id, deleted_dns)
                    else:
                        failed_deletes.append(f"orphan ({inst.label}, id={inst.id}): {err}")
            elif orphans:
                labels = ", ".join(f"{i.label} (id={i.id})" for i in orphans)
                log.warning(
                    "Detected %d untracked madbench Linode instance(s) still running: %s. "
                    "Run `madbench teardown --sweep` to remove them.",
                    len(orphans),
                    labels,
                )

        if failed_deletes:
            err_msg = "; ".join(failed_deletes)
            state.finish_progress(ok=False, step=f"cleanup incomplete ({len(failed_deletes)} failed)", error=err_msg)
            raise RuntimeError(f"Failed to delete server(s): {err_msg}")

        state.finish_progress(ok=True, step=f"cleanup completed ({done} server(s) removed)")
        return 0
    except Exception as exc:
        state.finish_progress(ok=False, step="cleanup failed", error=str(exc))
        raise


def handle_remove(
    args: argparse.Namespace,
    settings: Settings,
    *,
    linode_factory: Callable[[Settings], LinodeProvider] = _make_linode,
    cf_factory: Callable[[Settings], CloudflareProvider] = _make_cloudflare,
) -> int:
    state = _load_state(args, settings)
    rec = state.resolve_server(args.target)
    if rec is None:
        raise RuntimeError(f"Server '{args.target}' not found in state ({state.path})")

    state.start_progress("remove", total_steps=1, step=f"removing {rec.label} ({rec.role})")
    try:
        has_cf = bool(settings.cloudflare_api_token or (settings.cloudflare_email and settings.cloudflare_api_key))
        if not args.state_only:
            cf = None if (args.keep_dns or not has_cf) else cf_factory(settings)
            linode = linode_factory(settings)
            log.info("Deleting Linode instance %d (%s)", rec.instance_id, rec.label)
            ok, _, err = delete_server_resources(linode, cf, settings.cloudflare_zone_id, rec)
            if not ok:
                raise RuntimeError(f"Failed to delete Linode instance {rec.instance_id} ({rec.label}): {err}")

        state.remove(rec.role)
        log.info("Removed server '%s' (role=%s) from state", rec.label, rec.role)
        state.finish_progress(ok=True, step=f"removed {rec.label}")
        return 0
    except Exception as exc:
        state.finish_progress(ok=False, step=f"remove failed for {rec.label}", error=str(exc))
        raise
