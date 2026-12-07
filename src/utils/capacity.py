"""Data-engineering capacity, bottleneck, and unit-economics cost model for Madmail vs Chatmail."""

from __future__ import annotations

import math
from typing import Any

# Linode VPS reference catalog (Monthly USD = Linode standard monthly cap; hourly = hourly rate)
VPS_SPECS: dict[str, dict[str, Any]] = {
    "g6-nanode-1": {"label": "Nanode 1GB", "vcpus": 1, "ram_mb": 1024, "monthly_usd": 5.0, "hourly_usd": 0.0075},
    "g6-standard-1": {"label": "Shared 2GB", "vcpus": 1, "ram_mb": 2048, "monthly_usd": 12.0, "hourly_usd": 0.018},
    "g6-standard-2": {"label": "Shared 4GB", "vcpus": 2, "ram_mb": 4096, "monthly_usd": 24.0, "hourly_usd": 0.036},
    "g6-standard-4": {"label": "Shared 8GB", "vcpus": 4, "ram_mb": 8192, "monthly_usd": 48.0, "hourly_usd": 0.072},
    "g6-dedicated-2": {"label": "Dedicated 4GB", "vcpus": 2, "ram_mb": 4096, "monthly_usd": 36.0, "hourly_usd": 0.054},
    "g6-dedicated-4": {"label": "Dedicated 8GB", "vcpus": 4, "ram_mb": 8192, "monthly_usd": 72.0, "hourly_usd": 0.108},
    "g6-dedicated-8": {"label": "Dedicated 16GB", "vcpus": 8, "ram_mb": 16384, "monthly_usd": 144.0, "hourly_usd": 0.216},
}

# Natural conversation workload baseline:
# - Active online chat user sends 12 messages/hour (1 msg every 5 min)
# - Mix: 65% 1:1 text (1x) + 15% 1:1 media (1x) + 20% 5-member group (4x) => 1.60x fan-out
# - Each online user holds 1 persistent TLS IMAP IDLE connection (:993)
DEFAULT_MSGS_PER_USER_HOUR = 12.0
DEFAULT_GROUP_FANOUT = 1.60
OS_HEADROOM_MB = 640.0
TARGET_CPU_UTIL = 0.70
SLO_HEADROOM = 0.70
DEFAULT_FD_LIMIT = 65536


def _get_result(results: list[dict[str, Any]], role: str, scenario: str) -> dict[str, Any] | None:
    for r in reversed(results):
        if r.get("target_role") == role and r.get("scenario") == scenario:
            return r
    return None


