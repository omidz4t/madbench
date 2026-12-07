"""Data-engineer grade offline 5-tab interactive WebXDC / HTML benchmark report (pure stdlib)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.utils.capacity import VPS_SPECS, build_capacity_comparison

WEBXDC_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#070d19"/>
      <stop offset="100%" stop-color="#162238"/>
    </linearGradient>
    <linearGradient id="cyan" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="100%" stop-color="#06b6d4"/>
    </linearGradient>
    <linearGradient id="amber" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#fbbf24"/>
      <stop offset="100%" stop-color="#f59e0b"/>
    </linearGradient>
  </defs>
  <rect width="128" height="128" rx="28" fill="url(#bg)"/>
  <rect x="7" y="7" width="114" height="114" rx="22" fill="none" stroke="#293952" stroke-width="2"/>
  <path d="M20 96 L46 68 L68 78 L96 34 L108 42" fill="none" stroke="#22d3ee" stroke-width="4" stroke-linecap="round" stroke-linejoin="round" opacity="0.45"/>
  <rect x="22" y="58" width="15" height="44" rx="4" fill="url(#amber)" opacity="0.92"/>
  <rect x="41" y="28" width="15" height="74" rx="4" fill="url(#cyan)"/>
  <rect x="70" y="68" width="15" height="34" rx="4" fill="url(#amber)" opacity="0.92"/>
  <rect x="89" y="38" width="15" height="64" rx="4" fill="url(#cyan)"/>
  <path d="M18 106 H110" stroke="#475569" stroke-width="2.5" stroke-linecap="round"/>
  <circle cx="96" cy="34" r="4.5" fill="#38bdf8"/>
</svg>
"""


def load_telemetry_series(jsonl_path: Path, max_points: int = 160) -> list[dict[str, float]]:
    """Read and downsample a 1 Hz telemetry JSONL file for interactive SVG time-series."""
    if not jsonl_path.is_file():
        return []
    raw: list[dict[str, float]] = []
    t0: float | None = None
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        ts = float(obj.get("ts", 0.0))
        if t0 is None:
            t0 = ts
        mem_tot = float(obj.get("mem_total_kb", 0.0))
        mem_avail = float(obj.get("mem_avail_kb", 0.0))
        mem_used_mb = max(0.0, (mem_tot - mem_avail) / 1024.0) if mem_tot > 0 else 0.0
        raw.append(
            {
                "t": round(max(0.0, ts - t0), 1),
                "cpu": round(float(obj.get("cpu_busy_pct", 0.0)), 2),
                "iowait": round(float(obj.get("cpu_iowait_pct", 0.0)), 2),
                "steal": round(float(obj.get("cpu_steal_pct", 0.0)), 2),
                "load1": round(float(obj.get("load1", 0.0)), 2),
                "mem_mb": round(mem_used_mb, 1),
                "swap_mb": round(float(obj.get("swap_used_kb", 0.0)) / 1024.0, 1),
                "stack_rss_mb": round(float(obj.get("stack_rss_mb", 0.0)), 2),
                "stack_procs": float(obj.get("stack_procs", 0)),
                "stack_fds": float(obj.get("stack_fds", 0)),
                "disk_w": round(float(obj.get("disk_write_mb_s", 0.0)), 3),
            }
        )
    if len(raw) <= max_points:
        return raw
    step = len(raw) / float(max_points)
    return [raw[min(len(raw) - 1, int(i * step))] for i in range(max_points)]


def _extract_lat_block(metrics: dict[str, Any]) -> dict[str, float]:
    """Extract min/p50/p95/p99/max latency milliseconds from any scenario's metrics dict."""
    for key in ("total_e2e_ms", "provision_latency_ms", "latency", "smtp_submit_ms"):
        blk = metrics.get(key)
        if isinstance(blk, dict) and float(blk.get("count", 0)) > 0:
            p50 = float(blk.get("p50_ms", 0.0))
            p95 = float(blk.get("p95_ms", p50))
            p99 = float(blk.get("p99_ms", p95))
            return {
                "min": float(blk.get("min_ms", p50)),
                "p50": p50,
                "p95": p95,
                "p99": p99,
                "max": float(blk.get("max_ms", p99)),
            }
    # max-throughput: latency of highest-throughput passing wave
    waves = metrics.get("waves")
    if isinstance(waves, list) and waves:
        best = max(waves, key=lambda w: float(w.get("throughput_e2e_per_s", 0.0)))
        blk = best.get("total_e2e_ms")
        if isinstance(blk, dict) and float(blk.get("count", 0)) > 0:
            p50 = float(blk.get("p50_ms", 0.0))
            p95 = float(blk.get("p95_ms", p50))
            p99 = float(blk.get("p99_ms", p95))
            return {
                "min": float(blk.get("min_ms", p50)),
                "p50": p50,
                "p95": p95,
                "p99": p99,
                "max": float(blk.get("max_ms", p99)),
            }
    # idle-scale: handshake_ms of largest step
    steps = metrics.get("steps")
    if isinstance(steps, list) and steps:
        last_hs = steps[-1].get("handshake_ms")
        if isinstance(last_hs, dict) and float(last_hs.get("count", 0)) > 0:
            p50 = float(last_hs.get("p50_ms", 0.0))
            p95 = float(last_hs.get("p95_ms", p50))
            p99 = float(last_hs.get("p99_ms", p95))
            return {
                "min": float(last_hs.get("min_ms", p50)),
                "p50": p50,
                "p95": p95,
                "p99": p99,
                "max": float(last_hs.get("max_ms", p99)),
            }
    # ramp-load: last stage p50/p95/p99
    stages = metrics.get("stages")
    if isinstance(stages, list) and stages:
        st = stages[-1]
        p50 = float(st.get("p50_ms", 0.0))
        p95 = float(st.get("p95_ms", p50))
        p99 = float(st.get("p99_ms", p95))
        return {"min": p50, "p50": p50, "p95": p95, "p99": p99, "max": p99}
    p50 = float(metrics.get("p50_ms", metrics.get("p50_median_ms", metrics.get("worker_p50_median_ms", 0.0))))
    p95 = float(metrics.get("p95_ms", metrics.get("p95_max_ms", metrics.get("worker_p95_max_ms", 0.0))))
    p99 = float(metrics.get("p99_ms", p95))
    return {"min": p50, "p50": p50, "p95": p95, "p99": p99, "max": p99}


def _extract_throughput_items(scenario: str, metrics: dict[str, Any]) -> list[tuple[str, float, str]]:
    """Return list of (chart_label, value, unit) for throughput comparison charts."""
    out: list[tuple[str, float, str]] = []
    if scenario == "provision-bench" and float(metrics.get("accounts_per_s", 0.0)) > 0:
        out.append(("01 Provision", float(metrics["accounts_per_s"]), "acct/s"))
    if scenario in ("stress-10w", "stress-30w") and float(metrics.get("throughput_e2e_per_s", 0.0)) > 0:
        lbl = "04a Stress 10w" if scenario == "stress-10w" else "04b Stress 30w"
        out.append((lbl, float(metrics["throughput_e2e_per_s"]), "msg/s"))
    if scenario == "max-throughput":
        if float(metrics.get("peak_e2e_per_s", 0.0)) > 0:
            out.append(("04e Peak Fair E2E", float(metrics["peak_e2e_per_s"]), "msg/s"))
        if float(metrics.get("slo_max_e2e_per_s", 0.0)) > 0:
            out.append(("04e SLO Max (<500ms)", float(metrics["slo_max_e2e_per_s"]), "msg/s"))
    if scenario == "single-sender-burst" and float(metrics.get("throughput_msg_per_s", 0.0)) > 0:
        out.append(("04d Single Burst", float(metrics["throughput_msg_per_s"]), "msg/s"))
    if scenario == "fan-in":
        if float(metrics.get("send_rate_per_s", 0.0)) > 0:
            out.append(("06a 1k Fan-In Send", float(metrics["send_rate_per_s"]), "msg/s"))
        if float(metrics.get("retrieve_rate_per_s", 0.0)) > 0:
            out.append(("06b 1k IMAP Fetch", float(metrics["retrieve_rate_per_s"]), "msg/s"))
    if scenario == "realistic-chat" and float(metrics.get("achieved_rps", 0.0)) > 0:
        out.append(("05 Realistic Chat", float(metrics["achieved_rps"]), "deliv/s"))
    if scenario == "ramp-load" and float(metrics.get("peak_achieved_rps", 0.0)) > 0:
        out.append(("07 Ramp-Load Peak", float(metrics["peak_achieved_rps"]), "rps"))
    if scenario == "large-group-chat" and float(metrics.get("achieved_rps", 0.0)) > 0:
        out.append(("G5 Large Group (100u)", float(metrics["achieved_rps"]), "deliv/s"))
    if scenario == "large-file-transfer" and float(metrics.get("throughput_mb_s", 0.0)) > 0:
        out.append(("G6 20MB Transfers", float(metrics["throughput_mb_s"]), "MB/s"))
    return out


