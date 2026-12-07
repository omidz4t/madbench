"""Pure-Python Madmail server deployer and binary updater over SSH."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from src.providers.cloudflare import CloudflareProvider
from src.utils.ssh import SSHClient, shell_quote

STAGED_DEPLOY_PATH = "/tmp/madmail.upload"
STAGED_UPDATE_PATH = "/tmp/madmail.new"


@dataclass(frozen=True)
class MadmailDeployConfig:
    domain: str
    acme_email: str = ""
    lang: str = "en"
    ip_only: bool = False
    ip_address: str = ""
    release_url_template: str = (
        "https://github.com/themadorg/madmail/releases/latest/download/madmail-linux-{arch}"
    )
    local_binary_path: str = ""
    binary_dest: str = "/usr/local/bin/madmail"


@dataclass(frozen=True)
class MadmailDeployResult:
    domain: str
    service_active: bool
    probe_ok: bool
    dns_record_ids: list[str] = field(default_factory=list)
    stdout: str = ""


@dataclass(frozen=True)
class MadmailUpdateResult:
    domain: str
    binary_path: str
    sha256: str
    service_active: bool
    probe_ok: bool
    stdout: str = ""


def build_install_script(
    config: MadmailDeployConfig,
    *,
    staged_binary_path: str = STAGED_DEPLOY_PATH,
) -> str:
    """Build an idempotent bash script to install and verify Madmail on a Linux host."""
    if not config.ip_only and not config.domain:
        raise ValueError("MadmailDeployConfig requires domain unless ip_only=True")
    if config.ip_only and not config.ip_address:
        raise ValueError("MadmailDeployConfig requires ip_address when ip_only=True")

    lines = [
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        "command -v curl >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq curl ca-certificates)",
    ]

    dest = shell_quote(config.binary_dest)
    if config.local_binary_path:
        staged = shell_quote(staged_binary_path)
        lines.extend(
            [
                "systemctl stop madmail 2>/dev/null || true",
                f"chmod +x {staged}",
                f"mv -f {staged} {dest}",
            ]
        )
    else:
        url_amd64 = shell_quote(config.release_url_template.format(arch="amd64"))
        url_arm64 = shell_quote(config.release_url_template.format(arch="arm64"))
        lines.extend(
            [
                "systemctl stop madmail 2>/dev/null || true",
                'ARCH="$(uname -m)"',
                'case "$ARCH" in',
                f"  x86_64|amd64) DOWNLOAD_URL={url_amd64} ;;",
                f"  aarch64|arm64) DOWNLOAD_URL={url_arm64} ;;",
                '  *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;;',
                "esac",
                f'curl -fsSL "$DOWNLOAD_URL" -o {dest}',
            ]
        )

    lines.append(f"chmod +x {dest}")

    install_args = [dest, "install", "--simple"]
    if config.ip_only:
        install_args.extend(["--ip", shell_quote(config.ip_address), "--auto-ip-cert"])
    else:
        install_args.extend(["--domain", shell_quote(config.domain)])
        if config.acme_email:
            install_args.extend(["--acme-email", shell_quote(config.acme_email)])
    if config.lang:
        install_args.extend(["--lang", shell_quote(config.lang)])

    lines.extend(
        [
            " ".join(install_args),
            "systemctl daemon-reload",
            "systemctl enable --now madmail",
            "systemctl is-active --quiet madmail",
        ]
    )

    probe_host = config.ip_address if config.ip_only else config.domain
    lines.append(
        f"curl -sfk --max-time 30 -X POST {shell_quote(f'https://{probe_host}/new')} >/dev/null"
    )
    return "\n".join(lines) + "\n"


def build_update_binary_script(
    staged_binary_path: str = STAGED_UPDATE_PATH,
    *,
    target_binary: str = "",
    domain: str = "",
    backup: bool = True,
) -> str:
    """Build a bash script to hot-swap the Madmail binary in-place without reinstalling."""
    q_staged = shell_quote(staged_binary_path)
    lines = [
        "set -euo pipefail",
        f"if [ ! -f {q_staged} ]; then echo 'Staged binary not found' >&2; exit 1; fi",
        f"chmod +x {q_staged}",
    ]

    if target_binary:
        lines.append(f"TARGET_BIN={shell_quote(target_binary)}")
    else:
        lines.extend(
            [
                'EXEC_LINE="$(systemctl show -p ExecStart --value madmail 2>/dev/null || true)"',
                'DETECTED="$(printf "%s" "$EXEC_LINE" | sed -n "s/.*path=\\([^ ;]*\\).*/\\1/p")"',
                'if [ -z "$DETECTED" ]; then',
                '  DETECTED="$(command -v madmail 2>/dev/null || echo /usr/local/bin/madmail)"',
                "fi",
                'TARGET_BIN="$DETECTED"',
            ]
        )

    lines.append("systemctl stop madmail 2>/dev/null || true")
    if backup:
        lines.append('if [ -f "$TARGET_BIN" ]; then cp -f "$TARGET_BIN" "${TARGET_BIN}.bak"; fi')

    lines.extend(
        [
            f'mv -f {q_staged} "$TARGET_BIN"',
            'chmod +x "$TARGET_BIN"',
            "systemctl daemon-reload",
            "systemctl start madmail",
            "systemctl is-active --quiet madmail",
        ]
    )

    if domain:
        lines.append(
            f"curl -sfk --max-time 30 -X POST {shell_quote(f'https://{domain}/new')} >/dev/null"
        )

    lines.extend(
        [
            'echo "MADBENCH_BIN_PATH=$TARGET_BIN"',
            'echo "MADBENCH_BIN_SHA256=$(sha256sum "$TARGET_BIN" | awk \'{print $1}\')"',
        ]
    )
    return "\n".join(lines) + "\n"


def deploy_madmail(
    ssh: SSHClient,
    config: MadmailDeployConfig,
    *,
    cf_provider: CloudflareProvider | None = None,
    zone_id: str = "",
    ipv4: str = "",
    ipv6: str = "",
    timeout: float = 600.0,
) -> MadmailDeployResult:
    """Deploy Madmail onto a remote host over SSH, optionally using a local binary file."""
    if config.local_binary_path:
        local_bin = Path(config.local_binary_path)
        if not local_bin.is_file():
            raise FileNotFoundError(f"Local madmail binary not found: {local_bin}")

    dns_ids: list[str] = []
    if cf_provider and zone_id and ipv4 and config.domain and not config.ip_only:
        records = cf_provider.ensure_mail_dns(
            zone_id=zone_id,
            fqdn=config.domain,
            ipv4=ipv4,
            ipv6=ipv6,
            include_mta_sts=True,
        )
        dns_ids = [r.id for r in records]

    if config.local_binary_path:
        ssh.upload(config.local_binary_path, STAGED_DEPLOY_PATH)

    script = build_install_script(config, staged_binary_path=STAGED_DEPLOY_PATH)
    res = ssh.run_script(script, timeout=timeout, check=True)
    return MadmailDeployResult(
        domain=config.domain or config.ip_address,
        service_active=True,
        probe_ok=True,
        dns_record_ids=dns_ids,
        stdout=res.stdout,
    )


def update_madmail_binary(
    ssh: SSHClient,
    local_binary_path: str | Path,
    *,
    domain: str = "",
    target_binary: str = "",
    backup: bool = True,
    staged_path: str = STAGED_UPDATE_PATH,
    timeout: float = 180.0,
) -> MadmailUpdateResult:
    """Upload a local Madmail binary and replace the running service binary in-place."""
    local_bin = Path(local_binary_path)
    if not local_bin.is_file():
        raise FileNotFoundError(f"Local madmail binary not found: {local_bin}")

    ssh.upload(local_bin, staged_path)
    script = build_update_binary_script(
        staged_path,
        target_binary=target_binary,
        domain=domain,
        backup=backup,
    )
    res = ssh.run_script(script, timeout=timeout, check=True)

    detected_path = target_binary or "/usr/local/bin/madmail"
    detected_sha = ""
    for line in res.stdout.splitlines():
        if line.startswith("MADBENCH_BIN_PATH="):
            detected_path = line.split("=", 1)[1].strip()
        elif line.startswith("MADBENCH_BIN_SHA256="):
            detected_sha = line.split("=", 1)[1].strip()

    return MadmailUpdateResult(
        domain=domain,
        binary_path=detected_path,
        sha256=detected_sha,
        service_active=True,
        probe_ok=bool(domain),
        stdout=res.stdout,
    )
