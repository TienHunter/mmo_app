from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

LOGGER = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
GITHUB_DOWNLOAD_HOST = "github.com"
USER_AGENT = "MMOApp/1.0"


@dataclass(frozen=True)
class BinaryTarget:
    name: str
    repo: str
    asset: str
    filename: str
    checksum_asset: str = ""


YT_DLP = BinaryTarget(
    "yt-dlp", "yt-dlp/yt-dlp", "yt-dlp.exe", "yt-dlp.exe", "SHA2-256SUMS")
CLOUDFLARED = BinaryTarget(
    "cloudflared", "cloudflare/cloudflared",
    "cloudflared-windows-amd64.exe", "cloudflared.exe")
ALLOWED_TARGETS = {target.repo: target for target in (YT_DLP, CLOUDFLARED)}


class UpdateError(RuntimeError):
    pass


class UpdateDeferred(UpdateError):
    """Update skipped because a job or the running binary is busy."""


class HttpSource(Protocol):
    def get_json(self, url: str) -> dict: ...
    def get_bytes(self, url: str) -> bytes: ...


class UrllibHttp:
    def __init__(self, timeout: int = 60):
        self.timeout = timeout

    def _open(self, url: str):
        request = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT})
        return urllib.request.urlopen(request, timeout=self.timeout)

    def get_json(self, url: str) -> dict:
        with self._open(url) as response:
            return json.loads(response.read().decode("utf-8"))

    def get_bytes(self, url: str) -> bytes:
        with self._open(url) as response:
            return response.read()


def hidden_subprocess_kwargs() -> dict:
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return {
        "startupinfo": startupinfo,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }


def parse_sha256sums(text: str, asset_name: str) -> str:
    for line in (text or "").splitlines():
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(\S+)$", line.strip())
        if match and match.group(2) == asset_name:
            return match.group(1).lower()
    return ""


def _version_tuple(value: str) -> tuple[int, ...]:
    numbers = re.findall(r"\d+", value or "")[:4]
    return tuple(int(number) for number in numbers) or (0,)


