"""Section 11 Post-Run Hygiene, Integrity & Leak Audit over SSH."""

from __future__ import annotations

import json
from typing import Any

from src.utils.ssh import SSHClient


def build_hygiene_audit_script(role: str) -> str:
    """Build a pure-Python remote probe checking full-stack RSS, FDs, CPU-s, disk, blobs, and journal errors."""
    if role == "madmail":
        data_dirs = ["/var/lib/madmail", "/etc/madmail"]
        services = ["madmail"]
        comm_prefixes = ["madmail", "maddy", "iroh-relay"]
        blob_dirs = ["/var/lib/madmail/blobs"]
    else:
        data_dirs = ["/home/vmail", "/var/spool/postfix"]
        services = [
            "postfix",
            "postfix@-",
            "dovecot",
            "nginx",
            "filtermail",
            "filtermail-smtp",
            "doveauth",
            "opendkim",
            "chatmail-metadata",
            "turnserver",
            "iroh-relay",
        ]
        comm_prefixes = [
            "master",
            "smtpd",
            "qmgr",
            "cleanup",
            "lmtp",
            "tlsmgr",
            "pickup",
            "anvil",
            "proxymap",
            "trivial-rewrite",
            "dovecot",
            "imap",
            "imap-login",
            "auth",
            "config",
            "log",
            "filtermail",
            "doveauth",
            "nginx",
            "opendkim",
            "turnserver",
            "iroh-relay",
        ]
        blob_dirs = []

    return "\n".join(
        [
            "set -euo pipefail",
            "python3 - <<'PYEOF'",
            "import json, os, subprocess",
            "from pathlib import Path",
            f"DATA_DIRS = {data_dirs!r}",
            f"SERVICES = {services!r}",
            f"COMM_PREFIXES = {comm_prefixes!r}",
            f"BLOB_DIRS = {blob_dirs!r}",
            "CLK_TCK = os.sysconf(os.sysconf_names.get('SC_CLK_TCK', 'SC_CLK_TCK')) if hasattr(os, 'sysconf') else 100",
            "def du_bytes(paths):",
            "    total = 0",
            "    for p in paths:",
            "        if Path(p).exists():",
            "            out = subprocess.run(['du', '-sb', p], capture_output=True, text=True).stdout.strip()",
            "            if out: total += int(out.split()[0])",
            "    return total",
            "def collect_stack_pids():",
            "    found = set()",
            "    for svc in SERVICES:",
            "        cg = subprocess.run(['systemctl', 'show', '-p', 'ControlGroup', '--value', svc], capture_output=True, text=True).stdout.strip()",
            "        if cg:",
            "            cg_procs = Path('/sys/fs/cgroup') / cg.lstrip('/') / 'cgroup.procs'",
            "            if cg_procs.is_file():",
            "                for ln in cg_procs.read_text(errors='ignore').splitlines():",
            "                    if ln.strip().isdigit(): found.add(int(ln.strip()))",
            "        mp = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', svc], capture_output=True, text=True).stdout.strip()",
            "        if mp.isdigit() and int(mp) > 0: found.add(int(mp))",
            "    for ent in Path('/proc').iterdir():",
            "        if not ent.name.isdigit(): continue",
            "        pid = int(ent.name)",
            "        if pid == os.getpid(): continue",
            "        try:",
            "            comm = (ent / 'comm').read_text(errors='ignore').strip().lower()",
            "        except OSError:",
            "            continue",
            "        if any(comm == p or comm.startswith(p + '-') or comm.startswith(p + '/') for p in COMM_PREFIXES):",
            "            found.add(pid)",
            "    return sorted(found)",
            "pids = collect_stack_pids()",
            "open_fds = 0",
            "rss_kb = 0",
            "swap_kb = 0",
            "proc_cpu_sec = 0.0",
            "for pid in pids:",
            "    fd_dir = Path(f'/proc/{pid}/fd')",
            "    if fd_dir.is_dir():",
            "        try: open_fds += len(list(fd_dir.iterdir()))",
            "        except OSError: pass",
            "    status_p = Path(f'/proc/{pid}/status')",
            "    if status_p.is_file():",
            "        for line in status_p.read_text(errors='ignore').splitlines():",
            "            if line.startswith('VmRSS:'):",
            "                try: rss_kb += int(line.split()[1])",
            "                except Exception: pass",
            "            elif line.startswith('VmSwap:'):",
            "                try: swap_kb += int(line.split()[1])",
            "                except Exception: pass",
            "    stat_p = Path(f'/proc/{pid}/stat')",
            "    if stat_p.is_file():",
            "        try:",
            "            raw = stat_p.read_text(errors='ignore')",
            "            after = raw.rsplit(')', 1)[1].split()",
            "            proc_cpu_sec += (int(after[11]) + int(after[12])) / float(CLK_TCK)",
            "        except Exception: pass",
            "j = subprocess.run(['journalctl', '--since', '45 minutes ago', '-p', 'err', '--no-pager'], capture_output=True, text=True)",
            "critical_hits = [ln for ln in j.stdout.splitlines() if any(k in ln.lower() for k in ('panic', 'oom', 'out of memory', 'deadlock'))]",
            "sqlite_bytes = 0",
            "for d in DATA_DIRS:",
            "    dp = Path(d)",
            "    if dp.is_dir():",
            "        for ext in ('*.db', '*.sqlite', '*.sqlite3', '*-wal', '*-shm'):",
            "            for fp in dp.rglob(ext):",
            "                try: sqlite_bytes += fp.stat().st_size",
            "                except OSError: pass",
            "orphan_mail_files = 0",
            "for d in DATA_DIRS:",
            "    dp = Path(d)",
            "    if dp.is_dir():",
            "        for sub in ('new', 'cur'):",
            "            for fp in dp.rglob(f'{sub}/*'):",
            "                if fp.is_file(): orphan_mail_files += 1",
            "orphan_blob_files = 0",
            "blob_bytes = 0",
            "for bd in BLOB_DIRS:",
            "    bp = Path(bd)",
            "    if bp.is_dir():",
            "        for fp in bp.rglob('*'):",
            "            if fp.is_file():",
            "                orphan_blob_files += 1",
            "                try: blob_bytes += fp.stat().st_size",
            "                except OSError: pass",
            "disk_write_sectors = 0",
            "ds = Path('/proc/diskstats')",
            "if ds.is_file():",
            "    for ln in ds.read_text(errors='ignore').splitlines():",
            "        parts = ln.split()",
            "        if len(parts) >= 10 and parts[2] in ('sda', 'sdb', 'vda', 'vdb', 'nvme0n1', 'nvme1n1', 'xvda', 'xvdb'):",
            "            try: disk_write_sectors += int(parts[9])",
            "            except Exception: pass",
            "print(json.dumps({",
            "    'pids': pids[:64],",
            "    'process_count': len(pids),",
            "    'disk_bytes': du_bytes(DATA_DIRS),",
            "    'sqlite_bytes': sqlite_bytes,",
            "    'sqlite_mb': round(sqlite_bytes / (1024.0 * 1024.0), 3),",
            "    'orphan_mail_files': orphan_mail_files,",
            "    'orphan_blob_files': orphan_blob_files,",
            "    'blob_mb': round(blob_bytes / (1024.0 * 1024.0), 3),",
            "    'open_fds': open_fds,",
            "    'rss_mb': round(rss_kb / 1024.0, 2),",
            "    'swap_mb': round(swap_kb / 1024.0, 2),",
            "    'proc_cpu_sec': round(proc_cpu_sec, 2),",
            "    'disk_write_sectors': disk_write_sectors,",
            "    'critical_error_count': len(critical_hits),",
            "    'critical_errors': critical_hits[:10],",
            "}))",
            "PYEOF",
            "",
        ]
    )


