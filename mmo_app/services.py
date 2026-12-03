from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
import urllib.parse
from dataclasses import dataclass, replace
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .database import Database, utc_now
from .settings import DEFAULT_GPM_API_URL, Settings, bundled_path

LOGGER = logging.getLogger(__name__)
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{20,30}$")
LOCAL_TZ = timezone(timedelta(hours=7))
SKIP_HOUR_RANGE = re.compile(
    r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")

# Split-length thresholds applied to the already speed-adjusted duration.
SPLIT_THRESHOLDS_SECONDS = (300.0, 480.0, 900.0, 1080.0)
MAX_VIDEO_PARTS = 5
# shortcut: YouTube may raise the Shorts limit; adjust if that changes.
SHORT_VIDEO_MAX_SECONDS = 180.0
VIDEO_TYPE_FILTERS = ("all", "long", "short")

# codec + args; CRF/CQ 18 giữ chất lượng gần tương đương x264.
VIDEO_ENCODER_ARGS = {
    "cpu": ("libx264", ["-preset", "veryfast", "-crf", "18"]),
    "cuda": ("h264_nvenc", ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "23", "-b:v", "0"]),
    "cuda_cq27": ("h264_nvenc", ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "27", "-b:v", "0"]),
    "cuda_cq27_max": ("h264_nvenc", ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "27", "-b:v", "0", "-maxrate", "2.5M", "-bufsize", "5M"]),
    "intel": ("h264_qsv", ["-preset", "veryfast", "-global_quality", "18"]),
    "amd": ("h264_amf", ["-quality", "speed", "-rc", "cqp", "-qp_i", "18", "-qp_p", "18"]),
}
AUTO_ENCODER_ORDER = ("cuda", "intel", "amd")

DOWNLOAD_FORMATS = {
    "best": "bv*+ba/b[ext=mp4]/b",
    "av1_1080": "bv*[height<=1080][vcodec^=av01]+ba[acodec^=mp4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
    "h264_1080": "bv*[height<=1080][vcodec^=avc1]+ba[acodec^=mp4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
    "av1_720": "bv*[height<=720][vcodec^=av01]+ba[acodec^=mp4a]/bv*[height<=720]+ba/b[height<=720]/b",
}

ROUTE_ACCOUNT_SQL = """
SELECT a.*, s.background_path AS route_background_path,
       s.speed AS route_speed, s.video_type AS route_video_type,
       s.follow_account AS route_follow_account,
       s.zoom_width_percent AS route_zoom_width,
       s.zoom_height_percent AS route_zoom_height,
       s.trim_start_seconds AS route_trim_start,
       s.trim_end_seconds AS route_trim_end
FROM channel_route_sources s
JOIN channel_routes r ON r.id=s.route_id AND r.active=1
JOIN tiktok_accounts a ON a.id=r.account_id
WHERE s.channel_id=? ORDER BY r.id LIMIT 1
"""


def parse_skip_hours(raw: str) -> list[tuple[int, int]]:
    """Parse 'HH:MM-HH:MM' ranges (comma/newline separated) into minutes."""
    ranges: list[tuple[int, int]] = []
    for chunk in re.split(r"[,;\n]+", str(raw or "")):
        chunk = chunk.strip()
        if not chunk:
            continue
        match = SKIP_HOUR_RANGE.fullmatch(chunk)
        if not match:
            raise ValueError(
                f"Khung giờ không hợp lệ: '{chunk}'. Dùng dạng HH:MM-HH:MM, "
                "nhiều khung cách nhau bằng dấu phẩy.")
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        if (start_hour > 23 or end_hour > 23
                or start_minute > 59 or end_minute > 59):
            raise ValueError(f"Khung giờ không hợp lệ: '{chunk}'")
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        if start == end:
            raise ValueError(
                f"Khung giờ '{chunk}' có giờ bắt đầu trùng giờ kết thúc.")
        ranges.append((start, end))
    return ranges


def normalize_skip_hours(raw: str) -> str:
    """Canonical text for storage; raises ValueError for invalid input."""
    return ", ".join(
        f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"
        for start, end in parse_skip_hours(raw))


WEEKDAY_NAMES = ("Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ nhật")


def parse_post_weekdays(raw: str) -> list[int]:
    """Parse weekday numbers (Mon=0..Sun=6, comma separated) into sorted days."""
    days: set[int] = set()
    for chunk in re.split(r"[,;\s]+", str(raw or "")):
        if not chunk:
            continue
        try:
            day = int(chunk)
        except ValueError:
            raise ValueError(
                f"Thứ không hợp lệ: '{chunk}'. Dùng số 0-6 (0=Thứ 2, 6=Chủ nhật)."
            ) from None
        if not 0 <= day <= 6:
            raise ValueError(
                f"Thứ không hợp lệ: '{chunk}'. Dùng số 0-6 (0=Thứ 2, 6=Chủ nhật).")
        days.add(day)
    return sorted(days)


def normalize_post_weekdays(raw: str) -> str:
    """Canonical text for storage; empty means every weekday is allowed."""
    return ",".join(str(day) for day in parse_post_weekdays(raw))


def post_weekday_names(raw: str) -> str:
    return ", ".join(WEEKDAY_NAMES[day] for day in parse_post_weekdays(raw))


def published_outside_post_weekdays(published_at: str, raw: str) -> bool:
    """True when the UTC+7 publish weekday is not one of the configured days."""
    text = str(published_at or "").strip()
    if not text:
        return False
    try:
        allowed = parse_post_weekdays(raw)
    except ValueError:
        return False
    if not allowed:
        return False
    try:
        published = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    return published.astimezone(LOCAL_TZ).weekday() not in allowed


def published_in_skip_hours(published_at: str, raw: str) -> bool:
    """True when the YouTube publish time (shown in UTC+7) is in a skip range."""
    text = str(published_at or "").strip()
    if not text:
        return False
    try:
        ranges = parse_skip_hours(raw)
    except ValueError:
        return False
    if not ranges:
        return False
    try:
        published = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    local = published.astimezone(LOCAL_TZ)
    minute = local.hour * 60 + local.minute
    for start, end in ranges:
        if start < end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            # Range wraps past midnight, e.g. 22:00-06:00.
            return True
    return False


def format_elapsed_seconds(seconds: float) -> str:
    """Render a job duration like '45 giây' or '2 phút 5 giây'."""
    total = max(0, int(round(float(seconds or 0))))
    if total < 60:
        return f"{total} giây"
    minutes, remainder = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} phút {remainder} giây"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} giờ {minutes} phút"


def video_kind(duration: float | None, dimensions: tuple[int, int] | None = None) -> str:
    """Classify a YouTube video as a Short or a long video.

    Shorts are at most SHORT_VIDEO_MAX_SECONDS and vertical/square.
    """
    try:
        seconds = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        seconds = None
    if seconds is None or seconds > SHORT_VIDEO_MAX_SECONDS:
        return "long"
    if dimensions and dimensions[0] > dimensions[1]:
        return "long"
    return "short"


def channel_account(connection, channel_id: str | None):
    """Return the active TikTok account routed to a YouTube channel, if any."""
    if not channel_id:
        return None
    return connection.execute(ROUTE_ACCOUNT_SQL, (channel_id,)).fetchone()


