"""Fast-path ingest from YouTube toast notifications stored by Windows.

WebSub can arrive later than the browser toast. Chromium-based browsers
(Chrome, Edge, CocCoc) write each toast payload into the Windows notification
database, so polling that local SQLite file catches a new upload earlier.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from .database import Database
from .services import YOUTUBE_CHANNEL_ID, YOUTUBE_ID, YouTubeService
from .settings import Settings

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 3
FILETIME_EPOCH_OFFSET = 11644473600
FILETIME_TICKS = 10_000_000


def notification_database_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    return base / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"


def filetime_now() -> int:
    return int((time.time() + FILETIME_EPOCH_OFFSET) * FILETIME_TICKS)


def parse_youtube_toast(payload: bytes | None) -> tuple[str, str, str] | None:
    """Return (channel name, video title, launch) for a YouTube toast."""
    if not payload or b"youtube.com" not in payload.lower():
        return None
    try:
        root = ET.fromstring(payload.rstrip(b"\x00 \r\n\t"))
    except ET.ParseError:
        return None
    texts = [
        (node.text or "").strip()
        for node in root.iter()
        if str(node.tag).rsplit("}", 1)[-1] == "text"
    ]
    launch = (root.get("launch") or "").strip()
    if len(texts) < 2 or not launch:
        return None
    return texts[0], texts[1], launch


def toast_target(launch: str) -> tuple[str, str]:
    """Return ("video", id) or ("channel", id) from a toast launch argument."""
    direct = re.search(
        r"(?:watch\?v=|shorts/|youtu\.be/)([A-Za-z0-9_-]{11})(?:[^A-Za-z0-9_-]|$)",
        launch,
    )
    if direct and YOUTUBE_ID.fullmatch(direct.group(1)):
        return "video", direct.group(1)
    match = re.search(r"#1([A-Za-z0-9_-]+)", launch)
    target = match.group(1) if match else ""
    if YOUTUBE_ID.fullmatch(target):
        return "video", target
    if YOUTUBE_CHANNEL_ID.fullmatch(target):
        return "channel", target
    return "", ""


def normalize_title(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def title_matches(notification_title: str, candidate_title: str) -> bool:
    """Match a (usually truncated) toast title to the full title on the channel page."""
    left, right = normalize_title(notification_title), normalize_title(candidate_title)
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = sorted((left, right), key=len)
    return len(shorter) >= 10 and longer.startswith(shorter)


class YouTubeNotificationWatcher:
    def __init__(self, database: Database, settings: Settings, youtube: YouTubeService):
        self.db, self.settings, self.youtube = database, settings, youtube
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.watermark = 0

    def start(self) -> None:
        if not bool(getattr(self.settings, "youtube_notification_watch", True)):
            return
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        # Only notifications that arrive after Start are considered; older
        # action-center items are not re-downloaded.
        self.watermark = filetime_now()
        self.thread = threading.Thread(
            target=self._loop, name="youtube-notifications", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(3)
            self.thread = None

    def _loop(self) -> None:
        while not self.stop_event.wait(POLL_SECONDS):
            try:
                self.poll_once()
            except Exception:
                LOGGER.exception("YouTube notification watcher poll failed")

    def poll_once(self) -> int:
        path = notification_database_path()
        if not path.is_file():
            return 0
        added = 0
        for payload, arrival in self._recent_notifications(path):
            self.watermark = max(self.watermark, int(arrival))
            try:
                added += int(self.handle_payload(payload))
            except Exception as exc:
                LOGGER.info("Bỏ qua thông báo YouTube không xử lý được: %s", exc)
        return added

    def _recent_notifications(self, path: Path) -> list[tuple[bytes, int]]:
        try:
            connection = sqlite3.connect(
                f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as exc:
            LOGGER.debug("Không mở được Windows notification DB: %s", exc)
            return []
        try:
            return connection.execute(
                """SELECT Payload, ArrivalTime FROM Notification
                   WHERE ArrivalTime>? AND CAST(Payload AS TEXT) LIKE '%youtube.com%'
                   ORDER BY ArrivalTime""",
                (self.watermark,),
            ).fetchall()
        except sqlite3.Error as exc:
            LOGGER.debug("Không đọc được Windows notification DB: %s", exc)
            return []
        finally:
            connection.close()

    def handle_payload(self, payload: bytes) -> bool:
        parsed = parse_youtube_toast(payload)
        if not parsed:
            return False
        channel_name, video_title, launch = parsed
        kind, target = toast_target(launch)
        if not kind:
            return False
        channel = self._tracked_channel(kind, target, channel_name)
        if not channel:
            return False
        if kind == "video":
            resolved = self._resolve_video(target)
            if not resolved:
                return False
            title, resolved_channel, live_status, published = resolved
            if resolved_channel and resolved_channel != channel["channel_id"]:
                return False
            if live_status in {"is_live", "is_upcoming"}:
                self._event(
                    "INFO",
                    f"Thông báo YouTube: {self._channel_label(channel)} đang phát/công chiếu "
                    f"\"{title}\"; để WebSub tải khi video công khai",
                )
                return False
            video_id = target
        else:
            found = self._find_channel_video(channel["channel_id"], video_title)
            if not found:
                self._event(
                    "INFO",
                    f"Thông báo YouTube: {self._channel_label(channel)} có video mới "
                    f"\"{video_title}\" nhưng chưa thấy trên trang kênh; chờ WebSub",
                )
                return False
            video_id, title, published = found
        added = self.youtube.discover(video_id, channel["channel_id"], title, published)
        label = self._channel_label(channel)
        link = f"https://www.youtube.com/watch?v={video_id}"
        if added:
            LOGGER.info(
                "YouTube notification queued video=%s channel=%s title=%s",
                video_id, channel["channel_id"], title)
            self._event(
                "INFO",
                f"Thông báo YouTube: video mới {title} | kênh: {label} | link: {link}",
            )
        else:
            self._event(
                "INFO",
                f"Thông báo YouTube: video đã có trong hệ thống nên bỏ qua: {title} | kênh: {label} | link: {link}",
            )
        return added

    def _tracked_channel(self, kind: str, target: str, channel_name: str):
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT channel_id,title,source_url FROM channels WHERE active=1"
            ).fetchall()
        if kind == "channel":
            return next((row for row in rows if row["channel_id"] == target), None)
        wanted = normalize_title(channel_name)
        matches = [
            row for row in rows
            if wanted and normalize_title(row["title"] or "") == wanted
        ]
        if len(matches) > 1:
            self._event(
                "INFO",
                f"Thông báo YouTube: có {len(matches)} kênh theo dõi tên \"{channel_name}\"; bỏ qua",
            )
            return None
        return matches[0] if matches else None

    def _resolve_video(self, video_id: str) -> tuple[str, str, str, str] | None:
        try:
            import yt_dlp
            options = {"quiet": True, "no_warnings": True, "skip_download": True}
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={video_id}", download=False)
        except Exception as exc:
            LOGGER.info("Không đọc được video %s từ thông báo: %s", video_id, exc)
            return None
        info = info or {}
        published = ""
        stamp = info.get("timestamp") or info.get("release_timestamp")
        if stamp is not None:
            try:
                published = datetime.fromtimestamp(
                    float(stamp), tz=timezone.utc).isoformat()
            except (TypeError, ValueError, OSError):
                published = ""
        return (
            str(info.get("title") or video_id),
            str(info.get("channel_id") or ""),
            str(info.get("live_status") or ""),
            published,
        )

    def _find_channel_video(self, channel_id: str, video_title: str,
                            attempts: int = 3) -> tuple[str, str, str] | None:
        url = f"https://www.youtube.com/channel/{channel_id}/videos"
        for attempt in range(1, attempts + 1):
            try:
                import yt_dlp
                options = {"quiet": True, "no_warnings": True,
                           "extract_flat": True, "playlistend": 10,
                           "skip_download": True}
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
            except Exception as exc:
                LOGGER.info(
                    "Không đọc được trang kênh %s cho thông báo YouTube (lần %s/%s): %s",
                    channel_id, attempt, attempts, exc)
                info = {}
            for entry in (info or {}).get("entries") or []:
                if not entry:
                    continue
                entry_id = str(entry.get("id") or "")
                if not YOUTUBE_ID.fullmatch(entry_id):
                    continue
                if entry.get("live_status") in {"is_live", "is_upcoming"}:
                    continue
                entry_title = str(entry.get("title") or "")
                if title_matches(video_title, entry_title):
                    published = ""
                    stamp = entry.get("timestamp")
                    if stamp is not None:
                        try:
                            published = datetime.fromtimestamp(
                                float(stamp), tz=timezone.utc).isoformat()
                        except (TypeError, ValueError, OSError):
                            published = ""
                    return entry_id, entry_title or video_title, published
            if attempt < attempts and self.stop_event.wait(2):
                return None
        return None

    def _channel_label(self, row) -> str:
        title = (row["title"] or "").strip()
        source_url = (row["source_url"] or "").strip()
        channel_id = row["channel_id"]
        if title and source_url:
            return f"{title} ({source_url}) [{channel_id}]"
        return f"{title} [{channel_id}]" if title else channel_id

    def _event(self, level: str, message: str) -> None:
        try:
            self.db.event(None, level, message)
        except Exception:
            LOGGER.exception("Could not write YouTube notification event")
