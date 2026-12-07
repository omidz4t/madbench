"""CLI handlers for `madbench report` (generate, compare) in pure Python stdlib."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from src.settings import LOGS_DIR, Settings
from src.utils.webxdc import (
    _extract_lat_block,
    _primary_score,
    render_webxdc_html_report,
)


def _load_summary(path: Path) -> dict[str, Any]:
    target = path / "summary.json" if path.is_dir() else path
    if not target.is_file():
        raise FileNotFoundError(f"Summary file not found: {target}")
    return json.loads(target.read_text(encoding="utf-8"))


def _extract_key_latency_ms(metrics: dict[str, Any]) -> tuple[float, float]:
    blk = _extract_lat_block(metrics)
    return blk["p50"], blk["p95"]


def _render_markdown_report(runs: list[dict[str, Any]]) -> str:
    lines = [
        "# madbench Benchmark Report",
        "",
        "| Run | Scenario | Target | Domain | Status | Duration (s) | Key Result | p50 (ms) | p95 (ms) |",
        "| --- | --- | --- | --- | --- | ---: | --- | ---: | ---: |",
    ]
    for item in runs:
        run_name = item["run_name"]
        for res in item["data"].get("results") or []:
            metrics = res.get("metrics") or {}
            p50, p95 = _extract_key_latency_ms(metrics)
            status = "PASS" if res.get("ok") else "FAIL"
            score = _primary_score(str(res.get("scenario", "")), res)["text"]
            lines.append(
                f"| {run_name} | {res.get('scenario', '')} | {res.get('target_role', '')} | "
                f"{res.get('target_domain', '')} | {status} | {float(res.get('duration_sec', 0.0)):.3f} | "
                f"{score} | {p50:.2f} | {p95:.2f} |"
            )
    return "\n".join(lines) + "\n"


def render_ascii_stage_message(run_id: str, res: dict[str, Any]) -> str:
    """Render a compact, mobile-friendly pure-ASCII update for a single scenario result."""
    metrics = res.get("metrics") or {}
    sc = str(res.get("scenario", "scenario"))
    p50, p95 = _extract_key_latency_ms(metrics)
    status = "PASS" if res.get("ok") else "FAIL"
    score_txt = _primary_score(sc, res)["text"]
    lines = [
        f"[{status}] {res.get('target_role', '-')} | {sc}",
        f"Result: {score_txt}",
        f"Time: {float(res.get('duration_sec', 0.0)):.2f}s",
    ]
    if p50 > 0 or p95 > 0:
        lines.append(f"Latency: p50 {p50:.2f}ms | p95 {p95:.2f}ms")
    if "delivered_deliveries" in metrics and "expected_deliveries" in metrics:
        deliv = int(metrics["delivered_deliveries"])
        exp = int(metrics["expected_deliveries"])
        pct = (deliv / exp * 100.0) if exp else 0.0
        lines.append(f"Delivery: {deliv}/{exp} ({pct:.1f}%)")
    if isinstance(metrics.get("group_skew_ms"), dict) and metrics["group_skew_ms"].get("count"):
        lines.append(f"Group skew: p50 {float(metrics['group_skew_ms'].get('p50_ms', 0.0)):.2f}ms")
    if res.get("error"):
        lines.append(f"Error: {str(res['error'])[:120]}")
    elif isinstance(metrics.get("sample_errors"), list) and metrics["sample_errors"]:
        lines.append(f"Note: {str(metrics['sample_errors'][0])[:120]}")
    return "\n".join(lines)


def render_ascii_final_report(
    run_id: str,
    results: list[dict[str, Any]],
    tel_summaries: dict[str, Any] | None = None,
    hygiene_audits: dict[str, Any] | None = None,
    capacity_model: dict[str, Any] | None = None,
) -> str:
    """Render a clean, narrow mobile-friendly pure-ASCII final scorecard for Sigma chat."""
    passed = sum(1 for r in results if r.get("ok"))
    total = len(results)
    lines = [
        "[MADBENCH] FINAL SCORECARD",
        f"Run: {run_id}",
        f"Result: {passed}/{total} PASSED",
        "",
    ]
    by_role: dict[str, list[dict[str, Any]]] = {}
    for res in results:
        by_role.setdefault(str(res.get("target_role", "-")), []).append(res)

    for role, role_results in by_role.items():
        lines.append(f"{role}:")
        for res in role_results:
            sc = str(res.get("scenario", "-"))
            st = "OK" if res.get("ok") else "FAIL"
            score_txt = _primary_score(sc, res)["text"]
            lines.append(f"  [{st}] {sc}: {score_txt}")
        lines.append("")

    if capacity_model and isinstance(capacity_model.get("targets"), dict):
        lines.append("Capacity & Cost (Q1-Q3):")
        for role, m in sorted(capacity_model["targets"].items()):
            q1 = m.get("q1_max_throughput") or {}
            q2 = m.get("q2_natural_user_capacity") or {}
            q3 = m.get("q3_costs") or {}
            lines.append(
                f"  {role}: max {q1.get('peak_fair_e2e_mps', 0)}/s (SLO {q1.get('slo_max_e2e_mps', 0)}/s)"
                f" | {q2.get('max_concurrent_users', 0):,} users ({q2.get('binding_bottleneck', '-')})"
                f" | ${q3.get('cost_per_1k_users_month_usd', 0):.2f}/1k/mo"
            )
        lines.append("")

    if tel_summaries or hygiene_audits:
        lines.append("Telemetry & Hygiene:")
        roles = sorted(set(list((tel_summaries or {}).keys()) + list((hygiene_audits or {}).keys())))
        for role in roles:
            ts = (tel_summaries or {}).get(role) or {}
            hy = (hygiene_audits or {}).get(role) or {}
            parts = []
            if ts:
                parts.append(f"CPU {ts.get('cpu_avg_pct', 0)}%/{ts.get('cpu_max_pct', 0)}%")
                parts.append(f"{ts.get('total_cpu_sec', 0)}s")
                parts.append(f"load {ts.get('load1_max', 0)}")
            if hy:
                parts.append(f"RSS {ts.get('stack_rss_max_mb', hy.get('rss_mb', 0))}MB")
                parts.append(f"procs {hy.get('process_count', 1)}")
                parts.append(f"blobs {hy.get('orphan_blob_files', 0)}")
                parts.append(f"diskW {hy.get('disk_written_mb', 0)}MB")
                parts.append("PASS" if hy.get("hygiene_ok", True) else "FAIL")
            lines.append(f"  {role}: " + " | ".join(parts))
    return "\n".join(lines).rstrip()


def _render_html_report(
    runs: list[dict[str, Any]],
    tel_summaries: dict[str, Any] | None = None,
    hygiene_audits: dict[str, Any] | None = None,
    tel_series: dict[str, list[dict[str, float]]] | None = None,
    capacity_model: dict[str, Any] | None = None,
    plan_id: str = "g6-dedicated-2",
) -> str:
    return render_webxdc_html_report(
        runs,
        tel_summaries=tel_summaries,
        hygiene_audits=hygiene_audits,
        tel_series=tel_series,
        capacity_model=capacity_model,
        plan_id=plan_id,
    )


def register_report_commands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_rep = subparsers.add_parser("report", help="Generate benchmark reports or compare two runs")
    rep_sub = p_rep.add_subparsers(dest="report_action", required=True)

    p_gen = rep_sub.add_parser("generate", help="Generate a Markdown, JSON, or HTML report from run logs")
    p_gen.add_argument("--input-dir", default="", help="Directory containing run folders (default: data/logs)")
    p_gen.add_argument("--format", default="md", choices=["md", "json", "html"], help="Output format")
    p_gen.add_argument("--out", default="", help="Optional output file path (prints to stdout if omitted)")
    p_gen.set_defaults(handler=handle_report_generate)

    p_cmp = rep_sub.add_parser("compare", help="Compare two benchmark runs side by side")
    p_cmp.add_argument("run_a", help="First run directory or summary.json path")
    p_cmp.add_argument("run_b", help="Second run directory or summary.json path")
    p_cmp.add_argument("--out", default="", help="Optional output file path (prints to stdout if omitted)")
    p_cmp.set_defaults(handler=handle_report_compare)


def handle_report_generate(args: argparse.Namespace, settings: Settings) -> int:
    input_dir = Path(args.input_dir) if args.input_dir else Path(settings.logs_dir or LOGS_DIR)
    runs: list[dict[str, Any]] = []
    if input_dir.is_dir():
        for summary_path in sorted(input_dir.rglob("summary.json")):
            runs.append(
                {
                    "run_name": summary_path.parent.name,
                    "path": str(summary_path),
                    "data": json.loads(summary_path.read_text(encoding="utf-8")),
                }
            )

    if args.format == "json":
        rendered = json.dumps({"runs": runs}, indent=2) + "\n"
    elif args.format == "html":
        rendered = _render_html_report(runs)
    else:
        rendered = _render_markdown_report(runs)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


def handle_report_compare(args: argparse.Namespace, _settings: Settings) -> int:
    data_a = _load_summary(Path(args.run_a))
    data_b = _load_summary(Path(args.run_b))

    res_a = (data_a.get("results") or [{}])[0]
    res_b = (data_b.get("results") or [{}])[0]
    p50_a, p95_a = _extract_key_latency_ms(res_a.get("metrics") or {})
    p50_b, p95_b = _extract_key_latency_ms(res_b.get("metrics") or {})

    def _pct_delta(a: float, b: float) -> str:
        if a == 0:
            return "n/a"
        return f"{((b - a) / a) * 100.0:+.1f}%"

    lines = [
        "# madbench Run Comparison",
        "",
        f"- **Run A:** `{args.run_a}` (`{res_a.get('target_role', '-')}` / `{res_a.get('scenario', '-')}`)",
        f"- **Run B:** `{args.run_b}` (`{res_b.get('target_role', '-')}` / `{res_b.get('scenario', '-')}`)",
        "",
        "| Metric | Run A | Run B | Delta (B vs A) |",
        "| --- | ---: | ---: | ---: |",
        f"| Status | {'PASS' if res_a.get('ok') else 'FAIL'} | {'PASS' if res_b.get('ok') else 'FAIL'} | - |",
        f"| Duration (s) | {float(res_a.get('duration_sec', 0.0)):.3f} | {float(res_b.get('duration_sec', 0.0)):.3f} | {_pct_delta(float(res_a.get('duration_sec', 0.0)), float(res_b.get('duration_sec', 0.0)))} |",
        f"| p50 Latency (ms) | {p50_a:.2f} | {p50_b:.2f} | {_pct_delta(p50_a, p50_b)} |",
        f"| p95 Latency (ms) | {p95_a:.2f} | {p95_b:.2f} | {_pct_delta(p95_a, p95_b)} |",
        "",
    ]
    rendered = "\n".join(lines)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0
