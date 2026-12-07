"""Core benchmark scenarios: idle-scale, realistic-chat, ramp-load, and soak."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import math
import random
import re
import time
from typing import Any

from src.scenarios.base import Scenario, ScenarioContext, ScenarioResult
from src.scenarios.ping import _exec_relay_ping, _percentile


def parse_duration_seconds(value: str | int | float) -> float:
    """Parse duration strings like '30s', '5m', '1h', or plain seconds into float seconds."""
    if isinstance(value, (int, float)):
        return max(1.0, float(value))
    raw = str(value).strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h)?", raw)
    if not m:
        raise ValueError(f"Invalid duration '{value}' (expected e.g. 30s, 5m, 1h)")
    num = float(m.group(1))
    unit = m.group(2) or "s"
    mult = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
    return max(0.1, num * mult)


def parse_int_list(raw: str | list[int], default: list[int]) -> list[int]:
    if isinstance(raw, list):
        return [int(x) for x in raw]
    text = str(raw or "").strip()
    if not text:
        return list(default)
    return [int(part.strip()) for part in text.split(",") if part.strip()]


class IdleScaleScenario(Scenario):
    """Stage 1: Progressive TLS IMAP IDLE connection concurrency scaling via Go `idle-scale`."""

    name = "idle-scale"
    description = "Measure IMAP IDLE connection scalability across stepped concurrency levels."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        steps = parse_int_list(ctx.params.get("steps", "100,250,500"), [100, 250, 500])
        hold_sec = float(ctx.params.get("hold_sec", 5.0))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "idle-scale",
            "-domain",
            ctx.target_domain,
            "-steps",
            ",".join(str(s) for s in steps),
            "-hold-sec",
            f"{hold_sec:.2f}",
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])

        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(120.0, max(steps) * 1.0 + len(steps) * hold_sec + 30.0))
            step_rows = out.get("steps") or []
            all_ok = bool(step_rows) and all(int(s.get("failed", 0)) == 0 and int(s.get("connected", 0)) > 0 for s in step_rows)
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=all_ok,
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


class RealisticChatScenario(Scenario):
    """Open-loop Poisson-paced concurrent chat workload via Go `chat-swarm`."""

    name = "realistic-chat"
    description = "Run open-loop Poisson-paced realistic concurrent chat traffic with optional canaries."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        users = max(2, int(ctx.params.get("users", 20)))
        rate_rps = max(0.2, float(ctx.params.get("rate", 4.0)))
        duration_str = str(ctx.params.get("duration", "15s"))
        duration_sec = parse_duration_seconds(duration_str)
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))
        group_size = max(2, min(users, int(ctx.params.get("group_size", 5))))

        cmd = [
            "chat-swarm",
            "-domain",
            ctx.target_domain,
            "-mode",
            "realistic",
            "-users",
            str(users),
            "-rate",
            f"{rate_rps:.2f}",
            "-duration",
            duration_str,
            "-group-size",
            str(group_size),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])

        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(120.0, duration_sec + users * 1.5 + 45.0))
            delivered = int(out.get("delivered_deliveries", 0))
            send_errs = int(out.get("send_errors", 0))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=delivered > 0 and send_errs == 0,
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


class RampLoadScenario(Scenario):
    """Progressive multi-client open-loop RPS ramp to locate saturation knee fairly for cmdeploy & Madmail."""

    name = "ramp-load"
    description = "Multi-client open-loop RPS ramp (5->15->30 rps across 30 users) finding the saturation knee."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        start_rps = max(1, int(ctx.params.get("start_rps", 5)))
        max_rps = max(start_rps, int(ctx.params.get("max_rps", 25)))
        step_sec = max(1, int(ctx.params.get("step_sec", 8)))
        users = max(4, int(ctx.params.get("ramp_users", 30)))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))
        raw_steps = ctx.params.get("ramp_steps", ctx.params.get("steps", 3))
        if isinstance(raw_steps, str) and "," in raw_steps:
            steps = max(1, len(parse_int_list(raw_steps, [1, 2, 3])))
        else:
            steps = max(1, int(raw_steps))

        if steps == 1 or start_rps == max_rps:
            rates = [start_rps]
        else:
            delta = (max_rps - start_rps) / (steps - 1)
            rates = [max(1, int(round(start_rps + i * delta))) for i in range(steps)]

        stage_metrics: list[dict[str, Any]] = []
        peak_rps = 0.0
        all_ok = True
        try:
            for rate in rates:
                cmd = [
                    "chat-swarm",
                    "-domain",
                    ctx.target_domain,
                    "-mode",
                    "soak",
                    "-users",
                    str(users),
                    "-rate",
                    str(rate),
                    "-duration",
                    f"{step_sec}s",
                    "-drain",
                    "10s",
                ]
                if src_cidr:
                    cmd.extend(["-src-cidr", src_cidr])
                out = _exec_relay_ping(ctx, cmd, timeout=max(90.0, step_sec * 4.0 + 45.0))
                e2e = out.get("total_e2e_ms") or {}
                sent = int(out.get("sent_messages", 0))
                expected = int(out.get("expected_deliveries", sent))
                received = int(out.get("delivered_deliveries", int(e2e.get("count", 0))))
                achieved = round(float(out.get("achieved_rps", received / max(1.0, float(step_sec)))), 2)
                peak_rps = max(peak_rps, achieved)
                ok = received > 0 and int(out.get("send_errors", 0)) == 0 and received >= int(expected * 0.95)
                if not ok:
                    all_ok = False
                stage_metrics.append(
                    {
                        "target_rps": rate,
                        "achieved_rps": achieved,
                        "sent": sent,
                        "received": received,
                        "expected": expected,
                        "send_errors": int(out.get("send_errors", 0)),
                        "p50_ms": float(e2e.get("p50_ms", 0.0)),
                        "p95_ms": float(e2e.get("p95_ms", 0.0)),
                        "p99_ms": float(e2e.get("p99_ms", e2e.get("p95_ms", 0.0))),
                        "ok": ok,
                    }
                )
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=all_ok and len(stage_metrics) > 0,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={
                    "start_rps": start_rps,
                    "max_rps": max_rps,
                    "step_sec": step_sec,
                    "users": users,
                    "peak_achieved_rps": peak_rps,
                    "stages": stage_metrics,
                },
            )
        except Exception as exc:
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=False,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={"stages": stage_metrics},
                error=str(exc),
            )


class SoakScenario(Scenario):
    """Sustained constant-rate soak test measuring latency drift and long-term stability."""

    name = "soak"
    description = "Run a sustained steady-state load soak test to detect latency drift or leaks."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        duration_sec = parse_duration_seconds(ctx.params.get("duration", "30s"))
        workers = max(1, int(ctx.params.get("workers", 2)))
        rate_rps = max(0.5, float(ctx.params.get("rate", 2.0)))
        count_per_worker = max(2, int(round((rate_rps * duration_sec) / workers)))
        interval_ms = max(50, int(round(1000.0 * workers / rate_rps)))

        try:
            def _worker(_idx: int) -> dict[str, Any]:
                return _exec_relay_ping(
                    ctx,
                    [
                        "ping",
                        "-domain",
                        ctx.target_domain,
                        "-count",
                        str(count_per_worker),
                        "-interval-ms",
                        str(interval_ms),
                    ],
                    timeout=max(90.0, duration_sec + 60.0),
                )

            outputs: list[dict[str, Any]] = []
            errs = 0
            t0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in as_completed([pool.submit(_worker, i) for i in range(workers)]):
                    try:
                        outputs.append(fut.result())
                    except Exception:
                        errs += 1
            elapsed = max(0.001, time.monotonic() - t0)

            attempted = workers * count_per_worker
            succeeded = sum(int((w.get("total_e2e_ms") or {}).get("count", 0)) for w in outputs)
            p50s = sorted(float((w.get("total_e2e_ms") or {}).get("p50_ms", 0.0)) for w in outputs)
            p95s = sorted(float((w.get("total_e2e_ms") or {}).get("p95_ms", 0.0)) for w in outputs)

            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=succeeded == attempted and errs == 0,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={
                    "duration_sec": round(duration_sec, 1),
                    "workers": workers,
                    "target_rate_rps": rate_rps,
                    "achieved_rps": round(succeeded / elapsed, 2),
                    "attempted": attempted,
                    "succeeded": succeeded,
                    "failed": max(0, attempted - succeeded),
                    "p50_median_ms": round(_percentile(p50s, 50.0), 2),
                    "p95_max_ms": round(p95s[-1], 2) if p95s else 0.0,
                },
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
