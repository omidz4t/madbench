"""Base abstractions and sequential runner for benchmark scenarios."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import time
from typing import Any, Callable

from src.logger import append_ascii_journal
from src.utils.ssh import SSHClient


@dataclass
class ScenarioContext:
    target_role: str
    target_domain: str
    target_ipv4: str = ""
    vlan_ip: str = ""
    sender_ssh: SSHClient | None = None
    relay_ping_bin: str = "relay-ping"
    output_dir: Path = field(default_factory=lambda: Path("results"))
    journal_path: Path | None = None
    params: dict[str, Any] = field(default_factory=dict)

    def log_event(self, category: str, title: str, body: str) -> None:
        if self.journal_path is not None:
            append_ascii_journal(self.journal_path, category, title, body)


@dataclass
class ScenarioResult:
    scenario: str
    target_role: str
    target_domain: str
    ok: bool
    duration_sec: float
    metrics: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Scenario:
    """Base class for all madbench benchmark scenarios."""

    name: str = "base"
    description: str = ""

    def run(self, ctx: ScenarioContext) -> ScenarioResult:
        raise NotImplementedError


def format_metrics_ascii(metrics: dict[str, Any]) -> str:
    """Render scenario metrics (including nested latency buckets) as a readable ASCII table."""
    if not metrics:
        return "(no metrics recorded)"

    scalars: list[tuple[str, Any]] = []
    buckets: list[tuple[str, dict[str, Any]]] = []
    for k, v in metrics.items():
        if isinstance(v, dict) and any(stat in v for stat in ("p50_ms", "avg_ms", "min_ms")):
            buckets.append((k, v))
        else:
            scalars.append((k, v))

    lines: list[str] = []
    for k, v in scalars:
        lines.append(f"  {k:<26}: {v}")

    if buckets:
        if lines:
            lines.append("")
        header = (
            f"  {'metric':<22} {'count':>6} {'min_ms':>8} {'avg_ms':>8} "
            f"{'p50_ms':>8} {'p95_ms':>8} {'p99_ms':>8} {'max_ms':>8}"
        )
        lines.append(header)
        lines.append("  " + "-" * (len(header) - 2))
        for name, stats in buckets:
            lines.append(
                f"  {name:<22} "
                f"{int(stats.get('count', 0)):>6d} "
                f"{float(stats.get('min_ms', 0.0)):>8.2f} "
                f"{float(stats.get('avg_ms', 0.0)):>8.2f} "
                f"{float(stats.get('p50_ms', 0.0)):>8.2f} "
                f"{float(stats.get('p95_ms', 0.0)):>8.2f} "
                f"{float(stats.get('p99_ms', 0.0)):>8.2f} "
                f"{float(stats.get('max_ms', 0.0)):>8.2f}"
            )

    return "\n".join(lines)


def run_sequential_scenarios(
    scenario: Scenario,
    contexts: list[ScenarioContext],
    *,
    cooldown_sec: float = 0.0,
    output_file: Path | None = None,
    on_progress: Callable[[str, int], None] | None = None,
) -> list[ScenarioResult]:
    """Run a scenario strictly sequentially across targets with optional cooldown."""
    results: list[ScenarioResult] = []
    total = len(contexts)
    for idx, ctx in enumerate(contexts):
        if idx > 0 and cooldown_sec > 0:
            if on_progress is not None:
                on_progress(f"cooldown {cooldown_sec:.0f}s before {ctx.target_role}", idx)
            ctx.log_event(
                "COOLDOWN",
                f"Waiting {cooldown_sec:.1f}s before target {idx + 1}/{total} ({ctx.target_role})",
                f"Strict sequential isolation cooldown: {cooldown_sec:.1f} seconds",
            )
            time.sleep(cooldown_sec)

        if on_progress is not None:
            on_progress(f"running {scenario.name} on {ctx.target_role} ({idx + 1}/{total})", idx)
        ctx.log_event(
            "TARGET_START",
            f"[{idx + 1}/{total}] {ctx.target_role} ({ctx.target_domain})",
            "\n".join(
                [
                    f"target_role   : {ctx.target_role}",
                    f"target_domain : {ctx.target_domain}",
                    f"target_ipv4   : {ctx.target_ipv4 or '-'}",
                    f"vlan_ip       : {ctx.vlan_ip or '-'}",
                    f"exec_mode     : {'remote-ssh (' + ctx.sender_ssh.host + ')' if ctx.sender_ssh else 'local'}",
                    f"relay_ping    : {ctx.relay_ping_bin}",
                    f"params        : {json.dumps(ctx.params, sort_keys=True)}",
                ]
            ),
        )
        res = scenario.run(ctx)
        results.append(res)
        if on_progress is not None:
            on_progress(f"finished {ctx.target_role} ({'ok' if res.ok else 'failed'})", idx + 1)

    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "scenario": scenario.name,
            "sequential": True,
            "results": [r.to_dict() for r in results],
        }
        output_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return results
