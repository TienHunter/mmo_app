from __future__ import annotations

import logging
import os
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .database import Database
from .services import PipelineOrchestrator, UploadHandler, YouTubeService
from .settings import Settings
from .settings import bundled_path
from .telegram import TelegramService
from .tunnel import CloudflareQuickTunnel
from .updater import CLOUDFLARED, YT_DLP, BinaryUpdater, UpdateDeferred
from .websub import WebSubService
from .youtube_notifications import YouTubeNotificationWatcher

LOGGER = logging.getLogger(__name__)


class Application:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings.load()
        self.settings.ensure_dirs()
        runtime = bundled_path("tools", "runtime")
        if runtime.exists():
            os.environ["PATH"] = str(runtime) + os.pathsep + os.environ.get("PATH", "")
        configure_logging(self.settings)
        self.database = Database(self.settings.database_path)
        self.database.migrate()
        self.youtube = YouTubeService(self.database, self.settings)
        self.websub = WebSubService(self.database, self.settings, self.youtube)
        self.youtube_notifications = YouTubeNotificationWatcher(
            self.database, self.settings, self.youtube)
        self.pipeline = PipelineOrchestrator(self.database, self.settings)
        self.telegram = TelegramService(self.database, self.settings)
        self.updater = BinaryUpdater(Path(self.settings.data_dir))
        self.tunnel = CloudflareQuickTunnel(
            self.settings,
            self.updater,
            event=lambda level, message: self.database.event(
                None, level.upper(), message),
            on_recovered=self._on_tunnel_recovered,
            local_port=lambda: self.websub.port,
        )
        self.stop_event = threading.Event()
        self.websub_scheduler_thread: threading.Thread | None = None
        self.websub_subscribe_thread: threading.Thread | None = None
        self.binary_update_thread: threading.Thread | None = None
        self.pending_binary_updates: list[dict[str, str]] = []
        self._pending_updates_lock = threading.Lock()
        self._websub_thread_lock = threading.Lock()
        self.started = False

    def start(self) -> bool:
        was_running = self.is_running
        self._validate_channels_ready()
        self._prepare_binaries_before_start()
        # The local /health endpoint must be up before the tunnel health check.
        self.websub.start()
        try:
            if self.settings.cloudflare_quick_tunnel:
                self.tunnel.start()
            self._validate_ready_to_start()
        except Exception:
            self.websub.stop()
            if self.settings.cloudflare_quick_tunnel:
                self.tunnel.stop()
            raise
        self.started = True
        self.stop_event.clear()
        self.youtube_notifications.start()
        self.telegram.start()
        self.pipeline.start()
        if not self.websub_scheduler_thread or not self.websub_scheduler_thread.is_alive():
            self.websub_scheduler_thread = threading.Thread(
                target=self._websub_loop, name="websub-scheduler", daemon=True)
            self.websub_scheduler_thread.start()
        self._start_binary_update_thread()
        return not was_running

    def kill_running_jobs(self) -> tuple[int, int]:
        """Kill-job panic button: cancel running jobs and their subprocesses."""
        return self.pipeline.kill_running_jobs()

    def pause(self) -> None:
        self.started = False
        self.stop_event.set()
        self.websub.stop()
        self.youtube_notifications.stop()
        self.telegram.stop()
        self.pipeline.pause()
        UploadHandler.close_all_profiles(self.database, self.settings)
        self.tunnel.stop()
        if self.websub_scheduler_thread:
            self.websub_scheduler_thread.join(3)
        if self.websub_subscribe_thread:
            self.websub_subscribe_thread.join(3)
        if self.binary_update_thread:
            self.binary_update_thread.join(3)

    @property
    def is_running(self) -> bool:
        alive = getattr(self.pipeline, "is_alive", None)
        if alive is None:
            alive = bool(
                getattr(self.pipeline, "thread", None)
                and self.pipeline.thread.is_alive())
        elif callable(alive):
            alive = alive()
        return bool(
            self.started and alive
            and not self.pipeline.pause_event.is_set()
        )

    def shutdown(self) -> None:
        self.started = False
        self.stop_event.set()
        self.websub.stop()
        self.youtube_notifications.stop()
        self.telegram.stop()
        self.pipeline.stop()
        self.tunnel.stop()
        if self.websub_scheduler_thread:
            self.websub_scheduler_thread.join(3)
        if self.websub_subscribe_thread:
            self.websub_subscribe_thread.join(3)
        if self.binary_update_thread:
            self.binary_update_thread.join(3)

    def _websub_loop(self) -> None:
        next_renew = 0.0
        force = True
        while not self.stop_event.is_set():
            if time.monotonic() >= next_renew:
                try:
                    self.websub.renew_due(force=force)
                except Exception:
                    logging.getLogger(__name__).exception("WebSub renew failed")
                force = False
                next_renew = time.monotonic() + max(60, self.settings.websub_renew_interval_seconds)
            self.stop_event.wait(5)

    def restart_websub(self) -> None:
        if not self.started:
            return
        self.websub.stop()
        self.websub.start()
        self._start_websub_subscribe_thread(force=True)

    def _on_tunnel_recovered(self) -> None:
        """Quick tunnel changed URL: resubscribe WebSub to the new callback."""
        if self.started:
            self._start_websub_subscribe_thread(force=True)

    def refresh_youtube_notification_watch(self) -> None:
        """Apply the notification fast-path toggle without restarting the app."""
        if not self.started:
            return
        if self.settings.youtube_notification_watch:
            self.youtube_notifications.start()
        else:
            self.youtube_notifications.stop()

    def refresh_telegram(self) -> None:
        """Apply Telegram settings without restarting the app."""
        if self.started and self.telegram.configured:
            self.telegram.start()
        else:
            self.telegram.stop()

    def refresh_websub_subscriptions(self, force: bool = False) -> None:
        """Subscribe newly added/reactivated channels without restarting the app."""
        if self.started:
            self._start_websub_subscribe_thread(force=force)

    def _start_websub_subscribe_thread(self, force: bool = False) -> None:
        with self._websub_thread_lock:
            if self.websub_subscribe_thread and self.websub_subscribe_thread.is_alive():
                return
            thread = threading.Thread(
                target=lambda: self.websub.renew_due(force=force),
                name="websub-subscribe",
                daemon=True,
            )
            self.websub_subscribe_thread = thread
            thread.start()

    def _validate_ready_to_start(self) -> None:
        self._validate_channels_ready()
        if not self.settings.websub_public_domain:
            if self.settings.cloudflare_quick_tunnel:
                raise RuntimeError(
                    "WebSub cần Cloudflare quick tunnel nhưng chưa lấy được URL. "
                    "Kiểm tra mạng rồi bấm Bắt đầu lại.")
            raise RuntimeError(
                "WebSub cần Public domain HTTPS. Hãy nhập domain trong Cài đặt "
                "hoặc bật Cloudflare quick tunnel.")

    def _validate_channels_ready(self) -> None:
        with self.database.connect() as connection:
            has_channels = connection.execute("SELECT 1 FROM channels WHERE active=1 LIMIT 1").fetchone()
            has_routes = connection.execute("SELECT 1 FROM channel_routes WHERE active=1 LIMIT 1").fetchone()
        if not has_routes or not has_channels:
            raise RuntimeError("Chưa có layout/kênh YouTube. Hãy nhập cấu hình trong tab 'Luồng YouTube → TikTok', bấm lưu rồi mới bấm Bắt đầu.")

    def _has_leased_jobs(self) -> bool:
        try:
            with self.database.connect() as connection:
                return connection.execute(
                    "SELECT 1 FROM jobs WHERE status='leased' LIMIT 1"
                ).fetchone() is not None
        except Exception:
            LOGGER.exception("Could not check leased jobs; deferring binary update")
            return True

    @staticmethod
    def _binary_target(name: str):
        return YT_DLP if name == YT_DLP.name else CLOUDFLARED

    def _update_mode(self, target) -> str:
        field = ("ytdlp_update_mode" if target.name == YT_DLP.name
                 else "cloudflared_update_mode")
        value = str(getattr(self.settings, field, "off") or "off").lower()
        return value if value in {"off", "check", "auto"} else "off"

    def _update_targets(self) -> list:
        return [target for target in (YT_DLP, CLOUDFLARED)
                if self._update_mode(target) != "off"]

    def _prepare_binaries_before_start(self) -> None:
        targets = self._update_targets()
        if not targets:
            return
        if not self.updater.should_check_today():
            return
        if self._has_leased_jobs():
            return
        auto_targets = [
            target for target in targets if self._update_mode(target) == "auto"]
        check_targets = [
            target for target in targets if self._update_mode(target) == "check"]
        deferred = (
            self._run_binary_updates(auto_targets) if auto_targets else False)
        if check_targets:
            self._check_binary_updates(check_targets)
        if not deferred:
            self.updater.mark_checked()

    def _check_binary_updates(self, targets) -> None:
        found = []
        for target in targets:
            try:
                tag = self.updater.available_version(target)
            except Exception as exc:
                self.database.event(
                    None, "WARNING",
                    f"Kiểm tra bản mới {target.name} lỗi: {exc}")
                continue
            if tag:
                found.append({"name": target.name, "tag": tag})
                self.database.event(
                    None, "INFO",
                    f"Có bản cập nhật {target.name} {tag}; bấm nút Cập nhật để cài")
        if not found:
            return
        with self._pending_updates_lock:
            pending = {item["name"]: item for item in self.pending_binary_updates}
            for item in found:
                pending[item["name"]] = item
            self.pending_binary_updates = list(pending.values())

    def pending_binary_update_labels(self, names: list[str] | None = None) -> list[str]:
        with self._pending_updates_lock:
            return [f"{item['name']} {item['tag']}"
                    for item in self.pending_binary_updates
                    if names is None or item["name"] in names]

    def check_binary_versions_now(self, names: list[str] | None = None) -> list[dict]:
        """Manual check: return installed/latest versions and queue updates."""
        if names is None:
            targets = [YT_DLP]
            if (self.settings.cloudflare_quick_tunnel
                    or self.updater.binary_path(CLOUDFLARED).is_file()):
                targets.append(CLOUDFLARED)
        else:
            targets = [
                self._binary_target(name) for name in names
                if name in {YT_DLP.name, CLOUDFLARED.name}]
        results: list[dict] = []
        for target in targets:
            try:
                info = self.updater.version_info(target)
            except Exception as exc:
                results.append({"name": target.name, "error": str(exc)})
                continue
            results.append({"name": target.name, **info})
        checked_names = {item["name"] for item in results}
        with self._pending_updates_lock:
            pending = {
                item["name"]: item for item in self.pending_binary_updates
                if item["name"] not in checked_names}
            for item in results:
                if item.get("update_available"):
                    pending[item["name"]] = {
                        "name": item["name"], "tag": item["latest"]}
            self.pending_binary_updates = list(pending.values())
        return results

    def install_pending_binary_updates(self, names: list[str] | None = None) -> tuple[bool, str]:
        """Install pending updates, optionally only the named binaries."""
        with self._pending_updates_lock:
            pending = list(self.pending_binary_updates)
        selected_names = {
            item["name"] for item in pending
            if names is None or item["name"] in names}
        selected = [
            item for item in pending if item["name"] in selected_names]
        if not selected:
            return True, "Không có bản cập nhật nào đang chờ."
        if self._has_leased_jobs():
            raise RuntimeError(
                "Đang có job chạy nên chưa cập nhật binary. "
                "Đợi job xong rồi bấm Cập nhật lại.")
        remaining: list[dict[str, str]] = []
        messages: list[str] = []
        for item in selected:
            target = self._binary_target(item["name"])
            restart_tunnel = (
                target.name == CLOUDFLARED.name and self.tunnel.running)
            if restart_tunnel:
                self.tunnel.stop()
            try:
                message = self.updater.update(
                    target,
                    can_update=lambda: not self._has_leased_jobs(),
                )
                messages.append(message)
                self.database.event(
                    None, "INFO", f"Cập nhật binary: {message}")
            except UpdateDeferred as exc:
                remaining.append(item)
                messages.append(str(exc))
                self.database.event(None, "INFO", f"Cập nhật binary: {exc}")
            except Exception as exc:
                remaining.append(item)
                messages.append(f"{target.name}: {exc}")
                self.database.event(
                    None, "WARNING",
                    f"Cập nhật binary {target.name} lỗi: {exc}")
            finally:
                if restart_tunnel and self.started:
                    try:
                        self.tunnel.start()
                        self.restart_websub()
                    except Exception as exc:
                        remaining.append(item)
                        messages.append(f"Cloudflare quick tunnel: {exc}")
                        self.database.event(
                            None, "ERROR",
                            f"Cloudflare quick tunnel không khởi động lại được: {exc}")
        with self._pending_updates_lock:
            others = [
                item for item in self.pending_binary_updates
                if item["name"] not in selected_names]
            self.pending_binary_updates = others + remaining
        return not remaining, "\n".join(messages)

    def refresh_binary_update_schedule(self) -> None:
        if self.started:
            self._start_binary_update_thread()

    def _run_binary_updates(self, targets) -> bool:
        """Update targets; return True when a target was deferred by running jobs."""
        deferred = False
        for target in targets:
            try:
                message = self.updater.update(
                    target,
                    can_update=lambda: not self._has_leased_jobs(),
                )
                self.database.event(None, "INFO", f"Cập nhật binary: {message}")
            except UpdateDeferred as exc:
                deferred = True
                self.database.event(None, "INFO", f"Cập nhật binary: {exc}")
            except Exception as exc:
                self.database.event(
                    None, "WARNING",
                    f"Cập nhật binary {target.name} lỗi: {exc}")
        return deferred

    def _start_binary_update_thread(self) -> None:
        if not self._update_targets():
            return
        if self.binary_update_thread and self.binary_update_thread.is_alive():
            return
        self.binary_update_thread = threading.Thread(
            target=self._binary_update_loop,
            name="binary-updater",
            daemon=True,
        )
        self.binary_update_thread.start()

    def _binary_update_loop(self) -> None:
        while not self.stop_event.is_set():
            targets = self._update_targets()
            if not targets:
                return
            deferred = False
            if self.updater.should_check_today():
                if self._has_leased_jobs():
                    deferred = True
                else:
                    auto_targets = [
                        target for target in targets
                        if self._update_mode(target) == "auto"
                        and not (
                            target.name == CLOUDFLARED.name
                            and self.tunnel.running)]
                    check_targets = [
                        target for target in targets
                        if self._update_mode(target) == "check"]
                    if auto_targets:
                        deferred = self._run_binary_updates(auto_targets)
                    if check_targets:
                        self._check_binary_updates(check_targets)
                    if not deferred:
                        self.updater.mark_checked()
            if self.stop_event.wait(1800 if deferred else 3600):
                return


def configure_logging(settings: Settings) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(settings.log_dir / "mmo_app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(threadName)s | %(name)s | %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(item, RotatingFileHandler) for item in root.handlers):
        root.addHandler(handler)
