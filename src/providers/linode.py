"""Pure-Python Linode API v4 provider client."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets
import string
import time
from typing import Any

from src.utils.http import HttpError, JsonHttpClient


class LinodeError(RuntimeError):
    """Raised on Linode API failures."""


@dataclass(frozen=True)
class LinodeInstance:
    id: int
    label: str
    status: str
    region: str
    instance_type: str
    image: str
    ipv4: list[str] = field(default_factory=list)
    ipv6: str = ""
    tags: list[str] = field(default_factory=list)
    created: str = ""

    @property
    def primary_ipv4(self) -> str:
        return self.ipv4[0] if self.ipv4 else ""

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> LinodeInstance:
        return cls(
            id=int(data["id"]),
            label=str(data.get("label", "")),
            status=str(data.get("status", "")),
            region=str(data.get("region", "")),
            instance_type=str(data.get("type", "")),
            image=str(data.get("image", "")),
            ipv4=[str(ip) for ip in (data.get("ipv4") or [])],
            ipv6=str(data.get("ipv6", "") or ""),
            tags=[str(t) for t in (data.get("tags") or [])],
            created=str(data.get("created", "") or ""),
        )


@dataclass(frozen=True)
class LinodeSSHKey:
    id: int
    label: str
    ssh_key: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> LinodeSSHKey:
        return cls(
            id=int(data["id"]),
            label=str(data.get("label", "")),
            ssh_key=str(data.get("ssh_key", "")),
        )


@dataclass(frozen=True)
class LinodeRegion:
    id: str
    country: str
    label: str
    status: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> LinodeRegion:
        return cls(
            id=str(data["id"]),
            country=str(data.get("country", "")),
            label=str(data.get("label", "")),
            status=str(data.get("status", "")),
        )


@dataclass(frozen=True)
class LinodeType:
    id: str
    label: str
    vcpus: int
    memory_mb: int
    disk_mb: int
    monthly_price: float

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> LinodeType:
        price = data.get("price") or {}
        return cls(
            id=str(data["id"]),
            label=str(data.get("label", "")),
            vcpus=int(data.get("vcpus", 0)),
            memory_mb=int(data.get("memory", 0)),
            disk_mb=int(data.get("disk", 0)),
            monthly_price=float(price.get("monthly", 0.0)),
        )


@dataclass(frozen=True)
class LinodeImage:
    id: str
    label: str
    vendor: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> LinodeImage:
        return cls(
            id=str(data["id"]),
            label=str(data.get("label", "")),
            vendor=str(data.get("vendor", "") or ""),
        )


def generate_root_password(length: int = 28) -> str:
    """Generate a strong random root password satisfying Linode complexity rules."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*-_=+"
    required = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
        secrets.choice("!@#$%^&*-_=+"),
    ]
    rest = [secrets.choice(alphabet) for _ in range(max(12, length) - len(required))]
    chars = required + rest
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


class LinodeProvider:
    """Linode API v4 client for server provisioning, VLAN attachment, and lifecycle management."""

    DEFAULT_BASE_URL = "https://api.linode.com/v4"

    def __init__(
        self,
        api_token: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        if not api_token:
            raise ValueError("LINODE_API_TOKEN is required")
        self._http = JsonHttpClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=timeout,
        )

    def _call(self, method: str, path: str, payload: Any | None = None) -> Any:
        try:
            _, data = self._http.request(method, path, payload=payload)
            return data
        except HttpError as exc:
            raise LinodeError(str(exc)) from exc

    def _paginate(self, path: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            sep = "&" if "?" in path else "?"
            data = self._call("GET", f"{path}{sep}page={page}&page_size=100")
            if not isinstance(data, dict):
                break
            items = data.get("data") or []
            results.extend(items)
            pages = int(data.get("pages", 1))
            if page >= pages:
                break
            page += 1
        return results

    def list_instances(self) -> list[LinodeInstance]:
        return [LinodeInstance.from_api(item) for item in self._paginate("/linode/instances")]

    def get_instance(self, instance_id: int) -> LinodeInstance:
        data = self._call("GET", f"/linode/instances/{instance_id}")
        return LinodeInstance.from_api(data)

    def create_instance(
        self,
        *,
        label: str,
        region: str,
        instance_type: str,
        image: str,
        root_pass: str = "",
        authorized_keys: list[str] | None = None,
        tags: list[str] | None = None,
        vlan_label: str = "",
        vlan_ipam: str = "",
        booted: bool = True,
    ) -> LinodeInstance:
        payload: dict[str, Any] = {
            "label": label,
            "region": region,
            "type": instance_type,
            "image": image,
            "root_pass": root_pass or generate_root_password(),
            "booted": booted,
        }
        if authorized_keys:
            payload["authorized_keys"] = [k.strip() for k in authorized_keys if k.strip()]
        if tags:
            payload["tags"] = list(tags)
        if vlan_label:
            vlan_iface: dict[str, Any] = {"purpose": "vlan", "label": vlan_label}
            if vlan_ipam:
                vlan_iface["ipam_address"] = vlan_ipam
            payload["interfaces"] = [
                {"purpose": "public"},
                vlan_iface,
            ]

        data = self._call("POST", "/linode/instances", payload=payload)
        return LinodeInstance.from_api(data)

    def delete_instance(self, instance_id: int) -> None:
        self._call("DELETE", f"/linode/instances/{instance_id}")

    def reboot_instance(self, instance_id: int) -> None:
        self._call("POST", f"/linode/instances/{instance_id}/reboot")

    def wait_until_running(
        self,
        instance_id: int,
        timeout: float = 300.0,
        poll_interval: float = 5.0,
    ) -> LinodeInstance:
        deadline = time.monotonic() + timeout
        last_status = "unknown"
        while time.monotonic() < deadline:
            inst = self.get_instance(instance_id)
            last_status = inst.status
            if inst.status == "running" and inst.primary_ipv4:
                return inst
            time.sleep(poll_interval)
        raise TimeoutError(
            f"Linode instance {instance_id} did not reach running state within {timeout:.0f}s "
            f"(last status: {last_status})"
        )

    def list_ssh_keys(self) -> list[LinodeSSHKey]:
        return [LinodeSSHKey.from_api(item) for item in self._paginate("/profile/sshkeys")]

    def create_ssh_key(self, label: str, ssh_key: str) -> LinodeSSHKey:
        data = self._call("POST", "/profile/sshkeys", payload={"label": label, "ssh_key": ssh_key.strip()})
        return LinodeSSHKey.from_api(data)

    def list_regions(self) -> list[LinodeRegion]:
        return [LinodeRegion.from_api(item) for item in self._paginate("/regions")]

    def list_types(self) -> list[LinodeType]:
        return [LinodeType.from_api(item) for item in self._paginate("/linode/types")]

    def list_images(self) -> list[LinodeImage]:
        return [LinodeImage.from_api(item) for item in self._paginate("/images")]