def compute_target_capacity(
    *,
    role: str,
    results: list[dict[str, Any]],
    tel_summary: dict[str, Any],
    hygiene: dict[str, Any],
    tel_series: list[dict[str, Any]] | None = None,
    plan_id: str = "g6-dedicated-2",
    msgs_per_user_hour: float = DEFAULT_MSGS_PER_USER_HOUR,
    fanout_mult: float = DEFAULT_GROUP_FANOUT,
) -> dict[str, Any]:
    """Compute empirically grounded Q1 (max msg/s), Q2 (max natural users), and Q3 (costs)."""
    spec = VPS_SPECS.get(plan_id, VPS_SPECS["g6-dedicated-2"])
    vcpus = int(tel_summary.get("cores") or spec["vcpus"])
    ram_mb = float(spec["ram_mb"])
    monthly_usd = float(spec["monthly_usd"])
    usable_ram_mb = max(512.0, ram_mb - OS_HEADROOM_MB)

    # --- Q1: Max fair E2E throughput (msg/s) ---
    mt_res = _get_result(results, role, "max-throughput")
    s10_res = _get_result(results, role, "stress-10w")
    s30_res = _get_result(results, role, "stress-30w")
    fi_res = _get_result(results, role, "fan-in")
    idle_res = _get_result(results, role, "idle-scale")
    real_res = _get_result(results, role, "realistic-chat")

    candidates_peak: list[float] = []
    candidates_slo: list[float] = []
    if mt_res and isinstance(mt_res.get("metrics"), dict):
        mtm = mt_res["metrics"]
        if float(mtm.get("peak_e2e_per_s", 0)) > 0:
            candidates_peak.append(float(mtm["peak_e2e_per_s"]))
        if float(mtm.get("slo_max_e2e_per_s", 0)) > 0:
            candidates_slo.append(float(mtm["slo_max_e2e_per_s"]))
    for sres in (s10_res, s30_res):
        if sres and isinstance(sres.get("metrics"), dict):
            sm = sres["metrics"]
            tps = float(sm.get("throughput_e2e_per_s", 0.0))
            if tps > 0:
                candidates_peak.append(tps)
                p95 = float((sm.get("total_e2e_ms") or {}).get("p95_ms", 9999.0))
                if p95 <= 500.0 and int(sm.get("rate_limited", 0)) == 0:
                    candidates_slo.append(tps)

    peak_e2e_mps = round(max(candidates_peak) if candidates_peak else 0.0, 2)
    slo_max_e2e_mps = round(max(candidates_slo) if candidates_slo else peak_e2e_mps, 2)

    fan_in_send_mps = float(((fi_res or {}).get("metrics") or {}).get("send_rate_per_s", 0.0))
    fan_in_fetch_mps = float(((fi_res or {}).get("metrics") or {}).get("retrieve_rate_per_s", 0.0))
    fan_in_leaked = int(((fi_res or {}).get("metrics") or {}).get("remaining_leaked", 0))
    max_idle_tested = int(((idle_res or {}).get("metrics") or {}).get("max_connected", 500)) or 500

    # --- Measured resource consumption slopes ---
    series = tel_series or []
    rss_vals = [float(p.get("stack_rss_mb", 0.0)) for p in series if float(p.get("stack_rss_mb", 0.0)) > 0]
    mem_vals = [float(p.get("mem_mb", 0.0)) for p in series if float(p.get("mem_mb", 0.0)) > 0]
    fds_vals = [int(p.get("stack_fds", 0)) for p in series if int(p.get("stack_fds", 0)) > 0]

    base_rss_mb = round(min(rss_vals[:15]) if rss_vals else float(hygiene.get("rss_mb", 40.0)), 2)
    peak_rss_mb = round(
        max(rss_vals)
        if rss_vals
        else max(float(tel_summary.get("stack_rss_max_mb", 0.0)), float(hygiene.get("rss_mb", base_rss_mb))),
        2,
    )
    peak_sys_mem_mb = round(
        max(mem_vals) if mem_vals else float(tel_summary.get("mem_used_max_mb", peak_rss_mb + 250.0)),
        1,
    )
    base_sys_mem_mb = round(min(mem_vals[:15]) if mem_vals else max(180.0, peak_sys_mem_mb * 0.4), 1)
    # Prefer direct full-stack VmRSS growth when 1 Hz samples exist, but cap by physical system
    # MemAvailable delta so forked multi-process stacks (e.g. 500 Dovecot workers sharing .so pages)
    # never double-count shared memory beyond true physical RAM consumption!
    if len(rss_vals) >= 5 and peak_rss_mb > 0:
        rss_delta = max(0.0, peak_rss_mb - base_rss_mb)
        sys_delta = max(0.0, peak_sys_mem_mb - base_sys_mem_mb)
        if sys_delta > 0 and rss_delta > sys_delta:
            delta_rss = sys_delta
        else:
            delta_rss = rss_delta
        # Include ~0.04 MB/conn kernel TCP socket buffer overhead on top of measured physical RAM growth
        mb_per_idle_user = round(max(0.08, (delta_rss / max(1, max_idle_tested)) + 0.04), 3)
    else:
        delta_rss = max(peak_rss_mb - base_rss_mb, (peak_sys_mem_mb - base_sys_mem_mb) * 0.5)
        mb_per_idle_user = round(max(0.08, delta_rss / max(1, max_idle_tested)), 3)

    peak_fds = max(fds_vals) if fds_vals else max(int(tel_summary.get("stack_fds_max", 0)), int(hygiene.get("open_fds", 0)))
    fds_per_user = round(max(1.2, peak_fds / max(1, max_idle_tested)), 2)

    # Total deliveries processed across the benchmark run for empirical CPU-ms/delivery
    total_deliveries = 0
    for r in results:
        if r.get("target_role") != role:
            continue
        m = r.get("metrics") or {}
        total_deliveries += int(
            m.get("delivered_deliveries")
            or m.get("total_delivered")
            or m.get("delivered")
            or m.get("fetched")
            or m.get("sent_messages")
            or m.get("succeeded")
            or m.get("count")
            or 0
        )
    total_deliveries = max(1, total_deliveries)
    total_cpu_sec = float(tel_summary.get("total_cpu_sec", 0.0))
    if total_cpu_sec <= 0 and float(tel_summary.get("samples", 0)) > 0:
        total_cpu_sec = (float(tel_summary.get("cpu_avg_pct", 1.0)) / 100.0) * vcpus * float(tel_summary["samples"])
    cpu_ms_per_delivery = round(max(0.05, (total_cpu_sec * 1000.0) / total_deliveries), 3)

    # --- Q2: Multi-Constraint Natural Conversation Capacity ---
    deliv_per_sec_per_user = (msgs_per_user_hour * fanout_mult) / 3600.0
    deliv_per_month_per_user = msgs_per_user_hour * fanout_mult * 24.0 * 30.0

    c_ram = int(math.floor(max(0.0, usable_ram_mb - base_rss_mb) / mb_per_idle_user))
    c_throughput = int(math.floor((slo_max_e2e_mps * SLO_HEADROOM) / max(1e-6, deliv_per_sec_per_user))) if slo_max_e2e_mps > 0 else 0
    # Include tiny 0.00003 vCPU/user for TLS keepalive/IDLE epoll overhead
    cpu_sec_per_sec_per_user = (cpu_ms_per_delivery / 1000.0) * deliv_per_sec_per_user + 0.00003
    c_cpu = int(math.floor((TARGET_CPU_UTIL * vcpus) / max(1e-6, cpu_sec_per_sec_per_user)))
    c_fd = int(math.floor((DEFAULT_FD_LIMIT - 2048) / fds_per_user))

    ceilings = {
        "RAM": max(0, c_ram),
        "Throughput SLO": max(0, c_throughput),
        "CPU (70% target)": max(0, c_cpu),
        "File Descriptors": max(0, c_fd),
    }
    positive = {k: v for k, v in ceilings.items() if v > 0}
    if positive:
        bottleneck, max_users = min(positive.items(), key=lambda kv: kv[1])
    else:
        bottleneck, max_users = "Throughput SLO", 0

    # --- Q3: Unit Economics & Deployment Costs ---
    cost_per_1k_users_mo = round((monthly_usd / max_users) * 1000.0, 2) if max_users > 0 else 0.0
    monthly_msgs_capacity = max_users * deliv_per_month_per_user
    cost_per_1m_msgs = round((monthly_usd / monthly_msgs_capacity) * 1_000_000.0, 4) if monthly_msgs_capacity > 0 else 0.0

    tiers: list[dict[str, Any]] = []
    for target_users in (1000, 10000, 50000):
        vps_needed = int(math.ceil(target_users / max_users)) if max_users > 0 else 0
        tiers.append(
            {
                "users": target_users,
                "vps_count": vps_needed,
                "monthly_usd": round(vps_needed * monthly_usd, 2),
                "annual_usd": round(vps_needed * monthly_usd * 12.0, 2),
            }
        )

    realistic_p50 = float(((real_res or {}).get("metrics") or {}).get("total_e2e_ms", {}).get("p50_ms", 0.0))
    return {
        "role": role,
        "vps": {
            "plan_id": plan_id,
            "label": spec["label"],
            "vcpus": vcpus,
            "ram_mb": int(ram_mb),
            "usable_ram_mb": int(usable_ram_mb),
            "monthly_usd": monthly_usd,
            "hourly_usd": spec["hourly_usd"],
        },
        "workload_assumptions": {
            "msgs_per_user_hour": msgs_per_user_hour,
            "group_fanout_multiplier": fanout_mult,
            "deliveries_per_user_hour": round(msgs_per_user_hour * fanout_mult, 2),
            "deliveries_per_sec_per_user": round(deliv_per_sec_per_user, 6),
        },
        "q1_max_throughput": {
            "peak_fair_e2e_mps": peak_e2e_mps,
            "slo_max_e2e_mps": slo_max_e2e_mps,
            "fan_in_1k_send_mps": round(fan_in_send_mps, 2),
            "fan_in_1k_fetch_mps": round(fan_in_fetch_mps, 2),
            "fan_in_1k_leaked": fan_in_leaked,
            "realistic_p50_ms": round(realistic_p50, 2),
        },
        "measured_slopes": {
            "base_rss_mb": base_rss_mb,
            "peak_rss_mb": peak_rss_mb,
            "peak_sys_mem_mb": peak_sys_mem_mb,
            "mb_per_idle_user": mb_per_idle_user,
            "cpu_ms_per_delivery": cpu_ms_per_delivery,
            "fds_per_user": fds_per_user,
            "total_cpu_sec": round(total_cpu_sec, 2),
            "total_deliveries_measured": total_deliveries,
            "process_count": int(hygiene.get("process_count", tel_summary.get("stack_procs_max", 0))),
        },
        "q2_natural_user_capacity": {
            "max_concurrent_users": max_users,
            "binding_bottleneck": bottleneck,
            "ceilings": ceilings,
        },
        "q3_costs": {
            "vps_monthly_usd": monthly_usd,
            "cost_per_1k_users_month_usd": cost_per_1k_users_mo,
            "cost_per_1m_messages_usd": cost_per_1m_msgs,
            "scaling_tiers": tiers,
        },
    }


