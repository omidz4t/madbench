"""Persistent local JSON state for madbench servers, SSH keys, VLAN, artifacts, and runs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

STATE_SCHEMA_VERSION = 2


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _from_dict(cls: type[T], raw: dict[str, Any]) -> T:
    """Construct a dataclass ignoring unknown keys for forward/backward compatibility."""
    valid = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    filtered = {k: v for k, v in raw.items() if k in valid}
    return cls(**filtered)  # type: ignore[return-value]


@dataclass
class SSHKeyRecord:
    name: str
    private_key_path: str = ""
    public_key_path: str = ""
    public_key: str = ""
    provider_key_id: int | None = None
    fingerprint: str = ""
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class ServerRecord:
    role: str  # "madmail" | "chatmail" | "sender"
    instance_id: int
    label: str
    ipv4: str
    ipv6: str = ""
    region: str = ""
    instance_type: str = ""
    image: str = ""
    domain: str = ""
    vlan_label: str = ""
    vlan_ip: str = ""
    ssh_user: str = "root"
    ssh_port: int = 22
    ssh_key_name: str = ""
    ssh_key_path: str = ""
    dns_record_ids: list[str] = field(default_factory=list)
    binary_path: str = ""
    binary_sha256: str = ""
    deployed_at: str = ""


@dataclass
class VlanState:
    label: str = ""
    subnet_cidr: str = "10.100.0.0/16"
    iface: str = "eth1"
    mtu: int = 1500
    netem_delay_ms: int = 0
    netem_jitter_ms: int = 0
    netem_loss_pct: float = 0.0


@dataclass
class ArtifactRecord:
    name: str
    local_path: str
    sha256: str = ""
    goos: str = ""
    goarch: str = ""
    built_at: str = field(default_factory=utc_now_iso)


@dataclass
class RunRecord:
    run_id: str
    scenario: str
    targets: list[str] = field(default_factory=list)
    ok: bool = False
    output_path: str = ""
    started_at: str = field(default_factory=utc_now_iso)
    finished_at: str = ""


@dataclass
class ProgressState:
    operation: str = "idle"  # "idle" | "init" | "scenario" | "teardown" | "remove"
    run_id: str = ""
    status: str = "idle"  # "idle" | "running" | "completed" | "failed"
    step: str = ""
    completed_steps: int = 0
    total_steps: int = 0
    percent: float = 0.0
    started_at: str = ""
    updated_at: str = ""
    finished_at: str = ""
    error: str = ""


class BenchmarkState:
    """Stores active benchmark infrastructure, SSH keys, VLAN, binaries, progress, and run history in JSON."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.schema_version: int = STATE_SCHEMA_VERSION
        self.ssh_keys: dict[str, SSHKeyRecord] = {}
        self.servers: dict[str, ServerRecord] = {}
        self.vlan: VlanState = VlanState()
        self.artifacts: dict[str, ArtifactRecord] = {}
        self.runs: list[RunRecord] = []
        self.progress: ProgressState = ProgressState()
        self.metadata: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self.ssh_keys = {}
            self.servers = {}
            self.vlan = VlanState()
            self.artifacts = {}
            self.runs = []
            self.progress = ProgressState()
            self.metadata = {}
            return

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.schema_version = int(raw.get("schema_version", 1))
        self.ssh_keys = {
            name: _from_dict(SSHKeyRecord, item)
            for name, item in (raw.get("ssh_keys") or {}).items()
        }
        self.servers = {
            role: _from_dict(ServerRecord, item)
            for role, item in (raw.get("servers") or {}).items()
        }
        vlan_raw = raw.get("vlan")
        self.vlan = _from_dict(VlanState, vlan_raw) if isinstance(vlan_raw, dict) else VlanState()
        self.artifacts = {
            name: _from_dict(ArtifactRecord, item)
            for name, item in (raw.get("artifacts") or {}).items()
        }
        self.runs = [_from_dict(RunRecord, item) for item in (raw.get("runs") or [])]
        prog_raw = raw.get("progress")
        self.progress = _from_dict(ProgressState, prog_raw) if isinstance(prog_raw, dict) else ProgressState()
        self.metadata = dict(raw.get("metadata") or {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "updated_at": utc_now_iso(),
            "progress": asdict(self.progress),
            "ssh_keys": {name: asdict(rec) for name, rec in sorted(self.ssh_keys.items())},
            "servers": {role: asdict(rec) for role, rec in sorted(self.servers.items())},
            "vlan": asdict(self.vlan),
            "artifacts": {name: asdict(rec) for name, rec in sorted(self.artifacts.items())},
            "runs": [asdict(run) for run in self.runs],
            "metadata": self.metadata,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    # --- Servers ---
    def put(self, record: ServerRecord) -> None:
        self.servers[record.role] = record
        self.save()

    def get(self, role: str) -> ServerRecord | None:
        return self.servers.get(role)

    def remove(self, role: str) -> ServerRecord | None:
        rec = self.servers.pop(role, None)
        self.save()
        return rec

    def resolve_server(self, target: str) -> ServerRecord | None:
        """Resolve a server by role, label, domain, ipv4, or stringified instance_id."""
        if target in self.servers:
            return self.servers[target]
        for rec in self.servers.values():
            if target in (rec.label, rec.domain, rec.ipv4, str(rec.instance_id)):
                return rec
        return None

    # --- SSH Keys ---
    def put_ssh_key(self, record: SSHKeyRecord) -> None:
        self.ssh_keys[record.name] = record
        self.save()

    def get_ssh_key(self, name: str) -> SSHKeyRecord | None:
        return self.ssh_keys.get(name)

    def remove_ssh_key(self, name: str) -> SSHKeyRecord | None:
        rec = self.ssh_keys.pop(name, None)
        self.save()
        return rec

    def resolve_ssh_key_path(self, target: str = "") -> str:
        """Return the best matching private key path for a server target or default key."""
        if target:
            srv = self.resolve_server(target)
            if srv is not None:
                if srv.ssh_key_path:
                    return srv.ssh_key_path
                if srv.ssh_key_name and srv.ssh_key_name in self.ssh_keys:
                    return self.ssh_keys[srv.ssh_key_name].private_key_path
        default_key = self.ssh_keys.get("default")
        if default_key and default_key.private_key_path:
            return default_key.private_key_path
        for key in self.ssh_keys.values():
            if key.private_key_path:
                return key.private_key_path
        return ""

    # --- VLAN ---
    def set_vlan(self, vlan: VlanState) -> None:
        self.vlan = vlan
        self.save()

    # --- Artifacts (built/deployed binaries) ---
    def put_artifact(self, artifact: ArtifactRecord) -> None:
        self.artifacts[artifact.name] = artifact
        self.save()

    def get_artifact(self, name: str) -> ArtifactRecord | None:
        return self.artifacts.get(name)

    # --- Benchmark Runs ---
    def add_run(self, run: RunRecord) -> None:
        self.runs.append(run)
        self.save()

    # --- Live Operation Progress ---
    def start_progress(
        self,
        operation: str,
        *,
        total_steps: int = 1,
        run_id: str = "",
        step: str = "starting",
    ) -> None:
        now = utc_now_iso()
        self.progress = ProgressState(
            operation=operation,
            run_id=run_id,
            status="running",
            step=step,
            completed_steps=0,
            total_steps=max(0, total_steps),
            percent=0.0,
            started_at=now,
            updated_at=now,
            finished_at="",
            error="",
        )
        self.save()

    def update_progress(
        self,
        step: str,
        *,
        completed_steps: int | None = None,
        status: str = "running",
    ) -> None:
        if completed_steps is not None:
            self.progress.completed_steps = max(0, completed_steps)
        total = self.progress.total_steps
        pct = (self.progress.completed_steps / total * 100.0) if total > 0 else 0.0
        self.progress.step = step
        self.progress.status = status
        self.progress.percent = round(min(100.0, pct), 1)
        self.progress.updated_at = utc_now_iso()
        self.save()

    def finish_progress(self, *, ok: bool = True, step: str = "completed", error: str = "") -> None:
        now = utc_now_iso()
        if ok and self.progress.total_steps > 0:
            self.progress.completed_steps = self.progress.total_steps
            self.progress.percent = 100.0
        self.progress.status = "completed" if ok else "failed"
        self.progress.step = step
        self.progress.error = error
        self.progress.updated_at = now
        self.progress.finished_at = now
        self.save()