class BinaryUpdater:
    """Downloads official yt-dlp/cloudflared binaries from GitHub releases.

    Each file is written to a temporary path, checked against the release
    SHA-256, then swapped in atomically. A failed download or hash leaves the
    existing binary untouched.
    """

    def __init__(
        self,
        data_dir: Path,
        http: HttpSource | None = None,
        verify: Callable[[Path], str] | None = None,
        verify_signature: Callable[[Path], None] | None = None,
        today: Callable[[], str] | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.bin_dir = self.data_dir / "bin"
        self.state_path = self.bin_dir / "binaries.json"
        self.http = http or UrllibHttp()
        self.verify = verify or self._verify_version
        self.verify_signature = verify_signature or self._verify_authenticode
        self.today = today or (
            lambda: datetime.now(timezone.utc).date().isoformat())

    def binary_path(self, target: BinaryTarget) -> Path:
        return self.bin_dir / target.filename

    def should_check_today(self) -> bool:
        return self._load_state().get("last_checked") != self.today()

    def mark_checked(self) -> None:
        state = self._load_state()
        state["last_checked"] = self.today()
        self._save_state(state)

    def ensure(self, target: BinaryTarget,
               can_update: Callable[[], bool] | None = None) -> Path:
        destination = self.binary_path(target)
        if destination.is_file():
            return destination
        if target.name == CLOUDFLARED.name:
            # shortcut: quick tunnel needs cloudflared before the GitHub API
            # quota matters; verify Authenticode instead of the API digest.
            self._download_latest_direct(target, can_update=can_update)
        else:
            self.update(target, can_update=can_update)
        if not destination.is_file():
            raise UpdateError(
                f"{target.name}: không tải được binary về {destination}")
        return destination

    def _download_latest_direct(
            self, target: BinaryTarget,
            can_update: Callable[[], bool] | None = None) -> str:
        can = can_update or (lambda: True)
        if not can():
            raise UpdateDeferred(
                f"{target.name}: có job đang chạy nên chưa tải binary")
        url = (
            f"https://github.com/{target.repo}/releases/latest/download/"
            f"{target.asset}")
        parsed = urllib.parse.urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname != GITHUB_DOWNLOAD_HOST
                or not parsed.path.startswith(
                    f"/{target.repo}/releases/latest/download/")):
            raise UpdateError(
                f"{target.name}: URL tải trực tiếp không hợp lệ: {url}")
        data = self.http.get_bytes(url)
        if len(data) < 1_000_000:
            raise UpdateError(
                f"{target.name}: file tải về quá nhỏ ({len(data)} bytes)")
        destination = self.binary_path(target)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_bytes(data)
        destination_existed = destination.exists()
        try:
            if target.name == CLOUDFLARED.name:
                self.verify_signature(temporary)
            if not can():
                raise UpdateDeferred(
                    f"{target.name}: có job đang chạy nên chưa thay binary")
            os.replace(temporary, destination)
            version = self.verify(destination)
        except Exception as exc:
            try:
                if not destination_existed and destination.exists():
                    destination.unlink()
            except OSError:
                LOGGER.exception("Could not remove partial %s", target.name)
            temporary.unlink(missing_ok=True)
            if isinstance(exc, UpdateDeferred):
                raise
            raise UpdateError(
                f"{target.name}: không cài được binary tải trực tiếp: {exc}"
            ) from exc
        tag_match = re.search(r"\d{4}\.\d+\.\d+", version or "")
        tag = tag_match.group(0) if tag_match else (version or "unknown")
        state = self._load_state()
        state.setdefault("targets", {})[target.name] = {
            "tag": tag,
            "sha256": hashlib.sha256(data).hexdigest(),
            "installed_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_state(state)
        return f"{target.name}: đã tải {tag}"

    def available_version(self, target: BinaryTarget) -> str | None:
        """Return the latest release tag when it differs from the installed one."""
        if target.repo not in ALLOWED_TARGETS:
            raise UpdateError(f"Repo không được phép kiểm tra: {target.repo}")
        release = self.http.get_json(GITHUB_API.format(repo=target.repo))
        tag = str(release.get("tag_name") or "").strip()
        if not tag:
            raise UpdateError(f"{target.name}: GitHub release thiếu tag_name")
        state = self._load_state()
        entry = (state.get("targets") or {}).get(target.name) or {}
        installed_tag = str(entry.get("tag") or "")
        destination = self.binary_path(target)
        if installed_tag == tag and destination.is_file():
            return None
        if installed_tag and _version_tuple(tag) < _version_tuple(installed_tag):
            return None
        return tag

    def installed_tag(self, target: BinaryTarget) -> str:
        state = self._load_state()
        entry = (state.get("targets") or {}).get(target.name) or {}
        tag = str(entry.get("tag") or "")
        destination = self.binary_path(target)
        if tag and destination.is_file():
            return tag
        if not destination.is_file():
            return ""
        try:
            output = self.verify(destination)
        except Exception:
            return ""
        match = re.search(r"\d{4}\.\d+\.\d+", output or "")
        return match.group(0) if match else (output or "")

    def version_info(self, target: BinaryTarget) -> dict:
        """Compare the managed binary with the latest GitHub release."""
        if target.repo not in ALLOWED_TARGETS:
            raise UpdateError(f"Repo không được phép kiểm tra: {target.repo}")
        release = self.http.get_json(GITHUB_API.format(repo=target.repo))
        latest = str(release.get("tag_name") or "").strip()
        if not latest:
            raise UpdateError(f"{target.name}: GitHub release thiếu tag_name")
        installed = self.installed_tag(target)
        update_available = bool(
            not installed
            or _version_tuple(latest) > _version_tuple(installed))
        return {
            "installed": installed,
            "latest": latest,
            "update_available": update_available,
        }

    def update(self, target: BinaryTarget,
               can_update: Callable[[], bool] | None = None,
               force: bool = False) -> str:
        if target.repo not in ALLOWED_TARGETS:
            raise UpdateError(f"Repo không được phép cập nhật: {target.repo}")
        can = can_update or (lambda: True)
        release = self.http.get_json(GITHUB_API.format(repo=target.repo))
        tag = str(release.get("tag_name") or "").strip()
        if not tag:
            raise UpdateError(f"{target.name}: GitHub release thiếu tag_name")
        assets = {
            str(asset.get("name") or ""): asset
            for asset in release.get("assets") or []
            if isinstance(asset, dict)
        }
        asset = assets.get(target.asset)
        if not asset:
            raise UpdateError(
                f"{target.name}: không thấy asset {target.asset} trong release {tag}")

        destination = self.binary_path(target)
        state = self._load_state()
        entry = (state.get("targets") or {}).get(target.name) or {}
        installed_tag = str(entry.get("tag") or "")
        if installed_tag == tag and destination.is_file() and not force:
            return f"{target.name}: đang là bản {tag}"
        if installed_tag and _version_tuple(tag) < _version_tuple(installed_tag):
            return (
                f"{target.name}: bỏ qua {tag} vì đang có bản mới hơn "
                f"{installed_tag}")
        if not can():
            raise UpdateDeferred(
                f"{target.name}: có job đang chạy nên chưa cập nhật")

        expected = self._expected_sha256(target, asset, assets)
        download_url = str(asset.get("browser_download_url") or "")
        self._check_download_url(download_url, target)
        data = self.http.get_bytes(download_url)
        actual = hashlib.sha256(data).hexdigest()
        if actual.lower() != expected.lower():
            raise UpdateError(
                f"{target.name}: SHA-256 không khớp (mong đợi {expected}, "
                f"nhận {actual}); giữ bản cũ")
        if not can():
            raise UpdateDeferred(
                f"{target.name}: có job đang chạy nên chưa thay binary")

        self.bin_dir.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        backup = destination.with_name(destination.name + ".bak")
        temporary.write_bytes(data)
        destination_existed = destination.exists()
        try:
            if backup.exists():
                backup.unlink()
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise UpdateError(
                f"{target.name}: không xóa được backup cũ {backup}: {exc}"
            ) from exc
        try:
            if destination_existed:
                os.replace(destination, backup)
            os.replace(temporary, destination)
            version = self.verify(destination)
        except Exception as exc:
            try:
                if backup.exists():
                    os.replace(backup, destination)
                elif not destination_existed and destination.exists():
                    destination.unlink()
            except OSError:
                LOGGER.exception("Could not restore previous %s", target.name)
            temporary.unlink(missing_ok=True)
            raise UpdateError(
                f"{target.name}: không thay được binary: {exc}") from exc
        try:
            backup.unlink(missing_ok=True)
        except OSError:
            LOGGER.warning("Could not remove backup %s", backup)

        state = self._load_state()
        targets = state.setdefault("targets", {})
        targets[target.name] = {
            "tag": tag,
            "sha256": actual.lower(),
            "installed_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save_state(state)
        detail = f" ({version})" if version else ""
        return f"{target.name}: đã cập nhật {tag}{detail}"

    def _expected_sha256(self, target: BinaryTarget, asset: dict,
                         assets: dict[str, dict]) -> str:
        if target.checksum_asset:
            sums_asset = assets.get(target.checksum_asset)
            if sums_asset:
                url = str(sums_asset.get("browser_download_url") or "")
                try:
                    self._check_download_url(url, target)
                    text = self.http.get_bytes(
                        url).decode("utf-8", errors="replace")
                    value = parse_sha256sums(text, target.asset)
                    if value:
                        return value
                    LOGGER.warning(
                        "%s: không thấy %s trong %s",
                        target.name, target.asset, target.checksum_asset)
                except Exception:
                    LOGGER.exception(
                        "%s: không đọc được %s, dùng digest GitHub",
                        target.name, target.checksum_asset)
        digest = str(asset.get("digest") or "")
        if digest.startswith("sha256:"):
            return digest[len("sha256:"):]
        raise UpdateError(
            f"{target.name}: release không có SHA-256 để xác minh")

    @staticmethod
    def _check_download_url(url: str, target: BinaryTarget) -> None:
        parsed = urllib.parse.urlparse(url)
        prefix = f"/{target.repo}/releases/download/"
        if (parsed.scheme != "https"
                or parsed.hostname != GITHUB_DOWNLOAD_HOST
                or not parsed.path.startswith(prefix)):
            raise UpdateError(
                f"{target.name}: URL tải không thuộc GitHub release hợp lệ: {url}")

    def _load_state(self) -> dict:
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    def _save_state(self, state: dict) -> None:
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.state_path)

    @staticmethod
    def _verify_authenticode(path: Path) -> None:
        if os.name != "nt":
            raise UpdateError("Chỉ kiểm tra Authenticode trên Windows")
        escaped = str(path).replace("'", "''")
        script = (
            "$s=Get-AuthenticodeSignature -LiteralPath '%s'; "
            "if ($s.Status -ne 'Valid') { exit 2 }; "
            "if ($s.SignerCertificate.Subject -notmatch 'Cloudflare') "
            "{ exit 3 }" % escaped)
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **hidden_subprocess_kwargs(),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise UpdateError(
                "cloudflared: chữ ký Authenticode không hợp lệ "
                f"(exit {result.returncode}): {detail[-300:]}")

    @staticmethod
    def _verify_version(path: Path) -> str:
        result = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            **hidden_subprocess_kwargs(),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise UpdateError(
                f"{path.name} --version lỗi (exit {result.returncode}): "
                f"{detail[-500:]}")
        lines = [line.strip() for line in (result.stdout or "").splitlines()
                 if line.strip()]
        return lines[0] if lines else ""