def _primary_score(scenario: str, res: dict[str, Any]) -> dict[str, Any]:
    """Compute human-readable cell text + numeric value + direction ('higher'|'lower')."""
    m = res.get("metrics") or {}
    ok = bool(res.get("ok"))
    lat = _extract_lat_block(m)
    dur = float(res.get("duration_sec", 0.0))

    if not ok:
        err = str(res.get("error") or "")
        if not err and isinstance(m.get("sample_errors"), list) and m["sample_errors"]:
            err = str(m["sample_errors"][0])
        if scenario == "fan-in" and int(m.get("remaining_leaked", 0)) > 0:
            err = f"{int(m['remaining_leaked'])} LEAKED!"
        return {
            "text": f"FAIL ({err[:44]})" if err else "FAIL",
            "val": None,
            "dir": "lower",
            "ok": False,
        }

    if scenario == "provision-bench":
        rate = float(m.get("accounts_per_s", 0.0))
        return {
            "text": f"{lat['p50']:.1f} ms p50 ({rate:.1f}/s)",
            "val": lat["p50"] if lat["p50"] > 0 else dur * 1000.0,
            "dir": "lower",
            "ok": True,
        }
    if scenario == "ping":
        return {"text": f"{lat['p50']:.2f} / {lat['p95']:.2f} ms", "val": lat["p50"], "dir": "lower", "ok": True}
    if scenario == "idle-scale":
        mc = int(m.get("max_connected", 0))
        return {
            "text": f"{mc} conns ({lat['p50']:.1f} ms hs)",
            "val": lat["p50"] if lat["p50"] > 0 else float(mc),
            "dir": "lower" if lat["p50"] > 0 else "higher",
            "ok": True,
        }
    if scenario in ("stress-10w", "stress-30w"):
        tps = float(m.get("throughput_e2e_per_s", 0.0))
        rl = int(m.get("rate_limited", 0))
        tag = f", {rl} RL" if rl > 0 else f", {int(m.get('send_errors', 0))} err"
        return {
            "text": f"{tps:.1f}/s ({int(m.get('delivered', 0))} ok{tag})",
            "val": tps,
            "dir": "higher",
            "ok": True,
        }
    if scenario == "max-throughput":
        pk = float(m.get("peak_e2e_per_s", 0.0))
        slo = float(m.get("slo_max_e2e_per_s", 0.0))
        rl = int(m.get("total_rate_limited", 0))
        return {
            "text": f"Peak {pk:.1f}/s | SLO {slo:.1f}/s ({rl} RL)",
            "val": pk,
            "dir": "higher",
            "ok": True,
        }
    if scenario == "single-sender-burst":
        tps = float(m.get("throughput_msg_per_s", 0.0))
        sent = int(m.get("sent_messages", 0))
        rl = int(m.get("rate_limited", 0))
        tag = "RL" if rl > 0 else "FLAT"
        return {"text": f"{sent:,} msgs ({tps:.1f}/s, {tag})", "val": tps, "dir": "higher", "ok": True}
    if scenario == "fan-in":
        sr = float(m.get("send_rate_per_s", 0.0))
        rr = float(m.get("retrieve_rate_per_s", 0.0))
        leaked = int(m.get("remaining_leaked", 0))
        drain = float(m.get("drain_sec", 0.0))
        return {
            "text": f"Send {sr:.0f}/s | Fetch {rr:.0f}/s ({drain:.1f}s drain, {leaked} left)",
            "val": sr,
            "dir": "higher",
            "ok": leaked == 0,
        }
    if scenario == "realistic-chat":
        deliv = int(m.get("delivered_deliveries", 0))
        exp = int(m.get("expected_deliveries", 0))
        return {"text": f"{lat['p50']:.1f} / {lat['p95']:.1f} ms ({deliv}/{exp})", "val": lat["p50"], "dir": "lower", "ok": True}
    if scenario == "large-group-chat":
        deliv = int(m.get("delivered_deliveries", 0))
        exp = int(m.get("expected_deliveries", 0))
        skew = float((m.get("group_skew_ms") or {}).get("p50_ms", 0.0))
        rps = float(m.get("achieved_rps", 0.0))
        return {
            "text": f"{lat['p50']:.1f}/{lat['p95']:.1f}ms (skew {skew:.1f}ms, {rps:.0f} deliv/s, {deliv}/{exp})",
            "val": lat["p50"],
            "dir": "lower",
            "ok": True,
        }
    if scenario == "large-file-transfer":
        tput = float(m.get("throughput_mb_s", 0.0))
        up_mb = float(m.get("total_upload_mb", 0.0))
        dn_mb = float(m.get("total_download_mb", 0.0))
        by_cls = m.get("by_class") or {}
        f1 = (by_cls.get("file_1to1") or {}).get("total_e2e_ms") or {}
        fg = (by_cls.get("file_group") or {}).get("total_e2e_ms") or {}
        bg = (by_cls.get("bg_text") or {}).get("total_e2e_ms") or {}
        f1_p50 = float(f1.get("p50_ms", lat["p50"]))
        fg_p95 = float(fg.get("p95_ms", lat["p95"]))
        bg_p95 = float(bg.get("p95_ms", 0.0))
        return {
            "text": (
                f"{tput:.1f} MB/s (1:1 {f1_p50:.0f}ms, grp25 p95 {fg_p95:.0f}ms, "
                f"bgTxt {bg_p95:.0f}ms, {up_mb:.0f}↑/{dn_mb:.0f}↓ MB)"
            ),
            "val": tput if tput > 0 else lat["p50"],
            "dir": "higher" if tput > 0 else "lower",
            "ok": True,
        }
    if scenario == "ramp-load":
        peak = float(m.get("peak_achieved_rps", 0.0))
        return {"text": f"Peak {peak:.1f} rps ({lat['p50']:.1f} ms p50)", "val": peak, "dir": "higher", "ok": True}
    if scenario in ("group-media-storm", "group-reply-cascade"):
        skew = float((m.get("group_skew_ms") or {}).get("p50_ms", 0.0))
        return {"text": f"{lat['p50']:.1f} ms p50 (skew {skew:.1f} ms)", "val": lat["p50"], "dir": "lower", "ok": True}
    if scenario == "group-federated":
        return {"text": f"{int(m.get('sample_local_fetched', 0))} fetched ({dur:.2f}s)", "val": dur, "dir": "lower", "ok": True}
    if scenario == "group-rcpt-limit":
        mr = int(m.get("max_accepted_rcpt", 0))
        med = float(m.get("median_tx_ms", dur * 1000.0))
        return {"text": f"Max {mr} RCPT ({med:.0f} ms med)", "val": float(mr) * 10000.0 - med, "dir": "higher", "ok": True}
    if scenario == "soak":
        deliv = int(m.get("succeeded", m.get("delivered_deliveries", 0)))
        exp = int(m.get("attempted", m.get("expected_deliveries", 0)))
        return {"text": f"{lat['p50']:.1f} / {lat['p95']:.1f} ms ({deliv}/{exp})", "val": lat["p50"], "dir": "lower", "ok": True}
    if lat["p50"] > 0:
        return {"text": f"{lat['p50']:.2f} ms p50 ({dur:.1f}s)", "val": lat["p50"], "dir": "lower", "ok": True}
    return {"text": f"PASS ({dur:.2f}s)", "val": dur, "dir": "lower", "ok": True}


SCENARIO_DISPLAY: dict[str, str] = {
    "provision-bench": "01 Provision (60 accts)",
    "ping": "02 Protocol E2E Ping",
    "idle-scale": "03 IDLE Scale (500 conns)",
    "stress-10w": "04a Stress 10w (Fair <=8/acc)",
    "stress-30w": "04b Stress 30w (Fair <=8/acc)",
    "max-throughput": "04e Max Fair Throughput (10w-75w)",
    "single-sender-burst": "04d Single-Sender Burst",
    "realistic-chat": "05 Realistic Chat (Poisson)",
    "fan-in": "06a/b 1k Fan-In + IMAP Delete",
    "ramp-load": "07 Ramp-Load Open-Loop",
    "group-media-storm": "[G1] Group Media Storm",
    "group-reply-cascade": "[G2] Group Reply Cascade",
    "group-federated": "[G3] Group Federated",
    "group-rcpt-limit": "[G4] Group RCPT Limit",
    "soak": "08 Stability Soak",
}