def build_capacity_comparison(
    *,
    results: list[dict[str, Any]],
    tel_summaries: dict[str, Any],
    hygiene_audits: dict[str, Any],
    tel_series: dict[str, list[dict[str, Any]]] | None = None,
    plan_id: str = "g6-dedicated-2",
) -> dict[str, Any]:
    """Compute Q1/Q2/Q3 capacity & cost models for all tested roles plus comparative ratios."""
    roles = sorted({str(r.get("target_role", "")) for r in results if r.get("target_role")})
    models: dict[str, Any] = {}
    for role in roles:
        models[role] = compute_target_capacity(
            role=role,
            results=results,
            tel_summary=tel_summaries.get(role) or {},
            hygiene=hygiene_audits.get(role) or {},
            tel_series=(tel_series or {}).get(role) or [],
            plan_id=plan_id,
        )

    comparison: dict[str, Any] = {"plan_id": plan_id, "vps_catalog": VPS_SPECS, "targets": models}
    if "madmail" in models and "chatmail" in models:
        mm = models["madmail"]
        cm = models["chatmail"]
        mm_tps = mm["q1_max_throughput"]["peak_fair_e2e_mps"]
        cm_tps = cm["q1_max_throughput"]["peak_fair_e2e_mps"]
        mm_u = mm["q2_natural_user_capacity"]["max_concurrent_users"]
        cm_u = cm["q2_natural_user_capacity"]["max_concurrent_users"]
        mm_10k_yr = mm["q3_costs"]["scaling_tiers"][1]["annual_usd"]
        cm_10k_yr = cm["q3_costs"]["scaling_tiers"][1]["annual_usd"]
        comparison["comparison"] = {
            "throughput_ratio_mm_vs_cm": round(mm_tps / cm_tps, 2) if cm_tps > 0 else 0.0,
            "user_capacity_ratio_mm_vs_cm": round(mm_u / cm_u, 2) if cm_u > 0 else 0.0,
            "annual_savings_10k_users_usd": round(max(0.0, cm_10k_yr - mm_10k_yr), 2),
        }
    return comparison
