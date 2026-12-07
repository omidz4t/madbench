"""Concurrent 1:1 chat throughput scenario powered by `relay-ping`."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from typing import Any

from src.scenarios.base import Scenario, ScenarioContext, ScenarioResult
from src.scenarios.ping import _exec_relay_ping, _percentile


class ConcurrentChatScenario(Scenario):
    """Runs concurrent `relay-ping ping` workers against a single target server."""

    name = "concurrent-chat"
    description = "Measure sustained concurrent SMTP->IMAP delivery throughput and latency."

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        started = time.monotonic()
        workers = max(1, int(ctx.params.get("workers", 4)))
        messages_per_worker = max(1, int(ctx.params.get("messages_per_worker", 5)))
        interval_ms = int(ctx.params.get("interval_ms", 250))
        timeout_sec = max(60.0, float(ctx.params.get("timeout", 30)) + messages_per_worker * 3.0)
        local_ip_prefix = str(ctx.params.get("local_ip_prefix", ""))

        try:
            def _worker(idx: int) -> dict[str, Any]:
                cmd = [
                    "ping",
                    "-domain",
                    ctx.target_domain,
                    "-count",
                    str(messages_per_worker),
                    "-interval-ms",
                    str(interval_ms),
                ]
                if local_ip_prefix:
                    cmd.extend(["-local-ip", f"{local_ip_prefix}.{idx + 10}"])
                return _exec_relay_ping(ctx, cmd, timeout=timeout_sec)

            worker_outputs: list[dict[str, Any]] = []
            errors = 0
            bench_start = time.monotonic()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_worker, i) for i in range(workers)]
                for fut in as_completed(futs):
                    try:
                        worker_outputs.append(fut.result())
                    except Exception:
                        errors += 1
            bench_elapsed = max(0.001, time.monotonic() - bench_start)

            attempted = workers * messages_per_worker
            succeeded = sum(
                int(
                    (w.get("total_e2e_ms") or {}).get("count", w.get("received", w.get("succeeded", 0)))
                )
                for w in worker_outputs
            )
            failed = max(0, attempted - succeeded)
            p50s = sorted(
                float((w.get("total_e2e_ms") or {}).get("p50_ms", w.get("p50_ms", 0.0)))
                for w in worker_outputs
            )
            p95s = sorted(
                float((w.get("total_e2e_ms") or {}).get("p95_ms", w.get("p95_ms", 0.0)))
                for w in worker_outputs
            )

            metrics = {
                "workers": workers,
                "messages_per_worker": messages_per_worker,
                "attempted": attempted,
                "succeeded": succeeded,
                "failed": failed,
                "delivery_ratio": round(succeeded / attempted, 4) if attempted else 0.0,
                "throughput_msg_per_sec": round(succeeded / bench_elapsed, 2),
                "worker_p50_median_ms": round(_percentile(p50s, 50.0), 2),
                "worker_p95_max_ms": round(p95s[-1], 2) if p95s else 0.0,
            }
            return ScenarioResult(
                scenario=self.name,
                target_role=ctx.target_role,
                target_domain=ctx.target_domain,
                ok=succeeded > 0 and failed == 0,
                duration_sec=round(time.monotonic() - started, 3),
                metrics=metrics,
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