def render_webxdc_html_report(
    runs: list[dict[str, Any]],
    *,
    tel_summaries: dict[str, Any] | None = None,
    hygiene_audits: dict[str, Any] | None = None,
    tel_series: dict[str, list[dict[str, float]]] | None = None,
    capacity_model: dict[str, Any] | None = None,
    plan_id: str = "g6-dedicated-2",
) -> str:
    """Build a self-contained, zero-CDN, mobile+desktop interactive 5-tab WebXDC SPA."""
    flat_results: list[dict[str, Any]] = []
    raw_results_for_cap: list[dict[str, Any]] = []
    run_names: list[str] = []
    profile = "lan"
    for item in runs:
        rn = str(item.get("run_name", "run"))
        run_names.append(rn)
        data = item.get("data") or {}
        if data.get("profile"):
            profile = str(data["profile"])
        if capacity_model is None and isinstance(data.get("capacity_model"), dict):
            capacity_model = data["capacity_model"]
        for res in data.get("results") or []:
            raw_results_for_cap.append(res)
            metrics = res.get("metrics") or {}
            sc = str(res.get("scenario", ""))
            flat_results.append(
                {
                    "run": rn,
                    "scenario": sc,
                    "label": SCENARIO_DISPLAY.get(sc, sc),
                    "role": str(res.get("target_role", "")),
                    "domain": str(res.get("target_domain", "")),
                    "ok": bool(res.get("ok")),
                    "duration_sec": round(float(res.get("duration_sec", 0.0)), 3),
                    "error": str(res.get("error", "")),
                    "lat": _extract_lat_block(metrics),
                    "score": _primary_score(sc, res),
                    "throughput": _extract_throughput_items(sc, metrics),
                    "metrics": metrics,
                }
            )

    if capacity_model is None and raw_results_for_cap:
        capacity_model = build_capacity_comparison(
            results=raw_results_for_cap,
            tel_summaries=tel_summaries or {},
            hygiene_audits=hygiene_audits or {},
            tel_series=tel_series or {},
            plan_id=plan_id,
        )

    payload = {
        "run_names": run_names,
        "profile": profile,
        "results": flat_results,
        "telemetry": tel_summaries or {},
        "hygiene": hygiene_audits or {},
        "series": tel_series or {},
        "capacity": capacity_model or {"plan_id": plan_id, "vps_catalog": VPS_SPECS, "targets": {}},
    }
    json_blob = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>madbench Data Report</title>
