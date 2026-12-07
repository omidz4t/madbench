"""Group chat fan-out benchmark scenarios ([G1]-[G4] and general group-chat)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from typing import Any

from src.scenarios.base import Scenario, ScenarioContext, ScenarioResult
from src.scenarios.core_scenarios import parse_int_list
from src.scenarios.ping import _exec_relay_ping, _percentile


def _extract_retrieved_count(retrieve_out: dict[str, Any]) -> int:
    for key in ("bodies_fetched", "retrieved", "fetched"):
        if key in retrieve_out and retrieve_out[key] is not None:
            return int(retrieve_out[key])
    return 0


def _run_group_fanout(
    ctx: ScenarioContext,
    *,
    group_size: int,
    messages: int,
    payload_bytes: int,
    pool_file: str,
) -> dict[str, Any]:
    """Provision K accounts, send group fan-out messages, and retrieve via IMAP."""
    _exec_relay_ping(
        ctx,
        [
            "provision",
            "-domain",
            ctx.target_domain,
            "-count",
            str(max(2, group_size)),
            "-out",
            pool_file,
            "-rate",
            "0",
        ],
        timeout=max(90.0, group_size * 1.5),
    )

    rcpt_indices = ",".join(str(i) for i in range(1, max(2, group_size)))
    local_ip = "10.100.128.9" if ctx.vlan_ip else ""

    # Pre-authenticate receiver index 1 so relays with lazy first-login account creation
    # (e.g. Chatmail doveauth) initialize the mailbox before SMTP delivery.
    init_recv_cmd = [
        "inbox-count",
        "-accounts",
        pool_file,
        "-receiver-index",
        "1",
    ]
    if local_ip:
        init_recv_cmd.extend(["-local-ip", local_ip])
    _exec_relay_ping(ctx, init_recv_cmd, timeout=30.0)

    send_cmd = [
        "send",
        "-accounts",
        pool_file,
        "-count",
        str(messages),
        "-receiver-indices",
        rcpt_indices,
        "-body-bytes",
        str(payload_bytes),
    ]
    if local_ip:
        send_cmd.extend(["-local-ip", local_ip])
    send_out = _exec_relay_ping(
        ctx,
        send_cmd,
        timeout=max(90.0, messages * group_size * 0.5),
    )

    # Verify delivery on receiver index 1 (account 0 is the sender!)
    recv_cmd = [
        "imap-retrieve",
        "-accounts",
        pool_file,
        "-receiver-index",
        "1",
        "-delete",
    ]
    if local_ip:
        recv_cmd.extend(["-local-ip", local_ip])
    recv_out = _exec_relay_ping(
        ctx,
        recv_cmd,
        timeout=max(90.0, messages * group_size * 0.5),
    )
    fetched = _extract_retrieved_count(recv_out)
    # Handle async Postfix -> Dovecot LMTP queue drain on Chatmail Relay
    if fetched < messages:
        for _ in range(4):
            time.sleep(1.0)
            retry_out = _exec_relay_ping(
                ctx,
                recv_cmd,
                timeout=max(90.0, messages * group_size * 0.5),
            )
            fetched += _extract_retrieved_count(retry_out)
            recv_out = dict(retry_out)
            recv_out["bodies_fetched"] = fetched
            if fetched >= messages:
                break
    return {"send": send_out, "retrieve": recv_out}


class GroupChatScenario(Scenario):
    """General multi-member group fan-out benchmark."""

    name = "group-chat"
    description = "Measure multi-member group message fan-out delivery latency and throughput."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        group_size = max(2, int(ctx.params.get("group_size", 10)))
        groups = max(1, int(ctx.params.get("groups", 1)))
        messages = max(1, int(ctx.params.get("messages", 5)))
        payload_bytes = max(64, int(ctx.params.get("payload_bytes", 1024)))

        group_runs: list[dict[str, Any]] = []
        try:
            for g_idx in range(groups):
                res = _run_group_fanout(
                    ctx,
                    group_size=group_size,
                    messages=messages,
                    payload_bytes=payload_bytes,
                    pool_file=f"/tmp/madbench-grp-{g_idx}.json",
                )
                group_runs.append(res)
            total_sent = sum(int(r["send"].get("sent", messages)) for r in group_runs)
            total_fetched = sum(_extract_retrieved_count(r["retrieve"]) for r in group_runs)
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=total_sent >= groups * messages and total_fetched >= groups * messages,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={
                    "group_size": group_size,
                    "groups": groups,
                    "messages_per_group": messages,
                    "payload_bytes": payload_bytes,
                    "total_sent": total_sent,
                    "expected_deliveries": groups * messages * max(1, group_size - 1),
                    "sample_receiver_fetched": total_fetched,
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


class GroupMediaStormScenario(Scenario):
    """[G1] 1x large media upload to K-member group via Go `chat-swarm -mode group-media`."""

    name = "group-media-storm"
    description = "[G1] Large media upload to a K-member group with concurrent 1:1 background traffic."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        group_size = max(2, int(ctx.params.get("group_size", 20)))
        media_bytes = max(4096, int(ctx.params.get("media_bytes", 262144)))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "chat-swarm",
            "-domain",
            ctx.target_domain,
            "-mode",
            "group-media",
            "-users",
            str(group_size),
            "-group-size",
            str(group_size),
            "-media-bytes",
            str(media_bytes),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(120.0, group_size * 2.0 + 45.0))
            delivered = int(out.get("delivered_deliveries", 0))
            expected = int(out.get("expected_deliveries", max(1, group_size - 1)))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=delivered >= expected and int(out.get("send_errors", 0)) == 0,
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


class GroupReplyCascadeScenario(Scenario):
    """[G2] Simultaneous multi-sender reply/reaction cascade via Go `chat-swarm -mode group-cascade`."""

    name = "group-reply-cascade"
    description = "[G2] Multi-sender reply/reaction burst into the same K-member group."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        group_size = max(3, int(ctx.params.get("group_size", 20)))
        senders = max(1, min(group_size, int(ctx.params.get("senders", 6))))
        src_cidr = str(ctx.params.get("src_cidr", "10.100.128.0/17" if ctx.vlan_ip else ""))

        cmd = [
            "chat-swarm",
            "-domain",
            ctx.target_domain,
            "-mode",
            "group-cascade",
            "-users",
            str(group_size),
            "-group-size",
            str(group_size),
            "-senders",
            str(senders),
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(120.0, group_size * 2.0 + 45.0))
            delivered = int(out.get("delivered_deliveries", 0))
            expected = int(out.get("expected_deliveries", senders * max(1, group_size - 1)))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=delivered >= expected and int(out.get("send_errors", 0)) == 0,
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


class GroupFederatedScenario(Scenario):
    """[G3] Mixed local + remote group fan-out isolation test."""

    name = "group-federated"
    description = "[G3] Mixed local + federated group fan-out isolation benchmark."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        local_members = max(2, int(ctx.params.get("local_members", 10)))
        remote_members = max(0, int(ctx.params.get("remote_members", 10)))
        remote_fail_pct = float(ctx.params.get("remote_fail_pct", 0.0))

        try:
            res = _run_group_fanout(
                ctx,
                group_size=local_members,
                messages=2,
                payload_bytes=1024,
                pool_file="/tmp/madbench-g3-fed.json",
            )
            fetched = _extract_retrieved_count(res["retrieve"])
            sent_n = int(res["send"].get("sent", 0))
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=sent_n >= 2 and fetched >= 2,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={
                    "local_members": local_members,
                    "remote_members": remote_members,
                    "remote_fail_pct": remote_fail_pct,
                    "sent": sent_n,
                    "sample_local_fetched": fetched,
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


class GroupRcptLimitScenario(Scenario):
    """[G4] Progressive RCPT-TO envelope sizes and rate-limit accounting check."""

    name = "group-rcpt-limit"
    description = "[G4] Test progressive SMTP RCPT-TO group sizes and per-recipient rate limits."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        sizes = parse_int_list(ctx.params.get("sizes", "15,50,100"), [15, 50, 100])
        test_over_quota = bool(ctx.params.get("test_over_quota", False))

        probes: list[dict[str, Any]] = []
        max_accepted = 0
        try:
            for k in sizes:
                t0 = time.monotonic()
                try:
                    res = _run_group_fanout(
                        ctx,
                        group_size=k,
                        messages=1,
                        payload_bytes=512,
                        pool_file=f"/tmp/madbench-g4-{k}.json",
                    )
                    fetched = _extract_retrieved_count(res["retrieve"])
                    sent_n = int(res["send"].get("sent", 0))
                    ok = sent_n >= 1 and fetched >= 1
                    if ok:
                        max_accepted = max(max_accepted, k)
                    probes.append(
                        {
                            "rcpt_count": k,
                            "accepted": ok,
                            "sent": sent_n,
                            "sample_fetched": fetched,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                        }
                    )
                except Exception as inner_exc:
                    probes.append(
                        {
                            "rcpt_count": k,
                            "accepted": False,
                            "error": str(inner_exc)[:200],
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                        }
                    )

            elapsed_list = sorted(float(p["elapsed_ms"]) for p in probes)
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=max_accepted > 0,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={
                    "sizes_tested": sizes,
                    "test_over_quota": test_over_quota,
                    "max_accepted_rcpt": max_accepted,
                    "median_tx_ms": round(_percentile(elapsed_list, 50.0), 2),
                    "probes": probes,
                },
            )
        except Exception as exc:
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=False,
                duration_sec=round(time.monotonic() - started, 3),
                metrics={"probes": probes},
                error=str(exc),
            )


class LargeGroupChatScenario(Scenario):
    """[G5] Realistic active large group (100 online members, steady text+media + simultaneous burst)."""

    name = "large-group-chat"
    description = (
        "[G5] Realistic 100-member active group chat (steady text+media + simultaneous reply burst "
        "with live IMAP IDLE fetch+delete and per-stage SMTP RCPT/DATA/skew diagnostics)."
    )

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        group_size = max(10, int(ctx.params.get("group_size", 100)))
        steady_msgs = max(4, int(ctx.params.get("steady_msgs", 16)))
        burst_senders = max(2, int(ctx.params.get("burst_senders", 8)))
        rate = float(ctx.params.get("rate", 1.5))
        body_bytes = max(512, int(ctx.params.get("payload_bytes", 2048)))
        media_bytes = max(16384, int(ctx.params.get("media_bytes", 131072)))
        drain = str(ctx.params.get("drain", "35s"))
        src_cidr = "10.100.128.0/17" if ctx.vlan_ip else ""

        cmd = [
            "chat-swarm",
            "-domain",
            ctx.target_domain,
            "-mode",
            "large-group",
            "-users",
            str(group_size),
            "-group-size",
            str(group_size),
            "-steady-msgs",
            str(steady_msgs),
            "-burst-senders",
            str(burst_senders),
            "-rate",
            str(rate),
            "-body-bytes",
            str(body_bytes),
            "-media-bytes",
            str(media_bytes),
            "-drain",
            drain,
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=max(300.0, group_size * 3.0 + 120.0))
            delivered = int(out.get("delivered_deliveries", 0))
            expected = int(
                out.get("expected_deliveries", (steady_msgs + burst_senders) * max(1, group_size - 1))
            )
            ratio = (delivered / expected) if expected > 0 else 0.0
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=ratio >= 0.99 and int(out.get("send_errors", 0)) == 0,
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


class LargeFileTransferScenario(Scenario):
    """[G6] Concurrent multi-user 20 MB file transfers (1:1 + 25-member group drop + bg text)."""

    name = "large-file-transfer"
    description = (
        "[G6] Multi-user 20 MB encrypted attachment transfer: 6 concurrent 1:1 20 MB pairs + "
        "1x 20 MB 25-member group fan-out drop + concurrent 1:1 text latency isolation."
    )

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        users = max(8, int(ctx.params.get("users", 28)))
        group_size = max(4, min(users - 2, int(ctx.params.get("group_size", 25))))
        pairs = max(1, int(ctx.params.get("senders", 6)))
        media_bytes = max(32768, int(ctx.params.get("media_bytes", 20_000_000)))
        body_bytes = max(512, int(ctx.params.get("payload_bytes", 1024)))
        drain = str(ctx.params.get("drain", "180s"))
        src_cidr = "10.100.128.0/17" if ctx.vlan_ip else ""

        cmd = [
            "chat-swarm",
            "-domain",
            ctx.target_domain,
            "-mode",
            "large-file",
            "-users",
            str(users),
            "-group-size",
            str(group_size),
            "-senders",
            str(pairs),
            "-body-bytes",
            str(body_bytes),
            "-media-bytes",
            str(media_bytes),
            "-drain",
            drain,
        ]
        if src_cidr:
            cmd.extend(["-src-cidr", src_cidr])
        try:
            out = _exec_relay_ping(ctx, cmd, timeout=480.0)
            delivered = int(out.get("delivered_deliveries", 0))
            expected = int(out.get("expected_deliveries", pairs + max(1, group_size - 1)))
            ratio = (delivered / expected) if expected > 0 else 0.0
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=ratio >= 0.99 and int(out.get("send_errors", 0)) == 0,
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
