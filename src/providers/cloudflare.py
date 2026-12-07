"""Pure-Python Cloudflare API v4 DNS provider client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from src.utils.http import HttpError, JsonHttpClient


class CloudflareError(RuntimeError):
    """Raised on Cloudflare API failures."""


@dataclass(frozen=True)
class CloudflareZone:
    id: str
    name: str
    status: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> CloudflareZone:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name", "")),
            status=str(data.get("status", "")),
        )


@dataclass(frozen=True)
class DNSRecord:
    id: str
    record_type: str
    name: str
    content: str
    ttl: int = 120
    proxied: bool = False
    priority: int | None = None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> DNSRecord:
        prio = data.get("priority")
        return cls(
            id=str(data["id"]),
            record_type=str(data.get("type", "")),
            name=str(data.get("name", "")),
            content=str(data.get("content", "")),
            ttl=int(data.get("ttl", 120)),
            proxied=bool(data.get("proxied", False)),
            priority=int(prio) if prio is not None else None,
        )


class CloudflareProvider:
    """Cloudflare API v4 client for managing benchmark DNS records."""

    DEFAULT_BASE_URL = "https://api.cloudflare.com/client/v4"

    def __init__(
        self,
        api_token: str = "",
        *,
        auth_email: str = "",
        auth_key: str = "",
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        headers: dict[str, str] = {}
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        elif auth_email and auth_key:
            headers["X-Auth-Email"] = auth_email
            headers["X-Auth-Key"] = auth_key
        else:
            raise ValueError("CLOUDFLARE_API_TOKEN (or auth_email + auth_key) is required")

        self._http = JsonHttpClient(base_url=base_url, headers=headers, timeout=timeout)

    def _call(self, method: str, path: str, payload: Any | None = None) -> dict[str, Any]:
        try:
            _, data = self._http.request(method, path, payload=payload)
        except HttpError as exc:
            raise CloudflareError(str(exc)) from exc

        if not isinstance(data, dict):
            raise CloudflareError(f"Unexpected Cloudflare response for {method} {path}")
        if not data.get("success", False):
            errors = data.get("errors") or []
            details = "; ".join(f"{e.get('code', '')}: {e.get('message', '')}" for e in errors)
            raise CloudflareError(f"Cloudflare API error on {method} {path}: {details or data}")
        return data

    def list_zones(self) -> list[CloudflareZone]:
        zones: list[CloudflareZone] = []
        page = 1
        while True:
            resp = self._call("GET", f"/zones?page={page}&per_page=50")
            for item in resp.get("result") or []:
                zones.append(CloudflareZone.from_api(item))
            info = resp.get("result_info") or {}
            total_pages = int(info.get("total_pages", 1))
            if page >= total_pages:
                break
            page += 1
        return zones

    def list_dns_records(
        self,
        zone_id: str,
        *,
        record_type: str = "",
        name: str = "",
    ) -> list[DNSRecord]:
        records: list[DNSRecord] = []
        page = 1
        while True:
            params: dict[str, str | int] = {"page": page, "per_page": 100}
            if record_type:
                params["type"] = record_type.upper()
            if name:
                params["name"] = name
            resp = self._call("GET", f"/zones/{zone_id}/dns_records?{urlencode(params)}")
            for item in resp.get("result") or []:
                records.append(DNSRecord.from_api(item))
            info = resp.get("result_info") or {}
            total_pages = int(info.get("total_pages", 1))
            if page >= total_pages:
                break
            page += 1
        return records

    def create_dns_record(
        self,
        zone_id: str,
        *,
        record_type: str,
        name: str,
        content: str,
        ttl: int = 120,
        proxied: bool = False,
        priority: int | None = None,
    ) -> DNSRecord:
        payload: dict[str, Any] = {
            "type": record_type.upper(),
            "name": name,
            "content": content,
            "ttl": ttl,
            "proxied": proxied,
        }
        if priority is not None:
            payload["priority"] = priority
        resp = self._call("POST", f"/zones/{zone_id}/dns_records", payload=payload)
        return DNSRecord.from_api(resp["result"])

    def update_dns_record(
        self,
        zone_id: str,
        record_id: str,
        *,
        record_type: str,
        name: str,
        content: str,
        ttl: int = 120,
        proxied: bool = False,
        priority: int | None = None,
    ) -> DNSRecord:
        payload: dict[str, Any] = {
            "type": record_type.upper(),
            "name": name,
            "content": content,
            "ttl": ttl,
            "proxied": proxied,
        }
        if priority is not None:
            payload["priority"] = priority
        resp = self._call("PUT", f"/zones/{zone_id}/dns_records/{record_id}", payload=payload)
        return DNSRecord.from_api(resp["result"])

    def delete_dns_record(self, zone_id: str, record_id: str) -> None:
        self._call("DELETE", f"/zones/{zone_id}/dns_records/{record_id}")

    def upsert_dns_record(
        self,
        zone_id: str,
        *,
        record_type: str,
        name: str,
        content: str,
        ttl: int = 120,
        proxied: bool = False,
        priority: int | None = None,
    ) -> DNSRecord:
        rtype = record_type.upper()
        existing = self.list_dns_records(zone_id, record_type=rtype, name=name)
        if existing:
            return self.update_dns_record(
                zone_id,
                existing[0].id,
                record_type=rtype,
                name=name,
                content=content,
                ttl=ttl,
                proxied=proxied,
                priority=priority,
            )
        return self.create_dns_record(
            zone_id,
            record_type=rtype,
            name=name,
            content=content,
            ttl=ttl,
            proxied=proxied,
            priority=priority,
        )

    def ensure_mail_dns(
        self,
        zone_id: str,
        fqdn: str,
        ipv4: str,
        *,
        ipv6: str = "",
        include_mta_sts: bool = True,
        dkim_txt: str = "",
        dkim_selector: str = "dkim",
        ttl: int = 120,
    ) -> list[DNSRecord]:
        """Create or update DNS-only records required for a mail relay host."""
        records: list[DNSRecord] = []
        records.append(
            self.upsert_dns_record(
                zone_id, record_type="A", name=fqdn, content=ipv4, ttl=ttl, proxied=False
            )
        )
        if ipv6:
            records.append(
                self.upsert_dns_record(
                    zone_id, record_type="AAAA", name=fqdn, content=ipv6, ttl=ttl, proxied=False
                )
            )
        records.append(
            self.upsert_dns_record(
                zone_id,
                record_type="MX",
                name=fqdn,
                content=fqdn,
                ttl=ttl,
                proxied=False,
                priority=10,
            )
        )
        records.append(
            self.upsert_dns_record(
                zone_id,
                record_type="TXT",
                name=fqdn,
                content="v=spf1 a mx ~all",
                ttl=ttl,
                proxied=False,
            )
        )
        if include_mta_sts:
            for sub in ("www", "mta-sts"):
                records.append(
                    self.upsert_dns_record(
                        zone_id,
                        record_type="CNAME",
                        name=f"{sub}.{fqdn}",
                        content=fqdn,
                        ttl=ttl,
                        proxied=False,
                    )
                )
            records.append(
                self.upsert_dns_record(
                    zone_id,
                    record_type="TXT",
                    name=f"_mta-sts.{fqdn}",
                    content="v=STSv1; id=1",
                    ttl=ttl,
                    proxied=False,
                )
            )
        if dkim_txt:
            records.append(
                self.upsert_dns_record(
                    zone_id,
                    record_type="TXT",
                    name=f"{dkim_selector}._domainkey.{fqdn}",
                    content=dkim_txt,
                    ttl=ttl,
                    proxied=False,
                )
            )
        return records
