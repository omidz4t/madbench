"""End-to-end SMTP -> IMAP IDLE ping latency scenario powered by `relay-ping`."""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from typing import Any

from src.scenarios.base import Scenario, ScenarioContext, ScenarioResult


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _exec_relay_ping(ctx: ScenarioContext, args: list[str], timeout: float = 120.0) -> dict[str, Any]:
    cmd = [ctx.relay_ping_bin, *args]
    joined = " ".join(shlex.quote(part) for part in cmd)
    exec_where = f"ssh:{ctx.sender_ssh.host}" if ctx.sender_ssh is not None else "local"
    ctx.log_event(
        "EXEC",
        f"relay-ping ({exec_where})",
        f"command : {joined}\ntimeout : {timeout:.1f}s",
    )

    t0 = time.monotonic()
    if ctx.sender_ssh is not None:
        res = ctx.sender_ssh.run(joined, timeout=timeout, check=False)
        rc, stdout, stderr = res.returncode, res.stdout, res.stderr
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    log_body_parts = [
        f"returncode : {rc}",
        f"elapsed_ms : {elapsed_ms:.1f}",
    ]
    if stderr.strip():
        log_body_parts.append("stderr:\n" + stderr.strip()[:2000])
    if stdout.strip():
        log_body_parts.append("stdout:\n" + stdout.strip()[:4000])
    ctx.log_event("EXEC_OUTPUT", f"relay-ping exit={rc} ({elapsed_ms:.0f} ms)", "\n".join(log_body_parts))

    if rc != 0:
        raise RuntimeError(
            f"relay-ping failed on {exec_where} (exit {rc}): {(stderr or stdout).strip()}"
        )
    raw = stdout.strip()
    return json.loads(raw) if raw else {}


class PingScenario(Scenario):
    """Runs `relay-ping ping` against a target relay and records SMTP->IMAP IDLE latency."""

    name = "ping"
    description = "Measure end-to-end SMTP->IMAP IDLE delivery latency using relay-ping."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        count = max(1, int(ctx.params.get("count", 5)))
        interval_ms = int(ctx.params.get("interval_ms", 500))
        body_bytes = int(ctx.params.get("body_bytes", 256))
        local_ip = str(ctx.params.get("local_ip", ""))
        accounts_file = str(ctx.params.get("accounts", ""))
        timeout_sec = max(60.0, float(ctx.params.get("timeout", 30)) + count * (interval_ms / 1000.0 + 3.0))

        ping_args = [
            "ping",
            "-domain",
            ctx.target_domain,
            "-count",
            str(count),
            "-interval-ms",
            str(interval_ms),
            "-body-bytes",
            str(body_bytes),
        ]
        if accounts_file:
            ping_args.extend(["-accounts", accounts_file])
        if local_ip:
            ping_args.extend(["-local-ip", local_ip])

        try:
            out = _exec_relay_ping(ctx, ping_args, timeout=timeout_sec)
            e2e = out.get("total_e2e_ms") if isinstance(out.get("total_e2e_ms"), dict) else {}
            received = int(e2e.get("count", out.get("received", out.get("succeeded", 0))))
            sent = int(out.get("count", out.get("sent", count)))
            failed = int(out.get("failed", max(0, sent - received)))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=received > 0 and failed == 0,
                duration_sec=round(time.monotonic() - started, 3),
                metrics=out,
            )
        except Exception as exc:
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=False,
                duration_sec=round(time.monotonic() - started, 3),
                error=str(exc),
            )
