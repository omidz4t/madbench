"""Pure-Python SSH/SCP runner built on subprocess (no paramiko/fabric dependencies)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import socket
import subprocess
import time


def shell_quote(value: str) -> str:
    """POSIX single-quote escaping for remote shell scripts."""
    return "'" + value.replace("'", "'\\''") + "'"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class SSHClient:
    """Thin wrapper over system `ssh` and `scp` binaries."""

    def __init__(
        self,
        host: str,
        user: str = "root",
        port: int = 22,
        key_path: str | Path | None = None,
        connect_timeout: int = 10,
    ) -> None:
        self.host = host
        self.user = user
        self.port = port
        self.key_path = str(key_path) if key_path else None
        self.connect_timeout = connect_timeout

    def _base_opts(self) -> list[str]:
        opts = [
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
            "-p",
            str(self.port),
        ]
        if self.key_path:
            opts.extend(["-i", self.key_path])
        return opts

    def run(self, command: str, timeout: float = 300.0, check: bool = True) -> CommandResult:
        argv = ["ssh", *self._base_opts(), f"{self.user}@{self.host}", command]
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        res = CommandResult(proc.returncode, proc.stdout, proc.stderr)
        if check and not res.ok:
            raise RuntimeError(
                f"SSH command failed on {self.host} (exit {res.returncode}): "
                f"{(res.stderr or res.stdout).strip()[:400]}"
            )
        return res

    def run_script(self, script: str, timeout: float = 600.0, check: bool = True) -> CommandResult:
        """Execute a multi-line bash script over stdin (avoids quoting limits)."""
        argv = ["ssh", *self._base_opts(), f"{self.user}@{self.host}", "bash -s"]
        proc = subprocess.run(
            argv,
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        res = CommandResult(proc.returncode, proc.stdout, proc.stderr)
        if check and not res.ok:
            raise RuntimeError(
                f"SSH script failed on {self.host} (exit {res.returncode}): "
                f"{(res.stderr or res.stdout).strip()[:400]}"
            )
        return res

    def upload(self, local_path: str | Path, remote_path: str, timeout: float = 180.0) -> None:
        opts = [
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
            "-P",
            str(self.port),
        ]
        if self.key_path:
            opts.extend(["-i", self.key_path])
        argv = ["scp", *opts, str(local_path), f"{self.user}@{self.host}:{remote_path}"]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"SCP upload failed to {self.host}:{remote_path}: {proc.stderr.strip()}")

    def download(self, remote_path: str, local_path: str | Path, timeout: float = 180.0) -> None:
        opts = [
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
            "-P",
            str(self.port),
        ]
        if self.key_path:
            opts.extend(["-i", self.key_path])
        argv = ["scp", *opts, f"{self.user}@{self.host}:{remote_path}", str(local_path)]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"SCP download failed from {self.host}:{remote_path}: {proc.stderr.strip()}")

    def wait_ready(self, timeout: float = 180.0, poll_interval: float = 3.0) -> None:
        """Wait until TCP port 22 accepts connections and `ssh true` succeeds."""
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((self.host, self.port), timeout=3.0):
                    pass
                res = self.run("true", timeout=15.0, check=False)
                if res.ok:
                    return
                last_err = res.stderr.strip()
            except OSError as exc:
                last_err = str(exc)
            time.sleep(poll_interval)
        raise TimeoutError(f"SSH on {self.host}:{self.port} not ready after {timeout:.0f}s ({last_err})")
