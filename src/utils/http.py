"""Pure-Python JSON HTTP client built on urllib.request with 429 retry support."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest


class HttpError(RuntimeError):
    """Raised when an HTTP API returns a non-2xx status or transport failure."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class JsonHttpClient:
    """Minimal stdlib JSON REST client with Bearer/custom headers and backoff retries."""

    def __init__(
        self,
        base_url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.max_retries = max(1, max_retries)

    def request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        url = self.base_url + (path if path.startswith("/") else "/" + path)
        data: bytes | None = None
        req_headers = {"Accept": "application/json", "User-Agent": "madbench/0.1"}
        req_headers.update(self.headers)
        if extra_headers:
            req_headers.update(extra_headers)
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            req = urlrequest.Request(url, data=data, headers=req_headers, method=method.upper())
            try:
                with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
                    raw = resp.read().decode("utf-8", errors="replace")
                    if not raw.strip():
                        return status, None
                    return status, json.loads(raw)
            except urlerror.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                exc.close()
                retryable = exc.code == 429 or 500 <= exc.code < 600
                last_err = HttpError(exc.code, f"HTTP {exc.code} {method} {path}: {raw[:240]}", raw)
                if retryable and attempt < self.max_retries:
                    time.sleep(0.4 * attempt)
                    continue
                raise last_err from exc
            except urlerror.URLError as exc:
                last_err = HttpError(0, f"Network error {method} {path}: {exc.reason}")
                if attempt < self.max_retries:
                    time.sleep(0.4 * attempt)
                    continue
                raise last_err from exc
            except json.JSONDecodeError as exc:
                raise HttpError(0, f"Invalid JSON from {method} {path}: {exc}") from exc

        assert last_err is not None
        raise last_err
