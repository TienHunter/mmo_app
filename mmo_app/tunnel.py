from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

from .settings import Settings, bundled_path
from .updater import CLOUDFLARED, BinaryUpdater, UpdateError, hidden_subprocess_kwargs

LOGGER = logging.getLogger(__name__)

QUICK_TUNNEL_URL = re.compile(r"https://[A-Za-z0-9-]+\.trycloudflare\.com")
TUNNEL_START_TIMEOUT_SECONDS = 30


class CloudflareQuickTunnel:
    """Run `cloudflared tunnel --url ...` and expose its public URL to WebSub."""

    def __init__(self, settings: Settings, updater: BinaryUpdater,
                 event: Callable[[str, str], None] | None = None):
        self.settings = settings
        self.updater = updater
        self.event = event or (lambda _level, _message: None)
        self.process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._stopping = threading.Event()
        self._url_ready = threading.Event()
        self._lines: list[str] = []

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def binary_path(self) -> Path | None:
        for candidate in (
            self.updater.binary_path(CLOUDFLARED),
            bundled_path("tools", "cloudflared", "cloudflared.exe"),
        ):
            if candidate.is_file():
                return candidate
        found = shutil.which("cloudflared")
        return Path(found) if found else None

    def ensure_binary(
            self, can_update: Callable[[], bool] | None = None) -> Path:
        path = self.binary_path()
        if path:
            return path
        self.event(
            "info", "Cloudflare quick tunnel: chưa có cloudflared, đang tải từ GitHub")
        try:
            self.updater.ensure(CLOUDFLARED, can_update=can_update)
        except UpdateError as exc:
            raise RuntimeError(
                f"Không tải được cloudflared cho quick tunnel: {exc}") from exc
        path = self.binary_path()
        if not path:
            raise RuntimeError(
                "Không tìm thấy cloudflared.exe sau khi tải. Kiểm tra mạng rồi thử lại.")
        return path

    def start(self, can_update: Callable[[], bool] | None = None) -> str:
        self.stop()
        self.settings.quick_tunnel_url = ""
        self._stopping.clear()
        self._url_ready.clear()
        self._lines.clear()
        binary = self.ensure_binary(can_update)
        host = (self.settings.webhook_host or "127.0.0.1").strip()
        if host in {"0.0.0.0", "::", "[::]"}:
            host = "127.0.0.1"
        local_url = f"http://{host}:{int(self.settings.webhook_port)}"
        self.event(
            "info",
            f"Cloudflare quick tunnel: đang chạy {binary.name} cho {local_url}")
        self.process = subprocess.Popen(
            [str(binary), "tunnel", "--url", local_url, "--no-autoupdate"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **hidden_subprocess_kwargs(),
        )
        self._reader = threading.Thread(
            target=self._read_output, name="cloudflare-quick-tunnel", daemon=True)
        self._reader.start()
        if not self._url_ready.wait(TUNNEL_START_TIMEOUT_SECONDS):
            tail = " | ".join(self._lines[-5:])
            self.stop()
            raise RuntimeError(
                f"Cloudflare quick tunnel không trả URL sau "
                f"{TUNNEL_START_TIMEOUT_SECONDS} giây: {tail or 'không có log'}")
        self.event(
            "info",
            f"Cloudflare quick tunnel: WebSub dùng {self.settings.quick_tunnel_url}")
        return self.settings.quick_tunnel_url

    def stop(self) -> None:
        self._stopping.set()
        process = self.process
        self.process = None
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(2)
                except subprocess.TimeoutExpired:
                    pass
        self.settings.quick_tunnel_url = ""
        self._url_ready.clear()

    def _read_output(self) -> None:
        process = self.process
        if not process or not process.stdout:
            return
        for line in process.stdout:
            line = line.rstrip()
            if line:
                self._lines.append(line)
                del self._lines[:-40]
            match = QUICK_TUNNEL_URL.search(line)
            if (match and process is self.process
                    and not self.settings.quick_tunnel_url):
                self.settings.quick_tunnel_url = match.group(0)
                self._url_ready.set()
        if process is not self.process or self._stopping.is_set():
            return
        self.settings.quick_tunnel_url = ""
        self.event(
            "error",
            "Cloudflare quick tunnel đã dừng ngoài ý muốn; "
            "bấm Dừng rồi Bắt đầu để tạo URL mới.")
