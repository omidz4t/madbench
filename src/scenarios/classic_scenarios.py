"""Classic throughput & leak-audit benchmark scenarios (01 Provision, 04a/b Stress, 04d Burst, 06a/b Fan-In + IMAP Retrieve)."""

from __future__ import annotations

import time

from src.scenarios.base import Scenario, ScenarioContext, ScenarioResult
from src.scenarios.ping import _exec_relay_ping


class ProvisionBenchScenario(Scenario):
    """01 Provision: Measure account creation latency (p50/p95) and signup throughput."""

    name = "provision-bench"
    description = "[01] Provision N accounts at full speed and measure signup p50/p95 latency and rate."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        count = max(10, int(ctx.params.get("provision_count", 60)))
        cmd = [
            "provision",
            "-domain",
            ctx.target_domain,
            "-count",
            str(count),
            "-rate",
            "0",
            "-out",
            f"/tmp/madbench-prov-{ctx.target_role}.json",
        ]
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(90.0, count * 1.5))
            created = int(out.get("created", 0))
            errs = int(out.get("errors", 0))
            elapsed_s = max(0.001, float(out.get("elapsed_s", 1.0)))
            out["accounts_per_s"] = round(created / elapsed_s, 2)
            # Expose latency under total_e2e_ms alias for unified chart rendering
            if isinstance(out.get("latency"), dict):
                out["provision_latency_ms"] = out["latency"]
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=created >= count and errs == 0,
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


class _StressBaseScenario(Scenario):
    default_workers: int = 10
    default_messages: int = 200

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        workers = max(2, int(ctx.params.get("stress_workers", self.default_workers)))
        messages = max(workers, int(ctx.params.get("stress_messages", self.default_messages)))
        body_bytes = max(64, int(ctx.params.get("body_bytes", 512)))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "stress",
            "-domain",
            ctx.target_domain,
            "-workers",
            str(workers),
            "-messages",
            str(messages),
            "-max-per-sender",
            str(int(ctx.params.get("max_per_sender", 8))),
            "-body-bytes",
            str(body_bytes),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(240.0, messages * 0.6 + workers * 3.0))
            delivered = int(out.get("delivered", 0))
            rate_limited = int(out.get("rate_limited", 0))
            send_errors = int(out.get("send_errors", 0))
            # A server enforcing a real rate limit still produces a valid measured benchmark result
            ok = delivered > 0 and (send_errors == rate_limited or delivered >= int(messages * 0.9))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=ok,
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


class Stress10wScenario(_StressBaseScenario):
    """04a Stress 10w: 10 concurrent worker pairs sending end-to-end messages."""

    name = "stress-10w"
    description = "[04a] 10 concurrent E2E worker pairs (SMTP -> IMAP IDLE -> DELETE) measuring msg/s."
    default_workers = 10
    default_messages = 200


class Stress30wScenario(_StressBaseScenario):
    """04b Stress 30w: 30 concurrent worker pairs under high E2E load (fair <=8/sender)."""

    name = "stress-30w"
    description = "[04b] 30 concurrent E2E worker pairs (480 msgs, <=8/sender) measuring sustained throughput & RAM/FD."
    default_workers = 30
    default_messages = 480


class MaxThroughputScenario(Scenario):
    """04e Max Fair Throughput: Stepped multi-client E2E scaling curve (10w->25w->50w->75w, <=8/sender)."""

    name = "max-throughput"
    description = "[04e] Stepped multi-client E2E waves (10w->25w->50w->75w, <=8/sender) finding true peak & SLO msg/s."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        steps = str(ctx.params.get("throughput_steps", "10,25,50,75"))
        msgs_per_sender = max(2, int(ctx.params.get("msgs_per_sender", 8)))
        body_bytes = max(64, int(ctx.params.get("body_bytes", 512)))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "max-throughput",
            "-domain",
            ctx.target_domain,
            "-steps",
            steps,
            "-msgs-per-sender",
            str(msgs_per_sender),
            "-body-bytes",
            str(body_bytes),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=420.0)
            delivered = int(out.get("total_delivered", 0))
            peak = float(out.get("peak_e2e_per_s", 0.0))
            waves = out.get("waves") or []
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=delivered > 0 and peak > 0 and len(waves) > 0,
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


class SingleSenderBurstScenario(Scenario):
    """04d Single-Sender Burst: 4 SMTP connections from 1 account for 15s (measures throughput & rate limit)."""

    name = "single-sender-burst"
    description = "[04d] Single-sender 4-worker SMTP burst for 15s (measures flat throughput vs rate-limit)."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        workers = max(1, int(ctx.params.get("burst_workers", 4)))
        duration = str(ctx.params.get("burst_duration", "15s"))
        local_ip = str(ctx.params.get("local_ip", "10.100.128.5" if ctx.vlan_ip else ""))

        cmd = [
            "burst",
            "-domain",
            ctx.target_domain,
            "-workers",
            str(workers),
            "-duration",
            duration,
        ]
        if local_ip:
            cmd.extend(["-local-ip", local_ip])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=90.0)
            sent = int(out.get("sent_messages", 0))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=sent > 0,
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


class FanInRetrieveScenario(Scenario):
    """06a 1k Fan-In + 06b Raw IMAP Retrieve & Delete Leak Audit."""

    name = "fan-in"
    description = "[06a/06b] 1,000-msg fan-in (125 senders -> 1 INBOX, 8/sender) + bulk IMAP retrieve + delete leak audit."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        senders = max(5, int(ctx.params.get("fan_in_senders", 125)))
        messages = max(senders, int(ctx.params.get("fan_in_messages", 1000)))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "fan-in",
            "-domain",
            ctx.target_domain,
            "-senders",
            str(senders),
            "-messages",
            str(messages),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(300.0, messages * 0.4 + senders * 1.5))
            sent = int(out.get("sent_messages", 0))
            fetched = int(out.get("fetched", 0))
            leaked = int(out.get("remaining_leaked", 0))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=sent > 0 and fetched >= int(sent * 0.95) and leaked == 0,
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
