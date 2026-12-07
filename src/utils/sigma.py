"""Pure-Python Sigma CLI downloader (with SHA-256 verification), WebXDC packager, and notifier."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib import request as urlrequest
import zipfile

from src.utils.webxdc import WEBXDC_ICON_SVG

SIGMA_RELEASES_API = "https://api.github.com/repos/omidz4t/sigma/releases"
SIGMA_ASSET_NAME = "sigma-linux-x86_64"
SIGMA_SHA256_ASSET_NAME = "sigma-linux-x86_64.sha256"


def resolve_latest_sigma_urls(
    api_url: str = SIGMA_RELEASES_API,
    timeout: float = 30.0,
) -> tuple[str, str]:
    """Query GitHub Releases for the latest Sigma release containing linux-x86_64 + sha256."""
    req = urlrequest.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "madbench/0.1"},
    )
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        releases = json.loads(resp.read().decode("utf-8"))
    for rel in releases:
        assets = {a.get("name"): a.get("browser_download_url") for a in (rel.get("assets") or [])}
        bin_url = assets.get(SIGMA_ASSET_NAME)
        sha_url = assets.get(SIGMA_SHA256_ASSET_NAME)
        if bin_url and sha_url:
            return str(bin_url), str(sha_url)
    raise RuntimeError(
        f"No Sigma release found with both {SIGMA_ASSET_NAME} and {SIGMA_SHA256_ASSET_NAME}"
    )


@dataclass(frozen=True)
class SigmaDownloadResult:
    binary_path: str
    sha256: str
    verified: bool
    downloaded: bool


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_to(url: str, dest: Path, timeout: float = 120.0) -> None:
    req = urlrequest.Request(url, headers={"User-Agent": "madbench/0.1"})
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urlrequest.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)


def download_and_verify_sigma(
    dest_path: str | Path,
    *,
    download_url: str = "",
    checksum_url: str = "",
    force: bool = False,
    timeout: float = 120.0,
) -> SigmaDownloadResult:
    """Download the latest Sigma binary from GitHub and verify its SHA-256 checksum."""
    dest = Path(dest_path).resolve()
    if dest.is_file() and not force:
        return SigmaDownloadResult(
            binary_path=str(dest),
            sha256=_sha256_file(dest),
            verified=True,
            downloaded=False,
        )

    if not download_url or not checksum_url:
        download_url, checksum_url = resolve_latest_sigma_urls()

    tmp_bin = dest.with_suffix(".download")
    tmp_sha = dest.with_suffix(".sha256")
    try:
        _download_to(checksum_url, tmp_sha, timeout=30.0)
        sha_line = tmp_sha.read_text(encoding="utf-8").strip()
        expected = sha_line.split()[0].lower() if sha_line else ""
        if len(expected) != 64:
            raise ValueError(f"Invalid SHA-256 checksum payload from {checksum_url}: {sha_line!r}")

        _download_to(download_url, tmp_bin, timeout=timeout)
        actual = _sha256_file(tmp_bin).lower()
        if actual != expected:
            raise ValueError(
                f"Sigma SHA-256 mismatch! expected={expected} actual={actual}"
            )

        os.chmod(tmp_bin, 0o755)
        tmp_bin.replace(dest)
        return SigmaDownloadResult(
            binary_path=str(dest),
            sha256=actual,
            verified=True,
            downloaded=True,
        )
    finally:
        for p in (tmp_bin, tmp_sha):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


def build_webxdc_report(
    report_html_path: str | Path,
    output_xdc_path: str | Path,
    *,
    app_name: str = "madbench Report",
    description: str = "Madmail vs Chatmail interactive benchmark scorecard & charts",
) -> Path:
    """Package a standalone HTML report + custom SVG icon into a valid WebXDC (.xdc) archive."""
    html_src = Path(report_html_path)
    if not html_src.is_file():
        raise FileNotFoundError(f"HTML report not found: {html_src}")

    out = Path(output_xdc_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = f'name = "{app_name}"\ndescription = "{description}"\n'
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.toml", manifest)
        zf.writestr("icon.svg", WEBXDC_ICON_SVG)
        zf.write(html_src, arcname="index.html")
    return out


def ensure_sigma_account(
    sigma_bin: str | Path,
    data_path: str | Path,
    *,
    display_name: str = "madbench",
    timeout: float = 120.0,
) -> None:
    """Initialize the Sigma bot account under data_path if it does not exist yet."""
    bin_path = Path(sigma_bin)
    data_dir = Path(data_path)
    data_dir.mkdir(parents=True, exist_ok=True)
    status = subprocess.run(
        [str(bin_path), "--data-path", str(data_dir), "status", "--json"],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if status.returncode == 0:
        return
    init_proc = subprocess.run(
        [str(bin_path), "--data-path", str(data_dir), "init", "--name", display_name, "--json"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RuntimeError(
            f"sigma init failed (exit {init_proc.returncode}): {(init_proc.stderr or init_proc.stdout).strip()[:400]}"
        )


def send_sigma_notification(
    *,
    sigma_bin: str | Path,
    data_path: str | Path,
    target: str,
    text: str,
    is_chat: bool = False,
    send_webxdc: bool = False,
    report_html_path: str | Path | None = None,
    xdc_output_path: str | Path | None = None,
    timeout: float = 120.0,
) -> dict[str, object]:
    """Send a benchmark summary message (and optional WebXDC report) via Sigma CLI."""
    bin_path = Path(sigma_bin)
    if not bin_path.is_file():
        raise FileNotFoundError(f"Sigma binary not found at {bin_path}; run `madbench init` first")
    target = target.strip()
    if not target:
        raise ValueError("SIGMA_TARGET is required when Sigma notifications are enabled")

    ensure_sigma_account(bin_path, data_path, timeout=timeout)

    base = [str(bin_path), "--data-path", str(data_path), "--json"]
    is_invite = target.startswith("https://i.delta.chat/") or target.startswith("OPENPGP4FPR:")
    is_group_invite = is_invite and ("&g=" in target or "#g=" in target)

    effective_target = target
    effective_is_chat = is_chat and not is_invite

    if is_group_invite:
        join_proc = subprocess.run(
            [*base, "join-group", target, "--timeout", str(int(timeout))],
            capture_output=True,
            text=True,
            timeout=timeout + 15.0,
            check=False,
        )
        if join_proc.returncode == 0:
            for line in join_proc.stdout.splitlines():
                try:
                    obj = json.loads(line)
                    if obj.get("chat_id"):
                        effective_target = str(obj["chat_id"])
                        effective_is_chat = True
                        break
                except Exception:
                    pass
    elif is_invite:
        # Reuse existing 'madbench-target' contact if already joined; otherwise join once with alias
        alias = "madbench-target"
        contacts_proc = subprocess.run(
            [*base, "contacts"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        already_has_contact = False
        if contacts_proc.returncode == 0:
            for line in contacts_proc.stdout.splitlines():
                try:
                    obj = json.loads(line)
                    cid = obj.get("id") or obj.get("contact_id")
                    if cid and int(cid) >= 10:
                        effective_target = str(cid)
                        effective_is_chat = False
                        already_has_contact = True
                        break
                except Exception:
                    pass
        if not already_has_contact:
            join_proc = subprocess.run(
                [*base, "create-contact", target, "--alias", alias, "--timeout", str(int(timeout))],
                capture_output=True,
                text=True,
                timeout=timeout + 15.0,
                check=False,
            )
            if join_proc.returncode == 0:
                for line in join_proc.stdout.splitlines():
                    try:
                        obj = json.loads(line)
                        if obj.get("contact_id"):
                            effective_target = str(obj["contact_id"])
                            effective_is_chat = False
                            break
                    except Exception:
                        pass

    msg_cmd = [*base, "send-message", effective_target, text, "--timeout", str(int(timeout))]
    if effective_is_chat:
        msg_cmd.append("--chat")

    proc = subprocess.run(msg_cmd, capture_output=True, text=True, timeout=timeout + 15.0, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"sigma send-message failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}"
        )

    result: dict[str, object] = {
        "message_sent": True,
        "webxdc_sent": False,
        "xdc_path": "",
    }

    if send_webxdc and report_html_path is not None:
        html_p = Path(report_html_path)
        xdc_p = Path(xdc_output_path) if xdc_output_path else html_p.with_suffix(".xdc")
        build_webxdc_report(html_p, xdc_p)
        xdc_cmd = [
            *base,
            "send-webxdc",
            effective_target,
            str(xdc_p),
            "--caption",
            "madbench benchmark report",
            "--timeout",
            str(int(timeout)),
        ]
        if effective_is_chat:
            xdc_cmd.append("--chat")
        xproc = subprocess.run(xdc_cmd, capture_output=True, text=True, timeout=timeout + 15.0, check=False)
        if xproc.returncode != 0:
            raise RuntimeError(
                f"sigma send-webxdc failed (exit {xproc.returncode}): {(xproc.stderr or xproc.stdout).strip()[:400]}"
            )
        result["webxdc_sent"] = True
        result["xdc_path"] = str(xdc_p)

    return result
