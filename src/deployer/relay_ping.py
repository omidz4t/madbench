"""Pure-Python builder and SSH uploader for the Go `madbench/tools/relay-ping` tool."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

from src.settings import BASE_DIR, BIN_DIR
from src.utils.ssh import SSHClient, shell_quote

DEFAULT_RELAY_PING_SRC = BASE_DIR / "tools" / "relay-ping"
DEFAULT_RELAY_PING_OUT = BIN_DIR / "relay-ping"
STAGED_RELAY_PING_PATH = "/tmp/relay-ping.upload"


@dataclass(frozen=True)
class RelayPingBuildResult:
    binary_path: str
    goos: str
    goarch: str
    cgo_enabled: bool
    sha256: str
    tests_ran: bool = False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_relay_ping(
    *,
    source_dir: str | Path = DEFAULT_RELAY_PING_SRC,
    output_path: str | Path = DEFAULT_RELAY_PING_OUT,
    goos: str = "linux",
    goarch: str = "amd64",
    native: bool = False,
    cgo_enabled: bool = False,
    run_tests: bool = False,
    ldflags: str = "-s -w",
) -> RelayPingBuildResult:
    """Build `madbench/tools/relay-ping` using the local Go toolchain."""
    go_bin = shutil.which("go")
    if not go_bin:
        raise RuntimeError("Go toolchain (`go`) not found on PATH")

    src = Path(source_dir).resolve()
    if not (src / "go.mod").is_file():
        raise FileNotFoundError(f"relay-ping go.mod not found in {src}")

    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    if run_tests:
        test_proc = subprocess.run(
            [go_bin, "test", "./..."],
            cwd=str(src),
            capture_output=True,
            text=True,
            check=False,
        )
        if test_proc.returncode != 0:
            raise RuntimeError(
                f"go test failed in {src} (exit {test_proc.returncode}): "
                f"{(test_proc.stderr or test_proc.stdout).strip()[:500]}"
            )

    env = dict(os.environ)
    env["CGO_ENABLED"] = "1" if cgo_enabled else "0"
    if not native:
        if goos:
            env["GOOS"] = goos
        if goarch:
            env["GOARCH"] = goarch
    else:
        env.pop("GOOS", None)
        env.pop("GOARCH", None)

    cmd = [go_bin, "build"]
    if ldflags:
        cmd.extend(["-ldflags", ldflags])
    cmd.extend(["-o", str(out), "./cmd/relay-ping"])

    proc = subprocess.run(
        cmd,
        cwd=str(src),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"go build failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:500]}"
        )

    out.chmod(0o755)
    return RelayPingBuildResult(
        binary_path=str(out),
        goos="native" if native else goos,
        goarch="native" if native else goarch,
        cgo_enabled=cgo_enabled,
        sha256=_sha256_file(out),
        tests_ran=run_tests,
    )


def deploy_relay_ping(
    ssh: SSHClient,
    local_binary_path: str | Path,
    *,
    remote_path: str = "/usr/local/bin/relay-ping",
    timeout: float = 120.0,
) -> str:
    """Upload a built `relay-ping` binary to a remote host (typically the sender node)."""
    local_bin = Path(local_binary_path)
    if not local_bin.is_file():
        raise FileNotFoundError(f"Built relay-ping binary not found: {local_bin}")

    ssh.upload(local_bin, STAGED_RELAY_PING_PATH, timeout=timeout)
    q_staged = shell_quote(STAGED_RELAY_PING_PATH)
    q_remote = shell_quote(remote_path)
    script = "\n".join(
        [
            "set -euo pipefail",
            f"chmod +x {q_staged}",
            f"mv -f {q_staged} {q_remote}",
            f"ls -lh {q_remote}",
            "",
        ]
    )
    return ssh.run_script(script, timeout=60.0, check=True).stdout
