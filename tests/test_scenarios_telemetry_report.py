"""Unit tests for all core/group scenarios, scenario runner, telemetry, and report handlers."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import madbench
from src.handlers.report import handle_report_compare, handle_report_generate
from src.handlers.scenario import (
    handle_scenario_describe,
    handle_scenario_list,
    handle_scenario_preflight,
    handle_scenario_run,
    handle_scenario_start,
    handle_scenario_suite,
)
from src.handlers.telemetry import (
    handle_telemetry_pull,
    handle_telemetry_start,
    handle_telemetry_stop,
    summarize_telemetry_jsonl,
)
from src.scenarios import SCENARIOS, ScenarioContext, get_scenario
from src.settings import Settings
from src.state import BenchmarkState, ServerRecord
from src.utils.ssh import CommandResult


class _MockRelayPingSSH:
    """Simulates remote `relay-ping` and `/proc` commands over SSH."""

    def __init__(self, host: str = "203.0.113.99") -> None:
        self.host = host
        self.commands: list[str] = []
        self.scripts: list[str] = []

    def run(self, command: str, timeout: float = 120.0, check: bool = True) -> CommandResult:
        self.commands.append(command)
        if "/proc/loadavg" in command:
            return CommandResult(0, "LOAD=0.05\nSWAP=SwapTotal:0 SwapFree:0\nUTC=1700000000\n", "")
        if " idle-scale " in command:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "idle-scale",
                        "max_connected": 20,
                        "steps": [
                            {"target_connections": 10, "connected": 10, "failed": 0},
                            {"target_connections": 20, "connected": 20, "failed": 0},
                        ],
                    }
                ),
                "",
            )
        if " chat-swarm " in command:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "chat-swarm",
                        "mode": "realistic",
                        "sent_messages": 10,
                        "expected_deliveries": 14,
                        "delivered_deliveries": 14,
                        "send_errors": 0,
                        "delivery_ratio": 1.0,
                        "total_e2e_ms": {"count": 14, "p50_ms": 6.2, "p95_ms": 9.1},
                    }
                ),
                "",
            )
        if " provision " in command:
            parts = command.split()
            cnt = int(parts[parts.index("-count") + 1]) if "-count" in parts else 60
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "provision",
                        "created": cnt,
                        "errors": 0,
                        "elapsed_s": 0.4,
                        "latency": {"count": cnt, "p50_ms": 3.2, "p95_ms": 5.4, "p99_ms": 6.1},
                    }
                ),
                "",
            )
        if " stress " in command:
            parts = command.split()
            msgs = int(parts[parts.index("-messages") + 1]) if "-messages" in parts else 200
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "stress",
                        "workers": 10,
                        "target_messages": msgs,
                        "sent_messages": msgs,
                        "delivered": msgs,
                        "send_errors": 0,
                        "rate_limited": 0,
                        "duration_sec": 0.5,
                        "throughput_e2e_per_s": float(msgs) * 2.0,
                        "total_e2e_ms": {"count": msgs, "p50_ms": 8.4, "p95_ms": 14.2, "p99_ms": 18.0},
                    }
                ),
                "",
            )
        if " max-throughput " in command:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "max-throughput",
                        "msgs_per_sender": 8,
                        "total_delivered": 1280,
                        "total_rate_limited": 0,
                        "peak_e2e_per_s": 950.0,
                        "slo_max_e2e_per_s": 950.0,
                        "waves": [
                            {"workers": 10, "target_messages": 80, "delivered": 80, "delivery_ratio": 1.0, "throughput_e2e_per_s": 420.0, "total_e2e_ms": {"count": 80, "p50_ms": 6.1, "p95_ms": 12.0, "p99_ms": 15.0}},
                            {"workers": 25, "target_messages": 200, "delivered": 200, "delivery_ratio": 1.0, "throughput_e2e_per_s": 950.0, "total_e2e_ms": {"count": 200, "p50_ms": 11.4, "p95_ms": 22.0, "p99_ms": 29.0}},
                        ],
                    }
                ),
                "",
            )
        if " burst " in command:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "single-sender-burst",
                        "workers": 4,
                        "duration_sec": 15.0,
                        "sent_messages": 1500,
                        "send_errors": 0,
                        "rate_limited": 0,
                        "throughput_msg_per_s": 100.0,
                        "smtp_submit_ms": {"count": 1500, "p50_ms": 2.1, "p95_ms": 4.8, "p99_ms": 6.5},
                    }
                ),
                "",
            )
        if " fan-in " in command:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "fan-in",
                        "senders": 125,
                        "target_messages": 1000,
                        "sent_messages": 1000,
                        "send_errors": 0,
                        "send_duration_sec": 1.0,
                        "send_rate_per_s": 1000.0,
                        "drain_sec": 0.05,
                        "inbox_before_fetch": 1000,
                        "fetched": 1000,
                        "remaining_leaked": 0,
                        "retrieve_sec": 0.12,
                        "retrieve_rate_per_s": 8333.0,
                        "smtp_submit_ms": {"count": 1000, "p50_ms": 3.5, "p95_ms": 7.1, "p99_ms": 9.0},
                    }
                ),
                "",
            )
        if " send " in command:
            return CommandResult(0, json.dumps({"sent": 5, "failed": 0}), "")
        if " imap-retrieve " in command:
            return CommandResult(0, json.dumps({"bodies_fetched": 200, "remaining_after_delete": 0}), "")
        if " ping " in command:
            # Parse -count N if present
            parts = command.split()
            cnt = 5
            if "-count" in parts:
                cnt = int(parts[parts.index("-count") + 1])
            return CommandResult(
                0,
                json.dumps(
                    {
                        "test": "ping",
                        "count": cnt,
                        "total_e2e_ms": {
                            "count": cnt,
                            "min_ms": 4.2,
                            "avg_ms": 5.1,
                            "p50_ms": 5.0,
                            "p95_ms": 6.4,
                            "p99_ms": 6.8,
                            "max_ms": 6.8,
                        },
                    }
                ),
                "",
            )
        return CommandResult(0, "{}", "")

    def wait_ready(self, timeout: float = 180.0) -> None:
        return

    def upload(self, local_path: str | Path, remote_path: str, timeout: float = 120.0) -> None:
        return

    def run_script(self, script: str, timeout: float = 60.0, check: bool = True) -> CommandResult:
        self.scripts.append(script)
        return CommandResult(0, "12345\n", "")

    def download(self, remote_path: str, local_path: str | Path, timeout: float = 60.0) -> None:
        samples = [
            {"ts": 1.0, "cpu_busy_pct": 12.5, "cpu_steal_pct": 0.0, "mem_total_kb": 4096000, "mem_avail_kb": 3072000, "load1": 0.25},
            {"ts": 2.0, "cpu_busy_pct": 37.5, "cpu_steal_pct": 0.1, "mem_total_kb": 4096000, "mem_avail_kb": 2560000, "load1": 0.80},
        ]
        Path(local_path).write_text("\n".join(json.dumps(s) for s in samples) + "\n", encoding="utf-8")


def _settings(tmp: Path) -> Settings:
    return Settings(
        cloudflare_api_token="",
        cloudflare_zone_id="",
        cloudflare_domain="example.test",
        linode_api_token="",
        linode_region="eu-central",
        linode_type="g6-dedicated-2",
        linode_image="linode/debian12",
        linode_root_password="",
        linode_ssh_public_key="",
        data_dir=str(tmp / "data"),
        bin_dir=str(tmp / "data" / "bin"),
        logs_dir=str(tmp / "data" / "logs"),
        keys_dir=str(tmp / "data" / "keys"),
        state_file=str(tmp / "data" / "state.json"),
    )


class TestAllScenariosTelemetryReport(unittest.TestCase):
    def test_all_18_scenarios_execute_cleanly(self) -> None:
        self.assertEqual(len(SCENARIOS), 18)
        ssh = _MockRelayPingSSH()
        with tempfile.TemporaryDirectory() as tmp:
            for name in sorted(SCENARIOS):
                sc = get_scenario(name)
                ctx = ScenarioContext(
                    target_role="madmail",
                    target_domain="m1.example.test",
                    sender_ssh=ssh,  # type: ignore[arg-type]
                    relay_ping_bin="/usr/local/bin/relay-ping",
                    output_dir=Path(tmp),
                    params={
                        "count": 2,
                        "workers": 2,
                        "messages_per_worker": 2,
                        "steps": "10,20",
                        "hold_sec": 0.0,
                        "users": 4,
                        "rate": 2.0,
                        "duration": "1s",
                        "start_rps": 2,
                        "max_rps": 4,
                        "step_sec": 1,
                        "group_size": 5,
                        "groups": 1,
                        "messages": 1,
                        "senders": 2,
                        "local_members": 4,
                        "remote_members": 2,
                        "sizes": "5,10",
                    },
                )
                res = sc.run(ctx)
                self.assertTrue(res.ok, f"Scenario {name} failed: {res.error}")

    def test_scenario_telemetry_and_report_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            settings = _settings(tmp)
            state_path = Path(settings.state_file)
            st = BenchmarkState(state_path)
            st.put(ServerRecord(role="madmail", instance_id=1, label="b-madmail", ipv4="203.0.113.1", domain="m1.example.test", vlan_ip="10.100.0.1/16"))
            st.put(ServerRecord(role="sender", instance_id=2, label="b-sender", ipv4="203.0.113.99", vlan_ip="10.100.255.254/16"))

            parser = madbench.build_parser()
            ssh = _MockRelayPingSSH()

            # scenario list & describe
            self.assertEqual(handle_scenario_list(parser.parse_args(["scenario", "list", "--json"]), settings), 0)
            self.assertEqual(handle_scenario_describe(parser.parse_args(["scenario", "describe", "group-media-storm"]), settings), 0)

            # scenario preflight
            rc = handle_scenario_preflight(
                parser.parse_args(["--state-file", str(state_path), "scenario", "preflight", "--target", "madmail"]),
                settings,
                ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)

            # scenario run + suite
            out_a = tmp / "run_a" / "summary.json"
            rc = handle_scenario_run(
                parser.parse_args(
                    [
                        "--state-file",
                        str(state_path),
                        "scenario",
                        "run",
                        "ping",
                        "--target",
                        "madmail",
                        "--profile",
                        "wan",
                        "--remote-sender",
                        "--output",
                        str(out_a),
                    ]
                ),
                settings,
                ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_a.is_file())

            suite_dir = tmp / "suite_out"
            rc = handle_scenario_suite(
                parser.parse_args(
                    [
                        "--state-file",
                        str(state_path),
                        "scenario",
                        "suite",
                        "--target",
                        "madmail",
                        "--stages",
                        "0",
                        "--remote-sender",
                        "--out-dir",
                        str(suite_dir),
                    ]
                ),
                settings,
                ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((suite_dir / "summary.json").is_file())

            # telemetry start, stop, pull
            self.assertEqual(
                handle_telemetry_start(
                    parser.parse_args(["--state-file", str(state_path), "telemetry", "start", "--role", "madmail"]),
                    settings,
                    ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
                ),
                0,
            )
            self.assertEqual(
                handle_telemetry_stop(
                    parser.parse_args(["--state-file", str(state_path), "telemetry", "stop", "--role", "madmail"]),
                    settings,
                    ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
                ),
                0,
            )
            tel_dir = tmp / "tel"
            self.assertEqual(
                handle_telemetry_pull(
                    parser.parse_args(["--state-file", str(state_path), "telemetry", "pull", "--role", "madmail", "--out-dir", str(tel_dir)]),
                    settings,
                    ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
                ),
                0,
            )
            summary = summarize_telemetry_jsonl(tel_dir / "telemetry-madmail.jsonl")
            self.assertEqual(summary["samples"], 2)
            self.assertEqual(summary["cpu_max_pct"], 37.5)

            # report generate (md, html, json) & compare
            md_out = tmp / "report.md"
            html_out = tmp / "report.html"
            cmp_out = tmp / "compare.md"
            self.assertEqual(
                handle_report_generate(
                    parser.parse_args(["report", "generate", "--input-dir", str(tmp), "--format", "md", "--out", str(md_out)]),
                    settings,
                ),
                0,
            )
            self.assertIn("# madbench Benchmark Report", md_out.read_text(encoding="utf-8"))

            self.assertEqual(
                handle_report_generate(
                    parser.parse_args(["report", "generate", "--input-dir", str(tmp), "--format", "html", "--out", str(html_out)]),
                    settings,
                ),
                0,
            )
            self.assertIn("<table>", html_out.read_text(encoding="utf-8"))

            self.assertEqual(
                handle_report_compare(
                    parser.parse_args(["report", "compare", str(out_a), str(suite_dir), "--out", str(cmp_out)]),
                    settings,
                ),
                0,
            )
            self.assertIn("# madbench Run Comparison", cmp_out.read_text(encoding="utf-8"))

            # turnkey `madbench scenario ping start --skip-provision`
            rp_bin = tmp / "data" / "bin" / "relay-ping"
            rp_bin.parent.mkdir(parents=True, exist_ok=True)
            rp_bin.write_bytes(b"fake-bin")
            norm = madbench._normalize_argv(
                ["--state-file", str(state_path), "scenario", "ping", "start", "--target", "madmail", "--skip-provision", "--yes"]
            )
            rc = handle_scenario_start(
                parser.parse_args(norm),
                settings,
                ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            # turnkey `madbench scenario suite start --skip-provision` (verify interactive 'y' confirmation)
            norm_suite = madbench._normalize_argv(
                [
                    "--state-file",
                    str(state_path),
                    "scenario",
                    "suite",
                    "start",
                    "--target",
                    "madmail",
                    "--stages",
                    "0,1,2,3",
                    "--skip-provision",
                ]
            )
            rc = handle_scenario_start(
                parser.parse_args(norm_suite),
                settings,
                ssh_factory=lambda *_: ssh,  # type: ignore[arg-type]
                input_fn=lambda _: "y",
            )
            self.assertEqual(rc, 0)
            reports = list((tmp / "data" / "logs").rglob("report.md"))
            self.assertTrue(len(reports) >= 2)
            xdcs = list((tmp / "data" / "logs").rglob("madbench-report.xdc"))
            self.assertTrue(len(xdcs) >= 2)
            with zipfile.ZipFile(xdcs[-1], "r") as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.toml", names)
                self.assertIn("icon.svg", names)
                self.assertIn("index.html", names)
                html_text = zf.read("index.html").decode("utf-8")
                for tab_id in ("tab-exec", "tab-scorecard", "tab-latency", "tab-throughput", "tab-telemetry"):
                    self.assertIn(tab_id, html_text)


if __name__ == "__main__":
    unittest.main()
