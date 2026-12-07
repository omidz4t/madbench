"""Pure-Python Chatmail Relay server deployer over SSH."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.providers.cloudflare import CloudflareProvider
from src.utils.ssh import SSHClient, shell_quote


@dataclass(frozen=True)
class ChatmailDeployConfig:
    domain: str
    acme_email: str = ""
    repo_url: str = "https://github.com/chatmail/relay.git"
    install_dir: str = "/opt/chatmail-relay"
    disable_ipv6: bool = True
    max_user_send_per_minute: int | None = None
    max_user_send_burst_size: int | None = None
    passthrough_senders: str = ""
    passthrough_recipients: str = ""


@dataclass(frozen=True)
class ChatmailDeployResult:
    domain: str
    services_active: bool
    probe_ok: bool
    dns_record_ids: list[str] = field(default_factory=list)
    stdout: str = ""


def build_ini_updates(config: ChatmailDeployConfig) -> dict[str, str]:
    """Return key=value settings to patch into chatmail.ini."""
    updates: dict[str, str] = {}
    if config.acme_email:
        updates["acme_email"] = config.acme_email
    if config.disable_ipv6:
        updates["disable_ipv6"] = "true"
    if config.max_user_send_per_minute is not None:
        updates["max_user_send_per_minute"] = str(config.max_user_send_per_minute)
    if config.max_user_send_burst_size is not None:
        updates["max_user_send_burst_size"] = str(config.max_user_send_burst_size)
    if config.passthrough_senders:
        updates["passthrough_senders"] = config.passthrough_senders
    if config.passthrough_recipients:
        updates["passthrough_recipients"] = config.passthrough_recipients
    return updates


def build_install_script(config: ChatmailDeployConfig) -> str:
    """Build an idempotent bash script to install and verify Chatmail Relay on Debian 12."""
    if not config.domain:
        raise ValueError("ChatmailDeployConfig requires domain")

    updates = build_ini_updates(config)
    install_dir = shell_quote(config.install_dir)
    repo_url = shell_quote(config.repo_url)
    domain = shell_quote(config.domain)

    lines = [
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        'if [ -r /etc/os-release ]; then . /etc/os-release; fi',
        'if [ "${ID:-}" != "debian" ] || [ "${VERSION_ID:-}" != "12" ]; then',
        '  echo "Chatmail Relay requires Debian 12 (found ${ID:-unknown} ${VERSION_ID:-unknown})" >&2',
        "  exit 1",
        "fi",
        "apt-get update -qq",
        "apt-get install -y -qq python3-dev python3-venv gcc git rsync ca-certificates curl",
        f"if [ -d {install_dir}/.git ]; then",
        f"  git -C {install_dir} pull --ff-only",
        "else",
        f"  rm -rf {install_dir}",
        f"  git clone --depth 1 {repo_url} {install_dir}",
        "fi",
        f"cd {install_dir}",
        "./scripts/initenv.sh",
        f"./scripts/cmdeploy init {domain} --force",
    ]

    if updates:
        lines.append("python3 - <<'PYEOF'")
        lines.append("from pathlib import Path")
        lines.append("ini_path = Path('chatmail.ini')")
        lines.append("lines = ini_path.read_text(encoding='utf-8').splitlines()")
        lines.append(f"updates = {updates!r}")
        lines.append("seen = set()")
        lines.append("out = []")
        lines.append("for line in lines:")
        lines.append("    stripped = line.strip()")
        lines.append("    if stripped and not stripped.startswith('#') and '=' in stripped:")
        lines.append("        key = stripped.split('=', 1)[0].strip()")
        lines.append("        if key in updates:")
        lines.append("            out.append(f'{key} = {updates[key]}')")
        lines.append("            seen.add(key)")
        lines.append("            continue")
        lines.append("    out.append(line)")
        lines.append("for key, val in updates.items():")
        lines.append("    if key not in seen:")
        lines.append("        out.append(f'{key} = {val}')")
        lines.append("ini_path.write_text('\\n'.join(out) + '\\n', encoding='utf-8')")
        lines.append("PYEOF")

    lines.extend(
        [
            "./scripts/cmdeploy run --ssh-host localhost",
            "systemctl is-active --quiet postfix dovecot nginx",
            f"curl -sfk --max-time 45 {shell_quote(f'https://{config.domain}/')} >/dev/null",
        ]
    )
    return "\n".join(lines) + "\n"


def deploy_chatmail(
    ssh: SSHClient,
    config: ChatmailDeployConfig,
    *,
    cf_provider: CloudflareProvider | None = None,
    zone_id: str = "",
    ipv4: str = "",
    ipv6: str = "",
    timeout: float = 900.0,
) -> ChatmailDeployResult:
    """Deploy Chatmail Relay onto a remote Debian 12 host over SSH."""
    dns_ids: list[str] = []
    if cf_provider and zone_id and ipv4:
        records = cf_provider.ensure_mail_dns(
            zone_id=zone_id,
            fqdn=config.domain,
            ipv4=ipv4,
            ipv6=ipv6,
            include_mta_sts=True,
        )
        dns_ids = [r.id for r in records]

    script = build_install_script(config)
    res = ssh.run_script(script, timeout=timeout, check=True)
    return ChatmailDeployResult(
        domain=config.domain,
        services_active=True,
        probe_ok=True,
        dns_record_ids=dns_ids,
        stdout=res.stdout,
    )