class NotificationBell:
    """Loop a notification sound for a fixed duration with a manual stop."""

    def __init__(self, duration_seconds: int = 15):
        self.duration_seconds = max(1, int(duration_seconds))
        self._lock = threading.Lock()
        self._generation = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._playing = False

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._playing

    def play(self, sound_path: str = "", ffmpeg_binary: str = "ffmpeg",
             duration_seconds: int | None = None) -> bool:
        """Start the bell loop. Returns False on non-Windows systems."""
        if os.name != "nt":
            return False
        duration = max(1, int(
            duration_seconds if duration_seconds is not None else self.duration_seconds))
        with self._lock:
            self._generation += 1
            generation = self._generation
            previous_event = self._stop_event
            self._stop_event = threading.Event()
            event = self._stop_event
            self._playing = True
        previous_event.set()
        thread = threading.Thread(
            target=self._run,
            args=(generation, event, str(sound_path or ""), str(ffmpeg_binary or "ffmpeg"),
                  duration),
            name="notification-bell",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        thread.start()
        return True

    def stop(self) -> None:
        """Stop the bell immediately, if it is ringing."""
        with self._lock:
            self._stop_event.set()
            self._playing = False
        if os.name == "nt":
            try:
                import winsound
                winsound.PlaySound(None, 0)
            except Exception:
                pass

    def _run(self, generation: int, event: threading.Event,
             sound_path: str, ffmpeg_binary: str, duration_seconds: int) -> None:
        import winsound
        temporary: Path | None = None
        try:
            sound = Path(sound_path) if sound_path else None
            playable: Path | None = None
            if sound and sound.is_file():
                if sound.suffix.lower() == ".wav":
                    playable = sound
                else:
                    try:
                        temporary = self._convert_to_wav(
                            sound, ffmpeg_binary, duration_seconds)
                        playable = temporary
                    except Exception:
                        LOGGER.exception("Cannot convert notification sound to WAV: %s", sound)
            if event.is_set():
                return
            if playable:
                winsound.PlaySound(
                    str(playable),
                    winsound.SND_FILENAME | winsound.SND_ASYNC
                    | winsound.SND_LOOP | winsound.SND_NODEFAULT,
                )
                event.wait(duration_seconds)
            else:
                deadline = time.monotonic() + duration_seconds
                while not event.is_set() and time.monotonic() < deadline:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                    event.wait(1.0)
        except Exception:
            LOGGER.exception("Cannot play notification bell")
        finally:
            with self._lock:
                is_current = generation == self._generation
                if is_current:
                    self._playing = False
            if is_current:
                try:
                    winsound.PlaySound(None, 0)
                except Exception:
                    pass
            if temporary:
                temporary.unlink(missing_ok=True)

    def _convert_to_wav(self, source: Path, ffmpeg_binary: str,
                        duration_seconds: int | None = None) -> Path:
        import uuid
        temporary = Path(tempfile.gettempdir()) / f"mmo_bell_{uuid.uuid4().hex}.wav"
        command = [
            ffmpeg_binary or "ffmpeg", "-y", "-i", str(source),
            "-t", str(max(1, int(duration_seconds if duration_seconds is not None
                                 else self.duration_seconds))),
            "-vn", "-ac", "1", "-ar", "44100",
            str(temporary),
        ]
        try:
            subprocess.run(
                command, capture_output=True, check=True, timeout=120,
                **_hidden_subprocess_kwargs(),
            )
            if not temporary.is_file() or temporary.stat().st_size <= 0:
                raise RuntimeError(f"Không chuyển được âm thanh sang WAV: {source}")
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return temporary


NOTIFICATION_BELL = NotificationBell()


def play_notification_bell(sound_path: str = "", ffmpeg_binary: str = "ffmpeg",
                           duration_seconds: int | None = None) -> bool:
    """Play the per-account notification sound, looping for the configured duration."""
    return NOTIFICATION_BELL.play(sound_path, ffmpeg_binary, duration_seconds)


def local_today() -> str:
    """Current date in Vietnam time (UTC+7), used for daily counters."""
    return datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")


def _hidden_subprocess_kwargs() -> dict:
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return {
        "startupinfo": startupinfo,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }


@contextmanager
def _hide_child_console_windows():
    """Prevent short-lived console windows from ffmpeg/ffprobe/yt-dlp children on Windows."""
    if os.name != "nt":
        yield
        return
    original_popen = subprocess.Popen

    def hidden_popen(*args, **kwargs):
        hidden = _hidden_subprocess_kwargs()
        if "startupinfo" not in kwargs:
            kwargs["startupinfo"] = hidden["startupinfo"]
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | int(
            hidden["creationflags"] or 0)
        return original_popen(*args, **kwargs)

    subprocess.Popen = hidden_popen
    try:
        yield
    finally:
        subprocess.Popen = original_popen


class JobKilled(RuntimeError):
    """Raised when the Kill job button terminates a running child process."""


_ACTIVE_PROCESSES: dict[subprocess.Popen, bool] = {}
_ACTIVE_PROCESSES_LOCK = threading.Lock()


def run_tracked(command, *, timeout=None, check=False, capture_output=False, **kwargs):
    """subprocess.run for job work that Kill job can terminate."""
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
    process = subprocess.Popen(command, **kwargs)
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES[process] = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        with _ACTIVE_PROCESSES_LOCK:
            _ACTIVE_PROCESSES.pop(process, None)
        raise
    with _ACTIVE_PROCESSES_LOCK:
        killed = _ACTIVE_PROCESSES.pop(process, False)
    if killed:
        raise JobKilled("Đã hủy tiến trình đang chạy theo yêu cầu Kill job")
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def kill_active_processes() -> int:
    """Terminate every tracked job subprocess; returns the number actually killed."""
    with _ACTIVE_PROCESSES_LOCK:
        processes = list(_ACTIVE_PROCESSES)
        for process in processes:
            _ACTIVE_PROCESSES[process] = True
    killed = 0
    for process in processes:
        if process.poll() is None:
            try:
                process.kill()
                killed += 1
            except OSError:
                pass
    return killed


class YouTubeService:
    def __init__(self, database: Database, settings: Settings):
        self.db, self.settings = database, settings

    @staticmethod
    def normalize_channel_url(value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("URL kênh YouTube đang trống")
        if "://" not in value:
            value = "https://" + value
        parsed = urllib.parse.urlparse(value)
        host = (parsed.hostname or "").lower()
        if host not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            raise ValueError(f"Không phải URL kênh YouTube: {value}")
        if not parsed.path or parsed.path == "/":
            raise ValueError(f"URL chưa trỏ tới một kênh YouTube: {value}")
        return urllib.parse.urlunparse(("https", "www.youtube.com", parsed.path.rstrip("/"), "", "", ""))

    def resolve_channel_url(self, value: str) -> tuple[str, str, str]:
        url = self.normalize_channel_url(value)
        direct = re.search(
            r"/channel/(UC[A-Za-z0-9_-]{20,30})(?:/|$)", urllib.parse.urlparse(url).path)
        if direct:
            return direct.group(1), "", url
        try:
            import yt_dlp
            options = {"quiet": True, "no_warnings": True,
                       "extract_flat": True, "playlistend": 1, "skip_download": True}
            with _hide_child_console_windows():
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
            channel_id = (info or {}).get(
                "channel_id") or (info or {}).get("id")
            title = (info or {}).get("channel") or (info or {}).get(
                "uploader") or (info or {}).get("title") or ""
            if channel_id and YOUTUBE_CHANNEL_ID.fullmatch(str(channel_id)):
                return str(channel_id), str(title), url
        except Exception as exc:
            raise ValueError(
                f"Không lấy được Channel ID từ {url}: {exc}") from exc
        raise ValueError(f"Không tìm thấy Channel ID trong URL: {url}")

    def resolve_channel_urls(self, values: list[str]) -> list[tuple[str, str, str]]:
        resolved, seen = [], set()
        for value in values:
            channel_id, title, url = self.resolve_channel_url(value)
            if channel_id not in seen:
                resolved.append((channel_id, title, url))
                seen.add(channel_id)
        return resolved

    @staticmethod
    def video_id_from_url(value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("URL video YouTube đang trống")
        if "://" not in value:
            value = "https://" + value
        parsed = urllib.parse.urlparse(value)
        host = (parsed.hostname or "").lower()
        parts = [part for part in parsed.path.split("/") if part]
        if host in {"youtu.be", "www.youtu.be"}:
            candidate = parts[0] if parts else ""
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
            query = urllib.parse.parse_qs(parsed.query)
            if "v" in query:
                candidate = (query.get("v") or [""])[0]
            elif len(parts) >= 2 and parts[0] in {"shorts", "live", "embed"}:
                candidate = parts[1]
            else:
                candidate = ""
        else:
            raise ValueError(f"Không phải URL video YouTube: {value}")
        if not candidate or not YOUTUBE_ID.fullmatch(candidate):
            raise ValueError(f"Không tìm thấy ID video YouTube trong URL: {value}")
        return candidate

    def resolve_video_url(self, value: str) -> tuple[str, str, str]:
        video_id = self.video_id_from_url(value)
        url = f"https://www.youtube.com/watch?v={video_id}"
        try:
            import yt_dlp
            options = {"quiet": True, "no_warnings": True, "skip_download": True}
            with _hide_child_console_windows():
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
        except Exception as exc:
            raise ValueError(f"Không lấy được thông tin video {url}: {exc}") from exc
        title = str((info or {}).get("title") or video_id)
        channel_id = str((info or {}).get("channel_id") or "")
        return video_id, title, channel_id

    def queue_video_link(self, value: str, account_id: int) -> int:
        """Queue a video link for one TikTok account, keeping its YouTube channel."""
        video_id, title, channel_id = self.resolve_video_url(value)
        with self.db.connect() as connection:
            account = connection.execute(
                "SELECT id,name FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
            if not account:
                raise ValueError("Tài khoản TikTok không tồn tại")
            existing = connection.execute(
                "SELECT id,channel_id FROM media_items WHERE youtube_video_id=?",
                (video_id,)).fetchone()
            if existing:
                media_id = int(existing["id"])
                if channel_id and str(existing["channel_id"] or "").startswith(
                        "test_account_"):
                    # Older link-added videos stored a placeholder channel.
                    connection.execute(
                        "UPDATE media_items SET channel_id=? WHERE id=?",
                        (channel_id, media_id))
            else:
                media_id = int(connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES (?,?,?,?)""",
                    (video_id, channel_id or f"test_account_{int(account_id)}", title,
                     f"https://www.youtube.com/watch?v={video_id}"),
                ).lastrowid)
        self.db.enqueue(
            "download", media_id,
            f"test:{int(account_id)}:{video_id}:{time.time_ns()}",
            json.dumps({"test_account_id": int(account_id), "is_test": 1}),
        )
        self.db.event(
            None, "INFO",
            f"Dùng link video: đã xếp hàng {video_id} cho tài khoản {account['name']}")
        return media_id

    def sync_channels(self, resolved: list[tuple[str, str, str]] | None = None) -> None:
        values = [value.strip()
                  for value in self.settings.channel_ids if value.strip()]
        if resolved is not None:
            values = [item[0] for item in resolved]
            self.settings.channel_ids = values
        with self.db.connect() as connection:
            for channel_id, title, source_url in (resolved or [(item, "", "") for item in values]):
                connection.execute(
                    """INSERT INTO channels(channel_id,title,source_url) VALUES (?,?,?)
                    ON CONFLICT(channel_id) DO UPDATE SET title=COALESCE(NULLIF(excluded.title,''),channels.title),
                    source_url=COALESCE(NULLIF(excluded.source_url,''),channels.source_url)""",
                    (channel_id, title, source_url),
                )
            if values:
                marks = ",".join("?" for _ in values)
                connection.execute(
                    f"UPDATE channels SET active=(channel_id IN ({marks}))", values)

    @staticmethod
    def _skip_message(connection, channel_id: str,
                      published_at: str) -> str:
        row = connection.execute(
            """SELECT s.skip_hours, s.post_weekdays FROM channel_route_sources s
               JOIN channel_routes r ON r.id=s.route_id AND r.active=1
               WHERE s.channel_id=? ORDER BY r.id LIMIT 1""",
            (channel_id,),
        ).fetchone()
        hours = str(row["skip_hours"] or "") if row else ""
        weekdays = str(row["post_weekdays"] or "") if row else ""
        in_hours = bool(hours) and published_in_skip_hours(published_at, hours)
        outside_weekdays = published_outside_post_weekdays(published_at, weekdays)
        if not in_hours and not outside_weekdays:
            return ""
        try:
            published = datetime.fromisoformat(
                str(published_at).replace("Z", "+00:00"))
            reasons: list[str] = []
            if in_hours:
                reasons.append(f"bỏ qua khung giờ {normalize_skip_hours(hours)}")
            if outside_weekdays:
                reasons.append(
                    f"chỉ nhận video đăng vào {post_weekday_names(weekdays)}")
        except ValueError:
            return ""
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        local = published.astimezone(LOCAL_TZ)
        return (
            f"Bỏ qua video đăng lúc {local:%H:%M %d/%m/%Y} (UTC+7) vì kênh "
            + " và ".join(reasons))

    def discover(self, video_id: str, channel_id: str, title: str, published_at: str = "") -> bool:
        skip_message = ""
        skipped_existing = False
        with self.db.connect() as connection:
            skip_message = self._skip_message(
                connection, channel_id, published_at)
            existing = connection.execute(
                "SELECT id,status FROM media_items WHERE youtube_video_id=?",
                (video_id,),
            ).fetchone()
            if existing:
                # The notification fast path may discover first without a
                # publish time; apply the window when WebSub fills it in.
                if skip_message and existing["status"] == "discovered":
                    connection.execute(
                        """UPDATE media_items SET status='skipped',
                             error_message=?,updated_at=? WHERE id=?""",
                        (skip_message, utc_now(), existing["id"]),
                    )
                    connection.execute(
                        """UPDATE jobs SET status='cancelled',
                             error_message=?,updated_at=?
                           WHERE media_item_id=? AND kind='download'
                             AND status IN ('queued','retry_wait')""",
                        (skip_message, utc_now(), existing["id"]),
                    )
                    skipped_existing = True
                else:
                    return False
            else:
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO media_items(
                         youtube_video_id,channel_id,title,source_url,published_at,
                         status,error_message)
                       VALUES (?,?,?,?,?,?,?)""",
                    (video_id, channel_id, title,
                     f"https://www.youtube.com/watch?v={video_id}", published_at,
                     "skipped" if skip_message else "discovered",
                     skip_message or None),
                )
                if cursor.rowcount == 0:
                    return False
                media_id = int(cursor.lastrowid)
        if skipped_existing:
            self.db.event(None, "INFO", skip_message)
            return False
        if skip_message:
            self.db.event(None, "INFO", skip_message)
            return True
        self.db.enqueue("download", media_id, f"download:{video_id}")
        return True


class DownloadHandler:
    def __init__(self, database: Database, settings: Settings):
        self.db, self.settings = database, settings

    @staticmethod
    def download_format(value: str) -> str:
        return DOWNLOAD_FORMATS.get(
            str(value or "best").strip().lower(), DOWNLOAD_FORMATS["best"])

    @staticmethod
    def js_runtime_options() -> dict[str, dict]:
        """yt-dlp 2026+ needs an explicit JS runtime for YouTube n challenges."""
        for name in ("deno", "node", "bun"):
            if shutil.which(name):
                return {name: {}}
        return {}

    @staticmethod
    def yt_dlp_binary(settings) -> str:
        """Prefer the updater-managed yt-dlp.exe, then a bundled copy."""
        for candidate in (
            Path(settings.data_dir) / "bin" / "yt-dlp.exe",
            bundled_path("tools", "yt-dlp", "yt-dlp.exe"),
        ):
            if candidate.is_file():
                return str(candidate)
        return ""

    def run(self, job) -> None:
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (job["media_item_id"],)).fetchone()
        if not media:
            raise RuntimeError("Media item no longer exists")
        try:
            job_payload = json.loads(job["payload"] or "{}")
        except Exception:
            job_payload = {}
        self._notify_download_started(
            job["id"] if job and "id" in job.keys() else None,
            media["channel_id"],
            media["title"] or "",
            account_id=job_payload.get("test_account_id"),
        )
        target = Path(self.settings.download_dir) / \
            (media["channel_id"] or "unknown")
        target.mkdir(parents=True, exist_ok=True)
        options = {
            "outtmpl": str(target / "%(title).180B [%(id)s].%(ext)s"),
            "format": self.download_format(self.settings.download_quality),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
        }
        cookies_path = str(getattr(self.settings, "youtube_cookies_path", "") or "").strip()
        if cookies_path:
            if not Path(cookies_path).is_file():
                raise RuntimeError(f"Không tìm thấy file cookies YouTube: {cookies_path}")
            options["cookiefile"] = cookies_path
        elif bool(getattr(self.settings, "use_vpn_for_youtube", False)):
            raise RuntimeError("Đã bật VPN nhưng chưa cấu hình cookies YouTube")
        js_runtimes = self.js_runtime_options()
        if js_runtimes:
            options["js_runtimes"] = js_runtimes
        ffmpeg_binary = self.settings.media_binary("ffmpeg")
        if ffmpeg_binary and (ffmpeg_binary != "ffmpeg" or Path(ffmpeg_binary).exists()):
            options["ffmpeg_location"] = ffmpeg_binary
        orientation_filter = self._source_orientation_filter()
        video_filter = self._channel_video_type(media["channel_id"])
        binary = self.yt_dlp_binary(self.settings)
        if binary:
            self._run_binary_download(
                binary, media, job, job_payload, target, orientation_filter,
                video_filter, cookies_path, js_runtimes, ffmpeg_binary)
            return
        try:
            import yt_dlp
        except ImportError as exc:
            raise RuntimeError("Thiếu dependency yt-dlp") from exc
        with _hide_child_console_windows():
            with yt_dlp.YoutubeDL(options) as ydl:
                if orientation_filter != "both" or video_filter != "all":
                    metadata = ydl.extract_info(
                        media["source_url"], download=False)
                    metadata_dimensions = self._metadata_dimensions(metadata)
                    if orientation_filter != "both":
                        if metadata_dimensions and not self._orientation_allowed(metadata_dimensions, orientation_filter):
                            self._skip_for_orientation(
                                job, media, metadata_dimensions, orientation_filter, "metadata trước khi tải")
                            return
                        if not metadata_dimensions:
                            self.db.event(
                                job["id"] if job and "id" in job.keys() else None,
                                "INFO",
                                "Download: chưa lấy được hướng video từ metadata YouTube, sẽ tải rồi kiểm tra bằng ffprobe",
                            )
                    if video_filter != "all":
                        duration = self._metadata_duration(metadata)
                        if not self._video_type_allowed(duration, metadata_dimensions, video_filter):
                            self._skip_for_video_type(
                                job, media, duration, metadata_dimensions,
                                video_filter, "metadata trước khi tải")
                            return
                info = ydl.extract_info(media["source_url"], download=True)
                path = Path(ydl.prepare_filename(info))
        self._finish_download(
            job, media, job_payload, path, orientation_filter, video_filter)

    def _run_binary_download(self, binary: str, media, job, job_payload,
                             target: Path, orientation_filter: str,
                             video_filter: str, cookies_path: str,
                             js_runtimes: dict, ffmpeg_binary: str) -> None:
        base = [binary, "--ignore-config", "--no-warnings",
                "--no-progress", "--no-playlist", "--encoding", "utf-8"]
        if cookies_path:
            base += ["--cookies", cookies_path]
        if js_runtimes:
            base += ["--js-runtimes", next(iter(js_runtimes))]
        if ffmpeg_binary and (
                ffmpeg_binary != "ffmpeg" or Path(ffmpeg_binary).exists()):
            base += ["--ffmpeg-location", ffmpeg_binary]
        if orientation_filter != "both" or video_filter != "all":
            result = self._run_ytdlp_binary(
                [*base, "--dump-single-json", "--skip-download",
                 media["source_url"]],
                timeout=120,
            )
            try:
                metadata = json.loads((result.stdout or "").strip())
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    "yt-dlp binary không trả JSON metadata hợp lệ") from exc
            dimensions = self._metadata_dimensions(metadata)
            if orientation_filter != "both":
                if dimensions and not self._orientation_allowed(
                        dimensions, orientation_filter):
                    self._skip_for_orientation(
                        job, media, dimensions, orientation_filter,
                        "metadata trước khi tải")
                    return
                if not dimensions:
                    self.db.event(
                        job["id"] if job and "id" in job.keys() else None,
                        "INFO",
                        "Download: chưa lấy được hướng video từ metadata YouTube, sẽ tải rồi kiểm tra bằng ffprobe",
                    )
            if video_filter != "all":
                duration = self._metadata_duration(metadata)
                if not self._video_type_allowed(
                        duration, dimensions, video_filter):
                    self._skip_for_video_type(
                        job, media, duration, dimensions, video_filter,
                        "metadata trước khi tải")
                    return
        template = str(target / "%(title).180B [%(id)s].%(ext)s")
        result = self._run_ytdlp_binary(
            [*base, "-f", self.download_format(self.settings.download_quality),
             "--merge-output-format", "mp4", "-o", template,
             "--print", "after_move:filepath", media["source_url"]],
        )
        lines = [line.strip() for line in (result.stdout or "").splitlines()
                 if line.strip()]
        if not lines:
            raise RuntimeError(
                "yt-dlp binary kết thúc nhưng không trả đường dẫn file")
        self._finish_download(
            job, media, job_payload, Path(lines[-1]), orientation_filter,
            video_filter)

    @staticmethod
    def _run_ytdlp_binary(args: list[str], timeout: int | None = None):
        result = run_tracked(
            args,
            timeout=timeout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_hidden_subprocess_kwargs(),
        )
        if result.returncode != 0:
            detail = "\n".join(
                part for part in (result.stderr, result.stdout) if part).strip()
            raise RuntimeError(
                f"yt-dlp binary lỗi (exit {result.returncode}): {detail[-2000:]}")
        return result

    def _finish_download(self, job, media, job_payload, path: Path,
                         orientation_filter: str, video_filter: str = "all") -> None:
        if not path.exists() and path.suffix.lower() != ".mp4":
            path = path.with_suffix(".mp4")
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError(
                "yt-dlp kết thúc nhưng không tìm thấy output hợp lệ")
        if orientation_filter != "both":
            dimensions = self._dimensions(path)
            if not self._orientation_allowed(dimensions, orientation_filter):
                self._skip_for_orientation(
                    job, media, dimensions, orientation_filter, "file đã tải")
                return
            self.db.event(
                job["id"] if job and "id" in job.keys() else None,
                "INFO",
                f"Download: video {self._orientation_name(dimensions)} khớp bộ lọc {self._orientation_filter_label(orientation_filter)}",
            )
        if video_filter != "all":
            duration = self._duration(path)
            dimensions = self._dimensions(path)
            if not self._video_type_allowed(duration, dimensions, video_filter):
                self._skip_for_video_type(
                    job, media, duration, dimensions, video_filter, "file đã tải")
                return
        with self.db.connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO artifacts(media_item_id,kind,path,size_bytes) VALUES (?,?,?,?)",
                (media["id"], "download", str(path), path.stat().st_size),
            )
            artifact = connection.execute(
                "SELECT id FROM artifacts WHERE media_item_id=? AND kind='download' AND path=?",
                (media["id"], str(path)),
            ).fetchone()
            connection.execute(
                "UPDATE media_items SET status='downloaded',updated_at=? WHERE id=?", (utc_now(), media["id"]))
        process_payload = {"artifact_id": artifact["id"]}
        process_key = f"process:{media['id']}:{artifact['id']}"
        if job_payload.get("is_test"):
            process_payload["is_test"] = 1
            process_payload["test_account_id"] = int(job_payload["test_account_id"])
            process_key += f":test:{time.time_ns()}"
        self.db.enqueue(
            "process", media["id"], process_key, json.dumps(process_payload))

    def _notify_download_started(self, job_id: int | None, channel_id: str | None,
                                 title: str, account_id: int | None = None) -> None:
        """Ring the desktop bell as soon as the download starts."""
        sound_path = ""
        with self.db.connect() as connection:
            account = (
                connection.execute(
                    "SELECT * FROM tiktok_accounts WHERE id=?", (int(account_id),)
                ).fetchone()
                if account_id else channel_account(connection, channel_id)
            )
            if account and "notification_sound" in account.keys():
                sound_path = str(account["notification_sound"] or "").strip()
        if play_notification_bell(
                sound_path,
                self.settings.media_binary("ffmpeg"),
                int(getattr(self.settings, "notification_bell_seconds", 15) or 15)):
            self.db.event(
                job_id, "INFO",
                f"Thông báo: đã phát chuông bắt đầu tải video: {title}")
        else:
            self.db.event(
                job_id, "WARNING",
                "Thông báo: không phát được chuông bắt đầu tải video")

    def _source_orientation_filter(self) -> str:
        value = str(getattr(self.settings, "source_orientation_filter",
                    "both") or "both").strip().lower()
        return value if value in {"both", "landscape", "portrait"} else "both"

    def _channel_video_type(self, channel_id: str | None) -> str:
        if not channel_id:
            return "all"
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT s.video_type FROM channel_route_sources s
                JOIN channel_routes r ON r.id=s.route_id AND r.active=1
                WHERE s.channel_id=? ORDER BY r.id LIMIT 1""",
                (channel_id,),
            ).fetchone()
        value = str(row["video_type"] or "all").strip().lower() if row else "all"
        return value if value in VIDEO_TYPE_FILTERS else "all"

    @classmethod
    def _metadata_duration(cls, info: dict | None) -> float | None:
        if not isinstance(info, dict):
            return None
        try:
            return float(info.get("duration"))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _video_type_allowed(duration: float | None, dimensions: tuple[int, int] | None,
                            video_filter: str) -> bool:
        # Cannot classify without a duration: keep the video rather than drop it.
        if video_filter == "all" or duration is None:
            return True
        return video_kind(duration, dimensions) == video_filter

    def _skip_for_video_type(self, job, media, duration: float | None,
                             dimensions: tuple[int, int] | None,
                             video_filter: str, source: str) -> None:
        kind = video_kind(duration, dimensions)
        label = "video short" if kind == "short" else "video dài"
        message = (
            f"Download: bỏ qua {label} từ {source} vì kênh chỉ tải "
            f"{self._video_type_filter_label(video_filter)}"
        )
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE media_items SET status='skipped',error_message=?,updated_at=? WHERE id=?",
                (message, utc_now(), media["id"]),
            )
        self.db.event(job["id"] if job and "id" in job.keys()
                      else None, "INFO", message)

    def _duration(self, source: Path) -> float | None:
        try:
            result = subprocess.run(
                [self.settings.media_binary("ffprobe"), "-v", "error",
                 "-show_entries", "format=duration", "-of",
                 "default=nw=1:nk=1", str(source)],
                capture_output=True, text=True, check=True, timeout=60,
                **_hidden_subprocess_kwargs(),
            )
            return float(result.stdout.strip())
        except Exception:
            return None

    @staticmethod
    def _video_type_filter_label(video_filter: str) -> str:
        return {
            "long": "video dài",
            "short": "video short",
        }.get(video_filter, "mọi loại video")

    @classmethod
    def _metadata_dimensions(cls, info: dict | None) -> tuple[int, int] | None:
        if not isinstance(info, dict):
            return None
        direct = cls._dimension_pair(info)
        if direct:
            return direct
        for key in ("requested_formats", "formats"):
            candidates: list[tuple[int, int]] = []
            for item in info.get(key) or []:
                pair = cls._dimension_pair(item)
                if pair:
                    candidates.append(pair)
            if candidates:
                return max(candidates, key=lambda pair: pair[0] * pair[1])
        return None

    @staticmethod
    def _dimension_pair(value: dict | None) -> tuple[int, int] | None:
        if not isinstance(value, dict):
            return None
        try:
            width = int(value.get("width") or 0)
            height = int(value.get("height") or 0)
        except (TypeError, ValueError):
            return None
        if width > 0 and height > 0:
            return width, height
        return None

    def _skip_for_orientation(self, job, media, dimensions: tuple[int, int] | None,
                              orientation_filter: str, source: str) -> None:
        orientation = self._orientation_name(dimensions)
        message = (
            f"Download: bỏ qua video vì hướng {orientation} từ {source} không khớp bộ lọc "
            f"{self._orientation_filter_label(orientation_filter)}"
        )
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE media_items SET status='skipped',error_message=?,updated_at=? WHERE id=?",
                (message, utc_now(), media["id"]),
            )
        self.db.event(job["id"] if job and "id" in job.keys()
                      else None, "INFO", message)

    def _dimensions(self, source: Path) -> tuple[int, int] | None:
        try:
            result = subprocess.run(
                [
                    self.settings.media_binary("ffprobe"),
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height",
                    "-of",
                    "csv=s=x:p=0",
                    str(source),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
                **_hidden_subprocess_kwargs(),
            )
            width_text, height_text = result.stdout.strip().split("x", 1)
            width, height = int(width_text), int(height_text)
            if width > 0 and height > 0:
                return width, height
        except Exception:
            return None
        return None

    @staticmethod
    def _orientation_allowed(dimensions: tuple[int, int] | None, orientation_filter: str) -> bool:
        if orientation_filter == "both" or not dimensions:
            return True
        width, height = dimensions
        if orientation_filter == "landscape":
            return width > height
        if orientation_filter == "portrait":
            return height > width
        return True

    @staticmethod
    def _orientation_name(dimensions: tuple[int, int] | None) -> str:
        if not dimensions:
            return "không xác định"
        width, height = dimensions
        if width > height:
            return f"ngang ({width}x{height})"
        if height > width:
            return f"dọc ({width}x{height})"
        return f"vuông ({width}x{height})"

    @staticmethod
    def _orientation_filter_label(orientation_filter: str) -> str:
        return {
            "landscape": "chỉ video ngang",
            "portrait": "chỉ video dọc",
            "both": "cả ngang và dọc",
        }.get(orientation_filter, "cả ngang và dọc")


@dataclass(frozen=True)
class ProcessingOptions:
    segment_seconds: int
    aspect_ratio: str
    zoom_percent: int
    speed: float
    background_path: str = ""
    zoom_width_percent: int | None = None
    zoom_height_percent: int | None = None
    account_id: int | None = None
    output_dir: str = ""
    caption_mode: str = "fixed"
    caption_text: str = ""
    notification_sound: str = ""
    split_enabled: bool | None = None
    overlay_enabled: bool | None = None
    trim_start_seconds: int = 0
    trim_end_seconds: int = 0

    def zoom_pair(self) -> tuple[int, int]:
        width = self.zoom_width_percent if self.zoom_width_percent is not None else self.zoom_percent
        height = self.zoom_height_percent if self.zoom_height_percent is not None else self.zoom_percent
        return (
            max(0, min(300, int(width if width is not None else 100))),
            max(0, min(300, int(height if height is not None else 100))),
        )


@dataclass(frozen=True)
class VideoBox:
    canvas_width: int
    canvas_height: int
    video_width: int
    video_height: int
    video_x: int
    video_y: int

    @property
    def video_bottom(self) -> int:
        return self.video_y + self.video_height


class ProcessHandler:
    ASPECT_SIZES = {
        "9:16": (1080, 1920),
        "4:5": (1080, 1350),
        "1:1": (1080, 1080),
        "16:9": (1920, 1080),
    }

    def __init__(self, database: Database, settings: Settings):
        self.db, self.settings = database, settings
        self._encoder_cache: str | None = None

    def run(self, job) -> None:
        payload = json.loads(job["payload"])
        with self.db.connect() as connection:
            source_row = connection.execute(
                "SELECT * FROM artifacts WHERE id=?", (payload["artifact_id"],)).fetchone()
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (job["media_item_id"],)).fetchone()
        if not source_row or not Path(source_row["path"]).is_file():
            raise RuntimeError("Download artifact bị thiếu")
        source = Path(source_row["path"])
        test_account_id = payload.get("test_account_id")
        is_test = bool(payload.get("is_test"))
        options = self._processing_options(
            media["channel_id"] if media else None,
            account_id=test_account_id,
        )
        output = Path(options.output_dir or self.settings.output_dir)
        output.mkdir(parents=True, exist_ok=True)
        duration = self._duration(source)
        if video_kind(duration, self._dimensions(source)) == "short":
            # Shorts already carry their own text; never burn the title caption in.
            self.db.event(
                job["id"], "INFO",
                "Video short: không chèn caption overlay lên video")
            options = replace(options, overlay_enabled=False)
        segments = []
        trim_start = max(0.0, float(options.trim_start_seconds or 0))
        trim_end = max(0.0, float(options.trim_end_seconds or 0))
        if trim_start + trim_end >= duration - 0.5:
            self.db.event(
                job["id"],
                "WARNING",
                f"Bỏ đầu {trim_start:g}s + bỏ cuối {trim_end:g}s vượt thời lượng video "
                f"{duration:.1f}s; bỏ qua cắt đầu/cuối",
            )
            trim_start = trim_end = 0.0
        trimmed_duration = duration - trim_start - trim_end
        effective_duration = trimmed_duration / options.speed
        split_enabled = (
            self.settings.split_enabled
            if options.split_enabled is None else bool(options.split_enabled)
        )
        total_parts = self.part_count_for_duration(
            effective_duration,
            getattr(self.settings, "split_threshold_seconds", None),
        ) if split_enabled else 1
        average_settings = list(
            getattr(self.settings, "split_average_seconds_by_parts", None) or [])
        average_seconds = 0
        if 2 <= total_parts <= 5 and total_parts - 2 < len(average_settings):
            average_seconds = max(0, int(average_settings[total_parts - 2] or 0))
        processed_duration = effective_duration
        if total_parts > 1 and average_seconds > 0:
            target_duration = float(average_seconds * total_parts)
            if target_duration < effective_duration:
                processed_duration = target_duration
                self.db.event(
                    job["id"],
                    "INFO",
                    f"Cắt theo thời gian trung bình: {average_seconds}s × "
                    f"{total_parts} phần = {target_duration:.0f}s; bỏ "
                    f"{effective_duration - target_duration:.1f}s cuối video",
                )
        segment_ranges = self.segment_ranges_for_parts(
            processed_duration, total_parts)
        trim_note = (
            f", bỏ đầu={trim_start:g}s, bỏ cuối={trim_end:g}s, duration sau cắt={trimmed_duration:.1f}s"
            if trim_start or trim_end else "")
        average_note = (
            f", giới hạn trung bình={processed_duration:.1f}s"
            if processed_duration < effective_duration else "")
        self.db.event(
            job["id"],
            "INFO",
            f"Process: duration gốc={duration:.1f}s{trim_note}, speed={options.speed:.3g}x, duration sau speed={effective_duration:.1f}s{average_note}, parts={total_parts}, output={output}",
        )
        prepared_caption: str | None = None
        prepared_title_based = False
        caption_account = self._resolve_upload_account(media["id"], test_account_id)
        # Caption/AI is generated even for paused accounts; paused only blocks upload tasks.
        if caption_account:
            prepared_caption, used_ai, prepared_title_based = self._base_upload_caption(
                media["title"] or "", caption_account)
            if used_ai:
                self.db.event(
                    job["id"],
                    "INFO",
                    f"AI đã sinh caption/hashtag cho video: {media['title']}\n{prepared_caption}",
                )
        if prepared_caption:
            # Caption is generated during process, so persist it even when the
            # account is paused and no upload_task will be created.
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE media_items SET caption=?,updated_at=? WHERE id=?",
                    (prepared_caption, utc_now(), media["id"]),
                )
        for index, (output_start, output_length) in enumerate(segment_ranges, start=1):
            destination = self.output_path(
                output, media["title"] or "", index)
            render_started = time.monotonic()
            self._render(
                source,
                destination,
                trim_start + output_start * options.speed,
                output_length * options.speed
                if (total_parts > 1 or trim_end > 0) else None,
                media["title"] or "",
                index,
                total_parts,
                options,
            )
            render_elapsed = format_elapsed_seconds(
                time.monotonic() - render_started)
            LOGGER.info(
                "Process part %s/%s done: %s", index, total_parts, destination)
            account_label = (
                f" | Tài khoản TikTok: {caption_account['name']}"
                if caption_account else "")
            self.db.event(
                job["id"],
                "INFO",
                f"Xử lý xong phần {index}/{total_parts}: {destination.name} — sẵn sàng đăng TikTok{account_label} ({destination}) | Thời gian cắt: {render_elapsed}",
            )
            segments.append((index, destination))
        with self.db.connect() as connection:
            for index, path in segments:
                connection.execute(
                    """INSERT OR IGNORE INTO artifacts(media_item_id,kind,path,segment_index,size_bytes)
                    VALUES (?,?,?,?,?)""", (media["id"], "rendered", str(path), index, path.stat().st_size)
                )
            connection.execute(
                "UPDATE media_items SET status='processed',updated_at=? WHERE id=?", (utc_now(), media["id"]))
        self._route_uploads(
            media["id"], media["title"] or "",
            account_id=test_account_id, is_test=is_test,
            base_caption=prepared_caption, title_based=prepared_title_based)

    def _processing_options(self, channel_id: str | None,
                            account_id: int | None = None) -> ProcessingOptions:
        row = None
        with self.db.connect() as connection:
            if account_id:
                row = connection.execute(
                    """SELECT a.*, '' AS route_background_path,
                              1 AS route_follow_account,
                              0 AS route_speed, 'all' AS route_video_type
                       FROM tiktok_accounts a WHERE a.id=?""",
                    (int(account_id),),
                ).fetchone()
                if not row:
                    raise RuntimeError("Tài khoản TikTok của video dùng link không tồn tại")
            else:
                row = channel_account(connection, channel_id)
        default_zoom = max(
            0, min(300, int(self.settings.video_zoom_percent if self.settings.video_zoom_percent is not None else 100)))
        default_speed = max(0.25, min(4.0, float(self.settings.video_speed or 1.0)))
        if row:
            # follow_account=1: speed/zoom/trim come from the TikTok account.
            # follow_account=0: use the per-channel values below.
            if bool(row["route_follow_account"]):
                speed = float(row["speed"] if row["speed"] is not None else default_speed)
                zoom_width = int(
                    row["zoom_width_percent"] if row["zoom_width_percent"] is not None else default_zoom)
                zoom_height = int(
                    row["zoom_height_percent"] if row["zoom_height_percent"] is not None else default_zoom)
                trim_start = max(0, int(row["trim_start_seconds"] or 0))
                trim_end = max(0, int(row["trim_end_seconds"] or 0))
            else:
                route_speed = float(row["route_speed"] or 0)
                speed = route_speed if route_speed > 0 else float(
                    row["speed"] if row["speed"] is not None else default_speed)
                zoom_width = int(
                    row["route_zoom_width"] if row["route_zoom_width"] is not None else default_zoom)
                zoom_height = int(
                    row["route_zoom_height"] if row["route_zoom_height"] is not None else default_zoom)
                trim_start = max(0, int(row["route_trim_start"] or 0))
                trim_end = max(0, int(row["route_trim_end"] or 0))
            background_path = str(
                row["background_path"] or row["route_background_path"]
                or self.settings.video_background_path or "").strip()
            output_dir = str(row["output_dir"] or self.settings.output_dir)
            split_enabled = (
                self.settings.split_enabled if row["split_enabled"] is None
                else bool(row["split_enabled"])
            )
            overlay_enabled = (
                self.settings.overlay_text_enabled if row["overlay_enabled"] is None
                else bool(row["overlay_enabled"])
            )
            return ProcessingOptions(
                segment_seconds=max(5, int(self.settings.segment_seconds or 60)),
                aspect_ratio="9:16",
                zoom_percent=max(0, min(300, zoom_width)),
                speed=max(0.25, min(4.0, speed)),
                background_path=background_path,
                zoom_width_percent=max(0, min(300, zoom_width)),
                zoom_height_percent=max(0, min(300, zoom_height)),
                account_id=int(row["id"]),
                output_dir=output_dir,
                caption_mode=str(row["caption_mode"] or "fixed"),
                caption_text=str(row["caption_text"] or ""),
                notification_sound=str(row["notification_sound"] or ""),
                split_enabled=split_enabled,
                overlay_enabled=overlay_enabled,
                trim_start_seconds=trim_start,
                trim_end_seconds=trim_end,
            )
        return ProcessingOptions(
            segment_seconds=max(5, int(self.settings.segment_seconds or 60)),
            aspect_ratio="9:16",
            zoom_percent=default_zoom,
            speed=default_speed,
            background_path=str(self.settings.video_background_path or "").strip(),
            zoom_width_percent=default_zoom,
            zoom_height_percent=default_zoom,
            output_dir=self.settings.output_dir,
            split_enabled=bool(self.settings.split_enabled),
            overlay_enabled=bool(self.settings.overlay_text_enabled),
        )

    @staticmethod
    def part_count_for_duration(duration: float,
                                thresholds: list[float] | tuple[float, ...] | None = None) -> int:
        """Map the speed-adjusted duration to the configured number of parts."""
        limits: list[float] = []
        for value in thresholds or SPLIT_THRESHOLDS_SECONDS:
            try:
                limits.append(max(1.0, float(value)))
            except (TypeError, ValueError):
                continue
        limits = sorted(limits) or list(SPLIT_THRESHOLDS_SECONDS)
        if duration < limits[0]:
            return 1
        for index, threshold in enumerate(limits[1:], start=2):
            if duration < threshold:
                return index
        return min(MAX_VIDEO_PARTS, len(limits) + 1)

    @staticmethod
    def segment_ranges_for_parts(duration: float, parts: int) -> list[tuple[float, float]]:
        """Split into near-equal parts with a small deliberate length difference.

        Offsets stay within roughly 5% of the average part; the first part is
        always shorter than average so it is ready to upload soonest, and the
        last part absorbs the remainder so the total still matches the source.
        """
        parts = max(1, min(MAX_VIDEO_PARTS, int(parts)))
        if duration <= 0 or parts == 1:
            return [(0.0, max(0.0, duration))]
        base = duration / parts
        offsets = (-0.03, 0.05, 0.04, -0.02)
        ranges: list[tuple[float, float]] = []
        start = 0.0
        for index in range(parts - 1):
            length = base * (1.0 + offsets[index])
            ranges.append((start, length))
            start += length
        ranges.append((start, duration - start))
        return ranges

    @staticmethod
    def safe_filename(value: str) -> str:
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value or "").strip().rstrip(" .")
        return value[:180] or "video"

    @classmethod
    def output_path(cls, output_dir: Path, title: str, part: int) -> Path:
        return Path(output_dir) / f"{cls.safe_filename(title)}_{part}.mp4"

    def _output_group(self, channel_id: str | None) -> str:
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT a.name FROM channel_route_sources s
                JOIN channel_routes r ON r.id=s.route_id AND r.active=1
                JOIN tiktok_accounts a ON a.id=r.account_id AND a.active=1
                WHERE s.channel_id=? ORDER BY r.id LIMIT 1""",
                (channel_id,),
            ).fetchone()
        return self.safe_folder_name(row["name"] if row else (channel_id or "unknown"))

    @staticmethod
    def safe_folder_name(value: str) -> str:
        value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_",
                       value).strip().rstrip(".")
        return value or "unknown"

    def _duration(self, source: Path) -> float:
        result = subprocess.run(
            [self.settings.media_binary("ffprobe"), "-v", "error", "-show_entries",
             "format=duration", "-of", "default=nw=1:nk=1", str(source)],
            capture_output=True, text=True, check=True, timeout=60, **_hidden_subprocess_kwargs(),
        )
        return float(result.stdout.strip())

    def _dimensions(self, source: Path) -> tuple[int, int] | None:
        try:
            result = subprocess.run(
                [
                    self.settings.media_binary("ffprobe"),
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height",
                    "-of",
                    "csv=s=x:p=0",
                    str(source),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
                **_hidden_subprocess_kwargs(),
            )
            width_text, height_text = result.stdout.strip().split("x", 1)
            width, height = int(width_text), int(height_text)
            if width > 0 and height > 0:
                return width, height
        except Exception:
            return None
        return None

    def _probe_video_encoder(self, name: str) -> bool:
        codec, codec_args = VIDEO_ENCODER_ARGS[name]
        if name.startswith("cuda"):
            cuda_filter = (
                "format=nv12,hwupload_cuda,"
                "scale_cuda=256:256:force_original_aspect_ratio=decrease,"
                "pad_cuda=256:256:0:0:black"
            )
            command = [
                self.settings.media_binary("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=256x256:r=1", "-frames:v", "1",
                "-vf", cuda_filter, "-an", "-c:v", codec, *codec_args, "-f", "null", "-",
            ]
        else:
            command = [
                self.settings.media_binary("ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=256x256:r=1", "-frames:v", "1",
                "-an", "-c:v", codec, *codec_args, "-f", "null", "-",
            ]
        try:
            result = subprocess.run(
                command, capture_output=True, timeout=20, **_hidden_subprocess_kwargs())
            return result.returncode == 0
        except Exception:
            return False

    def _video_encoder_args(self) -> tuple[str, str, list[str]]:
        choice = str(getattr(self.settings, "video_encoder", "cpu") or "cpu").strip().lower()
        if choice == "nvidia":
            choice = "cuda"
        if choice == "auto":
            if self._encoder_cache is None:
                self._encoder_cache = next(
                    (name for name in AUTO_ENCODER_ORDER if self._probe_video_encoder(name)),
                    "cpu",
                )
            choice = self._encoder_cache
        if choice not in VIDEO_ENCODER_ARGS:
            choice = "cpu"
        codec, codec_args = VIDEO_ENCODER_ARGS[choice]
        return choice, codec, list(codec_args)

    def _render(self, source: Path, destination: Path, start: float, length: float | None,
                title: str = "", part: int = 1, total_parts: int = 1,
                options: ProcessingOptions | None = None) -> None:
        options = options or ProcessingOptions(
            max(5, int(self.settings.segment_seconds)),
            "9:16",
            max(0, min(300, int(getattr(self.settings, "video_zoom_percent", 100)))),
            max(0.25, min(4.0, float(getattr(self.settings, "video_speed", 1.0) or 1.0))),
            str(getattr(self.settings, "video_background_path", "") or ""),
        )
        zoom_width, zoom_height = options.zoom_pair()
        encoder_name, codec, codec_args = self._video_encoder_args()
        overlay_enabled = (
            bool(self.settings.overlay_text_enabled)
            if options.overlay_enabled is None else bool(options.overlay_enabled)
        )
        source_dimensions = (
            self._dimensions(source)
            if overlay_enabled and options.aspect_ratio in self.ASPECT_SIZES
            else None
        )
        video_box = self.scaled_video_box(
            source_dimensions, options.aspect_ratio, zoom_width, zoom_height)
        base_video_filter = self.video_filter(
            options.aspect_ratio, zoom_width, zoom_height)
        speed_changed = abs(options.speed - 1.0) > 0.001
        video_filters: list[str] = []
        if speed_changed:
            video_filters.append(f"setpts=PTS/{options.speed:.6g}")
        if base_video_filter:
            video_filters.append(base_video_filter)
        temporary_files: list[Path] = []
        caption_image: Path | None = None
        caption_x = caption_y = 0
        overlay_fallback = False
        if overlay_enabled:
            caption_text = self.caption_overlay_text(title, part, total_parts)
            try:
                caption_image, caption_x, caption_y = self.caption_overlay_image(
                    destination, caption_text, options.aspect_ratio, video_box,
                    opaque=encoder_name.startswith("cuda"))
                temporary_files.append(caption_image)
            except Exception as exc:
                overlay_fallback = True
                LOGGER.exception("Cannot render caption overlay image: %s", exc)
                overlay_filters, text_files = self.overlay_filters(
                    destination, title, part, total_parts, video_box)
                video_filters.extend(overlay_filters)
                temporary_files.extend(text_files)
        background = Path(
            options.background_path) if options.background_path else None
        use_background = bool(background and background.is_file(
        ) and self.ASPECT_SIZES.get(options.aspect_ratio))
        if destination.is_file() and destination.stat().st_size > 0 and not video_filters and not use_background and not caption_image and start == 0 and length is None:
            return
        command = [self.settings.media_binary(
            "ffmpeg"), "-y", "-ss", str(start)]
        if length is not None:
            command += ["-t", str(length)]
        command += ["-i", str(source)]
        if use_background:
            if background.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                command += ["-loop", "1", "-i", str(background)]
            else:
                command += ["-stream_loop", "-1", "-i", str(background)]
        if caption_image:
            command += ["-i", str(caption_image)]
            caption_index = 2 if use_background else 1
            if use_background:
                graph = self.background_video_filter(
                    options, [], output_label="base")
            else:
                graph = f"[0:v]{','.join(video_filters) or 'null'}[base]"
            graph += f";[base][{caption_index}:v]overlay={caption_x}:{caption_y}[v]"
            command += ["-filter_complex", graph, "-map", "[v]", "-map", "0:a?"]
        elif use_background:
            command += ["-filter_complex", self.background_video_filter(
                options, []), "-map", "[v]", "-map", "0:a?"]
        elif video_filters:
            command += ["-vf", ",".join(video_filters)]
        if speed_changed:
            command += ["-af", self.audio_speed_filter(options.speed)]
        cuda_command: list[str] | None = None
        if encoder_name.startswith("cuda") and not use_background and not overlay_fallback and base_video_filter:
            cuda_filter = self.cuda_video_filter(
                options.aspect_ratio, zoom_width, zoom_height)
            if cuda_filter:
                cuda_command = [
                    self.settings.media_binary("ffmpeg"), "-y",
                    "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                    "-ss", str(start),
                ]
                if length is not None:
                    cuda_command += ["-t", str(length)]
                cuda_command += ["-i", str(source)]
                if caption_image:
                    cuda_command += ["-loop", "1", "-i", str(caption_image)]
                speed_prefix = (
                    f"setpts=PTS/{options.speed:.6g}," if speed_changed else "")
                if caption_image:
                    graph = (
                        f"[1:v]format=nv12,hwupload_cuda[cap];"
                        f"[0:v]{speed_prefix}{cuda_filter}[base];"
                        f"[base][cap]overlay_cuda={caption_x}:{caption_y}[v]"
                    )
                else:
                    graph = f"[0:v]{speed_prefix}{cuda_filter}[v]"
                cuda_command += ["-filter_complex", graph, "-map", "[v]", "-map", "0:a?"]
                if speed_changed:
                    cuda_command += ["-af", self.audio_speed_filter(options.speed)]
                if length is not None:
                    cuda_command += ["-t", str(max(0.1, float(length) / options.speed))]
                elif caption_image:
                    cuda_command += ["-shortest"]
                cuda_command += ["-c:v", codec, *codec_args, "-c:a", "aac",
                                 "-movflags", "+faststart", str(destination)]
        output_args = ["-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(destination)]
        output_seconds = float(length) / options.speed if length is not None else None
        # GPU/CPU encode normally finishes within a few times the output length.
        # A watchdog timeout stops a driver-level ffmpeg hang instead of waiting 2 hours.
        cuda_timeout = max(300.0, output_seconds) if output_seconds else 900.0
        cpu_timeout = max(900.0, output_seconds * 4) if output_seconds else 3600.0
        try:
            if cuda_command is not None:
                try:
                    run_tracked(cuda_command, capture_output=True, check=True,
                                timeout=cuda_timeout, **_hidden_subprocess_kwargs())
                    return
                except subprocess.TimeoutExpired:
                    LOGGER.warning(
                        "Pipeline CUDA treo quá %.0fs, hủy và chuyển sang CPU (libx264)", cuda_timeout)
                    encoder_name = "cpu"
                    codec, codec_args = VIDEO_ENCODER_ARGS["cpu"]
                except subprocess.CalledProcessError:
                    LOGGER.exception("Pipeline CUDA lỗi, chuyển sang CPU (libx264)")
                    encoder_name = "cpu"
                    codec, codec_args = VIDEO_ENCODER_ARGS["cpu"]
            encode_command = command + ["-c:v", codec, *codec_args] + output_args
            try:
                run_tracked(encode_command, capture_output=True, check=True,
                            timeout=cpu_timeout, **_hidden_subprocess_kwargs())
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"ffmpeg không phản hồi sau {cpu_timeout:.0f}s khi xử lý {destination.name}") from exc
            except subprocess.CalledProcessError:
                if encoder_name == "cpu":
                    raise
                LOGGER.exception("Bộ mã hóa %s lỗi, chuyển sang CPU (libx264)", encoder_name)
                cpu_codec, cpu_args = VIDEO_ENCODER_ARGS["cpu"]
                run_tracked(command + ["-c:v", cpu_codec, *cpu_args] + output_args,
                            capture_output=True, check=True,
                            timeout=cpu_timeout, **_hidden_subprocess_kwargs())
        except Exception:
            # A killed/hung ffmpeg leaves a truncated mp4; remove it so a retry cannot reuse it.
            destination.unlink(missing_ok=True)
            raise
        finally:
            for path in temporary_files:
                path.unlink(missing_ok=True)

    @classmethod
    def caption_overlay_text(cls, title: str, part: int, total_parts: int) -> str:
        title = (title or "").strip() or " "
        if total_parts > 1:
            return f"{title} ({part})"
        return title

    def overlay_font_path(self) -> Path:
        if self.settings.overlay_font_path:
            return Path(self.settings.overlay_font_path)
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for name in ("arialbd.ttf", "arial.ttf"):
            candidate = fonts / name
            if candidate.is_file():
                return candidate
        return fonts / "arial.ttf"

    def caption_font(self, text: str, size: int):
        """Pick the rounded caption font when it covers the title glyphs."""
        from PIL import ImageFont

        if self.settings.overlay_font_path:
            configured = Path(self.settings.overlay_font_path)
            if configured.is_file():
                try:
                    return ImageFont.truetype(str(configured), size)
                except Exception:
                    pass
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        candidates = [
            fonts / name for name in ("arialbd.ttf", "arial.ttf")
        ]
        for path in candidates:
            if not path.is_file():
                continue
            try:
                font = ImageFont.truetype(str(path), size)
            except Exception:
                continue
            if self.font_covers_text(font, text):
                return font
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    @staticmethod
    def font_covers_text(font, text: str) -> bool:
        try:
            missing = font.getmask("\uFFFF")
            missing_signature = (missing.size, bytes(missing))
            for character in set(text or ""):
                if character in "\n\r\t ":
                    continue
                mask = font.getmask(character)
                if (mask.size, bytes(mask)) == missing_signature:
                    return False
            return True
        except Exception:
            return False

    @staticmethod
    def wrap_caption_lines(text: str, font, draw, max_width: int, max_lines: int = 3) -> list[str]:
        """Wrap caption text to the canvas width, keeping at most max_lines rows."""
        lines: list[str] = []
        for paragraph in (text or " ").split("\n"):
            words = paragraph.split()
            if not words:
                lines.append("")
                continue
            current = ""
            for word in words:
                if not current and draw.textlength(word, font=font) > max_width:
                    chunk = ""
                    for character in word:
                        if chunk and draw.textlength(chunk + character, font=font) > max_width:
                            lines.append(chunk)
                            chunk = character
                        else:
                            chunk += character
                    if chunk:
                        current = chunk
                    continue
                candidate = f"{current} {word}".strip()
                if current and draw.textlength(candidate, font=font) > max_width:
                    lines.append(current)
                    current = word
                else:
                    current = candidate
            if current:
                lines.append(current)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > max_width:
                lines[-1] = lines[-1][:-1]
            lines[-1] = lines[-1].rstrip() + "…"
        return lines or [" "]

    def caption_overlay_image(self, destination: Path, text: str, aspect_ratio: str,
                              video_box: VideoBox | None = None,
                              opaque: bool = False) -> tuple[Path, int, int]:
        """Render the white rounded caption plate as a PNG; opaque for CUDA overlay."""
        from PIL import Image, ImageDraw, ImageFont

        canvas_width, canvas_height = (
            (video_box.canvas_width, video_box.canvas_height) if video_box
            else self.ASPECT_SIZES.get(aspect_ratio, (1080, 1920))
        )
        font_size = max(16, int(self.settings.overlay_font_size or 56))
        font = self.caption_font(text, font_size)
        padding = 10
        measuring = Image.new("RGBA", (1, 1))
        draw = ImageDraw.Draw(measuring)
        lines = self.wrap_caption_lines(
            text, font, draw, max(64, int(canvas_width * 0.9)))
        block = "\n".join(lines)
        bbox = draw.multiline_textbbox((0, 0), block, font=font, spacing=10, align="center")
        width = max(2, int(bbox[2] - bbox[0] + 2 * padding))
        height = max(2, int(bbox[3] - bbox[1] + 2 * padding))
        image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        painter = ImageDraw.Draw(image)
        painter.rounded_rectangle(
            (0, 0, width - 1, height - 1), radius=18, fill=(255, 255, 255, 255))
        painter.multiline_text(
            (padding - bbox[0], padding - bbox[1]), block, font=font,
            fill=(0, 0, 0, 255), spacing=10, align="center",
        )
        path = destination.with_name(destination.stem + ".caption.png")
        if opaque:
            flat = Image.new("RGB", image.size, (255, 255, 255))
            flat.paste(image, mask=image.getchannel("A"))
            image = flat
        image.save(path)
        x = max(0, (canvas_width - width) // 2)
        # Keep the caption below TikTok's top navigation ("For You" header).
        safe_top = int(canvas_height * 0.16)
        y = (video_box.video_y - height - 8) if video_box else safe_top
        y = max(safe_top, y)
        return path, x, y

    def overlay_filters(self, destination: Path, title: str, part: int, total_parts: int,
                        video_box: VideoBox | None = None) -> tuple[list[str], list[Path]]:
        """Fallback drawtext overlay used only when Pillow cannot render the plate."""
        font = self.overlay_font_path()
        common = [
            "fontcolor=black",
            f"fontsize={max(16, int(self.settings.overlay_font_size or 56))}",
            "box=1",
            "boxcolor=white",
            "boxborderw=8",
        ]
        if font.is_file():
            common.insert(0, f"fontfile='{self.escape_filter_path(font)}'")
        text_file = destination.with_name(destination.stem + ".caption.txt")
        text = self.caption_overlay_text(title, part, total_parts)
        text_file.write_text(text, encoding="utf-8")
        safe_top = int((video_box.canvas_height if video_box else 1920) * 0.16)
        y = f"max({safe_top}\\,{video_box.video_y}-text_h-8)" if video_box else str(safe_top)
        filter_text = "drawtext=" + ":".join(
            [f"textfile='{self.escape_filter_path(text_file)}'", *common,
             "x=(w-text_w)/2", f"y={y}"])
        return [filter_text], [text_file]

    @staticmethod
    def escape_filter_path(path: Path) -> str:
        return path.resolve().as_posix().replace(":", r"\:").replace("'", r"\'")

    @classmethod
    def video_filter(cls, aspect_ratio: str, zoom_percent: int = 100,
                     zoom_height_percent: int | None = None) -> str:
        size = cls.ASPECT_SIZES.get(aspect_ratio)
        if not size:
            return ""
        width, height = size
        zoom_width = max(
            0, min(300, int(zoom_percent if zoom_percent is not None else 100))) / 100
        zoom_height = max(0, min(300, int(
            zoom_height_percent if zoom_height_percent is not None else zoom_percent))) / 100
        if abs(zoom_width - zoom_height) < 0.0001:
            target_width = max(2, int(width * zoom_width) // 2 * 2)
            target_height = max(2, int(height * zoom_height) // 2 * 2)
            if zoom_width <= 1.0:
                return (
                    f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
                )
            return (
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
            )
        zoom_width_expr = (
            "2" if zoom_width == 0 else f"trunc(iw*{zoom_width:.6g}/2)*2")
        zoom_height_expr = (
            "2" if zoom_height == 0 else f"trunc(ih*{zoom_height:.6g}/2)*2")
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"scale={zoom_width_expr}:{zoom_height_expr},"
            f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
        )

    @classmethod
    def cuda_video_filter(cls, aspect_ratio: str, zoom_percent: int = 100,
                          zoom_height_percent: int | None = None) -> str:
        """GPU filter chain; crop/pad fall back to CPU only when zoom needs cropping."""
        size = cls.ASPECT_SIZES.get(aspect_ratio)
        if not size:
            return ""
        width, height = size
        zoom_width = max(
            0, min(300, int(zoom_percent if zoom_percent is not None else 100))) / 100
        zoom_height = max(0, min(300, int(
            zoom_height_percent if zoom_height_percent is not None else zoom_percent))) / 100
        if abs(zoom_width - zoom_height) < 0.0001:
            target_width = max(2, int(width * zoom_width) // 2 * 2)
            target_height = max(2, int(height * zoom_height) // 2 * 2)
            if zoom_width <= 1.0:
                return (
                    f"scale_cuda={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                    f"pad_cuda={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
                )
            return (
                f"scale_cuda={target_width}:{target_height}:force_original_aspect_ratio=decrease,"
                f"hwdownload,format=nv12,"
                f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,hwupload_cuda"
            )
        zoom_width_expr = (
            "2" if zoom_width == 0 else f"trunc(iw*{zoom_width:.6g}/2)*2")
        zoom_height_expr = (
            "2" if zoom_height == 0 else f"trunc(ih*{zoom_height:.6g}/2)*2")
        return (
            f"scale_cuda={width}:{height}:force_original_aspect_ratio=decrease,"
            f"hwdownload,format=nv12,"
            f"scale={zoom_width_expr}:{zoom_height_expr},"
            f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,hwupload_cuda"
        )

    @classmethod
    def scaled_video_box(cls, source_dimensions: tuple[int, int] | None, aspect_ratio: str,
                         zoom_percent: int = 100,
                         zoom_height_percent: int | None = None) -> VideoBox | None:
        size = cls.ASPECT_SIZES.get(aspect_ratio)
        if not size or not source_dimensions:
            return None
        canvas_width, canvas_height = size
        source_width, source_height = source_dimensions
        if source_width <= 0 or source_height <= 0:
            return None
        zoom_width = max(
            0, min(300, int(zoom_percent if zoom_percent is not None else 100))) / 100
        zoom_height = max(0, min(300, int(
            zoom_height_percent if zoom_height_percent is not None else zoom_percent))) / 100
        if abs(zoom_width - zoom_height) < 0.0001:
            fit_width = max(2, int(canvas_width * zoom_width) // 2 * 2)
            fit_height = max(2, int(canvas_height * zoom_height) // 2 * 2)
            scale = min(fit_width / source_width, fit_height / source_height)
            video_width = min(canvas_width, max(
                2, int(source_width * scale) // 2 * 2))
            video_height = min(canvas_height, max(
                2, int(source_height * scale) // 2 * 2))
        else:
            fit_scale = min(canvas_width / source_width,
                            canvas_height / source_height)
            base_width = source_width * fit_scale * zoom_width
            base_height = source_height * fit_scale * zoom_height
            video_width = min(canvas_width, max(
                2, int(base_width) // 2 * 2))
            video_height = min(canvas_height, max(
                2, int(base_height) // 2 * 2))
        return VideoBox(
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            video_width=video_width,
            video_height=video_height,
            video_x=(canvas_width - video_width) // 2,
            video_y=(canvas_height - video_height) // 2,
        )

    @classmethod
    def background_video_filter(cls, options: ProcessingOptions, tail_filters: list[str],
                                output_label: str = "v") -> str:
        width, height = cls.ASPECT_SIZES[options.aspect_ratio]
        zoom_width, zoom_height = options.zoom_pair()
        source_filters = []
        if abs(options.speed - 1.0) > 0.001:
            source_filters.append(f"setpts=PTS/{options.speed:.6g}")
        if zoom_width == zoom_height:
            target_width = max(2, int(width * zoom_width / 100) // 2 * 2)
            target_height = max(2, int(height * zoom_height / 100) // 2 * 2)
            source_filters.append(
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=decrease")
            if zoom_width > 100 or zoom_height > 100:
                source_filters.append(
                    f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2")
        else:
            zoom_width_expr = (
                "2" if zoom_width == 0 else f"trunc(iw*{zoom_width / 100:.6g}/2)*2")
            zoom_height_expr = (
                "2" if zoom_height == 0 else f"trunc(ih*{zoom_height / 100:.6g}/2)*2")
            source_filters.append(
                f"scale={width}:{height}:force_original_aspect_ratio=decrease")
            source_filters.append(f"scale={zoom_width_expr}:{zoom_height_expr}")
            source_filters.append(
                f"crop=min(iw\\,{width}):min(ih\\,{height}):(iw-ow)/2:(ih-oh)/2")
        source_filters.append("setsar=1")
        merged = (
            f"[1:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1[bg];"
            f"[0:v]{','.join(source_filters)}[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1"
        )
        if tail_filters:
            merged += "," + ",".join(tail_filters)
        return merged + f"[{output_label}]"

    @staticmethod
    def audio_speed_filter(speed: float) -> str:
        speed = max(0.25, min(4.0, float(speed or 1.0)))
        parts: list[float] = []
        while speed > 2.0:
            parts.append(2.0)
            speed /= 2.0
        while speed < 0.5:
            parts.append(0.5)
            speed /= 0.5
        parts.append(speed)
        return ",".join(f"atempo={part:.6g}" for part in parts)

    def _resolve_upload_account(self, media_id: int, account_id: int | None = None):
        with self.db.connect() as connection:
            if account_id:
                account = connection.execute(
                    "SELECT * FROM tiktok_accounts WHERE id=?",
                    (int(account_id),),
                ).fetchone()
                if not account:
                    raise RuntimeError("Tài khoản TikTok của video dùng link không tồn tại")
                return account
            media = connection.execute(
                "SELECT channel_id FROM media_items WHERE id=?", (media_id,)).fetchone()
            if not media:
                return None
            account = connection.execute(
                """SELECT a.* FROM channel_route_sources s
                JOIN channel_routes r ON r.id=s.route_id AND r.active=1
                JOIN tiktok_accounts a ON a.id=r.account_id
                WHERE s.channel_id=? ORDER BY r.id LIMIT 1""",
                (media["channel_id"],),
            ).fetchone()
            if not account:
                account = connection.execute(
                    "SELECT * FROM tiktok_accounts WHERE active=1 ORDER BY id LIMIT 1").fetchone()
            return account

    def _route_uploads(self, media_id: int, caption: str,
                       account_id: int | None = None, is_test: bool = False,
                       base_caption: str | None = None,
                       title_based: bool = False) -> None:
        queued: list[tuple[int, int]] = []
        test_message = ""
        account = self._resolve_upload_account(media_id, account_id)
        if account and not account_id and not bool(account["active"]):
            # Account is paused: still process locally, but never post.
            return
        with self.db.connect() as connection:
            artifacts = connection.execute(
                """SELECT * FROM artifacts WHERE media_item_id=? AND kind='rendered'
                ORDER BY COALESCE(segment_index,1), id""",
                (media_id,),
            ).fetchall()
            if not account:
                return
            total_parts = len(artifacts)
            if base_caption is None:
                base_caption, _, title_based = self._base_upload_caption(caption, account)
            for artifact in artifacts:
                part = int(artifact["segment_index"] or 1)
                upload_caption = self._caption_for_part(
                    base_caption or "", part, total_parts, title_based)
                connection.execute(
                    """INSERT INTO upload_tasks(
                         media_item_id,artifact_id,account_id,caption,status,is_test,created_at)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(artifact_id,account_id) DO UPDATE SET
                         caption=excluded.caption,
                         is_test=excluded.is_test,
                         status=CASE
                           WHEN excluded.is_test=1 THEN 'test_ready'
                           WHEN upload_tasks.status='test_ready' THEN 'pending'
                           ELSE upload_tasks.status END""",
                    (media_id, artifact["id"], account["id"], upload_caption,
                     "test_ready" if is_test else "pending", 1 if is_test else 0,
                     utc_now()),
                )
                task = connection.execute(
                    "SELECT id FROM upload_tasks WHERE artifact_id=? AND account_id=?",
                    (artifact["id"], account["id"]),
                ).fetchone()
                if not is_test:
                    queued.append((int(task["id"]), media_id))
            if is_test:
                test_message = (
                    f"Dùng link video: đã tạo {len(artifacts)} bản ghi hàng đợi "
                    f"cho tài khoản {account['name']}")
        if test_message:
            self.db.event(None, "INFO", test_message)
        for task_id, item_id in queued:
            self.db.enqueue(
                "upload", item_id, f"upload:{task_id}", json.dumps({"task_id": task_id}))

    def _upload_caption(self, title: str, part: int, account,
                        total_parts: int = 1,
                        base_caption: str | None = None) -> str:
        """Compose the TikTok description from the account caption settings."""
        title_based = False
        if base_caption is None:
            base_caption, _, title_based = self._base_upload_caption(title, account)
        return self._caption_for_part(base_caption, part, total_parts, title_based)

    def _base_upload_caption(self, title: str, account) -> tuple[str, bool, bool]:
        """Generate the caption/hashtags once, before video parts are rendered."""
        caption_text = (
            str(getattr(self.settings, "caption_text", "") or "").strip()
            or str(account["caption_text"] or "").strip()
        )
        caption_mode = (
            str(account["caption_mode"] or "").strip().lower()
            or str(getattr(self.settings, "caption_mode", "fixed") or "fixed").strip().lower()
        )
        if caption_mode == "ai":
            try:
                generated = self._generate_caption(title, 1, account, 1)
                if generated:
                    lines = [(title or "").strip(), generated.strip()]
                    return "\n".join(line for line in lines if line), True, True
            except Exception as exc:
                LOGGER.exception("AI caption generation failed")
                self.db.event(
                    None,
                    "WARNING",
                    f"Generate caption bằng AI thất bại, dùng caption cố định: {exc}",
                )
        if caption_text:
            return caption_text, False, False
        title_line = (title or "").strip()
        lines = [title_line]
        hashtags = self.normalize_hashtag_caption(str(account["hashtags"] or ""))
        if hashtags:
            lines.append(hashtags)
        return "\n".join(line for line in lines if line).strip(), False, True

    @classmethod
    def _caption_for_part(cls, caption: str, part: int, total_parts: int,
                          title_based: bool = False) -> str:
        if title_based:
            lines = caption.splitlines()
            if lines and total_parts > 1 and part > 0:
                lines[0] = f"{lines[0]} ({part})"
            return "\n".join(lines)
        return cls._with_part_suffix(caption, part, total_parts)

    @staticmethod
    def _with_part_suffix(caption: str, part: int, total_parts: int = 1) -> str:
        caption = caption.strip()
        if caption and total_parts > 1 and part > 0:
            return f"{caption} ({part})"
        return caption

    def _ai_value(self, account, key: str, fallback: str = "") -> str:
        value = str(getattr(self.settings, key, "") or "").strip()
        if value:
            return value
        if account is not None and key in account.keys():
            account_value = str(account[key] or "").strip()
            if account_value:
                return account_value
        return fallback

    def _generate_caption(self, title: str, part: int = 1, account=None,
                          total_parts: int = 1) -> str:
        system_prompt = self._ai_value(account, "ai_system_prompt") or (
            "Bạn là trợ lý viết caption TikTok. Trả về caption hoàn chỉnh, có thể kèm hashtag."
        )
        user_prompt = title
        if total_parts > 1:
            user_prompt = f"{title} ({part})"
        return self._ai_chat(system_prompt, user_prompt, account).strip()

    def _ai_chat(self, system_prompt: str, user_prompt: str, account=None) -> str:
        url = self._ai_value(account, "ai_api_url")
        if not url:
            raise RuntimeError("Chưa cấu hình AI API URL")
        model = self._ai_value(account, "ai_model") or "gpt-4o-mini"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.7,
        }
        headers = {"Content-Type": "application/json"}
        api_key = self._ai_value(account, "ai_api_key")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
        return str((data.get("choices") or [{}])[0].get("message", {}).get("content", ""))

    @staticmethod
    def normalize_hashtag_caption(value: str) -> str:
        tags = []
        for token in re.split(r"[\s,;]+", value or ""):
            token = token.strip()
            if not token:
                continue
            token = token if token.startswith("#") else "#" + token
            token = re.sub(r"[^\w#\u00C0-\u1EF9]", "", token, flags=re.UNICODE)
            if len(token) > 1 and token not in tags:
                tags.append(token)
        return " ".join(tags)


class TikTokBrowserOutOfMemory(RuntimeError):
    pass


class UploadHandler:
    TIKTOK_UPLOAD_TIMEOUT_MS = 150_000
    TIKTOK_UPLOAD_MAX_ATTEMPTS = 2
    # GPM reports CDP before the profile's extensions finish loading; Proton VPN
    # needs this blank-tab wait or TikTok loads with the raw exit IP.
    TIKTOK_PROFILE_WARMUP_MS = 10_000
    TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video"
    TIKTOK_CONTENT_URL = "https://www.tiktok.com/tiktokstudio/content"
    TIKTOK_REGION_URLS = (
        ("https://ipwho.is/", "country_code"),
        ("https://api.country.is/", "country"),
    )
    TIKTOK_CONFIRM_POST_TEXT = re.compile(
        r"^("
        r"Post now|Publish now|Đăng ngay|Tiếp tục đăng|"
        r"Publicar ahora|Publicar agora|Publicar ya|"
        r"Publier maintenant|Jetzt posten|Jetzt veröffentlichen|"
        r"Pubblica ora|Posting sekarang|Terbitkan sekarang|"
        r"Siarkan sekarang|Nu plaatsen|Nu publiceren|"
        r"Opublikuj teraz|Şimdi paylaş|I-post ngay|I-post na|"
        r"今すぐ投稿|立即发布|지금 게시"
        r")$",
        re.IGNORECASE,
    )
    TIKTOK_PUBLISH_SUCCESS_TEXT = re.compile(
        r"("
        r"successfully (posted|published|scheduled)|"
        r"post (was )?(published|scheduled)|video (was )?published|"
        r"đã đăng|đăng thành công|đã lên lịch|"
        r"se ha publicado|publicado con éxito|programado|"
        r"foi publicado|publicado com sucesso|agendado|"
        r"publié|programmé|veröffentlicht|geplant|"
        r"pubblicato|programmato|"
        r"berhasil diunggah|dipublikasikan|dijadwalkan|diterbitkan|"
        r"gepubliceerd|ingepland|opublikowano|zaplanowano|"
        r"yayınlandı|planlandı|na-publish|naka-iskedyul|"
        r"投稿しました|公開|予約|已发布|发布成功|已安排"
        r")",
        re.IGNORECASE,
    )
    _account_locks: dict[int, threading.Lock] = {}
    _account_locks_guard = threading.Lock()

    def __init__(self, database: Database, settings: Settings):
        self.db, self.settings = database, settings

    @classmethod
    def _account_lock(cls, account_id: int) -> threading.Lock:
        with cls._account_locks_guard:
            return cls._account_locks.setdefault(int(account_id), threading.Lock())

    def manual_upload_file(
        self,
        path: Path,
        caption: str,
        mode: str,
        endpoint: str = "",
        gpm_profile_id: str = "",
        account_id: int | None = None,
        job_id: int | None = None,
    ) -> None:
        lock = self._account_lock(account_id) if account_id else None
        if lock:
            lock.acquire()
        try:
            self._manual_upload_locked(
                path, caption, mode, endpoint, gpm_profile_id, account_id, job_id)
        finally:
            if lock:
                lock.release()

    def _manual_upload_locked(
        self,
        path: Path,
        caption: str,
        mode: str,
        endpoint: str,
        gpm_profile_id: str,
        account_id: int | None,
        job_id: int | None,
    ) -> None:
        """Run the real TikTok upload flow for a user-selected local file.

        This is intentionally not queued as a normal pipeline job: it is a
        deliberate UI action for testing or one-off manual posting from a
        specific TikTok layout. It still writes full logs to job_events so the
        Log tab shows the same TikTok/GPM detail as automatic uploads.
        """
        path = Path(path)
        today = local_today()
        caption = self.normalize_manual_caption(caption)
        self.db.event(job_id, "INFO",
                      f"TikTok manual upload: bắt đầu file {path}")
        cdp_url = self._start_gpm_profile(
            gpm_profile_id, account_id or 0, job_id)
        expected_region = ""
        if account_id:
            with self.db.connect() as connection:
                account = connection.execute(
                    "SELECT region FROM tiktok_accounts WHERE id=?", (account_id,)
                ).fetchone()
            if account:
                expected_region = str(account["region"] or "")
        self._playwright_upload(
            path,
            caption,
            cdp_url,
            log=lambda message: self.db.event(job_id, "INFO", message),
            expected_region=expected_region,
            warn=lambda message: self.db.event(job_id, "WARNING", message),
        )
        if account_id:
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE tiktok_accounts SET posts_today=posts_today+1,counter_date=?,status='idle' WHERE id=?",
                    (today, account_id),
                )
        self.db.event(job_id, "INFO", "TikTok manual upload: hoàn tất")

    @staticmethod
    def normalize_manual_caption(value: str) -> str:
        return ProcessHandler.normalize_hashtag_caption(value or "")

    def run(self, job) -> None:
        payload = json.loads(job["payload"])
        with self.db.connect() as connection:
            task = connection.execute(
                """SELECT u.*,a.path,t.endpoint,t.mode,t.gpm_profile_id,t.daily_limit,t.posts_today,
                          t.counter_date,t.publish_enabled,t.active,t.region
                FROM upload_tasks u JOIN artifacts a ON a.id=u.artifact_id
                JOIN tiktok_accounts t ON t.id=u.account_id WHERE u.id=?""", (payload["task_id"],)
            ).fetchone()
        if not task:
            raise RuntimeError("Upload task không tồn tại")
        if task["status"] == "completed":
            # Marked as posted by hand: never upload the same task again.
            self.db.event(
                job["id"] if "id" in job.keys() else None, "INFO",
                "Task đã được đánh dấu đã đăng thủ công; bỏ qua đăng tự động")
            return
        if bool(task["is_test"]):
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE upload_tasks SET status='test_ready' WHERE id=?",
                    (task["id"],))
            return
        if not bool(task["active"]):
            raise ManualAction(
                "Tài khoản TikTok đang tắt; bật lại để mở profile và đăng bài.")
        lock = (
            self._account_lock(int(task["account_id"]))
            if task["account_id"] is not None else None
        )
        if lock:
            lock.acquire()
        try:
            self._run_locked(task, job)
        finally:
            if lock:
                lock.release()

    def _run_locked(self, task, job) -> None:
        today = local_today()
        posts_today = int(task["posts_today"] or 0)
        daily_limit = int(task["daily_limit"] or 0)
        if task["counter_date"] != today:
            posts_today = 0
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE tiktok_accounts SET posts_today=0,counter_date=? WHERE id=?", (today, task["account_id"]))
        if daily_limit > 0 and posts_today >= daily_limit:
            raise ManualAction("Tài khoản đã đạt giới hạn đăng trong ngày")
        publish_enabled = (
            self.settings.tiktok_publish_enabled if task["publish_enabled"] is None
            else bool(task["publish_enabled"])
        )
        if not publish_enabled:
            raise ManualAction(
                "Đã xử lý xong; bật 'Cho phép đăng TikTok' cho tài khoản này để publish")
        job_id = job["id"] if "id" in job.keys() else None
        cdp_url = self._start_gpm_profile(
            task["gpm_profile_id"], task["account_id"], job_id)
        self._playwright_upload(
            Path(task["path"]),
            task["caption"],
            cdp_url,
            log=lambda message: self.db.event(job_id, "INFO", message),
            expected_region=str(task["region"] or ""),
            check_existing=True,
            warn=lambda message: self.db.event(job_id, "WARNING", message),
        )
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='completed',posted_at=? WHERE id=?", (utc_now(), task["id"]))
            connection.execute(
                "UPDATE tiktok_accounts SET posts_today=posts_today+1,counter_date=?,status='idle' WHERE id=?", (today, task["account_id"]))
            connection.execute(
                "UPDATE media_items SET status='uploaded',updated_at=? WHERE id=?", (utc_now(), task["media_item_id"]))

    def _start_gpm_profile(self, profile_id: str, account_id: int, job_id: int | None = None) -> str:
        if not profile_id:
            raise ManualAction(
                "Chế độ GPM cần GPM Profile ID cho kênh TikTok này")
        try:
            self.db.event(job_id, "INFO", f"GPM: đang mở profile {profile_id}")
            if self.settings.gpm_reclaim_profile_in_use:
                self.db.event(
                    job_id, "INFO", "GPM: nếu profile đang mở nhưng không lấy được CDP, app sẽ đóng profile và mở lại")
            cdp_url = GpmLoginClient(
                self.settings.gpm_api_url,
                reclaim_profile_in_use=self.settings.gpm_reclaim_profile_in_use,
                event_callback=lambda message: self.db.event(
                    job_id, "INFO", message),
            ).start_profile(profile_id)
        except ManualAction:
            raise
        except Exception as exc:
            raise ManualAction(
                f"Không mở được GPM profile {profile_id}: {exc}") from exc
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET endpoint=?,status='uploading' WHERE id=?",
                (cdp_url, account_id),
            )
        self.db.event(
            job_id, "INFO", f"GPM: profile {profile_id} đã sẵn sàng qua CDP {cdp_url}")
        return cdp_url

    @staticmethod
    def _playwright_upload(path: Path, caption: str, cdp_url: str,
                           log: Callable[[str], None] | None = None,
                           expected_region: str = "",
                           check_existing: bool = False,
                           warn: Callable[[str], None] | None = None) -> None:
        if not cdp_url:
            raise ManualAction(
                "Chưa cấu hình CDP URL hoặc GPM profile cho TikTok")
        normalized_cdp_url = GpmLoginClient._normalize_cdp_url(
            cdp_url) or cdp_url
        emit = log or (lambda _message: None)
        emit_warning = warn or emit
        if normalized_cdp_url != cdp_url:
            emit(
                f"TikTok: chuyển CDP local sang HTTP endpoint {normalized_cdp_url} để upload file lớn ổn định hơn")
            cdp_url = normalized_cdp_url
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Thiếu dependency Playwright") from exc
        with sync_playwright() as playwright:
            upload_timeout = UploadHandler.TIKTOK_UPLOAD_TIMEOUT_MS
            emit("TikTok: đang kết nối Chrome/CDP")
            browser = UploadHandler._connect_over_cdp_with_retry(
                playwright, cdp_url)
            if not browser.contexts:
                raise ManualAction("Browser CDP không có context")
            context = browser.contexts[0]
            UploadHandler._warm_up_tiktok_profile(context, log=emit)
            UploadHandler._check_tiktok_region(
                context, expected_region, log=emit)
            last_oom_error: TikTokBrowserOutOfMemory | None = None
            for attempt in range(1, UploadHandler.TIKTOK_UPLOAD_MAX_ATTEMPTS + 1):
                UploadHandler._close_stale_tiktok_upload_pages(context, log=emit)
                if check_existing and UploadHandler._recent_post_matches_caption(
                        context, caption, log=emit, warn=emit_warning):
                    emit("TikTok: video đã có trên trang nội dung TikTok, bỏ qua đăng trùng")
                    return
                page = context.new_page()
                crash_state = UploadHandler._attach_tiktok_crash_monitor(page, log=emit)
                emit("TikTok: đã mở tab upload mới để tránh giữ preview video cũ trong bộ nhớ")
                try:
                    emit("TikTok: đang mở trang upload")
                    page.goto(UploadHandler.TIKTOK_UPLOAD_URL,
                              wait_until="domcontentloaded")
                    UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
                    emit("TikTok: đã mở trang upload")
                    try:
                        UploadHandler._select_tiktok_upload_file(
                            page, path, timeout=upload_timeout, log=emit, crash_state=crash_state)
                    except ManualAction:
                        raise
                    except Exception as exc:
                        if UploadHandler._is_tiktok_browser_oom_error(exc) or UploadHandler._page_has_tiktok_browser_oom(page, crash_state):
                            raise TikTokBrowserOutOfMemory(str(exc)) from exc
                        diagnostic = UploadHandler._diagnose_tiktok_upload_page(page)
                        raise RuntimeError(f"{exc}\n{diagnostic}") from exc
                    UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
                    emit("TikTok: đang chờ ô caption/hashtag")
                    editor = UploadHandler._find_tiktok_caption_editor(
                        page, timeout=upload_timeout, crash_state=crash_state)
                    emit(
                        "TikTok: đã thấy ô caption, bắt đầu nhập hashtag trong khi TikTok xử lý video")
                    UploadHandler._human_click(page, editor)
                    UploadHandler._fill_tiktok_caption(page, editor, caption, log=emit)
                    emit(
                        "TikTok: đã nhập hashtag, đang chờ video xử lý xong hoặc nút Post sẵn sàng")
                    post = UploadHandler._find_tiktok_post_button(page)
                    UploadHandler._wait_for_tiktok_video_ready(
                        page, post, timeout=upload_timeout, log=emit, crash_state=crash_state)
                    if not UploadHandler._is_tiktok_post_button_ready(post, timeout=10_000):
                        raise RuntimeError("TikTok: nút Đăng chưa sẵn sàng sau khi video xử lý xong")
                    UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
                    emit("TikTok: đang bấm Post")
                    UploadHandler._human_click(page, post)
                    UploadHandler._wait_for_tiktok_publish_result(
                        page,
                        context,
                        caption,
                        post,
                        timeout=upload_timeout,
                        log=emit,
                        warn=emit_warning,
                        crash_state=crash_state,
                    )
                    emit("TikTok: đăng video hoàn tất")
                    return
                except TikTokBrowserOutOfMemory as exc:
                    last_oom_error = exc
                    emit(f"TikTok: phát hiện Chrome/TikTok upload bị out of memory/crash ở lần {attempt}")
                    if attempt >= UploadHandler.TIKTOK_UPLOAD_MAX_ATTEMPTS:
                        raise RuntimeError(
                            "TikTok upload bị out of memory/crash sau khi đã reload tab upload. "
                            "App đã đóng tab lỗi; hãy thử lại job hoặc giảm dung lượng/thời lượng video."
                        ) from exc
                    emit("TikTok: đang đóng tab lỗi và reload luồng upload mới")
                finally:
                    UploadHandler._release_tiktok_upload_page(page, log=emit)
            if last_oom_error:
                raise last_oom_error

    @staticmethod
    def _is_tiktok_upload_page(page) -> bool:
        try:
            url = str(page.url or "")
        except Exception:
            return False
        return "tiktok.com/upload" in url or "tiktok.com/tiktokstudio/upload" in url or "/tiktokstudio/upload" in url

    @staticmethod
    def _warm_up_tiktok_profile(context, log: Callable[[str], None] | None = None) -> None:
        """Open a blank tab first so Chrome can finish loading the GPM profile's
        extensions (Proton VPN) before any TikTok page is requested."""
        emit = log or (lambda _message: None)
        emit("TikTok: mở tab trống, chờ Chrome nạp extension Proton VPN")
        page = context.new_page()
        try:
            page.wait_for_timeout(UploadHandler.TIKTOK_PROFILE_WARMUP_MS)
        finally:
            try:
                page.close()
            except Exception:
                pass
        emit("TikTok: đã chờ extension, bắt đầu mở trang TikTok")

    @staticmethod
    def _close_stale_tiktok_upload_pages(context, log: Callable[[str], None] | None = None) -> int:
        emit = log or (lambda _message: None)
        closed = 0
        for page in list(getattr(context, "pages", []) or []):
            if not UploadHandler._is_tiktok_upload_page(page):
                continue
            try:
                UploadHandler._release_tiktok_upload_page(page)
                closed += 1
            except Exception:
                continue
        if closed:
            emit(f"TikTok: đã dọn {closed} tab upload cũ để tránh lỗi out of memory")
        return closed

    @staticmethod
    def _release_tiktok_upload_page(page, log: Callable[[str], None] | None = None) -> None:
        emit = log or (lambda _message: None)
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return
        except Exception:
            pass
        try:
            page.goto("about:blank", wait_until="commit", timeout=5_000)
        except Exception:
            pass
        try:
            page.close()
            emit("TikTok: đã đóng tab upload để giải phóng preview video")
        except Exception:
            pass

    @staticmethod
    def _attach_tiktok_crash_monitor(page, log: Callable[[str], None] | None = None) -> dict:
        state = {"crashed": False}
        emit = log or (lambda _message: None)

        def mark_crashed(*_args):
            state["crashed"] = True
            emit("TikTok: Chrome báo page crash, app sẽ reload tab upload")

        try:
            page.on("crash", mark_crashed)
        except Exception:
            pass
        return state

    @staticmethod
    def _is_tiktok_browser_oom_error(error: Exception | str) -> bool:
        text = str(error or "").lower()
        patterns = (
            "out of memory",
            "not enough memory",
            "aw, snap",
            "page crashed",
            "target closed",
            "browser has been closed",
            "browser context closed",
            "renderer process crashed",
            "chrome-error://chromewebdata",
        )
        return any(pattern in text for pattern in patterns)

    @staticmethod
    def _page_has_tiktok_browser_oom(page, crash_state: dict | None = None) -> bool:
        if crash_state and crash_state.get("crashed"):
            return True
        try:
            url = str(page.url or "").lower()
            if "chrome-error://chromewebdata" in url:
                return True
        except Exception as exc:
            return UploadHandler._is_tiktok_browser_oom_error(exc)
        try:
            body_text = page.locator("body").inner_text(timeout=500)
            return bool(re.search(
                r"(out of memory|not enough memory|aw,\s*snap|this page isn.t working|ran out of memory|không đủ bộ nhớ|hết bộ nhớ)",
                body_text,
                re.IGNORECASE,
            ))
        except Exception as exc:
            return UploadHandler._is_tiktok_browser_oom_error(exc)

    @staticmethod
    def _raise_if_tiktok_browser_oom(page, crash_state: dict | None = None) -> None:
        if UploadHandler._page_has_tiktok_browser_oom(page, crash_state):
            raise TikTokBrowserOutOfMemory("Chrome/TikTok upload page crashed or out of memory")

    @staticmethod
    def _connect_over_cdp_with_retry(playwright, cdp_url: str, timeout: int = 60_000):
        deadline = time.monotonic() + timeout / 1000
        last_error: Exception | None = None
        while True:
            try:
                return playwright.chromium.connect_over_cdp(cdp_url)
            except Exception as exc:
                last_error = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(1)
        raise last_error or RuntimeError(f"Không kết nối được CDP {cdp_url}")

    @staticmethod
    def _human_click(page, locator, timeout: int = 10_000) -> None:
        """Click a DOM-selected element with visible mouse movement when possible."""
        locator.wait_for(state="visible", timeout=timeout)
        try:
            locator.scroll_into_view_if_needed(timeout=timeout)
        except Exception:
            pass
        try:
            box = locator.bounding_box(timeout=timeout)
        except TypeError:
            try:
                box = locator.bounding_box()
            except Exception:
                box = None
        except Exception:
            box = None
        if not box:
            locator.click()
            return
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        try:
            page.mouse.move(x, y, steps=8)
            page.wait_for_timeout(120)
            page.mouse.click(x, y)
        except Exception:
            locator.click()

    @staticmethod
    def _type_caption_text(editor, text: str) -> None:
        lines = (text or "").split("\n")
        for index, line in enumerate(lines):
            if line:
                editor.type(line, delay=25)
            if index < len(lines) - 1:
                editor.press("Enter")

    @staticmethod
    def _fill_tiktok_caption(page, editor, caption: str, log: Callable[[str], None] | None = None) -> None:
        emit = log or (lambda _message: None)
        editor.press("Control+A")
        editor.press("Backspace")
        caption = (caption or "").strip()
        if not caption:
            emit("TikTok: không có nội dung caption để nhập")
            return
        pattern = re.compile(r"#[^\s#]+")
        position = 0
        text_announced = False
        for match in pattern.finditer(caption):
            literal = caption[position:match.start()]
            if literal:
                UploadHandler._type_caption_text(editor, literal)
                if literal.strip() and not text_announced:
                    emit("TikTok: đã nhập nội dung caption")
                    text_announced = True
            tag = match.group(0)
            emit(f"TikTok: đang nhập hashtag {tag}")
            editor.type(tag, delay=35)
            if UploadHandler._select_first_hashtag_suggestion(page):
                emit(f"TikTok: đã chọn hashtag {tag}")
            else:
                emit(
                    f"TikTok: đã nhập hashtag {tag} nhưng không thấy popup gợi ý")
            position = match.end()
        tail = caption[position:]
        if tail:
            UploadHandler._type_caption_text(editor, tail)
            if tail.strip() and not text_announced:
                emit("TikTok: đã nhập nội dung caption")

    @staticmethod
    def _select_first_hashtag_suggestion(page, timeout: int = 5_000) -> bool:
        candidates = []
        for selector in (
            '.mention-list-popover [role="option"].focused',
            '.mention-list-popover [role="option"]',
            '.hashtag-suggestion-item.focused',
            '.hashtag-suggestion-item',
            'xpath=//div[contains(@class,"mention-list-popover")]//*[@role="option"][1]',
        ):
            try:
                candidates.append(page.locator(selector).first)
            except Exception:
                pass
        for candidate in candidates:
            try:
                candidate.wait_for(state="visible", timeout=timeout)
                UploadHandler._human_click(page, candidate, timeout=timeout)
                return True
            except Exception:
                continue
        try:
            page.keyboard.press("Enter")
        except Exception:
            pass
        return False

    @staticmethod
    def _find_tiktok_post_button(page):
        candidates = []
        for selector in (
            'button[data-e2e="post_video_button"][data-disabled="false"]',
            'button[data-e2e="post_video_button"][aria-disabled="false"]',
            'button[data-e2e="post_video_button"]',
            'xpath=//button[@data-e2e="post_video_button"]',
            'xpath=//button[@role="button" and @data-e2e="post_video_button"]',
            'button:has-text("Đăng")',
            'button:has-text("Post")',
        ):
            try:
                candidates.append(page.locator(selector).first)
            except Exception:
                pass
        try:
            candidates.append(page.get_by_role("button", name=re.compile(r"^(Post|Đăng)$")).first)
        except Exception:
            pass
        for candidate in candidates:
            try:
                candidate.wait_for(state="attached", timeout=1_000)
                return candidate
            except Exception:
                continue
        return page.locator('button[data-e2e="post_video_button"]').first

    @staticmethod
    def _is_tiktok_post_button_ready(post_locator, timeout: int = 1_000) -> bool:
        try:
            post_locator.wait_for(state="visible", timeout=timeout)
        except Exception:
            return False
        try:
            if hasattr(post_locator, "is_enabled") and not post_locator.is_enabled(timeout=timeout):
                return False
        except TypeError:
            try:
                if hasattr(post_locator, "is_enabled") and not post_locator.is_enabled():
                    return False
            except Exception:
                pass
        except Exception:
            pass
        for attr in ("aria-disabled", "data-disabled", "disabled", "data-loading"):
            try:
                value = post_locator.get_attribute(attr, timeout=timeout)
            except TypeError:
                try:
                    value = post_locator.get_attribute(attr)
                except Exception:
                    value = None
            except Exception:
                value = None
            if attr in {"aria-disabled", "data-disabled", "disabled"} and str(value).lower() == "true":
                return False
            if attr == "data-loading" and str(value).lower() == "true":
                return False
        return True

    @staticmethod
    def _wait_for_tiktok_video_ready(page, post_locator, timeout: int = 150_000, log: Callable[[str], None] | None = None, crash_state: dict | None = None) -> bool:
        """Wait until TikTok indicates the uploaded video is ready to post.

        TikTok can show the caption editor before the video finishes processing,
        so the uploader fills hashtags first and then waits for either the
        success check icon or the Post button to become available.
        """
        emit = log or (lambda _message: None)
        ready_selectors = (
            '[data-testid="CheckCircleFill"]',
            'span[role="img"][data-icon="CheckCircleFill"]',
            'span[data-icon="CheckCircleFill"]',
            'svg[data-icon="check-circle-fill"]',
            '.px-icon[data-testid="CheckCircleFill"]',
        )
        deadline = time.time() + timeout / 1000
        last_error = None
        video_ready_seen = False
        while time.time() < deadline:
            UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
            remaining = int(max(1_000, (deadline - time.time()) * 1000))
            if UploadHandler._is_tiktok_post_button_ready(post_locator, timeout=min(1_000, remaining)):
                if video_ready_seen:
                    emit("TikTok: video đã xử lý xong và nút Post đã sẵn sàng")
                else:
                    emit("TikTok: nút Post đã visible và sẵn sàng")
                return True
            for selector in ready_selectors:
                try:
                    page.locator(selector).first.wait_for(
                        state="visible", timeout=500)
                    if not video_ready_seen:
                        emit("TikTok: video đã xử lý xong (CheckCircleFill), đang chờ nút Post sẵn sàng")
                    video_ready_seen = True
                    break
                except Exception as exc:
                    last_error = exc
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        if last_error:
            raise last_error
        raise RuntimeError(
            "TikTok chưa báo video xử lý xong và nút Post chưa sẵn sàng")

    @staticmethod
    def _select_tiktok_upload_file(page, path: Path, timeout: int = 45_000, log: Callable[[str], None] | None = None, crash_state: dict | None = None) -> None:
        """Select a video file using a direct file input or TikTok's select-video button."""
        emit = log or (lambda _message: None)
        try:
            emit("TikTok: đang tìm input[type=file]")
            file_input = UploadHandler._find_tiktok_file_input(
                page, timeout=timeout)
            emit("TikTok: đã tìm thấy input[type=file]")
        except Exception as first_error:
            last_error = first_error
        else:
            if path.is_absolute() and not path.is_file():
                raise RuntimeError(
                    f"TikTok: không tìm thấy file video trên máy để upload: {path}")
            emit(f"TikTok: đang set file {path}")
            try:
                file_input.set_input_files(str(path))
            except Exception as exc:
                raise RuntimeError(
                    f"TikTok: đã tìm thấy input[type=file] nhưng set file thất bại cho {path}: {exc}") from exc
            emit(f"TikTok: đã set file {path.name}")
            emit("TikTok: file đã được gửi vào TikTok, tiếp tục chờ ô caption để nhập song song lúc video xử lý")
            return
        button_selectors = (
            'button[aria-label="Select video"]',
            'button:has-text("Select video")',
            'button:has-text("Chọn video")',
            'button:has-text("Tải video lên")',
            '[data-e2e="select_video_button"]',
            '[data-e2e="select_video_container"] button',
        )
        deadline = time.time() + (timeout / 1000)
        for selector in button_selectors:
            UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
            try:
                remaining = int(max(1_000, (deadline - time.time()) * 1000))
                button = page.locator(selector).first
                button.wait_for(state="visible",
                                timeout=min(10_000, remaining))
                with page.expect_file_chooser(timeout=min(10_000, remaining)) as chooser:
                    UploadHandler._human_click(
                        page, button, timeout=min(10_000, remaining))
                chooser.value.set_files(str(path))
                emit(f"TikTok: đã set file {path.name} qua file chooser")
                emit(
                    "TikTok: file đã được gửi vào TikTok, tiếp tục chờ ô caption để nhập song song lúc video xử lý")
                return
            except Exception as exc:
                last_error = exc
                if UploadHandler._has_tiktok_upload_form(page, timeout=1_000):
                    emit("TikTok: đã thấy form caption/upload details")
                    return
        raise last_error

    @staticmethod
    def _has_tiktok_upload_form(page, timeout: int = 1_000) -> bool:
        try:
            UploadHandler._find_tiktok_caption_editor(page, timeout=timeout)
            return True
        except Exception:
            return False

    @staticmethod
    def _find_tiktok_caption_editor(page, timeout: int = 20 * 60_000, crash_state: dict | None = None):
        selectors = (
            '.public-DraftEditor-content',
            '[contenteditable="true"][role="combobox"]',
            '[contenteditable="true"]',
            '[contenteditable="true"][role="textbox"]',
            '[contenteditable="true"][aria-label*="caption" i]',
            '[contenteditable="true"][aria-label*="description" i]',
            '[contenteditable="true"][data-e2e*="caption" i]',
            'textarea[placeholder*="caption" i]',
            'textarea[placeholder*="description" i]',
        )
        deadline = time.time() + timeout / 1000
        last_error = None
        for selector in selectors:
            UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
            try:
                remaining = int(max(1_000, (deadline - time.time()) * 1000))
                editor = page.locator(selector).first
                editor.wait_for(state="visible",
                                timeout=min(10_000, remaining))
                return editor
            except Exception as exc:
                last_error = exc
        for selector in ("iframe", 'iframe[src*="creator"]', 'iframe[src*="upload"]', 'iframe[src*="studio"]'):
            UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
            try:
                frame = page.frame_locator(selector).first
                for editor_selector in selectors:
                    remaining = int(
                        max(1_000, (deadline - time.time()) * 1000))
                    editor = frame.locator(editor_selector).first
                    editor.wait_for(state="visible",
                                    timeout=min(10_000, remaining))
                    return editor
            except Exception as exc:
                last_error = exc
        if last_error:
            raise last_error
        raise RuntimeError("Không tìm thấy ô caption/description TikTok")

    @staticmethod
    def _find_tiktok_file_input(page, timeout: int = 45_000):
        """Return the upload file input from TikTok page or embedded Studio iframe."""
        candidates = []
        for selector in (
            'input[type="file"][accept*="video"]',
            'input[accept*="video"]',
            'input[type="file"]',
        ):
            try:
                candidates.append(page.locator(selector).first)
            except Exception:
                pass
        for selector in ("iframe", 'iframe[src*="creator"]', 'iframe[src*="upload"]', 'iframe[src*="studio"]'):
            try:
                frame = page.frame_locator(selector).first
                candidates.append(frame.locator('input[type="file"]').first)
                candidates.append(frame.locator(
                    'input[accept*="video"]').first)
            except Exception:
                pass
        last_error = None
        per_candidate_timeout = max(3_000, min(timeout, 10_000))
        deadline = time.time() + (timeout / 1000)
        for candidate in candidates:
            try:
                remaining = int(max(1_000, (deadline - time.time()) * 1000))
                candidate.wait_for(state="attached", timeout=min(
                    per_candidate_timeout, remaining))
                return candidate
            except Exception as exc:
                last_error = exc
        if last_error:
            raise last_error
        raise RuntimeError("Không tìm thấy ô chọn file upload TikTok")

    @staticmethod
    def _diagnose_tiktok_upload_page(page) -> str:
        """Build a clearer manual-action message when TikTok upload input is not available."""
        url = ""
        try:
            url = page.url or ""
        except Exception:
            pass
        structural_checks = (
            (
                ('[data-e2e*="login" i]', '[data-e2e="login-modal"]', 'a[href*="/login"]'),
                "TikTok đang mở màn hình đăng nhập. Hãy đăng nhập đúng Chrome profile/CDP port rồi chạy lại job.",
            ),
            (
                ('iframe[src*="captcha" i]', '[data-e2e*="captcha" i]', '[id*="captcha" i]'),
                "TikTok đang yêu cầu xác minh/captcha trên Chrome profile này. Hãy xử lý thủ công trong Chrome rồi chạy lại job.",
            ),
            (
                ('[data-e2e*="error" i]', '[role="alert"][data-e2e*="error" i]'),
                "Trang upload TikTok đang báo lỗi. Hãy tải lại trang trong Chrome CDP rồi chạy lại job.",
            ),
        )
        for selectors, message in structural_checks:
            for selector in selectors:
                try:
                    if page.locator(selector).first.is_visible(timeout=500):
                        return message
                except Exception:
                    continue
        checks = (
            (r"(Log in|Login|Sign up|Đăng nhập|Đăng ký)",
             "TikTok đang mở màn hình đăng nhập. Hãy đăng nhập đúng Chrome profile/CDP port rồi chạy lại job."),
            (r"(captcha|verification|verify|xác minh|checkpoint|security check)",
             "TikTok đang yêu cầu xác minh/captcha trên Chrome profile này. Hãy xử lý thủ công trong Chrome rồi chạy lại job."),
            (r"(Something went wrong|Try again|Không thể|Lỗi)",
             "Trang upload TikTok đang báo lỗi. Hãy tải lại trang trong Chrome CDP rồi chạy lại job."),
        )
        for pattern, message in checks:
            try:
                if page.locator(f"body:has-text('{pattern}')").first.is_visible(timeout=1_000):
                    return message
            except Exception:
                pass
            try:
                body_text = page.locator("body").inner_text(timeout=1_000)
                if re.search(pattern, body_text, re.IGNORECASE):
                    return message
            except Exception:
                pass
        if "/login" in url or "login" in url:
            return "TikTok đang redirect sang trang đăng nhập. Có thể app đang kết nối nhầm CDP port hoặc nhầm Chrome profile chưa đăng nhập."
        if "/upload" in url:
            return "TikTok đã mở trang upload nhưng app không tìm thấy ô chọn file. Có thể TikTok đổi giao diện hoặc ô upload nằm trong iframe chưa tải xong; hãy thử reload Chrome/CDP rồi chạy lại."
        return f"TikTok chưa sẵn sàng upload tại URL hiện tại: {url or 'không đọc được URL'}. Kiểm tra đúng CDP URL/profile và trạng thái đăng nhập."

    @staticmethod
    def _normalize_region(value) -> str:
        return str(value or "").strip().upper()

    @classmethod
    def _region_matches(cls, expected_region, actual_region) -> bool:
        expected = cls._normalize_region(expected_region)
        if not expected:
            return True
        return cls._normalize_region(actual_region) == expected

    @staticmethod
    def _detect_exit_country(context, log: Callable[[str], None] | None = None) -> str:
        emit = log or (lambda _message: None)
        page = context.new_page()
        try:
            for url, key in UploadHandler.TIKTOK_REGION_URLS:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                    raw = page.locator("body").inner_text(timeout=5_000)
                    payload = json.loads(raw)
                    code = str(
                        payload.get(key) or payload.get("country_code")
                        or payload.get("country") or ""
                    ).strip().upper()
                    if len(code) == 2:
                        return code
                except Exception as exc:
                    emit(f"TikTok: không đọc được region từ {url}: {exc}")
            return ""
        finally:
            try:
                page.close()
            except Exception:
                pass

    @staticmethod
    def _check_tiktok_region(context, expected_region, log: Callable[[str], None] | None = None) -> None:
        emit = log or (lambda _message: None)
        expected = UploadHandler._normalize_region(expected_region)
        if not expected:
            return
        actual = UploadHandler._detect_exit_country(context, log=emit)
        if not actual:
            raise ManualAction(
                "TikTok: không xác định được quốc gia exit IP của GPM profile; "
                "không đăng để tránh sai region. Kiểm tra mạng/proxy trong GPM Login rồi Thử lại.")
        if not UploadHandler._region_matches(expected, actual):
            raise ManualAction(
                f"TikTok: sai region — exit IP đang là {actual}, tài khoản yêu cầu {expected}. "
                "Kiểm tra proxy trong GPM Login rồi Thử lại.")
        emit(f"TikTok: region exit IP {actual} khớp tài khoản {expected}")

    @staticmethod
    def _post_caption_match_key(caption: str) -> str:
        lines = [" ".join(line.split())
                 for line in (caption or "").splitlines() if line.strip()]
        if not lines:
            return ""
        first = lines[0]
        if not re.search(r"\(\d+\)$", first):
            if re.search(r"\(\d+\)$", lines[-1]):
                # Fixed multi-line caption: the part marker sits at the end and
                # content cards may truncate it, so a match proves nothing.
                return ""
        return first if len(first) >= 8 else ""

    @staticmethod
    def _caption_key_matches(key: str, text: str) -> bool:
        normalized = " ".join((text or "").split()).casefold()
        return bool(key) and key.casefold() in normalized

    @staticmethod
    def _recent_post_matches_caption(context, caption: str,
                                     log: Callable[[str], None] | None = None,
                                     warn: Callable[[str], None] | None = None) -> bool:
        emit = log or (lambda _message: None)
        emit_warning = warn or emit
        key = UploadHandler._post_caption_match_key(caption)
        if not key:
            emit("TikTok: caption không đủ khác biệt để kiểm tra đăng trùng, bỏ qua")
            return False
        page = context.new_page()
        try:
            page.goto(UploadHandler.TIKTOK_CONTENT_URL,
                      wait_until="domcontentloaded", timeout=15_000)
            texts: list[str] = []
            for selector in (
                '[data-e2e="post-item"]',
                '[data-e2e="post_video_item"]',
                '[data-e2e="content-item"]',
                '[data-e2e*="post-item"]',
            ):
                try:
                    items = page.locator(selector)
                    count = int(items.count())
                except Exception:
                    continue
                for index in range(min(count, 10)):
                    try:
                        texts.append(items.nth(index).inner_text(timeout=2_000))
                    except Exception:
                        continue
                if texts:
                    break
            if not texts:
                emit("TikTok: không thấy selector danh sách post, so caption trên toàn trang nội dung")
                texts.append(page.locator("body").inner_text(timeout=5_000))
            return any(UploadHandler._caption_key_matches(key, text) for text in texts)
        except Exception as exc:
            emit_warning(
                f"TikTok: không đọc được danh sách post gần nhất, bỏ qua kiểm tra đăng trùng: {exc}")
            return False
        finally:
            try:
                page.close()
            except Exception:
                pass

    @staticmethod
    def _has_tiktok_publish_success_text(page) -> bool:
        for selector in (
            '[role="alert"]',
            '[data-e2e*="success"]',
            '[data-e2e*="toast"]',
            '[class*="toast" i]',
            '[class*="Toast"]',
            '[class*="snackbar" i]',
        ):
            try:
                text = page.locator(selector).first.inner_text(timeout=500)
            except Exception:
                continue
            if text and UploadHandler.TIKTOK_PUBLISH_SUCCESS_TEXT.search(text):
                return True
        try:
            url = str(page.url or "")
            if "/tiktokstudio/content" in url:
                # The content list labels old posts as published; only the
                # exact caption check can prove this upload exists.
                return False
            body = page.locator("body").inner_text(timeout=1_000)
        except Exception:
            return False
        return bool(UploadHandler.TIKTOK_PUBLISH_SUCCESS_TEXT.search(body))

    @staticmethod
    def _wait_for_tiktok_publish_result(page, context, caption: str, post,
                                        timeout: int = 150_000,
                                        log: Callable[[str], None] | None = None,
                                        warn: Callable[[str], None] | None = None,
                                        crash_state: dict | None = None) -> None:
        emit = log or (lambda _message: None)
        emit_warning = warn or emit
        deadline = time.monotonic() + timeout / 1000
        start = time.monotonic()
        next_content_check = 0.0
        clicked_post_again = False
        emit("TikTok: đã bấm Post, đang chờ xác nhận đăng")
        while time.monotonic() < deadline:
            UploadHandler._raise_if_tiktok_browser_oom(page, crash_state)
            UploadHandler._confirm_tiktok_post_if_needed(
                page, timeout=500, log=emit)
            if UploadHandler._is_tiktok_upload_page(page):
                if (not clicked_post_again
                        and time.monotonic() - start > 5
                        and UploadHandler._is_tiktok_post_button_ready(post, timeout=500)):
                    emit("TikTok: nút Post vẫn còn, bấm lại một lần")
                    UploadHandler._human_click(page, post)
                    clicked_post_again = True
            else:
                try:
                    url = str(page.url or "")
                except Exception:
                    url = ""
                crashed = (
                    not url or url.startswith("about:")
                    or "chrome-error://" in url
                )
                if not crashed:
                    if UploadHandler._has_tiktok_publish_success_text(page):
                        emit("TikTok: TikTok báo đăng thành công")
                        return
                    now = time.monotonic()
                    if now >= next_content_check:
                        next_content_check = now + 10
                        if UploadHandler._recent_post_matches_caption(
                                context, caption, log=emit, warn=emit_warning):
                            emit("TikTok: đã xác nhận post trên trang nội dung")
                            return
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        raise ManualAction(
            "TikTok: bấm Post nhưng chưa xác nhận được đăng thành công "
            "(URL, toast, hoặc danh sách post). Kiểm tra TikTok trong GPM profile rồi bấm "
            "Thử lại; app không tự đăng lại để tránh đăng trùng.")

    @staticmethod
    def _confirm_tiktok_post_if_needed(page, timeout: int = 3_000,
                                       log: Callable[[str], None] | None = None) -> bool:
        """Click TikTok's secondary post confirmation dialog in any locale."""
        emit = log or (lambda _message: None)

        def click_candidate(candidate) -> bool:
            try:
                candidate.wait_for(state="visible", timeout=timeout)
                UploadHandler._human_click(page, candidate, timeout=timeout)
                return True
            except Exception:
                return False

        try:
            candidate = page.get_by_role(
                "button", name=UploadHandler.TIKTOK_CONFIRM_POST_TEXT).first
            if click_candidate(candidate):
                emit("TikTok: đã bấm xác nhận đăng lần hai")
                return True
        except Exception:
            pass
        for dialog_selector in ('div.TUXModal[role="dialog"]',):
            try:
                dialog = page.locator(dialog_selector).first
                if not dialog.is_visible(timeout=min(timeout, 500)):
                    continue
                try:
                    text = dialog.inner_text(timeout=min(timeout, 500))
                except Exception:
                    text = ""
                if click_candidate(dialog.locator('button.TUXButton--primary').first):
                    emit(f"TikTok: đã bấm nút chính trong dialog {text[:80]!r}")
                    return True
            except Exception:
                continue
        for selector in (
            'xpath=//div[contains(@class,"TUXModal") and @role="dialog" and @title="Continue to post?"]//button[.//*[normalize-space()="Post now"]]',
            'xpath=//div[contains(@class,"common-modal-confirm-modal") and .//*[normalize-space()="Continue to post?"]]//button[.//*[normalize-space()="Post now"]]',
            'div.TUXModal[role="dialog"]:has-text("Continue to post?") button.TUXButton--primary:has-text("Post now")',
            'button:has-text("Post now")',
        ):
            try:
                if click_candidate(page.locator(selector).first):
                    emit("TikTok: đã bấm Post now")
                    return True
            except Exception:
                continue
        return False


class ManualAction(RuntimeError):
    pass


def gpm_profiles_cache_path(settings: Settings) -> Path:
    return Path(settings.data_dir) / "gpm_profiles.json"


def load_gpm_profiles_cache(settings: Settings) -> list[dict]:
    """Last successfully loaded GPM profile list, used when GPM is offline."""
    try:
        raw = json.loads(gpm_profiles_cache_path(settings).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def save_gpm_profiles_cache(settings: Settings, profiles: list[dict]) -> None:
    path = gpm_profiles_cache_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(profiles, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        LOGGER.warning("Không ghi được cache GPM profile", exc_info=True)


class GpmLoginClient:
    """Small adapter for GPM Login API v3.

    GPM opens a real Chrome profile and returns a remote-debugging address.
    The TikTok uploader then connects to that address through Playwright CDP.
    """

    def __init__(
        self,
        api_url: str,
        timeout: int = 60,
        reclaim_profile_in_use: bool = True,
        reclaim_wait_seconds: float = 2.0,
        event_callback: Callable[[str], None] | None = None,
    ):
        self.api_url = (api_url or DEFAULT_GPM_API_URL).strip().rstrip("/")
        self.timeout = timeout
        self.reclaim_profile_in_use = reclaim_profile_in_use
        self.reclaim_wait_seconds = reclaim_wait_seconds
        self.event_callback = event_callback

    def start_profile(self, profile_id: str) -> str:
        profile_id = str(profile_id or "").strip()
        if not profile_id:
            raise ManualAction("GPM Profile ID đang trống")
        quoted_profile_id = urllib.parse.quote(profile_id, safe="")
        start_path = f"/profiles/start/{quoted_profile_id}"
        response = self._get_json(start_path)
        cdp_url = self._extract_cdp_url(response)
        if cdp_url:
            try:
                return self._wait_for_cdp_endpoint(cdp_url)
            except ManualAction as exc:
                if self.reclaim_profile_in_use:
                    self._event(
                        f"GPM: CDP {cdp_url} chưa sẵn sàng, app sẽ đóng profile và mở lại")
                    return self._reclaim_profile_and_start(profile_id, start_path, str(exc))
                raise
        if isinstance(response, dict) and response.get("success") is False:
            message = response.get("message") or response.get("msg") or response.get(
                "error") or "GPM API báo lỗi khi start profile"
            if "ProfileInUse" in str(message):
                running_cdp_url = self.find_running_profile_cdp(profile_id)
                if running_cdp_url:
                    return self._wait_for_cdp_endpoint(running_cdp_url)
                if self.reclaim_profile_in_use:
                    self._event(
                        "GPM: ProfileInUse, app đang đóng profile và mở lại")
                    return self._reclaim_profile_and_start(profile_id, start_path, "ProfileInUse")
                raise ManualAction(
                    "GPM báo ProfileInUse: profile đang mở ở nơi khác nhưng app không tìm thấy CDP port để dùng lại. "
                    "Hãy đóng profile trong GPM rồi chạy lại, bật option tự đóng/mở lại profile, hoặc mở profile với remote debugging/CDP và điền endpoint thủ công."
                )
            raise ManualAction(str(message))
        raise ManualAction(
            "GPM đã trả response nhưng không có remote_debugging_address/CDP endpoint. "
            "Hãy kiểm tra GPM Login API URL và phiên bản GPM."
        )

    def _reclaim_profile_and_start(self, profile_id: str, start_path: str, reason: str = "") -> str:
        self.stop_profile(profile_id)
        self._event(f"GPM: đã gửi lệnh stop profile {profile_id}, đang mở lại")
        if self.reclaim_wait_seconds > 0:
            time.sleep(self.reclaim_wait_seconds)
        retry_response = self._get_json(start_path)
        retry_cdp_url = self._extract_cdp_url(retry_response)
        if retry_cdp_url:
            self._event(
                f"GPM: đã lấy CDP mới {retry_cdp_url}, đang chờ Chrome sẵn sàng")
            return self._wait_for_cdp_endpoint(retry_cdp_url)
        retry_message = ""
        if isinstance(retry_response, dict):
            retry_message = str(retry_response.get("message") or retry_response.get(
                "msg") or retry_response.get("error") or "")
        raise ManualAction(
            "GPM cần reclaim profile nhưng sau khi đóng/mở lại vẫn không lấy được CDP endpoint. "
            f"Lý do ban đầu: {reason}. Phản hồi GPM sau khi mở lại: {retry_message or retry_response}"
        )

    def _event(self, message: str) -> None:
        if self.event_callback:
            try:
                self.event_callback(message)
            except Exception:
                LOGGER.exception("Could not write GPM event")

    def _get_json(self, path: str) -> object:
        return self._read_json(self.api_url + path)

    def _read_json(self, url: str) -> object:
        request = urllib.request.Request(
            url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            raise ManualAction(
                f"Không gọi được GPM API tại {url}. Hãy mở GPM Login và kiểm tra GPM API URL. Chi tiết: {exc}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ManualAction(
                f"GPM API trả dữ liệu không phải JSON tại {url}: {raw[:300]}") from exc

    @staticmethod
    def api_profiles_url(api_url: str) -> str:
        parsed = urllib.parse.urlparse(
            (api_url or DEFAULT_GPM_API_URL).strip())
        return f"{parsed.scheme or 'http'}://{parsed.netloc}/api/v3/profiles"

    def list_profiles(self) -> list[dict]:
        """Profiles from GPM's v3 API; GPM Login must be running."""
        payload = self._read_json(self.api_profiles_url(self.api_url))
        if isinstance(payload, dict) and payload.get("success") is False:
            message = payload.get("message") or payload.get(
                "msg") or payload.get("error") or "GPM API báo lỗi khi đọc danh sách profile"
            raise ManualAction(str(message))
        data = payload.get("data") if isinstance(payload, dict) else payload
        return [item for item in (data or []) if isinstance(item, dict)]

    @staticmethod
    def local_api_port(exe_path: str) -> int:
        """GPM writes the real local API port to api_port.dat next to its exe."""
        if not exe_path:
            return 0
        try:
            port = int((Path(exe_path).parent /
                        "api_port.dat").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0
        return port

    @classmethod
    def api_url_with_local_port(cls, api_url: str, exe_path: str) -> str:
        """Point a localhost API URL at the port in api_port.dat; leave remote URLs alone."""
        port = cls.local_api_port(exe_path)
        if not port:
            return api_url
        parsed = urllib.parse.urlparse(
            (api_url or DEFAULT_GPM_API_URL).strip())
        if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
            return api_url
        return parsed._replace(netloc=f"{parsed.hostname}:{port}").geturl()

    def stop_profile(self, profile_id: str) -> object:
        profile_id = str(profile_id or "").strip()
        if not profile_id:
            raise ManualAction("GPM Profile ID đang trống")
        response = self._get_json(
            f"/profiles/stop/{urllib.parse.quote(profile_id, safe='')}")
        if isinstance(response, dict) and response.get("success") is False:
            message = response.get("message") or response.get(
                "msg") or response.get("error") or "GPM API báo lỗi khi stop profile"
            if str(message).strip().lower() in {"ok", "success", "successful", "profile stopped", "stopped"}:
                return response
            raise ManualAction(
                f"Không đóng được GPM profile {profile_id}: {message}")
        return response

    @classmethod
    def _extract_cdp_url(cls, payload: object) -> str:
        candidates: list[object] = []
        if isinstance(payload, dict):
            candidates.append(payload)
            data = payload.get("data")
            if isinstance(data, dict):
                candidates.append(data)
            elif isinstance(data, list):
                candidates.extend(
                    item for item in data if isinstance(item, dict))
        for item in candidates:
            if not isinstance(item, dict):
                continue
            for key in (
                "remote_debugging_address",
                "remoteDebuggingAddress",
                "debugging_address",
                "debuggerAddress",
                "cdp_url",
                "cdpUrl",
                "endpoint",
                "browser_endpoint",
                "browserWSEndpoint",
                "wsEndpoint",
                "websocket_debugging_url",
                "websocketDebuggingUrl",
                "webSocketDebuggerUrl",
            ):
                value = item.get(key)
                cdp_url = cls._normalize_cdp_url(value)
                if cdp_url:
                    return cdp_url
            port = item.get("remote_debugging_port") or item.get(
                "remoteDebuggingPort") or item.get("debugging_port") or item.get("port")
            if port:
                host = item.get("host") or item.get("ip") or "127.0.0.1"
                cdp_url = cls._normalize_cdp_url(f"{host}:{port}")
                if cdp_url:
                    return cdp_url
        return ""

    @staticmethod
    def _normalize_cdp_url(value: object) -> str:
        if value is None:
            return ""
        text = str(value).strip().strip('"').strip("'")
        if not text:
            return ""
        if text.startswith(("ws://", "wss://")):
            try:
                parsed = urllib.parse.urlparse(text)
                host = (parsed.hostname or "").lower()
                if parsed.port and host in {"localhost", "127.0.0.1", "::1"}:
                    return f"http://127.0.0.1:{parsed.port}"
            except Exception:
                pass
            return text
        if text.startswith(("http://", "https://")):
            return text
        if re.fullmatch(r"\d{2,5}", text):
            return f"http://127.0.0.1:{text}"
        if re.fullmatch(r"[^/:]+:\d{2,5}", text):
            return f"http://{text}"
        return ""

    def _wait_for_cdp_endpoint(self, cdp_url: str, timeout: int = 60) -> str:
        if cdp_url.startswith(("ws://", "wss://")):
            return cdp_url
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._is_cdp_alive(cdp_url):
                return cdp_url
            time.sleep(1)
        raise ManualAction(
            f"GPM đã trả CDP {cdp_url} nhưng Chrome chưa mở cổng remote debugging sau {timeout}s. "
            "Hãy kiểm tra profile GPM có bật remote debugging và thử đóng/mở lại profile."
        )

    @classmethod
    def find_running_profile_cdp(cls, profile_id: str) -> str:
        """Best-effort Windows fallback for GPM versions that return ProfileInUse.

        Recent GPM API versions are documented to return the cached CDP endpoint
        when a profile is already running. Some local installs instead return
        ProfileInUse. In that case we inspect local Chrome process command lines,
        match the GPM profile id, and reuse its --remote-debugging-port.
        """
        if os.name != "nt" or not profile_id:
            return ""
        powershell = Path(os.environ.get("WINDIR", "C:/Windows")) / \
            "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        command = (
            "$profileId=$args[0]; "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($profileId) -and $_.CommandLine -match '--remote-debugging-port[= ](\\d+)' } | "
            "Select-Object -First 1 -ExpandProperty CommandLine"
        )
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-ExecutionPolicy",
                 "Bypass", "-Command", command, profile_id],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
        except Exception:
            LOGGER.exception(
                "Could not inspect running GPM/Chrome process for profile=%s", profile_id)
            return ""
        if result.returncode != 0:
            LOGGER.warning("Inspect running GPM profile failed: %s",
                           (result.stderr or result.stdout or "").strip()[:500])
            return ""
        match = re.search(
            r"--remote-debugging-port[= ](\d+)", result.stdout or "")
        if not match:
            return ""
        cdp_url = f"http://127.0.0.1:{match.group(1)}"
        if cls._is_cdp_alive(cdp_url):
            return cdp_url
        LOGGER.warning(
            "Found running GPM CDP port but /json/version did not respond: %s", cdp_url)
        return ""

    @staticmethod
    def _is_cdp_alive(cdp_url: str) -> bool:
        try:
            with urllib.request.urlopen(cdp_url.rstrip("/") + "/json/version", timeout=3) as response:
                return 200 <= response.status < 300
        except Exception:
            return False


class PipelineOrchestrator:
    def __init__(self, database: Database, settings: Settings):
        self.db, self.settings = database, settings
        self.handlers = {
            "download": DownloadHandler(database, settings),
            "process": ProcessHandler(database, settings),
            "upload": UploadHandler(database, settings),
        }
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.threads: list[threading.Thread] = []
        # Kept for compatibility with older callers.
        self.thread: threading.Thread | None = None

    @property
    def is_alive(self) -> bool:
        return any(thread.is_alive() for thread in self.threads)

    def _worker_counts(self) -> dict[str, int]:
        def clamp(value) -> int:
            return max(1, min(10, int(value or 1)))
        return {
            "download": clamp(getattr(self.settings, "max_download_workers", 2)),
            "process": clamp(getattr(self.settings, "max_process_workers", 1)),
            "upload": clamp(getattr(self.settings, "max_upload_workers", 1)),
        }

    def start(self) -> None:
        self.pause_event.clear()
        if self.is_alive:
            return
        self.stop_event.clear()
        self.db.recover_expired_leases()
        self.threads = []
        for kind, count in self._worker_counts().items():
            for index in range(count):
                thread = threading.Thread(
                    target=self._loop,
                    args=(kind, f"desktop-{kind}-{index + 1}"),
                    name=f"pipeline-{kind}-{index + 1}",
                    daemon=True,
                )
                self.threads.append(thread)
                thread.start()
        self.thread = self.threads[0] if self.threads else None

    def pause(self) -> None:
        self.pause_event.set()

    def kill_running_jobs(self) -> tuple[int, int]:
        """Stop leased jobs, then terminate their running child processes."""
        stopped = self.db.stop_running_jobs()
        killed = kill_active_processes()
        self.db.event(
            None, "WARNING",
            f"Kill job: đã dừng {stopped} job, dừng {killed} tiến trình đang chạy")
        return stopped, killed

    def stop(self, timeout: float = 10) -> None:
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for thread in list(self.threads):
            thread.join(max(0.0, deadline - time.monotonic()))
        if not any(thread.is_alive() for thread in self.threads):
            self.threads = []
            self.thread = None

    KIND_LABELS = {
        "download": "tải video",
        "process": "xử lý video",
        "upload": "đăng TikTok",
    }

    def _job_details(self, job) -> str:
        """Build a readable log line with video title, channel and account."""
        kind = job["kind"]
        label = self.KIND_LABELS.get(kind, kind)
        title = ""
        channel = ""
        account = ""
        download_link = ""
        try:
            payload = json.loads(job["payload"] or "{}")
        except Exception:
            payload = {}
        try:
            with self.db.connect() as connection:
                media = connection.execute(
                    """SELECT m.title,m.youtube_video_id,m.channel_id,m.source_url,
                              c.title AS channel_title
                       FROM media_items m
                       LEFT JOIN channels c ON c.channel_id=m.channel_id
                       WHERE m.id=?""",
                    (job["media_item_id"],),
                ).fetchone()
                if media:
                    title = media["title"] or media["youtube_video_id"] or ""
                    if kind == "download" and media["source_url"]:
                        download_link = str(media["source_url"])
                    if media["channel_title"]:
                        channel = media["channel_title"]
                    elif str(media["channel_id"] or "").startswith("test_account_"):
                        channel = "không rõ kênh"
                    else:
                        channel = media["channel_id"] or "không rõ kênh"
                if kind == "upload":
                    task = connection.execute(
                        """SELECT a.name FROM upload_tasks u
                           JOIN tiktok_accounts a ON a.id=u.account_id
                           WHERE u.id=?""",
                        (payload.get("task_id"),),
                    ).fetchone()
                    if task:
                        account = task["name"] or ""
                elif media:
                    test_account_id = payload.get("test_account_id")
                    row = (
                        connection.execute(
                            "SELECT name FROM tiktok_accounts WHERE id=?",
                            (int(test_account_id),),
                        ).fetchone()
                        if test_account_id else None
                    )
                    if not row:
                        row = channel_account(connection, media["channel_id"])
                    if row:
                        account = row["name"] or ""
        except Exception:
            LOGGER.exception("Cannot build job log details for job %s", job["id"])
        parts = [f"{label}: {title or 'không rõ video'}"]
        if account:
            parts.append(f"Tài khoản TikTok: {account}")
        if channel:
            parts.append(f"Kênh: {channel}")
        if download_link:
            parts.append(f"Link: {download_link}")
        return " | ".join(parts)

    def _loop(self, kind: str, worker_name: str) -> None:
        last_recover = 0.0
        while not self.stop_event.is_set():
            if time.monotonic() - last_recover >= 30:
                try:
                    self.db.recover_expired_leases()
                except Exception:
                    LOGGER.exception("Cannot recover expired job leases")
                last_recover = time.monotonic()
            if self.pause_event.is_set():
                self.stop_event.wait(0.5)
                continue
            try:
                job = self.db.claim(worker_name, (kind,))
            except Exception:
                LOGGER.exception("Cannot claim %s job", kind)
                self.stop_event.wait(1.0)
                continue
            if not job:
                self.stop_event.wait(self.settings.worker_poll_seconds)
                continue
            details = self._job_details(job)
            started = time.monotonic()
            try:
                self.db.event(job["id"], "INFO", f"Bắt đầu {details}")
                self.handlers[job["kind"]].run(job)
                if self.db.complete(job["id"]):
                    elapsed = format_elapsed_seconds(time.monotonic() - started)
                    self.db.event(
                        job["id"], "INFO",
                        f"Hoàn tất {details} | Thời gian xử lý: {elapsed}")
                else:
                    self.db.event(job["id"], "WARNING", "Job đã bị hủy trước khi hoàn tất")
            except JobKilled:
                # stop_running_jobs already wrote the status and the job event.
                pass
            except ManualAction as exc:
                self.db.manual_action(job["id"], str(exc))
                self.db.event(job["id"], "WARNING", str(exc))
            except Exception as exc:
                LOGGER.exception("Job %s failed", job["id"])
                self._handle_job_error(job["id"], str(exc), job["kind"])

    def _handle_job_error(self, job_id: int, message: str, kind: str = "") -> None:
        """Apply the configured failed-job policy for a crashed job."""
        policy = str(getattr(self.settings, "failed_job_policy", "retry") or "retry")
        lowered = message.lower()
        # YouTube demanding cookies will not fix itself on retry.
        cookie_blocked = kind == "download" and (
            "cookie" in lowered or "sign in to confirm" in lowered)
        if cookie_blocked:
            self.db.fail(job_id, message, retry=False)
            self.db.event(job_id, "ERROR", message)
        elif policy == "manual":
            self.db.manual_action(job_id, message)
            self.db.event(job_id, "WARNING", message)
        elif policy == "skip":
            self.db.cancel_job(job_id, f"Tự hủy job lỗi: {message[:3000]}")
            self.db.event(job_id, "ERROR", message)
        else:
            self.db.fail(job_id, message)
            self.db.event(job_id, "ERROR", message)
