from __future__ import annotations

import logging
import random
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .database import Database, utc_now
from .services import YouTubeService
from .settings import Settings

LOGGER = logging.getLogger(__name__)
HUB_URL = "https://pubsubhubbub.appspot.com/subscribe"
TOPIC_URL = "https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}"
ATOM = "http://www.w3.org/2005/Atom"
YT = "http://www.youtube.com/xml/schemas/2015"


class WebSubService:
    def __init__(self, database: Database, settings: Settings, youtube: YouTubeService):
        self.db, self.settings, self.youtube = database, settings, youtube
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self._renew_lock = threading.Lock()
        self._last_attempt: dict[str, tuple[float, str]] = {}

    @property
    def callback_url(self) -> str:
        return self.settings.websub_public_domain.rstrip("/") + "/webhook"

    def _channel_label(self, channel_id: str) -> str:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT title,source_url FROM channels WHERE channel_id=?", (channel_id,)
            ).fetchone()
        if not row:
            return channel_id
        title = (row["title"] or "").strip()
        source_url = (row["source_url"] or "").strip()
        if title and source_url:
            return f"{title} ({source_url}) [{channel_id}]"
        if title:
            return f"{title} [{channel_id}]"
        if source_url:
            return f"{source_url} [{channel_id}]"
        return channel_id

    def _event(self, level: str, message: str) -> None:
        try:
            self.db.event(None, level, message)
        except Exception:
            LOGGER.exception("Could not write WebSub event to job_events")

    def start(self) -> None:
        if self.server:
            return
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._reply(200, b'{"status":"ok"}', "application/json"); return
                if parsed.path != "/webhook":
                    self._reply(404, b"Not found"); return
                query = urllib.parse.parse_qs(parsed.query)
                challenge = query.get("hub.challenge", [""])[0]
                mode = query.get("hub.mode", [""])[0]
                topic = query.get("hub.topic", [""])[0]
                lease = query.get("hub.lease_seconds", [""])[0]
                if not challenge or mode not in {"subscribe", "unsubscribe"}:
                    self._reply(400, b"Invalid verification"); return
                service.record_verification(mode, topic, lease)
                self._reply(200, challenge.encode("utf-8"), "text/plain; charset=utf-8")

            def do_POST(self):
                if urllib.parse.urlparse(self.path).path != "/webhook":
                    self._reply(404, b"Not found"); return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(min(length, 2_000_000))
                    count = service.receive_notification(body)
                    self._reply(200, f"OK {count}".encode())
                except Exception as exc:
                    LOGGER.exception("Invalid WebSub notification")
                    self._reply(400, str(exc).encode("utf-8", errors="replace"))

            def _reply(self, status, body, content_type="text/plain"):
                self.send_response(status); self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def log_message(self, pattern, *args):
                LOGGER.info("WebSub HTTP: " + pattern, *args)

        self.server = self._bind(Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="websub-server", daemon=True)
        self.thread.start()
        LOGGER.info("WebSub callback listening on http://%s:%s/webhook", self.settings.webhook_host, self.port)
        self._event(
            "info",
            f"WebSub đang lắng nghe tại http://{self.settings.webhook_host}:{self.port}/webhook; callback public: {self.callback_url if self.settings.websub_public_domain else 'chưa cấu hình'}",
        )

    def _bind(self, handler) -> ThreadingHTTPServer:
        host = self.settings.webhook_host
        if not self.settings.webhook_random_port:
            return ThreadingHTTPServer((host, self.settings.webhook_port), handler)
        for _ in range(20):
            try:
                return ThreadingHTTPServer(
                    (host, random.randint(49152, 65535)), handler)
            except OSError:
                continue
        raise OSError("Không tìm được port ngẫu nhiên trống cho WebSub")

    @property
    def port(self) -> int:
        return self.server.server_address[1] if self.server else self.settings.webhook_port

    def stop(self) -> None:
        if self.server:
            self.server.shutdown(); self.server.server_close(); self.server = None
        if self.thread:
            self.thread.join(3); self.thread = None

    def renew_due(self, force: bool = False) -> int:
        with self._renew_lock:
            return self._renew_due_locked(force)

    def _renew_due_locked(self, force: bool) -> int:
        if not self.settings.websub_public_domain:
            LOGGER.warning("WebSub chưa subscribe: public domain/quick tunnel URL đang trống")
            self._event("warning", "WebSub chưa subscribe: Public domain/quick tunnel URL đang trống")
            return 0
        self.youtube.sync_channels()
        threshold = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        with self.db.connect() as connection:
            if force:
                rows = connection.execute("SELECT * FROM channels WHERE active=1").fetchall()
            else:
                rows = connection.execute(
                    """SELECT * FROM channels WHERE active=1 AND
                    (subscription_status!='subscribed' OR subscription_expires_at IS NULL OR subscription_expires_at<=?)""",
                    (threshold,),
                ).fetchall()
        succeeded = 0
        callback_url = self.callback_url
        for channel in rows:
            channel_id = channel["channel_id"]
            last_attempt = self._last_attempt.get(channel_id)
            if last_attempt and time.monotonic() - last_attempt[0] < 300 and last_attempt[1] == callback_url:
                LOGGER.info("WebSub bỏ qua renew trùng channel=%s", channel_id)
                continue
            try:
                channel_label = self._channel_label(channel_id)
                LOGGER.info("WebSub subscribing channel=%s callback=%s", channel_id, callback_url)
                self._event("info", f"WebSub gửi yêu cầu subscribe kênh YouTube: {channel_label}")
                self.subscribe(channel_id); succeeded += 1
                self._last_attempt[channel_id] = (time.monotonic(), callback_url)
            except Exception as exc:
                LOGGER.exception("WebSub subscribe %s failed", channel_id)
                with self.db.connect() as connection:
                    connection.execute("UPDATE channels SET subscription_status='error',subscription_error=? WHERE id=?", (str(exc)[:1000], channel["id"]))
                self._event("error", f"WebSub subscribe lỗi kênh YouTube {self._channel_label(channel_id)}: {str(exc)[:500]}")
        if rows:
            LOGGER.info("WebSub subscribe requests sent: %s/%s", succeeded, len(rows))
        return succeeded

    def subscribe(self, channel_id: str) -> None:
        data = urllib.parse.urlencode({
            "hub.callback": self.callback_url,
            "hub.topic": TOPIC_URL.format(channel_id=channel_id),
            "hub.verify": "async", "hub.mode": "subscribe",
            "hub.lease_seconds": str(self.settings.subscription_lease_seconds),
        }).encode()
        request = urllib.request.Request(HUB_URL, data=data, method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status not in {202, 204}:
                raise RuntimeError(f"YouTube Hub HTTP {response.status}")
            LOGGER.info("WebSub hub accepted subscribe request channel=%s http=%s", channel_id, response.status)
            self._event("info", f"YouTube Hub đã nhận yêu cầu subscribe kênh: {self._channel_label(channel_id)} (HTTP {response.status})")
        with self.db.connect() as connection:
            connection.execute("UPDATE channels SET subscription_status='pending',subscription_error=NULL WHERE channel_id=?", (channel_id,))

    def record_verification(self, mode: str, topic: str, lease: str) -> None:
        channel_id = urllib.parse.parse_qs(urllib.parse.urlparse(topic).query).get("channel_id", [""])[0]
        if not channel_id:
            return
        if mode == "unsubscribe":
            status, subscribed, expires = "not_subscribed", None, None
        else:
            seconds = int(lease or self.settings.subscription_lease_seconds)
            status, subscribed = "subscribed", utc_now()
            expires = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
        with self.db.connect() as connection:
            connection.execute("""UPDATE channels SET subscription_status=?,subscribed_at=?,subscription_expires_at=?,
                subscription_error=NULL WHERE channel_id=?""", (status, subscribed, expires, channel_id))
        if mode == "subscribe":
            LOGGER.info("WebSub subscribed channel=%s expires_at=%s", channel_id, expires)
            self._event("info", f"WebSub đã subscribe thành công kênh YouTube: {self._channel_label(channel_id)}; hết hạn: {expires}")
        else:
            LOGGER.info("WebSub unsubscribed channel=%s", channel_id)
            self._event("info", f"WebSub đã unsubscribe kênh YouTube: {self._channel_label(channel_id)}")

    def _channel_active(self, channel_id: str) -> bool:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT active FROM channels WHERE channel_id=?", (channel_id,)
            ).fetchone()
        return bool(row and row["active"])

    def receive_notification(self, body: bytes) -> int:
        root = ET.fromstring(body)
        count = 0
        for entry in root.findall(f"{{{ATOM}}}entry"):
            video_id = entry.findtext(f"{{{YT}}}videoId", "")
            channel_id = entry.findtext(f"{{{YT}}}channelId", "")
            title = entry.findtext(f"{{{ATOM}}}title", "")
            published = entry.findtext(f"{{{ATOM}}}published", "")
            if not (video_id and channel_id):
                continue
            if not self._channel_active(channel_id):
                LOGGER.info(
                    "WebSub notification ignored paused channel=%s video=%s",
                    channel_id, video_id)
                self._event(
                    "info",
                    f"WebSub bỏ qua video mới vì kênh đang tạm dừng: {title or video_id} | kênh: {self._channel_label(channel_id)} | link: https://www.youtube.com/watch?v={video_id}",
                )
                continue
            if self.youtube.discover(video_id, channel_id, title, published):
                LOGGER.info("WebSub notification queued video=%s channel=%s title=%s", video_id, channel_id, title)
                self._event(
                    "info",
                    f"WebSub đã nhận thông báo video mới: {title or video_id} | kênh: {self._channel_label(channel_id)} | link: https://www.youtube.com/watch?v={video_id}",
                )
                count += 1
            else:
                LOGGER.info("WebSub notification ignored duplicate video=%s channel=%s", video_id, channel_id)
                self._event(
                    "info",
                    f"WebSub nhận thông báo video đã có trong hệ thống nên bỏ qua: {title or video_id} | kênh: {self._channel_label(channel_id)} | link: https://www.youtube.com/watch?v={video_id}",
                )
        if count:
            LOGGER.info("WebSub notification processed new_videos=%s", count)
        return count
