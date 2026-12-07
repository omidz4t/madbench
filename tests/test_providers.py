"""Offline unit tests for LinodeProvider and CloudflareProvider using stdlib http.server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest
from typing import Any
from urllib.parse import parse_qs, urlparse

from src.providers.cloudflare import CloudflareError, CloudflareProvider
from src.providers.linode import LinodeProvider, generate_root_password


class _MockServer:
    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.httpd = HTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _MockServer:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)


class TestLinodeProvider(unittest.TestCase):
    def test_linode_crud_vlan_and_retry(self) -> None:
        state: dict[str, Any] = {
            "instances": {},
            "next_id": 100,
            "list_calls": 0,
            "last_create_payload": None,
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                assert self.headers.get("Authorization") == "Bearer test-linode-token"
                parsed = urlparse(self.path)
                if parsed.path == "/linode/instances":
                    state["list_calls"] += 1
                    if state["list_calls"] == 1:
                        self._send(429, {"errors": [{"reason": "rate limited"}]})
                        return
                    qs = parse_qs(parsed.query)
                    page = int(qs.get("page", ["1"])[0])
                    items = list(state["instances"].values())
                    self._send(200, {"data": items, "page": page, "pages": 1, "results": len(items)})
                    return
                if parsed.path.startswith("/linode/instances/"):
                    inst_id = int(parsed.path.rsplit("/", 1)[1])
                    inst = state["instances"][inst_id]
                    inst["status"] = "running"
                    self._send(200, inst)
                    return
                self._send(404, {"errors": [{"reason": "not found"}]})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/linode/instances":
                    state["last_create_payload"] = body
                    inst_id = state["next_id"]
                    state["next_id"] += 1
                    inst = {
                        "id": inst_id,
                        "label": body["label"],
                        "status": "provisioning",
                        "region": body["region"],
                        "type": body["type"],
                        "image": body["image"],
                        "ipv4": ["203.0.113.10"],
                        "ipv6": "2001:db8::1/128",
                        "tags": body.get("tags", []),
                    }
                    state["instances"][inst_id] = inst
                    self._send(200, inst)
                    return
                self._send(404, {"errors": [{"reason": "not found"}]})

            def do_DELETE(self) -> None:
                inst_id = int(self.path.rsplit("/", 1)[1])
                state["instances"].pop(inst_id, None)
                self._send(200, {})

        with _MockServer(Handler) as srv:
            client = LinodeProvider("test-linode-token", base_url=srv.base_url)
            inst = client.create_instance(
                label="bench-madmail",
                region="eu-central",
                instance_type="g6-dedicated-2",
                image="linode/debian12",
                vlan_label="madbench-vlan",
                vlan_ipam="10.100.0.1/16",
                tags=["madbench"],
            )
            self.assertEqual(inst.id, 100)
            self.assertEqual(inst.primary_ipv4, "203.0.113.10")
            self.assertEqual(
                state["last_create_payload"]["interfaces"],
                [
                    {"purpose": "public"},
                    {"purpose": "vlan", "label": "madbench-vlan", "ipam_address": "10.100.0.1/16"},
                ],
            )

            running = client.wait_until_running(inst.id, timeout=5.0, poll_interval=0.05)
            self.assertEqual(running.status, "running")

            # First list_instances hits 429 and retries cleanly
            listed = client.list_instances()
            self.assertEqual(len(listed), 1)
            self.assertEqual(state["list_calls"], 2)

            client.delete_instance(inst.id)
            self.assertEqual(len(client.list_instances()), 0)

    def test_generate_root_password_complexity(self) -> None:
        pw = generate_root_password(24)
        self.assertEqual(len(pw), 24)
        self.assertTrue(any(c.islower() for c in pw))
        self.assertTrue(any(c.isupper() for c in pw))
        self.assertTrue(any(c.isdigit() for c in pw))


class TestCloudflareProvider(unittest.TestCase):
    def test_cloudflare_upsert_and_mail_dns(self) -> None:
        records: dict[str, dict[str, Any]] = {}
        next_id = [1]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                assert self.headers.get("Authorization") == "Bearer test-cf-token"
                parsed = urlparse(self.path)
                if parsed.path == "/zones/zone-1/dns_records":
                    qs = parse_qs(parsed.query)
                    rtype = qs.get("type", [""])[0]
                    name = qs.get("name", [""])[0]
                    matched = [
                        r
                        for r in records.values()
                        if (not rtype or r["type"] == rtype) and (not name or r["name"] == name)
                    ]
                    self._send(200, {"success": True, "result": matched, "result_info": {"total_pages": 1}})
                    return
                if parsed.path == "/zones/bad-zone/dns_records":
                    self._send(200, {"success": False, "errors": [{"code": 7003, "message": "Invalid zone"}]})
                    return
                self._send(404, {"success": False, "errors": [{"code": 404, "message": "Not found"}]})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                rec_id = f"rec-{next_id[0]}"
                next_id[0] += 1
                rec = {"id": rec_id, **body}
                records[rec_id] = rec
                self._send(200, {"success": True, "result": rec})

            def do_PUT(self) -> None:
                rec_id = self.path.rsplit("/", 1)[1]
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                rec = {"id": rec_id, **body}
                records[rec_id] = rec
                self._send(200, {"success": True, "result": rec})

            def do_DELETE(self) -> None:
                rec_id = self.path.rsplit("/", 1)[1]
                records.pop(rec_id, None)
                self._send(200, {"success": True, "result": {"id": rec_id}})

        with _MockServer(Handler) as srv:
            cf = CloudflareProvider(api_token="test-cf-token", base_url=srv.base_url)
            created = cf.ensure_mail_dns(
                zone_id="zone-1",
                fqdn="m1.example.test",
                ipv4="203.0.113.10",
                include_mta_sts=True,
                dkim_txt="v=DKIM1; k=rsa; p=TEST",
            )
            self.assertEqual(len(created), 7)
            self.assertTrue(all(not r.proxied for r in created))

            # Idempotent re-sync updates existing records instead of duplicating
            updated = cf.ensure_mail_dns(
                zone_id="zone-1",
                fqdn="m1.example.test",
                ipv4="203.0.113.20",
                include_mta_sts=True,
                dkim_txt="v=DKIM1; k=rsa; p=TEST",
            )
            self.assertEqual(len(updated), 7)
            self.assertEqual(len(records), 7)
            a_rec = [r for r in updated if r.record_type == "A"][0]
            self.assertEqual(a_rec.content, "203.0.113.20")

            with self.assertRaises(CloudflareError):
                cf.list_dns_records("bad-zone")


if __name__ == "__main__":
    unittest.main()
