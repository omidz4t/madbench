"""Unit tests for Madmail, Chatmail, and Cloud VLAN deployers."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from src.deployer.chatmail import (
    ChatmailDeployConfig,
    build_ini_updates,
    build_install_script as build_chatmail_script,
    deploy_chatmail,
)
from src.deployer.madmail import (
    MadmailDeployConfig,
    STAGED_DEPLOY_PATH,
    STAGED_UPDATE_PATH,
    build_install_script as build_madmail_script,
    build_update_binary_script,
    deploy_madmail,
    update_madmail_binary,
)
from src.deployer.relay_ping import STAGED_RELAY_PING_PATH, build_relay_ping, deploy_relay_ping
from src.deployer.vlan import build_sender_vlan_script, build_target_vlan_script
from src.utils.ssh import CommandResult


class _FakeSSH:
    def __init__(self) -> None:
        self.uploaded: list[tuple[str, str]] = []
        self.scripts: list[str] = []
        self.commands: list[str] = []

    def upload(self, local_path: str, remote_path: str, timeout: float = 180.0) -> None:
        self.uploaded.append((str(local_path), remote_path))

    def run_script(self, script: str, timeout: float = 600.0, check: bool = True) -> CommandResult:
        self.scripts.append(script)
        return CommandResult(0, "ok\n", "")

    def run(self, command: str, timeout: float = 300.0, check: bool = True) -> CommandResult:
        self.commands.append(command)
        return CommandResult(0, "ok\n", "")


class TestDeployers(unittest.TestCase):
    def test_madmail_install_script_domain_mode(self) -> None:
        cfg = MadmailDeployConfig(domain="m1.example.test", acme_email="ops@example.test")
        script = build_madmail_script(cfg)
        self.assertIn("madmail-linux-amd64", script)
        self.assertIn("install --simple --domain 'm1.example.test' --acme-email 'ops@example.test'", script)
        self.assertIn("systemctl is-active --quiet madmail", script)
        self.assertIn("https://m1.example.test/new", script)

    def test_madmail_deploy_local_binary_upload(self) -> None:
        ssh = _FakeSSH()
        with tempfile.TemporaryDirectory() as tmp:
            bin_file = Path(tmp) / "madmail"
            bin_file.write_bytes(b"#!/bin/sh\necho madmail\n")
            cfg = MadmailDeployConfig(
                domain="m1.example.test",
                local_binary_path=str(bin_file),
            )
            res = deploy_madmail(ssh, cfg)  # type: ignore[arg-type]
            self.assertTrue(res.service_active)
            self.assertEqual(ssh.uploaded, [(str(bin_file), STAGED_DEPLOY_PATH)])
            self.assertEqual(len(ssh.scripts), 1)
            self.assertNotIn("DOWNLOAD_URL", ssh.scripts[0])
            self.assertIn(f"mv -f '{STAGED_DEPLOY_PATH}' '/usr/local/bin/madmail'", ssh.scripts[0])

        with self.assertRaises(FileNotFoundError):
            deploy_madmail(
                ssh,  # type: ignore[arg-type]
                MadmailDeployConfig(domain="m1.example.test", local_binary_path="/nonexistent/madmail"),
            )

    def test_madmail_update_binary_in_place(self) -> None:
        class _UpdateSSH(_FakeSSH):
            def run_script(self, script: str, timeout: float = 600.0, check: bool = True) -> CommandResult:
                self.scripts.append(script)
                return CommandResult(
                    0,
                    "MADBENCH_BIN_PATH=/usr/local/bin/madmail\nMADBENCH_BIN_SHA256=deadbeef1234\n",
                    "",
                )

        ssh = _UpdateSSH()
        script = build_update_binary_script(domain="m1.example.test", backup=True)
        self.assertIn("systemctl show -p ExecStart --value madmail", script)
        self.assertIn('cp -f "$TARGET_BIN" "${TARGET_BIN}.bak"', script)
        self.assertIn("systemctl start madmail", script)
        self.assertIn("https://m1.example.test/new", script)

        with tempfile.TemporaryDirectory() as tmp:
            bin_file = Path(tmp) / "madmail-opt"
            bin_file.write_bytes(b"fake-elf")
            res = update_madmail_binary(ssh, bin_file, domain="m1.example.test")  # type: ignore[arg-type]
            self.assertTrue(res.service_active)
            self.assertTrue(res.probe_ok)
            self.assertEqual(res.binary_path, "/usr/local/bin/madmail")
            self.assertEqual(res.sha256, "deadbeef1234")
            self.assertEqual(ssh.uploaded, [(str(bin_file), STAGED_UPDATE_PATH)])

    def test_chatmail_ini_updates_and_script(self) -> None:
        cfg = ChatmailDeployConfig(
            domain="c1.example.test",
            acme_email="ops@example.test",
            max_user_send_per_minute=600,
            max_user_send_burst_size=1200,
        )
        updates = build_ini_updates(cfg)
        self.assertEqual(updates["acme_email"], "ops@example.test")
        self.assertEqual(updates["disable_ipv6"], "true")
        self.assertEqual(updates["max_user_send_per_minute"], "600")
        self.assertEqual(updates["max_user_send_burst_size"], "1200")

        script = build_chatmail_script(cfg)
        self.assertIn('VERSION_ID:-}" != "12"', script)
        self.assertIn("./scripts/cmdeploy init 'c1.example.test' --force", script)
        self.assertIn("./scripts/cmdeploy run --ssh-host localhost", script)
        self.assertIn("systemctl is-active --quiet postfix dovecot nginx", script)

        ssh = _FakeSSH()
        res = deploy_chatmail(ssh, cfg)  # type: ignore[arg-type]
        self.assertTrue(res.services_active)
        self.assertEqual(len(ssh.scripts), 1)

    def test_vlan_scripts(self) -> None:
        t_script = build_target_vlan_script("10.100.0.1/16")
        self.assertIn("ip link set dev 'eth1' mtu 1500 up", t_script)
        self.assertIn("ip addr replace '10.100.0.1/16' dev 'eth1'", t_script)

        s_script = build_sender_vlan_script(
            "10.100.255.254/16",
            hosts_entries={"m1.example.test": "10.100.0.1", "c1.example.test": "10.100.0.2"},
            netem_delay_ms=25,
            netem_jitter_ms=5,
            netem_loss_pct=0.1,
        )
        self.assertIn("net.ipv4.ip_nonlocal_bind=1", s_script)
        self.assertIn("ip route replace local '10.100.128.0/17' dev lo", s_script)
        self.assertIn("BEGIN MADBENCH VLAN", s_script)
        self.assertIn("tc qdisc replace dev 'eth1' root netem delay 25ms 5ms distribution normal loss 0.100%", s_script)

    def test_build_and_deploy_relay_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_bin = Path(tmp) / "relay-ping"
            res = build_relay_ping(output_path=out_bin, goos="linux", goarch="amd64", run_tests=False)
            self.assertTrue(Path(res.binary_path).is_file())
            self.assertEqual(len(res.sha256), 64)

            ssh = _FakeSSH()
            deploy_relay_ping(ssh, out_bin, remote_path="/usr/local/bin/relay-ping")  # type: ignore[arg-type]
            self.assertEqual(ssh.uploaded, [(str(out_bin), STAGED_RELAY_PING_PATH)])
            self.assertIn(f"mv -f '{STAGED_RELAY_PING_PATH}' '/usr/local/bin/relay-ping'", ssh.scripts[0])


if __name__ == "__main__":
    unittest.main()
