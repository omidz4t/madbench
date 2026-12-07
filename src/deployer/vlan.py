"""Linode Cloud VLAN (`eth1`) and optional `tc netem` WAN emulation configuration over SSH."""

from __future__ import annotations

from src.utils.ssh import SSHClient, shell_quote


def build_target_vlan_script(
    vlan_ip_cidr: str,
    *,
    iface: str = "eth1",
    mtu: int = 1500,
) -> str:
    """Configure a target server's Cloud VLAN interface (`eth1`)."""
    q_iface = shell_quote(iface)
    q_cidr = shell_quote(vlan_ip_cidr)
    return "\n".join(
        [
            "set -euo pipefail",
            f"ip link set dev {q_iface} mtu {int(mtu)} up",
            f"ip addr replace {q_cidr} dev {q_iface}",
            f"ip -4 addr show dev {q_iface}",
            "",
        ]
    )


def build_sender_vlan_script(
    vlan_ip_cidr: str,
    *,
    local_subnet_cidr: str = "10.100.128.0/17",
    hosts_entries: dict[str, str] | None = None,
    iface: str = "eth1",
    mtu: int = 1500,
    netem_delay_ms: int = 0,
    netem_jitter_ms: int = 0,
    netem_loss_pct: float = 0.0,
) -> str:
    """Configure the sender node's Cloud VLAN interface, AnyIP local routing, /etc/hosts, and optional netem."""
    q_iface = shell_quote(iface)
    q_cidr = shell_quote(vlan_ip_cidr)
    q_subnet = shell_quote(local_subnet_cidr)

    lines = [
        "set -euo pipefail",
        f"ip link set dev {q_iface} mtu {int(mtu)} up",
        f"ip addr replace {q_cidr} dev {q_iface}",
        "sysctl -w net.ipv4.ip_nonlocal_bind=1 >/dev/null",
        "ip route del local 10.100.0.0/16 dev lo 2>/dev/null || true",
        f"ip route replace local {q_subnet} dev lo",
    ]

    if hosts_entries:
        lines.append("python3 - <<'PYEOF'")
        lines.append("from pathlib import Path")
        lines.append("hosts_path = Path('/etc/hosts')")
        lines.append("begin = '# BEGIN MADBENCH VLAN'")
        lines.append("end = '# END MADBENCH VLAN'")
        lines.append("existing = hosts_path.read_text(encoding='utf-8').splitlines()")
        lines.append("kept = []")
        lines.append("inside = False")
        lines.append("for line in existing:")
        lines.append("    if line.strip() == begin:")
        lines.append("        inside = True")
        lines.append("        continue")
        lines.append("    if line.strip() == end:")
        lines.append("        inside = False")
        lines.append("        continue")
        lines.append("    if not inside:")
        lines.append("        kept.append(line)")
        lines.append(f"entries = {dict(hosts_entries)!r}")
        lines.append("kept.append(begin)")
        lines.append("for fqdn, ip in sorted(entries.items()):")
        lines.append("    kept.append(f'{ip} {fqdn}')")
        lines.append("kept.append(end)")
        lines.append("hosts_path.write_text('\\n'.join(kept) + '\\n', encoding='utf-8')")
        lines.append("PYEOF")

    if netem_delay_ms > 0 or netem_loss_pct > 0.0:
        netem_parts = [f"tc qdisc replace dev {q_iface} root netem"]
        if netem_delay_ms > 0:
            netem_parts.append(f"delay {int(netem_delay_ms)}ms")
            if netem_jitter_ms > 0:
                netem_parts.append(f"{int(netem_jitter_ms)}ms distribution normal")
        if netem_loss_pct > 0.0:
            netem_parts.append(f"loss {netem_loss_pct:.3f}%")
        lines.append(" ".join(netem_parts))
    else:
        lines.append(f"tc qdisc del dev {q_iface} root 2>/dev/null || true")

    lines.append(f"ip -4 addr show dev {q_iface}")
    return "\n".join(lines) + "\n"


def configure_target_vlan(
    ssh: SSHClient,
    vlan_ip_cidr: str,
    *,
    iface: str = "eth1",
    mtu: int = 1500,
) -> str:
    """Apply target Cloud VLAN interface configuration over SSH."""
    script = build_target_vlan_script(vlan_ip_cidr, iface=iface, mtu=mtu)
    return ssh.run_script(script, timeout=60.0, check=True).stdout


def configure_sender_vlan(
    ssh: SSHClient,
    vlan_ip_cidr: str,
    *,
    local_subnet_cidr: str = "10.100.128.0/17",
    hosts_entries: dict[str, str] | None = None,
    iface: str = "eth1",
    mtu: int = 1500,
    netem_delay_ms: int = 0,
    netem_jitter_ms: int = 0,
    netem_loss_pct: float = 0.0,
) -> str:
    """Apply sender Cloud VLAN interface, AnyIP routing, /etc/hosts, and optional netem over SSH."""
    script = build_sender_vlan_script(
        vlan_ip_cidr,
        local_subnet_cidr=local_subnet_cidr,
        hosts_entries=hosts_entries,
        iface=iface,
        mtu=mtu,
        netem_delay_ms=netem_delay_ms,
        netem_jitter_ms=netem_jitter_ms,
        netem_loss_pct=netem_loss_pct,
    )
    return ssh.run_script(script, timeout=60.0, check=True).stdout
