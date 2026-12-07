"""CLI handlers for `madbench telemetry` (start, stop, pull) using /proc + PSI over SSH."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from src.logger import get_logger
from src.settings import LOGS_DIR, Settings
from src.state import BenchmarkState
from src.utils.ssh import SSHClient, shell_quote

log = get_logger("madbench.handlers.telemetry")

REMOTE_PID_FILE = "/tmp/madbench-telemetry.pid"
REMOTE_SCRIPT_FILE = "/tmp/madbench-telemetry.py"


def _remote_jsonl_path(role: str) -> str:
    return f"/tmp/madbench-telemetry-{role}.jsonl"


def _make_ssh(host: str, settings: Settings, key_path: str = "") -> SSHClient:
    return SSHClient(host=host, user="root", key_path=key_path or settings.ssh_private_key_path or None)


def build_telemetry_start_script(role: str, interval_ms: int = 1000) -> str:
    """Build a bash script that starts a lightweight 1 Hz pure-Python /proc + PSI + stack RSS/IO collector."""
    out_file = _remote_jsonl_path(role)
    interval_sec = max(0.2, interval_ms / 1000.0)
    if role == "madmail":
        comm_prefixes = ["madmail", "maddy", "iroh-relay"]
    else:
        comm_prefixes = [
            "master",
            "smtpd",
            "qmgr",
            "cleanup",
            "lmtp",
            "tlsmgr",
            "dovecot",
            "imap",
            "imap-login",
            "auth",
            "config",
            "filtermail",
            "doveauth",
            "nginx",
            "opendkim",
            "turnserver",
            "iroh-relay",
        ]
    return "\n".join(
        [
            "set -euo pipefail",
            f"if [ -f {REMOTE_PID_FILE} ]; then kill $(cat {REMOTE_PID_FILE}) 2>/dev/null || true; rm -f {REMOTE_PID_FILE}; fi",
            f"cat <<'PYEOF' > {REMOTE_SCRIPT_FILE}",
            "import json, os, time",
            "from pathlib import Path",
            f"OUT = Path({out_file!r})",
            f"INTERVAL = {interval_sec!r}",
            f"COMM_PREFIXES = {comm_prefixes!r}",
            "CORES = os.cpu_count() or 1",
            "def read_cpu():",
            "    parts = Path('/proc/stat').read_text().splitlines()[0].split()[1:]",
            "    return [int(x) for x in parts[:8]]",
            "def read_mem():",
            "    info = {}",
            "    for line in Path('/proc/meminfo').read_text().splitlines():",
            "        if ':' in line:",
            "            k, v = line.split(':', 1)",
            "            info[k.strip()] = int(v.strip().split()[0])",
            "    return info",
            "def read_disk_write_sectors():",
            "    total = 0",
            "    p = Path('/proc/diskstats')",
            "    if not p.is_file(): return 0",
            "    for ln in p.read_text(errors='ignore').splitlines():",
            "        toks = ln.split()",
            "        if len(toks) >= 10 and toks[2] in ('sda', 'sdb', 'vda', 'vdb', 'nvme0n1', 'nvme1n1', 'xvda', 'xvdb'):",
            "            try: total += int(toks[9])",
            "            except Exception: pass",
            "    return total",
            "def read_stack_metrics():",
            "    rss_kb = 0",
            "    procs = 0",
            "    fds = 0",
            "    me = os.getpid()",
            "    for ent in Path('/proc').iterdir():",
            "        if not ent.name.isdigit(): continue",
            "        pid = int(ent.name)",
            "        if pid == me: continue",
            "        try:",
            "            comm = (ent / 'comm').read_text(errors='ignore').strip().lower()",
            "        except OSError: continue",
            "        if not any(comm == p or comm.startswith(p + '-') or comm.startswith(p + '/') for p in COMM_PREFIXES):",
            "            continue",
            "        procs += 1",
            "        try:",
            "            for line in (ent / 'status').read_text(errors='ignore').splitlines():",
            "                if line.startswith('VmRSS:'):",
            "                    rss_kb += int(line.split()[1])",
            "                    break",
            "        except Exception: pass",
            "        try: fds += len(list((ent / 'fd').iterdir()))",
            "        except Exception: pass",
            "    return round(rss_kb / 1024.0, 2), procs, fds",
            "def read_psi(kind):",
            "    p = Path(f'/proc/pressure/{kind}')",
            "    if not p.is_file(): return {}",
            "    out = {}",
            "    for line in p.read_text().splitlines():",
            "        toks = line.split()",
            "        if toks: out[toks[0]] = ' '.join(toks[1:])",
            "    return out",
            "prev = read_cpu()",
            "prev_ws = read_disk_write_sectors()",
            "prev_t = time.time()",
            "with OUT.open('w', encoding='utf-8') as f:",
            "    while True:",
            "        time.sleep(INTERVAL)",
            "        now = time.time()",
            "        dt = max(0.1, now - prev_t)",
            "        prev_t = now",
            "        cur = read_cpu()",
            "        diffs = [c - p for c, p in zip(cur, prev)]",
            "        prev = cur",
            "        tot = max(1, sum(diffs))",
            "        idle = diffs[3] + (diffs[4] if len(diffs) > 4 else 0)",
            "        iowait = diffs[4] if len(diffs) > 4 else 0",
            "        steal = diffs[7] if len(diffs) > 7 else 0",
            "        ws = read_disk_write_sectors()",
            "        w_mb_s = round(max(0, ws - prev_ws) * 512.0 / (1024.0 * 1024.0) / dt, 3)",
            "        prev_ws = ws",
            "        mem = read_mem()",
            "        swap_used_kb = max(0, mem.get('SwapTotal', 0) - mem.get('SwapFree', 0))",
            "        stack_rss_mb, stack_procs, stack_fds = read_stack_metrics()",
            "        load1 = float(Path('/proc/loadavg').read_text().split()[0])",
            "        sample = {",
            "            'ts': round(now, 3),",
            "            'cores': CORES,",
            "            'cpu_busy_pct': round((tot - idle) * 100.0 / tot, 2),",
            "            'cpu_iowait_pct': round(iowait * 100.0 / tot, 2),",
            "            'cpu_steal_pct': round(steal * 100.0 / tot, 2),",
            "            'mem_total_kb': mem.get('MemTotal', 0),",
            "            'mem_avail_kb': mem.get('MemAvailable', 0),",
            "            'swap_used_kb': swap_used_kb,",
            "            'stack_rss_mb': stack_rss_mb,",
            "            'stack_procs': stack_procs,",
            "            'stack_fds': stack_fds,",
            "            'disk_write_mb_s': w_mb_s,",
            "            'load1': load1,",
            "            'psi_cpu': read_psi('cpu'),",
            "            'psi_io': read_psi('io'),",
            "        }",
            "        f.write(json.dumps(sample) + '\\n')",
            "        f.flush()",
            "PYEOF",
            f"nohup python3 {REMOTE_SCRIPT_FILE} >/dev/null 2>&1 &",
            f"echo $! > {REMOTE_PID_FILE}",
            f"cat {REMOTE_PID_FILE}",
            "",
        ]
    )


def build_telemetry_stop_script() -> str:
    return "\n".join(
        [
            "set -euo pipefail",
            f"if [ -f {REMOTE_PID_FILE} ]; then",
            f"  kill $(cat {REMOTE_PID_FILE}) 2>/dev/null || true",
            f"  rm -f {REMOTE_PID_FILE}",
            "fi",
            "",
        ]
    )


def summarize_telemetry_jsonl(path: Path) -> dict[str, Any]:
    """Compute peak/avg CPU, CPU-sec, full-stack RSS/procs/FDs, swap, disk write MB, and load1."""
    samples: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                samples.append(json.loads(line))
    if not samples:
        return {"samples": 0}
    cpus = [float(s.get("cpu_busy_pct", 0.0)) for s in samples]
    iowaits = [float(s.get("cpu_iowait_pct", 0.0)) for s in samples]
    steals = [float(s.get("cpu_steal_pct", 0.0)) for s in samples]
    loads = [float(s.get("load1", 0.0)) for s in samples]
    cores = max(1, int(samples[0].get("cores", 2)))
    mem_used_mb = [
        round((int(s.get("mem_total_kb", 0)) - int(s.get("mem_avail_kb", 0))) / 1024.0, 1)
        for s in samples
    ]
    swap_mb = [round(int(s.get("swap_used_kb", 0)) / 1024.0, 1) for s in samples]
    stack_rss = [float(s.get("stack_rss_mb", 0.0)) for s in samples]
    stack_procs = [int(s.get("stack_procs", 0)) for s in samples]
    stack_fds = [int(s.get("stack_fds", 0)) for s in samples]
    disk_w = [float(s.get("disk_write_mb_s", 0.0)) for s in samples]

    # Estimate total CPU-seconds across samples using timestamp deltas
    total_cpu_sec = 0.0
    total_disk_write_mb = 0.0
    for i, s in enumerate(samples):
        if i == 0:
            dt = 1.0
        else:
            dt = max(0.1, min(5.0, float(s.get("ts", 0.0)) - float(samples[i - 1].get("ts", 0.0))))
        total_cpu_sec += (float(s.get("cpu_busy_pct", 0.0)) / 100.0) * cores * dt
        total_disk_write_mb += float(s.get("disk_write_mb_s", 0.0)) * dt

    return {
        "samples": len(samples),
        "cores": cores,
        "cpu_avg_pct": round(sum(cpus) / len(cpus), 2),
        "cpu_max_pct": round(max(cpus), 2),
        "cpu_iowait_max_pct": round(max(iowaits), 2),
        "cpu_steal_max_pct": round(max(steals), 2),
        "total_cpu_sec": round(total_cpu_sec, 2),
        "mem_used_avg_mb": round(sum(mem_used_mb) / len(mem_used_mb), 1),
        "mem_used_max_mb": round(max(mem_used_mb), 1),
        "swap_used_max_mb": round(max(swap_mb), 1),
        "stack_rss_avg_mb": round(sum(stack_rss) / len(stack_rss), 2),
        "stack_rss_max_mb": round(max(stack_rss), 2),
        "stack_procs_max": max(stack_procs),
        "stack_fds_max": max(stack_fds),
        "disk_write_total_mb": round(total_disk_write_mb, 2),
        "disk_write_peak_mb_s": round(max(disk_w), 2),
        "load1_avg": round(sum(loads) / len(loads), 2),
        "load1_max": round(max(loads), 2),
    }


def register_telemetry_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_tel = subparsers.add_parser("telemetry", help="Start, stop, and pull 1 Hz server /proc + PSI telemetry")
    tel_sub = p_tel.add_subparsers(dest="telemetry_action", required=True)

    p_start = tel_sub.add_parser("start", help="Start background /proc + PSI telemetry collector on targets")
    p_start.add_argument("--role", default="all", choices=["all", "madmail", "chatmail"])
    p_start.add_argument("--interval-ms", type=int, default=1000, help="Sampling interval in ms (default: 1000)")
    p_start.add_argument("--out-dir", default="", help="Optional local output dir metadata")
    p_start.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_start.set_defaults(handler=handle_telemetry_start)

    p_stop = tel_sub.add_parser("stop", help="Stop telemetry collector on targets")
    p_stop.add_argument("--role", default="all", choices=["all", "madmail", "chatmail"])
    p_stop.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_stop.set_defaults(handler=handle_telemetry_stop)

    p_pull = tel_sub.add_parser("pull", help="Download telemetry JSONL logs from targets and summarize")
    p_pull.add_argument("--role", default="all", choices=["all", "madmail", "chatmail"])
    p_pull.add_argument("--out-dir", default="", help="Local directory to save telemetry JSONL files")
    p_pull.add_argument("--ssh-key", default="", help="Override SSH private key path")
    p_pull.set_defaults(handler=handle_telemetry_pull)


def handle_telemetry_start(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.role == "all" else [args.role]
    started: dict[str, str] = {}
    for role in roles:
        rec = state.get(role)
        if rec is None:
            log.warning("Role '%s' not in state; skipping telemetry start", role)
            continue
        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path(role))
        res = ssh.run_script(build_telemetry_start_script(role, args.interval_ms), timeout=30.0, check=True)
        pid = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "unknown"
        started[role] = pid
        log.info("Started telemetry on %s (%s) pid=%s interval=%dms", role, rec.ipv4, pid, args.interval_ms)
    print(json.dumps({"action": "start", "started": started}, indent=2))
    return 0


def handle_telemetry_stop(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.role == "all" else [args.role]
    stopped: list[str] = []
    for role in roles:
        rec = state.get(role)
        if rec is None:
            continue
        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path(role))
        ssh.run_script(build_telemetry_stop_script(), timeout=30.0, check=True)
        stopped.append(role)
        log.info("Stopped telemetry on %s (%s)", role, rec.ipv4)
    print(json.dumps({"action": "stop", "stopped": stopped}, indent=2))
    return 0


def handle_telemetry_pull(
    args: argparse.Namespace,
    settings: Settings,
    *,
    ssh_factory: Callable[[str, Settings, str], SSHClient] = _make_ssh,
) -> int:
    state = BenchmarkState(Path(getattr(args, "state_file", "") or settings.state_file))
    roles = ["madmail", "chatmail"] if args.role == "all" else [args.role]
    out_dir = Path(args.out_dir) if args.out_dir else (Path(settings.logs_dir or LOGS_DIR) / "telemetry")
    out_dir.mkdir(parents=True, exist_ok=True)

    pulled: dict[str, Any] = {}
    for role in roles:
        rec = state.get(role)
        if rec is None:
            continue
        ssh = ssh_factory(rec.ipv4, settings, args.ssh_key or state.resolve_ssh_key_path(role))
        remote_path = _remote_jsonl_path(role)
        local_path = out_dir / f"telemetry-{role}.jsonl"
        ssh.download(remote_path, local_path, timeout=60.0)
        pulled[role] = {
            "file": str(local_path),
            "summary": summarize_telemetry_jsonl(local_path),
        }
        log.info("Pulled telemetry for %s -> %s", role, local_path)

    print(json.dumps({"action": "pull", "out_dir": str(out_dir), "telemetry": pulled}, indent=2))
    return 0