def run_hygiene_audit(
    ssh: SSHClient,
    role: str,
    *,
    baseline_disk_bytes: int = 0,
    baseline_rss_mb: float = 0.0,
    baseline_fds: int = 0,
    baseline_write_sectors: int = 0,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Run the Section 11 post-run hygiene & leak audit on a target server."""
    res = ssh.run_script(build_hygiene_audit_script(role), timeout=timeout, check=True)
    raw = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "{}"
    data: dict[str, Any] = json.loads(raw)
    disk_bytes = int(data.get("disk_bytes", 0))
    delta_bytes = max(0, disk_bytes - baseline_disk_bytes) if baseline_disk_bytes > 0 else 0
    data["disk_delta_mb"] = round(delta_bytes / (1024.0 * 1024.0), 3)
    data["rss_delta_mb"] = round(float(data.get("rss_mb", 0.0)) - baseline_rss_mb, 2) if baseline_rss_mb > 0 else 0.0
    data["fd_delta"] = int(data.get("open_fds", 0)) - baseline_fds if baseline_fds > 0 else 0
    write_sec = int(data.get("disk_write_sectors", 0))
    write_delta = max(0, write_sec - baseline_write_sectors) if baseline_write_sectors > 0 else 0
    data["disk_written_mb"] = round((write_delta * 512.0) / (1024.0 * 1024.0), 2)
    data["hygiene_ok"] = int(data.get("critical_error_count", 0)) == 0
    return data
