from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from .settings import Settings, bundled_path
from .updater import CLOUDFLARED, BinaryUpdater, UpdateError, hidden_subprocess_kwargs

LOGGER = logging.getLogger(__name__)

QUICK_TUNNEL_URL = re.compile(r"https://[A-Za-z0-9-]+\.trycloudflare\.com")
QUICK_TUNNEL_RATE_LIMIT = re.compile(
    r"status 429|Tunnelstore request failed", re.IGNORECASE)
TUNNEL_START_TIMEOUT_SECONDS = 30
TUNNEL_STABLE_TIMEOUT_SECONDS = 60
TUNNEL_START_HEALTH_CHECKS_SECONDS = (30, 45, 60)
HEALTH_CHECK_INTERVALS_SECONDS = (300, 600, 1200)
HEALTH_CHECK_TIMEOUT_SECONDS = 10
HEALTH_FAILURES_BEFORE_RESTART = 1
RESTART_BACKOFF_SECONDS = 30
RESTART_BACKOFF_MAX_SECONDS = 150


class CloudflareQuickTunnel:
    """Run `cloudflared tunnel --url ...` and expose its public URL to WebSub."""

    def __init__(self, settings: Settings, updater: BinaryUpdater,
                 event: Callable[[str, str], None] | None = None,
                 on_recovered: Callable[[], None] | None = None,
                 local_port: Callable[[], int] | None = None):
        self.settings = settings
        self.updater = updater
        self.event = event or (lambda _level, _message: None)
        self.on_recovered = on_recovered or (lambda: None)
        # WebSub may listen on a random port, so ask it for the bound port.
        self.local_port = local_port or (lambda: int(self.settings.webhook_port))
        self.process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._monitor: threading.Thread | None = None
        self._stopping = threading.Event()
        self._url_ready = threading.Event()
        self._lines: list[str] = []
        self._control_lock = threading.Lock()
        self._generation = 0
        self._state = "stopped"
        # Tunable for tests; production keeps the module defaults.
        self.stability_timeout = TUNNEL_STABLE_TIMEOUT_SECONDS
        self.start_health_checks = TUNNEL_START_HEALTH_CHECKS_SECONDS
        self.health_intervals = HEALTH_CHECK_INTERVALS_SECONDS
        self.health_timeout = HEALTH_CHECK_TIMEOUT_SECONDS
        self.health_failures_before_restart = HEALTH_FAILURES_BEFORE_RESTART
        self.restart_backoff = RESTART_BACKOFF_SECONDS
        self.restart_backoff_max = RESTART_BACKOFF_MAX_SECONDS

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def status_text(self) -> str:
        """Short status for the main-window status bar."""
        if not self.settings.cloudflare_quick_tunnel:
            domain = self.settings.websub_public_domain
            return f"Kênh nhận thông báo: {domain}" if domain else \
                "Kênh nhận thông báo: chưa cấu hình domain"
        url = (self.settings.quick_tunnel_url or "").strip()
        if self._state == "retrying":
            return "Cloudflare quick tunnel: mất kết nối, đang tạo lại kết nối…"
        if url:
            suffix = "" if self._state == "online" else " (đang kiểm tra)"
            return f"Cloudflare quick tunnel: {url}{suffix}"
        return "Cloudflare quick tunnel: chưa kết nối (bấm Bắt đầu)"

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
        self._state = "starting"
        self._stopping.clear()
        self._url_ready.clear()
        self._lines.clear()
        with self._control_lock:
            self._generation += 1
            generation = self._generation
            self._launch(can_update)
        failure = self._wait_for_url(TUNNEL_START_TIMEOUT_SECONDS)
        if failure:
            tail = " | ".join(self._lines[-5:])
            self._stop_process()
            self._state = "stopped"
            if failure.startswith("rate_limit:"):
                raise RuntimeError(
                    self._rate_limit_message(failure.split(":", 1)[1]))
            raise RuntimeError(
                f"Cloudflare quick tunnel không trả URL sau "
                f"{TUNNEL_START_TIMEOUT_SECONDS} giây: {tail or 'không có log'}")
        self._state = "starting"
        self.event(
            "info",
            f"Cloudflare quick tunnel: đã có URL {self.settings.quick_tunnel_url}, "
            "đang chờ health check ổn định…")
        if not self.wait_until_stable():
            tail = " | ".join(self._lines[-5:])
            self._stop_process()
            self._state = "stopped"
            raise RuntimeError(
                f"Cloudflare quick tunnel chưa ổn định sau "
                f"{self.stability_timeout:g} giây (URL chưa truy cập được). "
                f"Kiểm tra mạng/Cloudflare rồi bấm Bắt đầu lại. "
                f"Log cuối: {tail or 'không có log'}")
        self._state = "online"
        self.event(
            "info",
            f"Cloudflare quick tunnel: WebSub dùng {self.settings.quick_tunnel_url}")
        self._monitor = threading.Thread(
            target=self._monitor_loop, args=(generation,),
            name="cloudflare-tunnel-monitor", daemon=True)
        self._monitor.start()
        return self.settings.quick_tunnel_url

    def _launch(self, can_update: Callable[[], bool] | None = None) -> None:
        self.settings.quick_tunnel_url = ""
        self._url_ready.clear()
        binary = self.ensure_binary(can_update)
        host = (self.settings.webhook_host or "127.0.0.1").strip()
        if host in {"0.0.0.0", "::", "[::]"}:
            host = "127.0.0.1"
        local_url = f"http://{host}:{int(self.local_port())}"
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

    def stop(self) -> None:
        self._stopping.set()
        with self._control_lock:
            self._generation += 1
            self._stop_process()
        self._state = "stopped"
        monitor = self._monitor
        self._monitor = None
        if monitor and monitor is not threading.current_thread():
            monitor.join(10)
        self._url_ready.clear()

    def _stop_process(self) -> None:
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

    def wait_until_stable(self, timeout: float | None = None) -> bool:
        """Health-check the public URL at 30s, 45s and 60s after start."""
        timeout = self.stability_timeout if timeout is None else timeout
        if timeout <= 0:
            return True
        started = time.monotonic()
        checks = sorted(
            delay for delay in self.start_health_checks if 0 < delay <= timeout)
        if not checks:
            checks = [timeout]
        for delay in checks:
            wait = started + delay - time.monotonic()
            if wait > 0 and self._stopping.wait(wait):
                return False
            if self._stopping.is_set() or not self.running:
                return False
            if self._healthy():
                return True
        return False

    def _health_delay(self, index: int) -> float:
        intervals = self.health_intervals or HEALTH_CHECK_INTERVALS_SECONDS
        return float(intervals[max(0, min(index, len(intervals) - 1))])

    def _next_backoff(self, current: float) -> float:
        return min(
            max(current * 2, self.restart_backoff), self.restart_backoff_max)

    def _monitor_loop(self, generation: int) -> None:
        """Health check the public URL and recreate the tunnel when it fails."""
        failures = 0
        backoff = self.restart_backoff
        interval_index = 0
        while not self._stopping.is_set() and generation == self._generation:
            if self._stopping.wait(self._health_delay(interval_index)):
                return
            if generation != self._generation:
                return
            if self._healthy():
                if failures:
                    self.event(
                        "info", "Cloudflare quick tunnel: health check đã ổn định lại")
                failures = 0
                backoff = self.restart_backoff
                interval_index += 1
                continue
            if self.running:
                failures += 1
                self.event(
                    "warning",
                    f"Cloudflare quick tunnel: health check thất bại "
                    f"({failures}/{self.health_failures_before_restart})")
                if failures < self.health_failures_before_restart:
                    continue
            failures = 0
            self._state = "retrying"
            while not self._stopping.is_set() and generation == self._generation:
                self.event(
                    "warning",
                    "Cloudflare quick tunnel: mất kết nối, đang tạo lại kết nối…")
                result = self._recreate(generation)
                if result == "ok":
                    self._state = "online"
                    self.event(
                        "info",
                        "Cloudflare quick tunnel: đã tạo lại kết nối với URL mới "
                        f"{self.settings.quick_tunnel_url}")
                    backoff = self.restart_backoff
                    interval_index = 0
                    try:
                        self.on_recovered()
                    except Exception:
                        LOGGER.exception("Tunnel recovered callback failed")
                    break
                delay = backoff
                backoff = self._next_backoff(backoff)
                self.event(
                    "error",
                    f"Cloudflare quick tunnel: tạo lại kết nối thất bại; "
                    f"thử lại sau {delay:g} giây")
                if self._stopping.wait(delay):
                    return

    def _healthy(self) -> bool:
        if not self.running:
            return False
        url = (self.settings.quick_tunnel_url or "").strip()
        if not url:
            return False
        return self._health_ok(url.rstrip("/") + "/health", self.health_timeout)

    @staticmethod
    def _health_ok(url: str, timeout: float) -> bool:
        # Bypass system proxies: the health check must test the tunnel itself.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=timeout) as response:
                return 200 <= response.status < 300
        except Exception:
            return False

    def _wait_for_url(self, timeout: float) -> str:
        """Wait for the tunnel URL; return "" on success or a failure reason."""
        deadline = time.monotonic() + timeout
        while not self._url_ready.is_set():
            if self._stopping.is_set():
                return "stopped"
            limited = self._rate_limit_error()
            if limited:
                return f"rate_limit:{limited}"
            if not self.running:
                # Let the output reader flush the last lines before deciding.
                self._url_ready.wait(0.2)
                limited = self._rate_limit_error()
                return f"rate_limit:{limited}" if limited else "dead"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            self._url_ready.wait(min(0.5, remaining))
        return ""

    def _rate_limit_error(self) -> str:
        for line in reversed(self._lines[-10:]):
            if QUICK_TUNNEL_RATE_LIMIT.search(line):
                return line
        return ""

    @staticmethod
    def _rate_limit_message(detail: str) -> str:
        detail = detail.strip()[-300:]
        return (
            "Cloudflare đang giới hạn tạo quick tunnel (HTTP 429 Tunnelstore "
            "request failed). Đợi khoảng 5–15 phút rồi bấm Bắt đầu lại, hoặc "
            "dùng domain/Cloudflare Tunnel cố định thay cho quick tunnel."
            + (f" Chi tiết: {detail}" if detail else ""))

    def _recreate(self, generation: int) -> str:
        with self._control_lock:
            if self._stopping.is_set() or generation != self._generation:
                return ""
            self._stop_process()
            try:
                self._launch()
            except Exception as exc:
                self.event(
                    "error",
                    f"Cloudflare quick tunnel: không chạy lại được cloudflared: {exc}")
                return ""
        failure = self._wait_for_url(TUNNEL_START_TIMEOUT_SECONDS)
        if self._stopping.is_set() or generation != self._generation:
            self._stop_process()
            return ""
        if failure.startswith("rate_limit:"):
            self.event(
                "error", self._rate_limit_message(failure.split(":", 1)[1]))
            self._stop_process()
            return "rate_limit"
        if failure:
            tail = " | ".join(self._lines[-5:])
            self.event(
                "error",
                f"Cloudflare quick tunnel: không trả URL sau "
                f"{TUNNEL_START_TIMEOUT_SECONDS} giây: {tail or 'không có log'}")
            self._stop_process()
            return ""
        return "ok"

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
            "warning",
            "Cloudflare quick tunnel: tiến trình cloudflared đã dừng ngoài ý muốn; "
            "đang tự tạo lại kết nối.")