<style>
:root {{
  --bg: #070c17;
  --surface: #0f172a;
  --surface2: #162137;
  --border: #23324b;
  --text: #e6eef9;
  --muted: #8fa3bf;
  --cyan: #22d3ee;
  --cyan-soft: rgba(34,211,238,0.14);
  --amber: #f59e0b;
  --amber-soft: rgba(245,158,11,0.15);
  --green: #10b981;
  --green-soft: rgba(16,185,129,0.15);
  --red: #f43f5e;
  --red-soft: rgba(244,63,94,0.15);
  --violet: #a78bfa;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 0 0 48px 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  font-size: 13px;
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}}
.header {{
  background: radial-gradient(circle at top right, rgba(34,211,238,0.13), transparent 48%),
              linear-gradient(135deg, #0b1326 0%, #111c34 65%, #0c172a 100%);
  border-bottom: 1px solid var(--border);
  padding: 14px 14px 12px 14px;
}}
.brand {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }}
.brand h1 {{
  margin: 0; font-size: 17px; font-weight: 800; letter-spacing: -0.02em;
  background: linear-gradient(90deg, #38bdf8, #22d3ee 55%, #fbbf24);
  -webkit-background-clip: text; -webkit-text-fill-color: transparent;
}}
.meta-pill {{
  font-size: 10.5px; color: var(--muted); background: var(--surface2);
  border: 1px solid var(--border); border-radius: 999px; padding: 2px 9px; white-space: nowrap;
}}
.banner {{
  margin-top: 10px; padding: 11px 13px; border-radius: 11px;
  border: 1px solid var(--border); background: rgba(15,23,42,0.86);
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
}}
.banner-title {{ font-size: 14.5px; font-weight: 800; }}
.banner-sub {{ font-size: 11px; color: var(--muted); }}
.kpi-strip {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr));
  gap: 8px; margin-top: 10px;
}}
.kpi {{
  background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
}}
.kpi .v {{ font-size: 17px; font-weight: 800; letter-spacing: -0.02em; }}
.kpi .s {{ font-size: 10.5px; color: var(--muted); margin-top: 1px; }}
.kpi .l {{ font-size: 9.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }}
.tabs {{
  position: sticky; top: 0; z-index: 25;
  display: flex; gap: 4px; padding: 8px 10px;
  background: rgba(7,12,23,0.95); backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border); overflow-x: auto;
}}
.tab-btn {{
  flex: 1 0 auto; border: 1px solid var(--border); background: var(--surface);
  color: var(--muted); padding: 7px 10px; border-radius: 8px;
  font-size: 11.5px; font-weight: 700; cursor: pointer; text-align: center;
}}
.tab-btn.active {{ background: var(--cyan-soft); border-color: var(--cyan); color: #ecfeff; }}
.wrap {{ padding: 12px; max-width: 1080px; margin: 0 auto; }}
.tab-pane {{ display: none; }}
.tab-pane.active {{ display: block; }}
.panel {{
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 12px; margin-bottom: 12px; overflow-x: auto;
}}
.panel-hdr {{
  display: flex; align-items: center; justify-content: space-between;
  gap: 8px; flex-wrap: wrap; margin-bottom: 10px;
}}
.panel h2 {{
  margin: 0; font-size: 12.5px; font-weight: 800; color: #cbd5e1;
  text-transform: uppercase; letter-spacing: 0.05em;
}}
.seg {{
  display: inline-flex; background: var(--bg); border: 1px solid var(--border);
  border-radius: 8px; padding: 2px; gap: 2px;
}}
.seg button {{
  border: none; background: transparent; color: var(--muted);
  font-size: 11px; font-weight: 700; padding: 4px 8px; border-radius: 6px; cursor: pointer;
}}
.seg button.active {{ background: var(--surface2); color: var(--cyan); }}
.legend {{
  display: flex; gap: 14px; font-size: 11px; color: var(--muted); margin-bottom: 8px; flex-wrap: wrap;
}}
.dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 5px; vertical-align: middle; }}
.grid2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 10px; }}
.grid3 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr)); gap: 10px; }}
.card {{
  background: var(--surface2); border: 1px solid var(--border); border-radius: 10px; padding: 11px;
}}
.card h3 {{
  margin: 0 0 8px 0; font-size: 12.5px; font-weight: 800;
  display: flex; justify-content: space-between; align-items: center; gap: 6px;
}}
.qtag {{
  font-size: 10px; font-weight: 800; padding: 2px 6px; border-radius: 6px;
  background: rgba(56,189,248,0.16); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.3);
}}
.big-pair {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin: 6px 0; }}
.big-box {{
  background: rgba(7,12,23,0.65); border: 1px solid var(--border); border-radius: 8px; padding: 8px 9px;
}}
.big-box .bv {{ font-size: 17px; font-weight: 800; }}
.big-box .bl {{ font-size: 10px; color: var(--muted); }}
.ctrl-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); gap: 10px; margin-bottom: 10px; }}
.ctrl {{ background: var(--bg); border: 1px solid var(--border); border-radius: 9px; padding: 8px 10px; }}
.ctrl label {{ display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); margin-bottom: 5px; font-weight: 700; }}
.ctrl select, .ctrl input[type=range] {{ width: 100%; accent-color: var(--cyan); }}
.ctrl select {{
  background: var(--surface2); color: var(--text); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 7px; font-size: 12px; font-weight: 600;
}}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th, td {{ padding: 7.5px 7px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }}
th {{ color: var(--muted); font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.03em; white-space: nowrap; }}
tr.clickable {{ cursor: pointer; }}
tr.clickable:hover {{ background: rgba(255,255,255,0.035); }}
.pill {{
  display: inline-block; padding: 2px 7px; border-radius: 999px;
  font-size: 10px; font-weight: 800; letter-spacing: 0.02em; white-space: nowrap;
}}
.pill-mm {{ background: var(--cyan-soft); color: #67e8f9; border: 1px solid rgba(34,211,238,0.35); }}
.pill-cm {{ background: var(--amber-soft); color: #fcd34d; border: 1px solid rgba(245,158,11,0.35); }}
.pill-ok {{ background: var(--green-soft); color: #6ee7b7; border: 1px solid rgba(16,185,129,0.35); }}
.pill-fail {{ background: var(--red-soft); color: #fda4af; border: 1px solid rgba(244,63,94,0.35); }}
.pill-tie {{ background: var(--surface2); color: var(--muted); border: 1px solid var(--border); }}
.num {{ font-variant-numeric: tabular-nums; }}
.detail-box {{
  background: var(--bg); border: 1px solid var(--border); border-radius: 9px;
  padding: 10px; margin-top: 10px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px; white-space: pre-wrap; word-break: break-word; color: #cbd5e1;
  max-height: 280px; overflow: auto;
}}
.hgrid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; }}
.hstat {{ background: rgba(7,12,23,0.6); border: 1px solid var(--border); border-radius: 7px; padding: 6px 8px; }}
.hstat .hv {{ font-size: 13.5px; font-weight: 800; }}
.hstat .hl {{ font-size: 10px; color: var(--muted); }}
.bar-row {{ margin-bottom: 11px; }}
.bar-lbl {{ display: flex; justify-content: space-between; align-items: baseline; font-size: 11.5px; margin-bottom: 4px; gap: 6px; }}
.bar-name {{ font-weight: 700; color: #e2e8f0; }}
.bar-track {{
  background: #0a101d; border-radius: 6px; height: 17px; margin-bottom: 3px;
  position: relative; overflow: hidden; border: 1px solid #1e2c44;
}}
.bar-fill {{ height: 100%; border-radius: 5px; min-width: 3px; transition: width 0.25s ease; }}
.bar-val {{
  position: absolute; right: 6px; top: 0; line-height: 16px;
  font-size: 10px; font-weight: 700; color: #f8fafc; text-shadow: 0 1px 2px #000;
}}
.empty {{ color: var(--muted); font-size: 12px; padding: 14px 0; text-align: center; }}
svg {{ max-width: 100%; height: auto; }}
</style>
</head>
<body>
<div class="header">
  <div class="brand">
    <h1>madbench Analytics &amp; Capacity Report</h1>
    <span class="meta-pill" id="metaPill"></span>
  </div>
  <div class="banner" id="winnerBanner"></div>
  <div class="kpi-strip" id="kpiStrip"></div>
</div>

<div class="tabs">
  <button class="tab-btn active" data-tab="exec">Q1-Q3 Model</button>
  <button class="tab-btn" data-tab="scorecard">Scorecard</button>
  <button class="tab-btn" data-tab="latency">Latency</button>
  <button class="tab-btn" data-tab="throughput">Scaling</button>
  <button class="tab-btn" data-tab="telemetry">Resources</button>
</div>

<div class="wrap">
  <!-- TAB 1: EXECUTIVE Q1-Q3 + INTERACTIVE SIMULATOR -->
  <section id="tab-exec" class="tab-pane active">
    <div class="panel">
      <div class="panel-hdr">
        <h2>Interactive VPS &amp; Natural Conversation Simulator</h2>
        <span class="meta-pill">Adjust workload live</span>
      </div>
      <div class="ctrl-grid">
        <div class="ctrl">
          <label><span>Selected VPS Plan</span><span id="vpsPriceLbl"></span></label>
          <select id="vpsSelect"></select>
        </div>
        <div class="ctrl">
          <label><span>Msgs / User / Hour</span><span id="msgHrLbl" class="num">12/hr</span></label>
          <input id="msgHrSlider" type="range" min="4" max="60" step="2" value="12">
        </div>
        <div class="ctrl">
          <label><span>Avg Group Fan-Out</span><span id="fanoutLbl" class="num">1.6x</span></label>
          <input id="fanoutSlider" type="range" min="1.0" max="4.0" step="0.2" value="1.6">
        </div>
      </div>
      <div id="execAnswers" class="grid3"></div>
    </div>

    <div class="panel">
      <div class="panel-hdr">
        <h2>Q2: 4-Constraint Capacity Ceilings (RAM vs Throughput vs CPU vs FDs)</h2>
        <span class="meta-pill">Lowest bar = binding bottleneck</span>
      </div>
      <div id="bottleneckChart" class="grid2"></div>
    </div>

    <div class="panel">
      <div class="panel-hdr">
        <h2>Q3: Infrastructure Cost Breakdown (Monthly &amp; Annual)</h2>
      </div>
      <div id="costTable"></div>
    </div>
  </section>

  <!-- TAB 2: SCORECARD -->
  <section id="tab-scorecard" class="tab-pane">
    <div class="panel">
      <div class="panel-hdr">
        <h2>Head-to-Head Benchmark Scorecard</h2>
        <span class="meta-pill">Tap any row to inspect percentiles &amp; JSON</span>
      </div>
      <div id="scorecardTable"></div>
      <div id="rowDetail" style="display:none"></div>
    </div>
  </section>

  <!-- TAB 3: LATENCY -->
  <section id="tab-latency" class="tab-pane">
    <div class="panel">
      <div class="panel-hdr">
        <h2>Latency &amp; Tail Health (ms — lower is faster)</h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <div class="seg" id="latModeSeg">
            <button class="active" data-mode="p50">p50</button>
            <button data-mode="p95">p95</button>
            <button data-mode="p99">p99</button>
            <button data-mode="whisker">Range</button>
          </div>
          <div class="seg" id="latScaleSeg">
            <button class="active" data-scale="linear">Linear</button>
            <button data-scale="log">Log</button>
          </div>
        </div>
      </div>
      <div class="legend">
        <span><i class="dot" style="background:var(--cyan)"></i>Madmail</span>
        <span><i class="dot" style="background:var(--amber)"></i>Chatmail Relay</span>
        <span><i class="dot" style="background:var(--red)"></i>500ms SLO threshold</span>
      </div>
      <div id="latencyChart"></div>
    </div>
  </section>

  <!-- TAB 4: THROUGHPUT & SCALING CURVES -->
  <section id="tab-throughput" class="tab-pane">
    <div class="panel">
      <div class="panel-hdr">
        <h2>Q1: Multi-Client Fair Throughput Scaling Curve (10w → 75w, &le;8/sender)</h2>
        <span class="meta-pill">Zero per-user RL penalty for cmdeploy</span>
      </div>
      <div class="legend">
        <span><i class="dot" style="background:var(--cyan)"></i>Madmail</span>
        <span><i class="dot" style="background:var(--amber)"></i>Chatmail Relay</span>
      </div>
      <div id="scalingCurves" class="grid2"></div>
    </div>
    <div class="panel">
      <div class="panel-hdr">
        <h2>All Throughput Benchmarks (higher is faster)</h2>
        <div class="seg" id="tpScaleSeg">
          <button class="active" data-scale="linear">Linear</button>
          <button data-scale="log">Log</button>
        </div>
      </div>
      <div id="throughputChart"></div>
    </div>
  </section>

  <!-- TAB 5: RESOURCES & HYGIENE -->
  <section id="tab-telemetry" class="tab-pane">
    <div class="panel">
      <div class="panel-hdr">
        <h2>1 Hz Dual-Overlay Telemetry (CPU%, Stack RSS MB, Load1, Disk Write MB/s)</h2>
      </div>
      <div class="legend">
        <span><i class="dot" style="background:var(--cyan)"></i>Madmail</span>
        <span><i class="dot" style="background:var(--amber)"></i>Chatmail Relay</span>
      </div>
      <div id="overlayCharts" class="grid2"></div>
    </div>
    <div class="panel">
      <div class="panel-hdr">
        <h2>Section 11 Full-Stack Memory, Process &amp; Leak Audit</h2>
      </div>
      <div id="hygieneCards" class="grid2"></div>
    </div>
  </section>
</div>

<script>
const DATA = {json_blob};
const esc = s => String(s ?? "").replace(/[&<>\"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}}[c]));
const fmtRatio = r => (r >= 10 ? r.toFixed(1) : r.toFixed(2)) + "x";
const fmtInt = n => Math.round(n || 0).toLocaleString("en-US");

const scOrder = [];
const bySc = {{}};
const rolesSet = new Set();
for (const r of DATA.results) {{
  rolesSet.add(r.role);
  if (!bySc[r.scenario]) {{
    bySc[r.scenario] = {{ label: r.label, scenario: r.scenario, roles: {{}} }};
    scOrder.push(r.scenario);
  }}
  bySc[r.scenario].roles[r.role] = r;
}}
const hasBoth = rolesSet.has("madmail") && rolesSet.has("chatmail");

function computeWinner(mm, cm) {{
  if (!mm || !cm) return null;
  if (mm.ok && !cm.ok) return {{ winner: "madmail", label: "Madmail (PASS)" }};
  if (cm.ok && !mm.ok) return {{ winner: "chatmail", label: "Chatmail (PASS)" }};
  if (!mm.ok && !cm.ok) return {{ winner: "tie", label: "Both FAIL" }};
  const sm = mm.score, sc = cm.score;
  if (sm.val == null || sc.val == null || sm.val <= 0 || sc.val <= 0) return {{ winner: "tie", label: "Tie" }};
  const ratio = sm.dir === "higher" ? (sm.val / sc.val) : (sc.val / sm.val);
  if (ratio >= 1.05) return {{ winner: "madmail", label: fmtRatio(ratio) + " Madmail" }};
  if (ratio <= 0.95) return {{ winner: "chatmail", label: fmtRatio(1 / ratio) + " Chatmail" }};
  return {{ winner: "tie", label: "~Parity" }};
}}

// Header & KPI Strip
const total = DATA.results.length;
const passed = DATA.results.filter(r => r.ok).length;
document.getElementById("metaPill").textContent = (DATA.run_names[0] || "run") + " | " + DATA.profile.toUpperCase();

let mmWins = 0, cmWins = 0, ties = 0;
if (hasBoth) {{
  for (const s of scOrder) {{
    const w = computeWinner(bySc[s].roles.madmail, bySc[s].roles.chatmail);
    if (!w) continue;
    if (w.winner === "madmail") mmWins++;
    else if (w.winner === "chatmail") cmWins++;
    else ties++;
  }}
}}

const bannerEl = document.getElementById("winnerBanner");
if (hasBoth) {{
  const overall = mmWins > cmWins ? "Madmail Dominates Head-to-Head" : (cmWins > mmWins ? "Chatmail Relay Leads" : "Head-to-Head Parity");
  const color = mmWins > cmWins ? "var(--cyan)" : (cmWins > mmWins ? "var(--amber)" : "var(--text)");
  bannerEl.innerHTML =
    `<div><div class="banner-title" style="color:${{color}}">${{overall}}</div>` +
    `<div class="banner-sub">Dedicated CPU &bull; Linode Cloud VLAN &bull; Strictly Sequential &bull; Multi-Client Fair</div></div>` +
    `<div style="display:flex;gap:6px;flex-wrap:wrap">` +
    `<span class="pill pill-mm">Madmail ${{mmWins}} wins</span>` +
    `<span class="pill pill-cm">Chatmail ${{cmWins}} wins</span>` +
    (ties ? `<span class="pill pill-tie">${{ties}} parity</span>` : ``) + `</div>`;
}} else {{
  bannerEl.innerHTML =
    `<div><div class="banner-title">Target: ${{esc(Array.from(rolesSet).join(", ").toUpperCase())}}</div>` +
    `<div class="banner-sub">${{passed}}/${{total}} scenarios passed</div></div>` +
    `<span class="pill ${{passed===total?'pill-ok':'pill-fail'}}">${{passed===total?'ALL PASS':'CHECK FAILS'}}</span>`;
}}

const capTargets = (DATA.capacity && DATA.capacity.targets) || {{}};
const mmCap = capTargets.madmail;
const cmCap = capTargets.chatmail;
const heroKpis = [
  {{ v: `${{passed}}/${{total}}`, l: "Suite Passed", s: scOrder.length + " benchmarks", c: passed===total?"var(--green)":"var(--red)" }},
];
if (mmCap) heroKpis.push({{ v: `${{mmCap.q1_max_throughput.peak_fair_e2e_mps}}/s`, l: "Madmail Max E2E", s: `SLO ${{mmCap.q1_max_throughput.slo_max_e2e_mps}}/s`, c: "var(--cyan)" }});
if (cmCap) heroKpis.push({{ v: `${{cmCap.q1_max_throughput.peak_fair_e2e_mps}}/s`, l: "Chatmail Max E2E", s: `SLO ${{cmCap.q1_max_throughput.slo_max_e2e_mps}}/s`, c: "var(--amber)" }});
if (mmCap) heroKpis.push({{ v: fmtInt(mmCap.q2_natural_user_capacity.max_concurrent_users), l: "Madmail Users/VPS", s: mmCap.q2_natural_user_capacity.binding_bottleneck, c: "var(--cyan)" }});
if (cmCap) heroKpis.push({{ v: fmtInt(cmCap.q2_natural_user_capacity.max_concurrent_users), l: "Chatmail Users/VPS", s: cmCap.q2_natural_user_capacity.binding_bottleneck, c: "var(--amber)" }});
document.getElementById("kpiStrip").innerHTML = heroKpis.map(k =>
  `<div class="kpi"><div class="l">${{esc(k.l)}}</div><div class="v num" style="color:${{k.c}}">${{esc(k.v)}}</div><div class="s">${{esc(k.s)}}</div></div>`
).join("");

// ---------- TAB 1: INTERACTIVE Q1-Q3 SIMULATOR ----------
const catalog = (DATA.capacity && DATA.capacity.vps_catalog) || {{}};
const vpsSelect = document.getElementById("vpsSelect");
const defaultPlan = (DATA.capacity && DATA.capacity.plan_id) || "g6-dedicated-2";
for (const [id, sp] of Object.entries(catalog)) {{
  const opt = document.createElement("option");
  opt.value = id;
  opt.textContent = `${{sp.label}} (${{sp.vcpus}} vCPU / ${{sp.ram_mb/1024}} GB — $${{sp.monthly_usd}}/mo)`;
  if (id === defaultPlan) opt.selected = true;
  vpsSelect.appendChild(opt);
}}

function evalDynamicCapacity(baseModel, planId, msgsHr, fanout) {{
  const sp = catalog[planId] || baseModel.vps;
  const scaleCpu = sp.vcpus / Math.max(1, baseModel.vps.vcpus);
  const usableRam = Math.max(512, sp.ram_mb - 640);
  const slopes = baseModel.measured_slopes;
  const delivPerSec = (msgsHr * fanout) / 3600.0;
  const delivPerMo = msgsHr * fanout * 24.0 * 30.0;
  const sloMps = baseModel.q1_max_throughput.slo_max_e2e_mps * scaleCpu;

  const cRam = Math.floor(Math.max(0, usableRam - slopes.base_rss_mb) / Math.max(0.08, slopes.mb_per_idle_user));
  const cTp = sloMps > 0 ? Math.floor((sloMps * 0.70) / Math.max(1e-6, delivPerSec)) : 0;
  const cpuPerUser = (slopes.cpu_ms_per_delivery / 1000.0) * delivPerSec + 0.00003;
  const cCpu = Math.floor((0.70 * sp.vcpus) / Math.max(1e-6, cpuPerUser));
  const cFd = Math.floor((65536 - 2048) / Math.max(1.2, slopes.fds_per_user));
  const ceilings = {{ "RAM": cRam, "Throughput SLO": cTp, "CPU (70%)": cCpu, "File Descriptors": cFd }};
  const valid = Object.entries(ceilings).filter(([,v]) => v > 0);
  let bottleneck = "Throughput SLO", maxUsers = 0;
  if (valid.length) {{
    valid.sort((a,b) => a[1] - b[1]);
    bottleneck = valid[0][0];
    maxUsers = valid[0][1];
  }}
  const cost1k = maxUsers > 0 ? (sp.monthly_usd / maxUsers) * 1000 : 0;
  const cost1m = maxUsers > 0 ? (sp.monthly_usd / (maxUsers * delivPerMo)) * 1e6 : 0;
  return {{ sp, maxUsers, bottleneck, ceilings, cost1k, cost1m, sloMps, peakMps: baseModel.q1_max_throughput.peak_fair_e2e_mps * scaleCpu }};
}}

function renderExec() {{
  const planId = vpsSelect.value || defaultPlan;
  const msgsHr = parseFloat(document.getElementById("msgHrSlider").value);
  const fanout = parseFloat(document.getElementById("fanoutSlider").value);
  const sp = catalog[planId] || {{ monthly_usd: 36, label: planId }};
  document.getElementById("vpsPriceLbl").textContent = `$${{sp.monthly_usd}}/mo`;
  document.getElementById("msgHrLbl").textContent = `${{msgsHr}}/hr`;
  document.getElementById("fanoutLbl").textContent = `${{fanout.toFixed(1)}}x`;

  const mm = mmCap ? evalDynamicCapacity(mmCap, planId, msgsHr, fanout) : null;
  const cm = cmCap ? evalDynamicCapacity(cmCap, planId, msgsHr, fanout) : null;

  const q1Ratio = (mm && cm && cm.peakMps > 0) ? `<span class="pill pill-mm">${{fmtRatio(mm.peakMps / cm.peakMps)}} faster</span>` : "";
  const q2Ratio = (mm && cm && cm.maxUsers > 0) ? `<span class="pill pill-mm">${{fmtRatio(mm.maxUsers / cm.maxUsers)}} more users</span>` : "";
  const q3Ratio = (mm && cm && mm.cost1k > 0) ? `<span class="pill pill-ok">${{fmtRatio(cm.cost1k / mm.cost1k)}} cheaper</span>` : "";

  document.getElementById("execAnswers").innerHTML = `
    <div class="card">
      <h3><span><span class="qtag">Q1</span> Max Fair Throughput</span>${{q1Ratio}}</h3>
      <div class="big-pair">
        <div class="big-box"><div class="bl">Madmail Peak</div><div class="bv num" style="color:var(--cyan)">${{mm ? mm.peakMps.toFixed(1)+'/s' : '-'}}</div><div class="bl">SLO: ${{mm ? mm.sloMps.toFixed(1)+'/s' : '-'}}</div></div>
        <div class="big-box"><div class="bl">Chatmail Peak</div><div class="bv num" style="color:var(--amber)">${{cm ? cm.peakMps.toFixed(1)+'/s' : '-'}}</div><div class="bl">SLO: ${{cm ? cm.sloMps.toFixed(1)+'/s' : '-'}}</div></div>
      </div>
      <div style="font-size:11px;color:var(--muted)">Measured via multi-client waves (&le;8 msgs/account) so cmdeploy is never rate-limited.</div>
    </div>
    <div class="card">
      <h3><span><span class="qtag">Q2</span> Max Natural Users</span>${{q2Ratio}}</h3>
      <div class="big-pair">
        <div class="big-box"><div class="bl">Madmail</div><div class="bv num" style="color:var(--cyan)">${{mm ? fmtInt(mm.maxUsers) : '-'}}</div><div class="bl">Limit: ${{mm ? esc(mm.bottleneck) : '-'}}</div></div>
        <div class="big-box"><div class="bl">Chatmail</div><div class="bv num" style="color:var(--amber)">${{cm ? fmtInt(cm.maxUsers) : '-'}}</div><div class="bl">Limit: ${{cm ? esc(cm.bottleneck) : '-'}}</div></div>
      </div>
      <div style="font-size:11px;color:var(--muted)">Active users @ ${{msgsHr}} msgs/hr &times; ${{fanout.toFixed(1)}}x fan-out on ${{esc(sp.label)}}.</div>
    </div>
    <div class="card">
      <h3><span><span class="qtag">Q3</span> Unit Cost Economics</span>${{q3Ratio}}</h3>
      <div class="big-pair">
        <div class="big-box"><div class="bl">Madmail $/1k Users</div><div class="bv num" style="color:var(--cyan)">${{mm ? '$'+mm.cost1k.toFixed(2) : '-'}}</div><div class="bl">${{mm ? '$'+mm.cost1m.toFixed(3)+'/1M msgs' : '-'}}</div></div>
        <div class="big-box"><div class="bl">Chatmail $/1k Users</div><div class="bv num" style="color:var(--amber)">${{cm ? '$'+cm.cost1k.toFixed(2) : '-'}}</div><div class="bl">${{cm ? '$'+cm.cost1m.toFixed(3)+'/1M msgs' : '-'}}</div></div>
      </div>
      <div style="font-size:11px;color:var(--muted)">Monthly server cost per 1,000 concurrent natural users.</div>
    </div>`;

  // Bottleneck chart
  const bCards = [];
  for (const [name, obj, col] of [["MADMAIL", mm, "#22d3ee"], ["CHATMAIL RELAY", cm, "#f59e0b"]]) {{
    if (!obj) continue;
    const maxC = Math.max(...Object.values(obj.ceilings), 1);
    const bars = Object.entries(obj.ceilings).map(([k, v]) => {{
      const isLim = k === obj.bottleneck;
      const pct = Math.max(4, (Math.log10(v + 10) / Math.log10(maxC + 10)) * 100);
      return `<div class="bar-row" style="margin-bottom:7px"><div class="bar-lbl"><span style="font-weight:${{isLim?800:600}};color:${{isLim?'#fda4af':'#cbd5e1'}}">${{esc(k)}}${{isLim?' (BOTTLENECK)':''}}</span><span class="num">${{fmtInt(v)}} users</span></div>` +
        `<div class="bar-track" style="height:13px"><div class="bar-fill" style="width:${{pct.toFixed(1)}}%;background:${{isLim?'#f43f5e':col}}"></div></div></div>`;
    }}).join("");
    bCards.push(`<div class="card"><h3><span style="color:${{col}}">${{name}}</span><span class="pill ${{name==='MADMAIL'?'pill-mm':'pill-cm'}}">Max ${{fmtInt(obj.maxUsers)}}</span></h3>${{bars}}</div>`);
  }}
  document.getElementById("bottleneckChart").innerHTML = bCards.join("") || `<div class="empty">No capacity data.</div>`;

  // Scaling Cost Table
  const tiers = [1000, 10000, 50000];
  let rows = "";
  for (const u of tiers) {{
    const mmV = mm && mm.maxUsers > 0 ? Math.ceil(u / mm.maxUsers) : 0;
    const cmV = cm && cm.maxUsers > 0 ? Math.ceil(u / cm.maxUsers) : 0;
    const mmMo = mmV * sp.monthly_usd;
    const cmMo = cmV * sp.monthly_usd;
    const saveYr = Math.max(0, (cmMo - mmMo) * 12);
    rows += `<tr><td><b>${{fmtInt(u)}} users</b></td>` +
      `<td class="num" style="color:#fcd34d">${{cmV ? cmV+' VPS ($'+fmtInt(cmMo)+'/mo)' : '-'}}</td>` +
      `<td class="num" style="color:#67e8f9">${{mmV ? mmV+' VPS ($'+fmtInt(mmMo)+'/mo)' : '-'}}</td>` +
      `<td class="num"><span class="pill pill-ok">Save $${{fmtInt(saveYr)}}/yr</span></td></tr>`;
  }}
  document.getElementById("costTable").innerHTML =
    `<table><thead><tr><th>Target Scale</th><th>Chatmail Relay</th><th>Madmail</th><th>Annual Savings</th></tr></thead><tbody>${{rows}}</tbody></table>`;
}}

vpsSelect.addEventListener("change", renderExec);
document.getElementById("msgHrSlider").addEventListener("input", renderExec);
document.getElementById("fanoutSlider").addEventListener("input", renderExec);

// ---------- TAB 2: SCORECARD ----------
function renderScorecard() {{
  const el = document.getElementById("scorecardTable");
  if (!scOrder.length) {{ el.innerHTML = `<div class="empty">No scenario results.</div>`; return; }}
  if (hasBoth) {{
    let rows = "";
    for (const s of scOrder) {{
      const e = bySc[s], mm = e.roles.madmail, cm = e.roles.chatmail;
      const w = computeWinner(mm, cm);
      const cls = !w ? "pill-tie" : (w.winner==="madmail"?"pill-mm":(w.winner==="chatmail"?"pill-cm":"pill-tie"));
      rows += `<tr class="clickable" data-sc="${{esc(s)}}"><td><b>${{esc(e.label)}}</b></td>` +
        `<td class="num" style="color:${{cm && cm.ok?'#fde68a':'#fda4af'}}">${{esc(cm ? cm.score.text : '-')}}</td>` +
        `<td class="num" style="color:${{mm && mm.ok?'#a5f3fc':'#fda4af'}}">${{esc(mm ? mm.score.text : '-')}}</td>` +
        `<td><span class="pill ${{cls}}">${{esc(w ? w.label : '-')}}</span></td></tr>`;
    }}
    el.innerHTML = `<table><thead><tr><th>Benchmark</th><th>Chatmail Relay</th><th>Madmail</th><th>Winner</th></tr></thead><tbody>${{rows}}</tbody></table>`;
  }} else {{
    let rows = "";
    for (const r of DATA.results) {{
      rows += `<tr class="clickable" data-sc="${{esc(r.scenario)}}"><td><b>${{esc(r.label)}}</b></td><td>${{esc(r.role)}}</td>` +
        `<td><span class="pill ${{r.ok?'pill-ok':'pill-fail'}}">${{r.ok?'PASS':'FAIL'}}</span></td>` +
        `<td class="num">${{esc(r.score.text)}}</td><td class="num">${{r.duration_sec.toFixed(1)}}s</td></tr>`;
    }}
    el.innerHTML = `<table><thead><tr><th>Benchmark</th><th>Target</th><th>Status</th><th>Result</th><th>Time</th></tr></thead><tbody>${{rows}}</tbody></table>`;
  }}
  el.querySelectorAll("tr.clickable").forEach(tr => {{
    tr.addEventListener("click", () => {{
      const sc = tr.getAttribute("data-sc");
      const box = document.getElementById("rowDetail");
      const entry = bySc[sc];
      if (!entry) return;
      if (box.dataset.open === sc && box.style.display !== "none") {{ box.style.display = "none"; return; }}
      box.dataset.open = sc;
      box.style.display = "block";
      const dump = {{}};
      for (const [role, obj] of Object.entries(entry.roles)) {{
        dump[role] = {{ ok: obj.ok, duration_sec: obj.duration_sec, error: obj.error || undefined, metrics: obj.metrics }};
      }}
      box.innerHTML = `<div class="detail-box"><b>${{esc(entry.label)}}</b>\\n${{esc(JSON.stringify(dump, null, 2))}}</div>`;
    }});
  }});
}}

// ---------- TAB 3: LATENCY & WHISKER PLOT ----------
let latMode = "p50", latScale = "linear";
function scalePct(val, maxVal, mode) {{
  if (val <= 0 || maxVal <= 0) return 0;
  if (mode === "log") return Math.max(3, (Math.log10(val + 1) / Math.log10(maxVal + 1)) * 100);
  return Math.max(2, (val / maxVal) * 100);
}}

function renderLatency() {{
  const el = document.getElementById("latencyChart");
  const items = [];
  for (const s of scOrder) {{
    const mm = bySc[s].roles.madmail, cm = bySc[s].roles.chatmail;
    const lm = mm ? mm.lat : null, lc = cm ? cm.lat : null;
    if ((lm && lm.p50 > 0) || (lc && lc.p50 > 0)) items.push({{ label: bySc[s].label, mm: lm, cm: lc }});
  }}
  if (!items.length) {{ el.innerHTML = `<div class="empty">No latency samples.</div>`; return; }}

  if (latMode === "whisker") {{
    const maxV = Math.max(550, ...items.flatMap(i => [i.mm ? i.mm.p99 : 0, i.cm ? i.cm.p99 : 0]));
    const W = 560, L = 165, R = 16, rowH = 38, H = items.length * rowH + 30;
    const xOf = v => L + (scalePct(v, maxV, latScale) / 100) * (W - L - R);
    const sloX = xOf(500);
    let svg = `<svg viewBox="0 0 ${{W}} ${{H}}" width="100%">`;
    svg += `<line x1="${{sloX.toFixed(1)}}" y1="12" x2="${{sloX.toFixed(1)}}" y2="${{H-16}}" stroke="#f43f5e" stroke-dasharray="4,3" stroke-width="1.2" opacity="0.7"/>`;
    svg += `<text x="${{sloX.toFixed(1)}}" y="10" fill="#fda4af" font-size="9" text-anchor="middle">500ms SLO</text>`;
    items.forEach((it, idx) => {{
      const y = 24 + idx * rowH;
      svg += `<text x="0" y="${{y+8}}" fill="#cbd5e1" font-size="10.5" font-weight="600">${{esc(it.label.slice(0,26))}}</text>`;
      if (it.mm && it.mm.p50 > 0) {{
        const x1 = xOf(it.mm.min), x50 = xOf(it.mm.p50), x95 = xOf(it.mm.p95), x99 = xOf(it.mm.p99);
        svg += `<line x1="${{x1.toFixed(1)}}" y1="${{y}}" x2="${{x99.toFixed(1)}}" y2="${{y}}" stroke="#22d3ee" stroke-width="2" opacity="0.5"/>`;
        svg += `<rect x="${{x50.toFixed(1)}}" y="${{y-4}}" width="${{Math.max(3, x95-x50).toFixed(1)}}" height="8" rx="2" fill="#22d3ee"/>`;
        svg += `<circle cx="${{x50.toFixed(1)}}" cy="${{y}}" r="3.2" fill="#ecfeff"/>`;
      }}
      if (it.cm && it.cm.p50 > 0) {{
        const y2 = y + 13;
        const x1 = xOf(it.cm.min), x50 = xOf(it.cm.p50), x95 = xOf(it.cm.p95), x99 = xOf(it.cm.p99);
        svg += `<line x1="${{x1.toFixed(1)}}" y1="${{y2}}" x2="${{x99.toFixed(1)}}" y2="${{y2}}" stroke="#f59e0b" stroke-width="2" opacity="0.5"/>`;
        svg += `<rect x="${{x50.toFixed(1)}}" y="${{y2-4}}" width="${{Math.max(3, x95-x50).toFixed(1)}}" height="8" rx="2" fill="#f59e0b"/>`;
        svg += `<circle cx="${{x50.toFixed(1)}}" cy="${{y2}}" r="3.2" fill="#fef3c7"/>`;
      }}
    }});
    svg += `</svg>`;
    el.innerHTML = svg;
    return;
  }}

  const maxV = Math.max(...items.flatMap(i => [i.mm ? (i.mm[latMode]||0) : 0, i.cm ? (i.cm[latMode]||0) : 0]), 1);
  el.innerHTML = items.map(it => {{
    const vm = it.mm ? (it.mm[latMode] || 0) : 0;
    const vc = it.cm ? (it.cm[latMode] || 0) : 0;
    let badge = "";
    if (vm > 0 && vc > 0) {{
      if (vc > vm * 1.05) badge = `<span class="pill pill-mm">${{fmtRatio(vc / vm)}} faster</span>`;
      else if (vm > vc * 1.05) badge = `<span class="pill pill-cm">${{fmtRatio(vm / vc)}} faster</span>`;
    }}
    let bars = "";
    if (vm > 0) bars += `<div class="bar-track"><div class="bar-fill" style="width:${{scalePct(vm,maxV,latScale).toFixed(1)}}%;background:linear-gradient(90deg,#0891b2,#22d3ee)"></div><span class="bar-val num">Madmail ${{vm.toFixed(2)}} ms</span></div>`;
    if (vc > 0) bars += `<div class="bar-track"><div class="bar-fill" style="width:${{scalePct(vc,maxV,latScale).toFixed(1)}}%;background:linear-gradient(90deg,#d97706,#fbbf24)"></div><span class="bar-val num">Chatmail ${{vc.toFixed(2)}} ms</span></div>`;
    return `<div class="bar-row"><div class="bar-lbl"><span class="bar-name">${{esc(it.label)}}</span>${{badge}}</div>${{bars}}</div>`;
  }}).join("");
}}

// ---------- TAB 4: MULTI-CLIENT SCALING CURVES & THROUGHPUT ----------
let tpScale = "linear";
function buildLineChartSVG(title, xVals, seriesList, yUnit, sloLine) {{
  const W = 420, H = 185, padL = 46, padR = 14, padT = 22, padB = 28;
  const allY = seriesList.flatMap(s => s.pts.map(p => p.y));
  const maxY = Math.max(sloLine || 0, ...allY, 1) * 1.12;
  const minX = Math.min(...xVals), maxX = Math.max(...xVals, minX + 1);
  const xOf = x => padL + ((x - minX) / Math.max(1, maxX - minX)) * (W - padL - padR);
  const yOf = y => H - padB - (y / maxY) * (H - padT - padB);

  let svg = `<div class="card"><h3><span>${{esc(title)}}</span><span class="meta-pill">${{esc(yUnit)}}</span></h3>`;
  svg += `<svg viewBox="0 0 ${{W}} ${{H}}" width="100%" style="background:#080e1b;border-radius:8px;border:1px solid #1e2c44">`;
  for (let g = 0; g <= 3; g++) {{
    const val = (maxY * g) / 3;
    const y = yOf(val);
    svg += `<line x1="${{padL}}" y1="${{y.toFixed(1)}}" x2="${{W-padR}}" y2="${{y.toFixed(1)}}" stroke="#1e2a3f" stroke-width="1"/>`;
    svg += `<text x="${{padL-6}}" y="${{(y+3).toFixed(1)}}" fill="#64748b" font-size="9" text-anchor="end">${{val >= 100 ? Math.round(val) : val.toFixed(0)}}</text>`;
  }}
  if (sloLine) {{
    const sy = yOf(sloLine);
    svg += `<line x1="${{padL}}" y1="${{sy.toFixed(1)}}" x2="${{W-padR}}" y2="${{sy.toFixed(1)}}" stroke="#f43f5e" stroke-dasharray="4,3" stroke-width="1.2"/>`;
    svg += `<text x="${{W-padR-2}}" y="${{(sy-4).toFixed(1)}}" fill="#fda4af" font-size="8.5" text-anchor="end">500ms SLO</text>`;
  }}
  for (const x of xVals) {{
    const xp = xOf(x);
    svg += `<text x="${{xp.toFixed(1)}}" y="${{H-8}}" fill="#94a3b8" font-size="9.5" text-anchor="middle">${{x}}w</text>`;
  }}
  for (const s of seriesList) {{
    if (!s.pts.length) continue;
    const coords = s.pts.map(p => `${{xOf(p.x).toFixed(1)}},${{yOf(p.y).toFixed(1)}}`).join(" ");
    svg += `<polyline points="${{coords}}" fill="none" stroke="${{s.color}}" stroke-width="2.4" stroke-linejoin="round"/>`;
    for (const p of s.pts) {{
      const cx = xOf(p.x), cy = yOf(p.y);
      svg += `<circle cx="${{cx.toFixed(1)}}" cy="${{cy.toFixed(1)}}" r="3.6" fill="${{s.color}}" stroke="#070c17" stroke-width="1.2"/>`;
      svg += `<text x="${{cx.toFixed(1)}}" y="${{(cy-7).toFixed(1)}}" fill="${{s.color}}" font-size="8.5" font-weight="700" text-anchor="middle">${{p.y >= 100 ? Math.round(p.y) : p.y.toFixed(1)}}</text>`;
    }}
  }}
  svg += `</svg></div>`;
  return svg;
}}

function renderThroughput() {{
  const scEl = document.getElementById("scalingCurves");
  const mt = bySc["max-throughput"];
  if (mt && (mt.roles.madmail || mt.roles.chatmail)) {{
    const mmW = (mt.roles.madmail && mt.roles.madmail.metrics && mt.roles.madmail.metrics.waves) || [];
    const cmW = (mt.roles.chatmail && mt.roles.chatmail.metrics && mt.roles.chatmail.metrics.waves) || [];
    const xs = Array.from(new Set([...mmW.map(w => w.workers), ...cmW.map(w => w.workers)])).sort((a,b) => a - b);
    if (xs.length) {{
      scEl.innerHTML =
        buildLineChartSVG("Achieved E2E Throughput vs Concurrency", xs, [
          {{ color: "#22d3ee", pts: mmW.map(w => ({{ x: w.workers, y: w.throughput_e2e_per_s || 0 }})) }},
          {{ color: "#f59e0b", pts: cmW.map(w => ({{ x: w.workers, y: w.throughput_e2e_per_s || 0 }})) }},
        ], "msg/s", 0) +
        buildLineChartSVG("E2E Tail Latency (p95) vs Concurrency", xs, [
          {{ color: "#22d3ee", pts: mmW.map(w => ({{ x: w.workers, y: (w.total_e2e_ms && w.total_e2e_ms.p95_ms) || 0 }})) }},
          {{ color: "#f59e0b", pts: cmW.map(w => ({{ x: w.workers, y: (w.total_e2e_ms && w.total_e2e_ms.p95_ms) || 0 }})) }},
        ], "p95 ms", 500);
    }} else {{
      scEl.innerHTML = `<div class="empty">No scaling wave data recorded.</div>`;
    }}
  }} else {{
    scEl.innerHTML = `<div class="empty">Run max-throughput to populate scaling curves.</div>`;
  }}

  const el = document.getElementById("throughputChart");
  const order = [], map = {{}};
  for (const r of DATA.results) {{
    for (const [lbl, val, unit] of (r.throughput || [])) {{
      if (!map[lbl]) {{ map[lbl] = {{ label: lbl, unit, mm: 0, cm: 0 }}; order.push(lbl); }}
      if (r.role === "chatmail") map[lbl].cm = val;
      else map[lbl].mm = val;
    }}
  }}
  if (!order.length) {{ el.innerHTML = `<div class="empty">No throughput metrics.</div>`; return; }}
  const items = order.map(k => map[k]);
  const maxV = Math.max(...items.flatMap(i => [i.mm, i.cm]), 1);
  el.innerHTML = items.map(it => {{
    let badge = "";
    if (it.mm > 0 && it.cm > 0) {{
      if (it.mm > it.cm * 1.05) badge = `<span class="pill pill-mm">${{fmtRatio(it.mm / it.cm)}} Madmail</span>`;
      else if (it.cm > it.mm * 1.05) badge = `<span class="pill pill-cm">${{fmtRatio(it.cm / it.mm)}} Chatmail</span>`;
    }}
    let bars = "";
    if (it.mm > 0) bars += `<div class="bar-track"><div class="bar-fill" style="width:${{scalePct(it.mm,maxV,tpScale).toFixed(1)}}%;background:linear-gradient(90deg,#0891b2,#22d3ee)"></div><span class="bar-val num">Madmail ${{it.mm.toFixed(1)}} ${{esc(it.unit)}}</span></div>`;
    if (it.cm > 0) bars += `<div class="bar-track"><div class="bar-fill" style="width:${{scalePct(it.cm,maxV,tpScale).toFixed(1)}}%;background:linear-gradient(90deg,#d97706,#fbbf24)"></div><span class="bar-val num">Chatmail ${{it.cm.toFixed(1)}} ${{esc(it.unit)}}</span></div>`;
    return `<div class="bar-row"><div class="bar-lbl"><span class="bar-name">${{esc(it.label)}}</span>${{badge}}</div>${{bars}}</div>`;
  }}).join("");
}}

// ---------- TAB 5: DUAL-OVERLAY 1 HZ TELEMETRY + SECTION 11 HYGIENE ----------
function buildDualOverlaySVG(title, key, unit, maxFixed) {{
  const W = 400, H = 115, padL = 38, padR = 8, padT = 10, padB = 18;
  const mmPts = (DATA.series && DATA.series.madmail) || [];
  const cmPts = (DATA.series && DATA.series.chatmail) || [];
  const allV = [...mmPts.map(p => p[key] || 0), ...cmPts.map(p => p[key] || 0)];
  if (allV.length < 2) {{
    return `<div class="card"><h3><span>${{esc(title)}}</span><span class="meta-pill">${{esc(unit)}}</span></h3><div class="empty">No 1 Hz samples</div></div>`;
  }}
  const maxV = Math.max(maxFixed || 0, ...allV, 0.1) * 1.08;
  const poly = (pts, col) => {{
    if (pts.length < 2) return "";
    const coords = pts.map((p, i) => {{
      const x = padL + (i / (pts.length - 1)) * (W - padL - padR);
      const y = H - padB - ((p[key] || 0) / maxV) * (H - padT - padB);
      return `${{x.toFixed(1)}},${{y.toFixed(1)}}`;
    }});
    const area = `${{padL}},${{H-padB}} ` + coords.join(" ") + ` ${{W-padR}},${{H-padB}}`;
    return `<polygon points="${{area}}" fill="${{col}}" opacity="0.11"/><polyline points="${{coords.join(" ")}}" fill="none" stroke="${{col}}" stroke-width="1.8" stroke-linejoin="round"/>`;
  }};
  const mmMax = mmPts.length ? Math.max(...mmPts.map(p => p[key] || 0)) : 0;
  const cmMax = cmPts.length ? Math.max(...cmPts.map(p => p[key] || 0)) : 0;
  let svg = `<div class="card"><h3><span>${{esc(title)}}</span><span class="meta-pill">MM ${{mmMax.toFixed(1)}} | CM ${{cmMax.toFixed(1)}} ${{esc(unit)}}</span></h3>`;
  svg += `<svg viewBox="0 0 ${{W}} ${{H}}" width="100%" style="background:#080e1b;border-radius:8px;border:1px solid #1e2c44">`;
  for (let g = 0; g <= 2; g++) {{
    const val = (maxV * g) / 2;
    const y = H - padB - (val / maxV) * (H - padT - padB);
    svg += `<line x1="${{padL}}" y1="${{y.toFixed(1)}}" x2="${{W-padR}}" y2="${{y.toFixed(1)}}" stroke="#1e2a3f" stroke-width="1"/>`;
    svg += `<text x="${{padL-5}}" y="${{(y+3).toFixed(1)}}" fill="#64748b" font-size="8.5" text-anchor="end">${{val >= 100 ? Math.round(val) : val.toFixed(1)}}</text>`;
  }}
  svg += poly(cmPts, "#f59e0b") + poly(mmPts, "#22d3ee");
  svg += `<text x="${{padL}}" y="${{H-4}}" fill="#64748b" font-size="8.5">0%</text><text x="${{W-padR}}" y="${{H-4}}" fill="#64748b" font-size="8.5" text-anchor="end">100% of run</text>`;
  svg += `</svg></div>`;
  return svg;
}}

function renderTelemetry() {{
  document.getElementById("overlayCharts").innerHTML =
    buildDualOverlaySVG("CPU Utilization", "cpu", "%", 100) +
    buildDualOverlaySVG("Full-Stack Memory RSS", "stack_rss_mb", "MB", 0) +
    buildDualOverlaySVG("Load Average (1m)", "load1", "", 1) +
    buildDualOverlaySVG("Disk Write Throughput", "disk_w", "MB/s", 0);

  const roles = Array.from(new Set([
    ...Object.keys(DATA.telemetry || {{}}),
    ...Object.keys(DATA.hygiene || {{}}),
  ])).sort();
  const hyEl = document.getElementById("hygieneCards");
  if (!roles.length) {{ hyEl.innerHTML = `<div class="empty">No hygiene data.</div>`; return; }}

  hyEl.innerHTML = roles.map(role => {{
    const hy = (DATA.hygiene || {{}})[role] || {{}};
    const ts = (DATA.telemetry || {{}})[role] || {{}};
    const ok = hy.hygiene_ok !== false;
    const col = role === "madmail" ? "#22d3ee" : "#f59e0b";
    const stats = [
      ["Stack RSS (Peak / End)", `${{ts.stack_rss_max_mb ?? hy.rss_mb ?? 0}} / ${{hy.rss_mb ?? 0}} MB`],
      ["System Mem Peak / Swap", `${{ts.mem_used_max_mb ?? 0}} MB / ${{ts.swap_used_max_mb ?? hy.swap_mb ?? 0}} MB`],
      ["Live Stack Processes", `${{ts.stack_procs_max ?? hy.process_count ?? 1}} peak (${{hy.process_count ?? 1}} end)`],
      ["Total CPU-Seconds", `${{ts.total_cpu_sec ?? 0}} s (avg ${{ts.cpu_avg_pct ?? 0}}%)`],
      ["Total Disk Written", `${{hy.disk_written_mb ?? ts.disk_write_total_mb ?? 0}} MB (delta +${{hy.disk_delta_mb ?? 0}} MB)`],
      ["Orphan Blobs / Mail Files", `${{hy.orphan_blob_files ?? 0}} blobs (${{hy.blob_mb ?? 0}} MB) | ${{hy.orphan_mail_files ?? 0}} mail`],
      ["Open FDs (Peak / End)", `${{ts.stack_fds_max ?? hy.open_fds ?? 0}} / ${{hy.open_fds ?? 0}}`],
      ["SQLite / Critical Errors", `${{hy.sqlite_mb ?? 0}} MB | ${{hy.critical_error_count ?? 0}} errs`],
    ];
    return `<div class="card"><h3><span style="color:${{col}}">${{esc(role.toUpperCase())}}</span>` +
      `<span class="pill ${{ok?'pill-ok':'pill-fail'}}">${{ok?'HYGIENE PASS':'HYGIENE FAIL'}}</span></h3>` +
      `<div class="hgrid">${{stats.map(([l,v]) => `<div class="hstat"><div class="hv num">${{esc(v)}}</div><div class="hl">${{esc(l)}}</div></div>`).join("")}}</div></div>`;
  }}).join("");
}}

// Wiring tabs & controls
document.querySelectorAll(".tab-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".tab-pane").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
  }});
}});
document.querySelectorAll("#latModeSeg button").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#latModeSeg button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    latMode = btn.dataset.mode;
    renderLatency();
  }});
}});
document.querySelectorAll("#latScaleSeg button").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#latScaleSeg button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    latScale = btn.dataset.scale;
    renderLatency();
  }});
}});
document.querySelectorAll("#tpScaleSeg button").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#tpScaleSeg button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    tpScale = btn.dataset.scale;
    renderThroughput();
  }});
}});

renderExec();
renderScorecard();
renderLatency();
renderThroughput();
renderTelemetry();
</script>
</body>
</html>
"""
