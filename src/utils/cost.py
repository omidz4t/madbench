"""Pure-Python Linode cost & duration estimator and interactive confirmation prompt."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import sys
from typing import Callable, Iterable

# Fallback Linode hourly USD rates (used when live API pricing is unavailable)
DEFAULT_PLAN_HOURLY_USD: dict[str, tuple[float, str]] = {
    "g6-nanode-1": (0.0075, "1 Shared CPU / 1 GB RAM"),
    "g6-standard-1": (0.018, "1 Shared CPU / 2 GB RAM"),
    "g6-standard-2": (0.036, "2 Shared CPU / 4 GB RAM"),
    "g6-standard-4": (0.072, "4 Shared CPU / 8 GB RAM"),
    "g6-dedicated-2": (0.054, "2 Dedicated CPU / 4 GB RAM"),
    "g6-dedicated-4": (0.108, "4 Dedicated CPU / 8 GB RAM"),
    "g6-dedicated-8": (0.216, "8 Dedicated CPU / 16 GB RAM"),
    "g6-dedicated-16": (0.432, "16 Dedicated CPU / 32 GB RAM"),
}

# Approximate scenario execution time per target (minutes)
DEFAULT_SCENARIO_MINUTES: dict[str, float] = {
    "provision-bench": 0.5,
    "ping": 0.5,
    "concurrent-chat": 1.0,
    "idle-scale": 1.5,
    "stress-10w": 1.0,
    "stress-30w": 1.5,
    "max-throughput": 2.5,
    "single-sender-burst": 0.5,
    "realistic-chat": 1.5,
    "fan-in": 2.0,
    "ramp-load": 1.0,
    "soak": 1.5,
    "group-chat": 1.0,
    "group-media-storm": 1.0,
    "group-reply-cascade": 1.0,
    "group-federated": 0.8,
    "group-rcpt-limit": 1.0,
    "large-group-chat": 2.0,
    "large-file-transfer": 2.5,
}


@dataclass(frozen=True)
class ServerCostItem:
    role: str
    plan: str
    specs: str
    hourly_usd: float
    existing: bool = False


@dataclass(frozen=True)
class RunEstimate:
    servers: list[ServerCostItem] = field(default_factory=list)
    estimated_minutes: float = 0.0
    billed_hours: int = 1
    hourly_total_usd: float = 0.0
    estimated_run_usd: float = 0.0
    keep_servers: bool = False


def lookup_plan_rate(
    plan_id: str,
    live_rates: dict[str, tuple[float, str]] | None = None,
) -> tuple[float, str]:
    if live_rates and plan_id in live_rates:
        return live_rates[plan_id]
    if plan_id in DEFAULT_PLAN_HOURLY_USD:
        return DEFAULT_PLAN_HOURLY_USD[plan_id]
    return (0.054, "custom plan (fallback rate)")


def estimate_run_cost(
    *,
    server_plans: list[tuple[str, str, bool]],  # (role, plan_id, already_existing)
    scenario_names: Iterable[str] = (),
    target_count: int = 1,
    cooldown_sec: float = 15.0,
    keep_servers: bool = False,
    live_rates: dict[str, tuple[float, str]] | None = None,
) -> RunEstimate:
    """Estimate runtime (minutes) and Linode hourly cost (USD) for a run."""
    items: list[ServerCostItem] = []
    hourly_total = 0.0
    provision_minutes = 0.0

    for role, plan_id, existing in server_plans:
        rate, specs = lookup_plan_rate(plan_id, live_rates)
        items.append(ServerCostItem(role=role, plan=plan_id, specs=specs, hourly_usd=rate, existing=existing))
        hourly_total += rate
        if not existing:
            if role == "chatmail":
                provision_minutes += 5.0
            elif role == "madmail":
                provision_minutes += 2.5
            else:
                provision_minutes += 1.5

    sc_minutes = sum(DEFAULT_SCENARIO_MINUTES.get(name, 1.5) for name in scenario_names) * max(1, target_count)
    cooldown_minutes = (max(0, target_count - 1) * cooldown_sec) / 60.0
    total_minutes = round(max(1.0, provision_minutes + sc_minutes + cooldown_minutes + 0.5), 1)
    # Linode bills in 1-hour increments per instance.
    billed_hours = max(1, int(math.ceil(total_minutes / 60.0)))
    estimated_run_usd = round(hourly_total * billed_hours, 4)

    return RunEstimate(
        servers=items,
        estimated_minutes=total_minutes,
        billed_hours=billed_hours,
        hourly_total_usd=round(hourly_total, 4),
        estimated_run_usd=estimated_run_usd,
        keep_servers=keep_servers,
    )


def format_estimate(est: RunEstimate, title: str = "Pre-Run Cost & Time Estimate") -> str:
    """Format a clean ASCII summary table of servers, estimated time, and Linode cost."""
    lines = [
        "=" * 74,
        f"  {title}",
        "=" * 74,
        f"  {'Role':<10} {'Plan':<18} {'Status':<10} {'Rate/hr':>10}  Specs",
        "  " + "-" * 70,
    ]
    for item in est.servers:
        status = "reused" if item.existing else "new"
        lines.append(
            f"  {item.role:<10} {item.plan:<18} {status:<10} "
            f"${item.hourly_usd:>8.4f}  {item.specs}"
        )
    lines.extend(
        [
            "  " + "-" * 70,
            f"  Estimated Duration : ~{est.estimated_minutes:.1f} min ({est.billed_hours} billed hr(s))",
            f"  Hourly Burn Rate   : ${est.hourly_total_usd:.4f}/hr (Cloud VLAN: $0.00/hr)",
            f"  Estimated Run Cost : ~${est.estimated_run_usd:.4f} USD"
            + (" (servers kept running after test!)" if est.keep_servers else " (auto-teardown after run)"),
            "=" * 74,
        ]
    )
    return "\n".join(lines)


def confirm_proceed(
    prompt: str = "Proceed with provisioning and running? [y/N]: ",
    *,
    auto_yes: bool = False,
    input_fn: Callable[[str], str] = input,
) -> bool:
    """Ask the user to confirm before creating billable cloud resources."""
    if auto_yes:
        return True
    if not sys.stdin.isatty() and input_fn is input:
        return False
    try:
        answer = input_fn(prompt).strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")
