"""Unit tests for BenchmarkState, CLI argument parsing, handlers, and sequential scenarios."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import madbench
from src.handlers.deploy import handle_deploy, handle_update_madmail
from src.handlers.infra import (
    delete_server_resources,
    handle_init,
    handle_provision,
    handle_status,
    handle_teardown,
    handle_vlan,
)
from src.handlers.scenario import handle_scenario_start
from src.providers.cloudflare import DNSRecord
from src.providers.linode import LinodeInstance
from src.scenarios.base import (
    Scenario,
    ScenarioContext,
    ScenarioResult,
    format_metrics_ascii,
    run_sequential_scenarios,
)
from src.settings import Settings
from src.utils.sigma import build_webxdc_report, download_and_verify_sigma
from src.utils.ssh import CommandResult
from src.state import ArtifactRecord, BenchmarkState, RunRecord, SSHKeyRecord, ServerRecord, VlanState


def _test_settings(state_file: Path) -> Settings:
    return Settings(
        cloudflare_api_token="cf-test-token",
        cloudflare_zone_id="zone-test",
        cloudflare_domain="example.test",
        linode_api_token="linode-test-token",
        linode_region="eu-central",
        linode_type="g6-dedicated-2",
        linode_image="linode/debian12",
        linode_root_password="TestPassword123!",
        linode_ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey test@local",
        linode_sender_type="g6-dedicated-8",
        acme_email="ops@example.test",
        vlan_label="madbench-vlan",
        state_file=str(state_file),
    )


class _FakeLinode:
    def __init__(self) -> None:
        self.created: dict[int, LinodeInstance] = {}
        self.deleted: list[int] = []
        self._next_id = 500

    def create_instance(self, **kwargs: object) -> LinodeInstance:
        inst_id = self._next_id
        self._next_id += 1
        inst = LinodeInstance(
            id=inst_id,
            label=str(kwargs["label"]),
            status="running",
            region=str(kwargs["region"]),
            instance_type=str(kwargs["instance_type"]),
            image=str(kwargs["image"]),
            ipv4=[f"203.0.113.{inst_id - 490}"],
        )
        self.created[inst_id] = inst
        return inst

    def wait_until_running(self, instance_id: int, timeout: float = 300.0) -> LinodeInstance:
        return self.created[instance_id]

    def get_instance(self, instance_id: int) -> LinodeInstance:
        return self.created[instance_id]

    def delete_instance(self, instance_id: int) -> None:
        self.deleted.append(instance_id)
        self.created.pop(instance_id, None)


class _FakeCloudflare:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self._n = 1

    def ensure_mail_dns(self, zone_id: str, fqdn: str, ipv4: str, **_: object) -> list[DNSRecord]:
        rec = DNSRecord(id=f"dns-{self._n}", record_type="A", name=fqdn, content=ipv4)
        self._n += 1
        return [rec]

    def delete_dns_record(self, zone_id: str, record_id: str) -> None:
        self.deleted.append(record_id)


class _FakeSSH:
    def __init__(self, host: str) -> None:
        self.host = host
        self.scripts: list[str] = []
        self.uploaded: list[tuple[str, str]] = []

    def wait_ready(self, timeout: float = 180.0) -> None:
        return

    def upload(self, local_path: str | Path, remote_path: str, timeout: float = 180.0) -> None:
        self.uploaded.append((str(local_path), remote_path))

    def run_script(self, script: str, timeout: float = 600.0, check: bool = True) -> CommandResult:
        self.scripts.append(script)
        return CommandResult(
            0,
            "MADBENCH_BIN_PATH=/usr/local/bin/madmail\nMADBENCH_BIN_SHA256=abc123\n",
            "",
        )


class TestHandlersAndCLI(unittest.TestCase):
    def test_state_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            st = BenchmarkState(path)
            st.put_ssh_key(
                SSHKeyRecord(
                    name="default",
                    private_key_path="/home/user/.ssh/id_ed25519",
                    public_key="ssh-ed25519 AAAA... test@local",
                    provider_key_id=42,
                )
            )
            st.put(
                ServerRecord(
                    role="madmail",
                    instance_id=1,
                    label="bench-madmail",
                    ipv4="203.0.113.1",
                    domain="m1.example.test",
                    ssh_key_name="default",
                )
            )
            st.set_vlan(VlanState(label="madbench-vlan", netem_delay_ms=30))
            st.put_artifact(ArtifactRecord(name="relay-ping", local_path="/tmp/relay-ping", sha256="deadbeef"))
            st.add_run(RunRecord(run_id="run-1", scenario="ping", targets=["madmail"], ok=True))

            st2 = BenchmarkState(path)
            rec = st2.get("madmail")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec.ipv4, "203.0.113.1")
            self.assertEqual(st2.resolve_server("bench-madmail"), rec)
            self.assertEqual(st2.resolve_server("203.0.113.1"), rec)
            self.assertEqual(st2.resolve_server("m1.example.test"), rec)
            self.assertEqual(st2.resolve_ssh_key_path("madmail"), "/home/user/.ssh/id_ed25519")
            self.assertEqual(st2.vlan.netem_delay_ms, 30)
            self.assertEqual(st2.get_artifact("relay-ping").sha256, "deadbeef")  # type: ignore[union-attr]
            self.assertEqual(len(st2.runs), 1)
            st2.remove("madmail")
            self.assertIsNone(BenchmarkState(path).get("madmail"))

    def test_full_handler_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            settings = _test_settings(state_path)
            parser = madbench.build_parser()

            fake_linode = _FakeLinode()
            fake_cf = _FakeCloudflare()
            ssh_clients: dict[str, _FakeSSH] = {}

            def ssh_factory(host: str, _settings: Settings, _key: str) -> _FakeSSH:
                cli = ssh_clients.setdefault(host, _FakeSSH(host))
                return cli

            # 1. provision (first verify cancel aborts cleanly with 0 VMs created)
            args_cancel = parser.parse_args(["--state-file", str(state_path), "provision", "--prefix", "run1"])
            rc_cancel = handle_provision(
                args_cancel,
                settings,
                linode_factory=lambda _: fake_linode,  # type: ignore[arg-type]
                cf_factory=lambda _: fake_cf,  # type: ignore[arg-type]
                input_fn=lambda _: "n",
            )
            self.assertEqual(rc_cancel, 0)
            self.assertEqual(len(fake_linode.created), 0)

            args = parser.parse_args(["--state-file", str(state_path), "provision", "--prefix", "run1", "--yes"])
            rc = handle_provision(
                args,
                settings,
                linode_factory=lambda _: fake_linode,  # type: ignore[arg-type]
                cf_factory=lambda _: fake_cf,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            st = BenchmarkState(state_path)
            self.assertEqual(set(st.servers.keys()), {"madmail", "chatmail", "sender"})
            self.assertEqual(st.servers["madmail"].domain, "run1-madmail.example.test")
            self.assertEqual(st.servers["sender"].instance_type, "g6-dedicated-8")

            # 2. status
            args = parser.parse_args(["--state-file", str(state_path), "status", "--live", "--json"])
            self.assertEqual(handle_status(args, settings, linode_factory=lambda _: fake_linode), 0)  # type: ignore[arg-type]

            # 3. deploy all
            args = parser.parse_args(["--state-file", str(state_path), "deploy", "all"])
            rc = handle_deploy(
                args,
                settings,
                cf_factory=lambda _: fake_cf,  # type: ignore[arg-type]
                ssh_factory=ssh_factory,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(ssh_clients[st.servers["madmail"].ipv4].scripts), 1)
            self.assertEqual(len(ssh_clients[st.servers["chatmail"].ipv4].scripts), 1)

            # 4. update-madmail (dedicated subcommand + deploy --update-bin)
            local_bin = Path(tmp) / "madmail-custom"
            local_bin.write_bytes(b"binary-bytes")
            args = parser.parse_args(
                ["--state-file", str(state_path), "update-madmail", "--binary", str(local_bin), "--json"]
            )
            rc = handle_update_madmail(args, settings, ssh_factory=ssh_factory)  # type: ignore[arg-type]
            self.assertEqual(rc, 0)
            self.assertEqual(len(ssh_clients[st.servers["madmail"].ipv4].uploaded), 1)

            args = parser.parse_args(
                [
                    "--state-file",
                    str(state_path),
                    "deploy",
                    "madmail",
                    "--madmail-binary",
                    str(local_bin),
                    "--update-bin",
                ]
            )
            rc = handle_deploy(
                args,
                settings,
                cf_factory=lambda _: fake_cf,  # type: ignore[arg-type]
                ssh_factory=ssh_factory,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(ssh_clients[st.servers["madmail"].ipv4].uploaded), 2)

            # 5. vlan
            args = parser.parse_args(["--state-file", str(state_path), "vlan", "--netem-delay-ms", "20"])
            rc = handle_vlan(args, settings, ssh_factory=ssh_factory)  # type: ignore[arg-type]
            self.assertEqual(rc, 0)
            self.assertEqual(len(ssh_clients[st.servers["sender"].ipv4].scripts), 1)

            # 6. teardown
            args = parser.parse_args(["--state-file", str(state_path), "teardown"])
            rc = handle_teardown(
                args,
                settings,
                linode_factory=lambda _: fake_linode,  # type: ignore[arg-type]
                cf_factory=lambda _: fake_cf,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(fake_linode.deleted), 3)
            after_down = BenchmarkState(state_path)
            self.assertEqual(len(after_down.servers), 0)
            self.assertEqual(after_down.progress.operation, "teardown")
            self.assertEqual(after_down.progress.status, "completed")
            self.assertEqual(after_down.progress.percent, 100.0)

    def test_init_generates_key_in_data_keys_and_tracks_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            keys_dir = data_dir / "keys"
            state_path = data_dir / "state.json"
            env_path = root / ".env"
            settings = Settings(
                cloudflare_api_token="",
                cloudflare_zone_id="",
                cloudflare_domain="",
                linode_api_token="",
                linode_region="eu-central",
                linode_type="g6-dedicated-2",
                linode_image="linode/debian12",
                linode_root_password="",
                linode_ssh_public_key="",
                data_dir=str(data_dir),
                bin_dir=str(data_dir / "bin"),
                logs_dir=str(data_dir / "logs"),
                keys_dir=str(keys_dir),
                state_file=str(state_path),
            )
            parser = madbench.build_parser()
            args = parser.parse_args(
                ["--env-file", str(env_path), "--state-file", str(state_path), "init", "--skip-sigma"]
            )
            rc = handle_init(args, settings)
            self.assertEqual(rc, 0)
            self.assertTrue((keys_dir / "madbench_ed25519").is_file())
            self.assertTrue((keys_dir / "madbench_ed25519.pub").is_file())
            self.assertTrue((data_dir / "bin" / "relay-ping").is_file())

            st = BenchmarkState(state_path)
            key = st.get_ssh_key("default")
            self.assertIsNotNone(key)
            assert key is not None
            self.assertEqual(key.private_key_path, str(keys_dir / "madbench_ed25519"))
            self.assertTrue(key.public_key.startswith("ssh-ed25519 "))
            art = st.get_artifact("relay-ping")
            self.assertIsNotNone(art)
            assert art is not None
            self.assertEqual(len(art.sha256), 64)
            self.assertEqual(st.progress.operation, "init")
            self.assertEqual(st.progress.status, "completed")
            self.assertEqual(st.progress.percent, 100.0)

    def test_sigma_checksum_and_webxdc_packaging(self) -> None:
        import hashlib
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        import zipfile

        payload = b"#!/bin/sh\necho sigma-mock\n"
        good_sha = hashlib.sha256(payload).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/sigma":
                    body = payload
                elif self.path == "/sigma.sha256":
                    body = f"{good_sha}  sigma-linux-x86_64\n".encode("utf-8")
                else:
                    body = ("0" * 64 + "  sigma-linux-x86_64\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "sigma"
                res = download_and_verify_sigma(
                    dest,
                    download_url=f"http://127.0.0.1:{port}/sigma",
                    checksum_url=f"http://127.0.0.1:{port}/sigma.sha256",
                )
                self.assertTrue(res.verified)
                self.assertEqual(res.sha256, good_sha)
                self.assertTrue(dest.is_file())

                # Bad checksum must raise ValueError and not leave binary behind
                bad_dest = Path(tmp) / "sigma-bad"
                with self.assertRaises(ValueError):
                    download_and_verify_sigma(
                        bad_dest,
                        download_url=f"http://127.0.0.1:{port}/sigma",
                        checksum_url=f"http://127.0.0.1:{port}/bad.sha256",
                    )
                self.assertFalse(bad_dest.exists())

                # WebXDC zip packaging
                html_path = Path(tmp) / "report.html"
                html_path.write_text("<html><body>ok</body></html>", encoding="utf-8")
                xdc_path = build_webxdc_report(html_path, Path(tmp) / "report.xdc")
                with zipfile.ZipFile(xdc_path, "r") as zf:
                    names = set(zf.namelist())
                    self.assertEqual(names, {"manifest.toml", "icon.svg", "index.html"})
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2.0)

    def test_sequential_scenario_runner(self) -> None:
        order: list[str] = []

        class DummyScenario(Scenario):
            name = "dummy"

            def run(self, ctx: ScenarioContext) -> ScenarioResult:
                order.append(ctx.target_role)
                return ScenarioResult(
                    scenario=self.name,
                    target_role=ctx.target_role,
                    target_domain=ctx.target_domain,
                    ok=True,
                    duration_sec=0.01,
                    metrics={"p50_ms": 12.3},
                )

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "summary.json"
            journal_file = Path(tmp) / "run.log"
            ctxs = [
                ScenarioContext(target_role="madmail", target_domain="m1.example.test", journal_path=journal_file),
                ScenarioContext(target_role="chatmail", target_domain="c1.example.test", journal_path=journal_file),
            ]
            results = run_sequential_scenarios(DummyScenario(), ctxs, cooldown_sec=0.0, output_file=out_file)
            self.assertEqual(order, ["madmail", "chatmail"])
            self.assertEqual(len(results), 2)
            saved = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(saved["sequential"])
            self.assertEqual(len(saved["results"]), 2)
            log_text = journal_file.read_text(encoding="utf-8")
            self.assertIn("[TARGET_START]", log_text)
            self.assertIn("m1.example.test", log_text)

            table = format_metrics_ascii(
                {
                    "count": 5,
                    "total_e2e_ms": {
                        "count": 5,
                        "min_ms": 4.8,
                        "avg_ms": 5.23,
                        "p50_ms": 5.3,
                        "p95_ms": 5.44,
                        "p99_ms": 5.44,
                        "max_ms": 5.44,
                    },
                }
            )
            self.assertIn("total_e2e_ms", table)
            self.assertIn("5.30", table)

    def test_teardown_retries_dns_sweep_and_orphan_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            settings = _test_settings(state_path)
            parser = madbench.build_parser()

            class _FlakyLinode(_FakeLinode):
                def __init__(self) -> None:
                    super().__init__()
                    self.attempts: dict[int, int] = {}

                def list_instances(self) -> list[LinodeInstance]:
                    return list(self.created.values())

                def delete_instance(self, instance_id: int) -> None:
                    self.attempts[instance_id] = self.attempts.get(instance_id, 0) + 1
                    if instance_id == 500 and self.attempts[instance_id] == 1:
                        raise RuntimeError("HTTP 503 Service Unavailable")
                    if instance_id == 501:
                        raise RuntimeError("HTTP 404 Not Found")
                    super().delete_instance(instance_id)

            class _SweepCF(_FakeCloudflare):
                def __init__(self) -> None:
                    super().__init__()
                    self.extra = [
                        DNSRecord(id="dns-tracked", record_type="A", name="r1-madmail.example.test", content="203.0.113.1"),
                        DNSRecord(id="dns-dkim", record_type="TXT", name="dkim._domainkey.r1-madmail.example.test", content="v=DKIM1"),
                        DNSRecord(id="dns-other", record_type="A", name="keep.example.test", content="198.51.100.1"),
                    ]

                def list_dns_records(self, zone_id: str) -> list[DNSRecord]:
                    return list(self.extra)

            fl = _FlakyLinode()
            fl.created[500] = LinodeInstance(
                id=500, label="r1-madmail", status="running", region="eu-central",
                instance_type="g6-dedicated-2", image="linode/debian13", ipv4=["203.0.113.1"], tags=["madbench", "madmail"],
            )
            fl.created[501] = LinodeInstance(
                id=501, label="r1-sender", status="running", region="eu-central",
                instance_type="g6-dedicated-8", image="linode/debian12", ipv4=["203.0.113.2"], tags=["madbench", "sender"],
            )
            fl.created[777] = LinodeInstance(
                id=777, label="orphan-madmail", status="running", region="eu-central",
                instance_type="g6-dedicated-2", image="linode/debian13", ipv4=["203.0.113.9"], tags=["madbench", "madmail"],
            )
            fl.created[888] = LinodeInstance(
                id=888, label="unrelated-prod", status="running", region="eu-central",
                instance_type="g6-nanode-1", image="linode/debian12", ipv4=["203.0.113.10"], tags=["prod"],
            )
            cf = _SweepCF()

            st = BenchmarkState(state_path)
            st.put(ServerRecord(role="madmail", instance_id=500, label="r1-madmail", ipv4="203.0.113.1", domain="r1-madmail.example.test", dns_record_ids=["dns-tracked"]))
            st.put(ServerRecord(role="sender", instance_id=501, label="r1-sender", ipv4="203.0.113.2"))

            # Verify direct delete_server_resources retries transient 503 + sweeps DKIM DNS, leaves unrelated DNS
            ok, dns_cnt, err = delete_server_resources(
                fl, cf, "zone-test", st.servers["madmail"], retries=3, retry_delay_sec=0.0,  # type: ignore[arg-type]
            )
            self.assertTrue(ok, err)
            self.assertEqual(dns_cnt, 2)
            self.assertIn("dns-tracked", cf.deleted)
            self.assertIn("dns-dkim", cf.deleted)
            self.assertNotIn("dns-other", cf.deleted)
            self.assertEqual(fl.attempts[500], 2)

            # Re-put madmail (already deleted -> 404 on next delete) and run `teardown --sweep`
            fl.created.pop(500, None)
            fl.created.pop(501, None)
            args = parser.parse_args(["--state-file", str(state_path), "teardown", "--sweep"])
            rc = handle_teardown(
                args,
                settings,
                linode_factory=lambda _: fl,  # type: ignore[arg-type]
                cf_factory=lambda _: cf,  # type: ignore[arg-type]
            )
            self.assertEqual(rc, 0)
            self.assertIn(777, fl.deleted)
            self.assertNotIn(888, fl.deleted)
            self.assertEqual(len(BenchmarkState(state_path).servers), 0)

    def test_scenario_start_cleans_up_on_wait_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.json"
            settings = _test_settings(state_path)
            settings = Settings(**{**settings.__dict__, "logs_dir": str(root / "logs")})
            parser = madbench.build_parser()

            class _TimeoutLinode(_FakeLinode):
                def wait_until_running(self, instance_id: int, timeout: float = 300.0) -> LinodeInstance:
                    raise TimeoutError("simulated wait timeout")

            tl = _TimeoutLinode()
            cf = _FakeCloudflare()
            args = parser.parse_args(
                ["--state-file", str(state_path), "scenario", "start", "ping", "--target", "madmail", "--yes"]
            )
            with self.assertRaises(TimeoutError):
                handle_scenario_start(
                    args,
                    settings,
                    linode_factory=lambda _: tl,  # type: ignore[arg-type]
                    cf_factory=lambda _: cf,  # type: ignore[arg-type]
                )
            # Even though wait_until_running failed, the newly created instance MUST be torn down!
            self.assertEqual(tl.deleted, [500])
            self.assertEqual(len(BenchmarkState(state_path).servers), 0)


if __name__ == "__main__":
    unittest.main()
