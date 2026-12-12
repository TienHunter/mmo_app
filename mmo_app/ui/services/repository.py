from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from PySide6.QtCore import QDateTime, QTimeZone

from ...database import Database, utc_now
from ...region_timezones import region_timezone
from ...services import normalize_post_weekdays, normalize_skip_hours


VIDEO_STATUS_LABELS = {
    "discovered": "Đã phát hiện",
    "downloading": "Đang tải",
    "downloaded": "Đã tải",
    "processing": "Đang xử lý",
    "processed": "Đã xử lý",
    "queued": "Chờ đăng",
    "uploading": "Đang đăng",
    "uploaded": "Đã đăng",
    "done": "Hoàn tất",
    "failed": "Lỗi",
    "skipped": "Đã bỏ qua",
}

JOB_KIND_LABELS = {"download": "Tải", "process": "Xử lý", "upload": "Đăng"}

JOB_STATUS_LABELS = {
    "queued": "Chờ chạy",
    "leased": "Đang chạy",
    "retry_wait": "Chờ thử lại",
    "completed": "Hoàn tất",
    "failed": "Lỗi",
    "manual_action": "Cần xử lý",
    "cancelled": "Đã hủy",
}


LOCAL_TZ = timezone(timedelta(hours=7))


def _optional_flag(value: bool | None) -> int | None:
    return None if value is None else (1 if value else 0)


def format_local_time(value: Any, include_date: bool = True) -> str:
    """Convert a stored UTC ISO timestamp to Vietnam time (UTC+7)."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:19].replace("T", " ") if include_date else text[11:19]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone(LOCAL_TZ)
    return local.strftime("%Y-%m-%d %H:%M:%S" if include_date else "%H:%M:%S")


def format_region_time(value: Any, region: str, include_date: bool = True) -> str:
    """Convert a stored UTC ISO timestamp to the account region's timezone."""
    zone_id = region_timezone(region)
    parsed = _parse_utc(value)
    if not zone_id or parsed is None:
        return ""
    zone = QTimeZone(zone_id.encode())
    if not zone.isValid():
        return ""
    moment = QDateTime.fromMSecsSinceEpoch(int(parsed.timestamp() * 1000), zone)
    fmt = "yyyy-MM-dd HH:mm:ss" if include_date else "HH:mm:ss"
    return f"{moment.toString(fmt)} ({region.strip().upper()})"


def _parse_utc(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso_day(days_ago: int = 0) -> str:
    """Return a ``YYYY-MM-DD`` date string in Vietnam time (UTC+7)."""
    return (datetime.now(LOCAL_TZ) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


class UIRepository:
    """Small, dependency-injected data facade used by every page.

    All SQL lives here, so pages never talk to the database directly. The core
    pipeline keeps using its own services and is not aware of this class.
    """

    def __init__(self, database: Database):
        self.database = database

    def dashboard_summary(self) -> dict[str, int]:
        today = _iso_day()
        with self.database.connect() as connection:
            found = connection.execute(
                """SELECT COUNT(*) AS c FROM media_items
                   WHERE substr(datetime(created_at,'+7 hours'),1,10)=?""",
                (today,),
            ).fetchone()["c"]
            downloading = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='download' AND status IN ('queued','leased','retry_wait')"
            ).fetchone()["c"]
            processing = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='process' AND status IN ('queued','leased','retry_wait')"
            ).fetchone()["c"]
            queued = connection.execute(
                "SELECT COUNT(*) AS c FROM upload_tasks WHERE status='pending'"
            ).fetchone()["c"]
            posted = connection.execute(
                """SELECT COUNT(*) AS c FROM upload_tasks
                   WHERE substr(datetime(posted_at,'+7 hours'),1,10)=?""",
                (today,),
            ).fetchone()["c"]
            issues = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE status IN ('manual_action','failed')"
            ).fetchone()["c"]
        return {
            "found": int(found),
            "downloading": int(downloading),
            "processing": int(processing),
            "queued": int(queued),
            "posted": int(posted),
            "issues": int(issues),
        }

    def attention_items(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT j.id AS job_id, j.kind, j.status, j.error_message,
                          m.title, m.id AS media_id
                   FROM jobs j
                   LEFT JOIN media_items m ON m.id = j.media_item_id
                   WHERE j.status IN ('manual_action','failed')
                   ORDER BY j.updated_at DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id, job_id, level, message, created_at
                   FROM job_events ORDER BY id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def pipeline_activity(self, event_limit: int = 8) -> dict[str, Any]:
        """Return live stage states plus the latest events for the side panel."""
        kinds = ("download", "process", "upload")
        labels = {"download": "Tải video", "process": "Xử lý video", "upload": "Đăng TikTok"}
        with self.database.connect() as connection:
            count_rows = connection.execute(
                """SELECT kind,status,COUNT(*) AS c FROM jobs
                   WHERE kind IN ('download','process','upload')
                   GROUP BY kind,status"""
            ).fetchall()
            latest_rows = connection.execute(
                """SELECT kind,status,error_message FROM jobs
                   WHERE kind IN ('download','process','upload')
                   ORDER BY updated_at DESC, id DESC LIMIT 60"""
            ).fetchall()
            events = connection.execute(
                """SELECT id,job_id,level,message,created_at FROM job_events
                   ORDER BY id DESC LIMIT ?""",
                (event_limit,),
            ).fetchall()
            pending_uploads = connection.execute(
                "SELECT COUNT(*) AS c FROM upload_tasks WHERE status IN ('pending','test_ready')"
            ).fetchone()["c"]
            now = datetime.now(timezone.utc)
            now_text = now.isoformat()
            stale_rows = connection.execute(
                """SELECT kind,COUNT(*) AS c FROM jobs
                   WHERE kind IN ('download','process','upload')
                     AND status='leased' AND lease_expires_at IS NOT NULL
                     AND lease_expires_at < ?
                   GROUP BY kind""",
                (now_text,),
            ).fetchall()
            stale_leased = {row["kind"]: int(row["c"]) for row in stale_rows}
            eta_seconds: dict[str, int | None] = {}
            running_tasks: dict[str, list[dict[str, Any]]] = {}
            for kind in kinds:
                history = connection.execute(
                    """SELECT j.id,
                         (SELECT e.created_at FROM job_events e
                          WHERE e.job_id=j.id AND e.message LIKE 'Bắt đầu %'
                          ORDER BY e.id DESC LIMIT 1) AS started,
                         (SELECT e.created_at FROM job_events e
                          WHERE e.job_id=j.id AND e.message LIKE 'Hoàn tất%'
                          ORDER BY e.id DESC LIMIT 1) AS finished
                       FROM jobs j
                       WHERE j.kind=? AND j.status='completed'
                       ORDER BY j.id DESC LIMIT 10""",
                    (kind,),
                ).fetchall()
                durations = []
                for row in history:
                    started = _parse_utc(row["started"])
                    finished = _parse_utc(row["finished"])
                    if started and finished and finished >= started:
                        durations.append((finished - started).total_seconds())
                estimate = statistics.median(durations) if durations else None
                rows = connection.execute(
                    """SELECT j.id,j.payload,m.title,m.youtube_video_id,
                              m.channel_id,c.title AS channel_title
                       FROM jobs j
                       LEFT JOIN media_items m ON m.id=j.media_item_id
                       LEFT JOIN channels c ON c.channel_id=m.channel_id
                       WHERE j.kind=? AND j.status='leased'
                         AND (j.lease_expires_at IS NULL OR j.lease_expires_at >= ?)
                       ORDER BY j.updated_at ASC, j.id ASC""",
                    (kind, now_text),
                ).fetchall()
                tasks: list[dict[str, Any]] = []
                for row in rows:
                    started = connection.execute(
                        """SELECT created_at FROM job_events
                           WHERE job_id=? AND message LIKE 'Bắt đầu %'
                           ORDER BY id DESC LIMIT 1""",
                        (row["id"],),
                    ).fetchone()
                    started_at = _parse_utc(started["created_at"]) if started else None
                    eta = None
                    if started_at and estimate is not None:
                        elapsed = (now - started_at).total_seconds()
                        eta = max(0, int(estimate - elapsed))
                    title = row["title"] or row["youtube_video_id"] or "Không rõ video"
                    channel = row["channel_title"] or row["channel_id"] or ""
                    if str(row["channel_id"] or "").startswith("test_account_"):
                        channel = ""
                    account = ""
                    if kind == "upload":
                        try:
                            payload = json.loads(row["payload"] or "{}")
                        except Exception:
                            payload = {}
                        task = connection.execute(
                            """SELECT a.name FROM upload_tasks u
                               JOIN tiktok_accounts a ON a.id=u.account_id
                               WHERE u.id=?""",
                            (payload.get("task_id"),),
                        ).fetchone()
                        if task:
                            account = task["name"] or ""
                    tasks.append({
                        "job_id": int(row["id"]),
                        "title": title,
                        "channel": channel,
                        "account": account,
                        "eta_seconds": eta,
                    })
                running_tasks[kind] = tasks
                eta_seconds[kind] = tasks[0]["eta_seconds"] if tasks else None
        counts: dict[str, dict[str, int]] = {kind: {} for kind in kinds}
        for row in count_rows:
            counts[row["kind"]][row["status"]] = int(row["c"])
        latest: dict[str, Any] = {}
        for row in latest_rows:
            latest.setdefault(row["kind"], row)
        stages = []
        for kind in kinds:
            active = counts[kind]
            stale = stale_leased.get(kind, 0)
            leased = active.get("leased", 0) - stale
            waiting = active.get("queued", 0) + active.get("retry_wait", 0) + stale
            last = latest.get(kind)
            if leased:
                state, detail = "running", f"{leased} tác vụ đang chạy"
            elif waiting:
                state, detail = "waiting", f"{waiting} tác vụ đang chờ"
            elif last and last["status"] == "failed":
                state, detail = "failed", (last["error_message"] or "Thất bại")[:120]
            elif last and last["status"] == "manual_action":
                state, detail = "warning", (last["error_message"] or "Cần can thiệp")[:120]
            elif last and last["status"] == "completed":
                state, detail = "success", "Hoàn tất"
            else:
                state, detail = "idle", "Chưa có hoạt động"
            stages.append({
                "kind": kind,
                "label": labels[kind],
                "state": state,
                "detail": detail,
                "waiting": waiting,
                "eta_seconds": eta_seconds.get(kind) if state == "running" else None,
                "tasks": running_tasks.get(kind, []) if state == "running" else [],
            })
        return {
            "stages": stages,
            "events": [dict(row) for row in events],
            "pending_uploads": int(pending_uploads),
        }

    def posting_trend(self, days: int = 7,
                      account_id: int | None = None) -> list[dict[str, Any]]:
        start = _iso_day(days - 1)
        query = """SELECT substr(datetime(posted_at,'+7 hours'),1,10) AS day,
                          COUNT(*) AS count
                   FROM upload_tasks
                   WHERE posted_at IS NOT NULL
                     AND substr(datetime(posted_at,'+7 hours'),1,10) >= ?"""
        params: list[Any] = [start]
        if account_id is not None:
            query += " AND account_id=?"
            params.append(int(account_id))
        query += " GROUP BY day"
        with self.database.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        counts = {row["day"]: int(row["count"]) for row in rows}
        result = []
        for index in range(days - 1, -1, -1):
            day = _iso_day(index)
            result.append({"day": day, "label": day[5:], "count": counts.get(day, 0)})
        return result

    def retry_job(self, job_id: int) -> None:
        self.database.retry_job(job_id)

    def cancel_job(self, job_id: int) -> None:
        self.database.cancel_job(job_id)

    def list_accounts(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tiktok_accounts ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def add_account(
        self,
        name: str,
        mode: str = "cdp",
        endpoint: str = "",
        gpm_profile_id: str = "",
        region: str = "",
        hashtags: str = "",
        daily_limit: int = 3,
        speed: float = 1.0,
        zoom_width_percent: int = 100,
        zoom_height_percent: int = 100,
        caption_mode: str = "fixed",
        caption_text: str = "",
        output_dir: str = "",
        notification_sound: str = "",
        bell_enabled: bool = True,
        split_enabled: bool | None = None,
        overlay_enabled: bool | None = None,
        background_path: str = "",
        publish_enabled: bool | None = None,
        one_source_per_day: bool = False,
        ai_api_url: str = "",
        ai_api_key: str = "",
        ai_model: str = "",
        ai_system_prompt: str = "",
        trim_start_seconds: int = 0,
        trim_end_seconds: int = 0,
        caption_hashtags_only: bool = False,
        tiktok_url: str = "",
        delete_source_after_cut: bool = True,
        delete_rendered_after_upload: bool = False,
        download_quality: str = "",
    ) -> int:
        with self.database.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,mode,endpoint,gpm_profile_id,region,hashtags,daily_limit,
                     speed,zoom_width_percent,zoom_height_percent,
                     caption_mode,caption_text,caption_hashtags_only,
                     output_dir,notification_sound,
                     bell_enabled,
                     split_enabled,overlay_enabled,background_path,publish_enabled,
                     one_source_per_day,
                     ai_api_url,ai_api_key,ai_model,ai_system_prompt,
                     trim_start_seconds,trim_end_seconds,tiktok_url,
                     delete_source_after_cut,delete_rendered_after_upload,
                     download_quality)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (name, mode, endpoint, gpm_profile_id, region, hashtags, daily_limit,
                 speed, zoom_width_percent, zoom_height_percent,
                 caption_mode, caption_text, 1 if caption_hashtags_only else 0,
                 output_dir, notification_sound,
                 1 if bell_enabled else 0,
                 _optional_flag(split_enabled), _optional_flag(overlay_enabled),
                 background_path, _optional_flag(publish_enabled),
                 1 if one_source_per_day else 0,
                 ai_api_url, ai_api_key, ai_model, ai_system_prompt,
                 max(0, int(trim_start_seconds)), max(0, int(trim_end_seconds)),
                 str(tiktok_url or "").strip(),
                 1 if delete_source_after_cut else 0,
                 1 if delete_rendered_after_upload else 0,
                 str(download_quality or "").strip()),
            )
            return int(cursor.lastrowid)

    def set_account_active(self, account_id: int, active: bool) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET active=? WHERE id=?",
                (1 if active else 0, account_id),
            )

    def update_account(
        self,
        account_id: int,
        name: str,
        mode: str,
        endpoint: str,
        gpm_profile_id: str,
        hashtags: str,
        daily_limit: int,
        speed: float = 1.0,
        zoom_width_percent: int = 100,
        zoom_height_percent: int = 100,
        caption_mode: str = "fixed",
        caption_text: str = "",
        output_dir: str = "",
        notification_sound: str = "",
        bell_enabled: bool = True,
        split_enabled: bool | None = None,
        overlay_enabled: bool | None = None,
        background_path: str = "",
        publish_enabled: bool | None = None,
        one_source_per_day: bool = False,
        ai_api_url: str = "",
        ai_api_key: str = "",
        ai_model: str = "",
        ai_system_prompt: str = "",
        region: str = "",
        trim_start_seconds: int = 0,
        trim_end_seconds: int = 0,
        caption_hashtags_only: bool = False,
        tiktok_url: str = "",
        delete_source_after_cut: bool = True,
        delete_rendered_after_upload: bool = False,
        download_quality: str = "",
    ) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """UPDATE tiktok_accounts
                   SET name=?,mode=?,endpoint=?,gpm_profile_id=?,hashtags=?,daily_limit=?,
                       speed=?,zoom_width_percent=?,zoom_height_percent=?,
                       caption_mode=?,caption_text=?,caption_hashtags_only=?,
                       output_dir=?,notification_sound=?,
                       bell_enabled=?,
                       split_enabled=?,overlay_enabled=?,background_path=?,publish_enabled=?,
                       one_source_per_day=?,
                       ai_api_url=?,ai_api_key=?,ai_model=?,ai_system_prompt=?,region=?,
                       trim_start_seconds=?,trim_end_seconds=?,tiktok_url=?,
                       delete_source_after_cut=?,delete_rendered_after_upload=?,
                       download_quality=?
                   WHERE id=?""",
                (name, mode, endpoint, gpm_profile_id, hashtags, daily_limit,
                 speed, zoom_width_percent, zoom_height_percent,
                 caption_mode, caption_text, 1 if caption_hashtags_only else 0,
                 output_dir, notification_sound,
                 1 if bell_enabled else 0,
                 _optional_flag(split_enabled), _optional_flag(overlay_enabled),
                 background_path, _optional_flag(publish_enabled),
                 1 if one_source_per_day else 0,
                 ai_api_url, ai_api_key, ai_model, ai_system_prompt, region,
                 max(0, int(trim_start_seconds)), max(0, int(trim_end_seconds)),
                 str(tiktok_url or "").strip(),
                 1 if delete_source_after_cut else 0,
                 1 if delete_rendered_after_upload else 0,
                 str(download_quality or "").strip(),
                 account_id),
            )

    def any_account_publish_enabled(self) -> bool:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM tiktok_accounts WHERE active=1 AND publish_enabled=1 LIMIT 1"
            ).fetchone()
        return bool(row)

    def list_channels(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT c.id, c.channel_id, c.title, c.source_url, c.active,
                          c.subscription_status, c.last_checked_at,
                          s.route_id, s.active AS route_active,
                          s.segment_seconds, s.speed AS route_speed,
                          s.video_type AS video_type,
                          s.skip_hours,
                          s.post_weekdays,
                          s.follow_account, s.zoom_width_percent AS route_zoom_width,
                          s.zoom_height_percent AS route_zoom_height,
                          s.trim_start_seconds AS route_trim_start,
                          s.trim_end_seconds AS route_trim_end,
                          a.name AS account_name, a.id AS account_id,
                          a.speed AS account_speed, a.zoom_width_percent AS account_zoom_width,
                          a.zoom_height_percent AS account_zoom_height,
                          a.trim_start_seconds AS account_trim_start,
                          a.trim_end_seconds AS account_trim_end
                   FROM channels c
                   LEFT JOIN channel_route_sources s ON s.channel_id = c.channel_id
                   LEFT JOIN channel_routes r ON r.id = s.route_id
                   LEFT JOIN tiktok_accounts a ON a.id = r.account_id
                   ORDER BY c.id DESC""",
            ).fetchall()
        return [dict(row) for row in rows]

    def save_channel_route(
        self,
        channel_id: str,
        title: str,
        source_url: str,
        account_id: int,
        segment_seconds: int | None = None,
        video_type: str = "all",
        speed: float = 0.0,
        follow_account: bool = True,
        zoom_width_percent: int = 100,
        zoom_height_percent: int = 100,
        trim_start_seconds: int = 0,
        trim_end_seconds: int = 0,
        skip_hours: str = "",
        post_weekdays: str = "",
    ) -> None:
        video_type = video_type if video_type in {"all", "long", "short"} else "all"
        speed = max(0.0, min(4.0, float(speed or 0)))
        zoom_width_percent = max(0, min(300, int(zoom_width_percent)))
        zoom_height_percent = max(0, min(300, int(zoom_height_percent)))
        trim_start_seconds = max(0, int(trim_start_seconds))
        trim_end_seconds = max(0, int(trim_end_seconds))
        skip_hours = normalize_skip_hours(skip_hours)
        post_weekdays = normalize_post_weekdays(post_weekdays)
        with self.database.connect() as connection:
            connection.execute(
                """INSERT INTO channels(channel_id,title,source_url,active)
                   VALUES (?,?,?,1)
                   ON CONFLICT(channel_id) DO UPDATE SET
                     title=COALESCE(NULLIF(excluded.title,''),channels.title),
                     source_url=COALESCE(NULLIF(excluded.source_url,''),channels.source_url),
                     active=1""",
                (channel_id, title, source_url),
            )
            route = connection.execute(
                "SELECT id FROM channel_routes WHERE account_id=? AND active=1 ORDER BY id LIMIT 1",
                (account_id,),
            ).fetchone()
            if route:
                route_id = int(route["id"])
            else:
                account_name = connection.execute(
                    "SELECT name FROM tiktok_accounts WHERE id=?", (account_id,)
                ).fetchone()["name"]
                route_id = int(
                    connection.execute(
                        "INSERT INTO channel_routes(name,account_id,active) VALUES (?,?,1)",
                        (account_name, account_id),
                    ).lastrowid
                )
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,segment_seconds,zoom_percent,
                     speed,background_path,video_type,follow_account,
                     zoom_width_percent,zoom_height_percent,
                     trim_start_seconds,trim_end_seconds,skip_hours,post_weekdays)
                   VALUES (?,?,?,?,100,?,'',?,?,?,?,?,?,?,?)
                   ON CONFLICT(route_id,channel_id) DO UPDATE SET
                     source_url=excluded.source_url,
                     segment_seconds=COALESCE(excluded.segment_seconds, channel_route_sources.segment_seconds),
                     speed=excluded.speed,
                     video_type=excluded.video_type,
                     follow_account=excluded.follow_account,
                     zoom_width_percent=excluded.zoom_width_percent,
                     zoom_height_percent=excluded.zoom_height_percent,
                     trim_start_seconds=excluded.trim_start_seconds,
                     trim_end_seconds=excluded.trim_end_seconds,
                     skip_hours=excluded.skip_hours,
                     post_weekdays=excluded.post_weekdays,
                     active=1""",
                (route_id, channel_id, source_url, segment_seconds, speed, video_type,
                 1 if follow_account else 0, zoom_width_percent, zoom_height_percent,
                 trim_start_seconds, trim_end_seconds, skip_hours, post_weekdays),
            )

    def update_channel_account(self, channel_id: str, account_id: int,
                               old_account_id: int | None = None) -> None:
        with self.database.connect() as connection:
            account = connection.execute(
                "SELECT name FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
            if not account:
                raise ValueError("Tài khoản TikTok không tồn tại")
            channel = connection.execute(
                "SELECT source_url FROM channels WHERE channel_id=?", (channel_id,)).fetchone()
            if not channel:
                raise ValueError("Kênh YouTube không tồn tại")
            route = connection.execute(
                "SELECT id FROM channel_routes WHERE account_id=? AND active=1 ORDER BY id LIMIT 1",
                (account_id,),
            ).fetchone()
            if route:
                route_id = int(route["id"])
            else:
                route_id = int(connection.execute(
                    "INSERT INTO channel_routes(name,account_id,active) VALUES (?,?,1)",
                    (account["name"], account_id),
                ).lastrowid)
            if old_account_id:
                old = connection.execute(
                    """SELECT s.route_id FROM channel_route_sources s
                       JOIN channel_routes r ON r.id=s.route_id
                       WHERE s.channel_id=? AND r.account_id=?
                       ORDER BY r.id LIMIT 1""",
                    (channel_id, int(old_account_id)),
                ).fetchone()
            else:
                old = connection.execute(
                    "SELECT route_id FROM channel_route_sources WHERE channel_id=? ORDER BY route_id LIMIT 1",
                    (channel_id,),
                ).fetchone()
            if old and int(old["route_id"]) == route_id:
                return
            if old:
                old_route_id = int(old["route_id"])
                target = connection.execute(
                    "SELECT 1 FROM channel_route_sources WHERE route_id=? AND channel_id=?",
                    (route_id, channel_id),
                ).fetchone()
                if target:
                    connection.execute(
                        "DELETE FROM channel_route_sources WHERE route_id=? AND channel_id=?",
                        (old_route_id, channel_id))
                else:
                    connection.execute(
                        "UPDATE channel_route_sources SET route_id=? WHERE route_id=? AND channel_id=?",
                        (route_id, old_route_id, channel_id))
                connection.execute(
                    """DELETE FROM channel_routes WHERE id=? AND NOT EXISTS (
                         SELECT 1 FROM channel_route_sources WHERE route_id=?)""",
                    (old_route_id, old_route_id))
            else:
                connection.execute(
                    """INSERT OR IGNORE INTO channel_route_sources(
                         route_id,channel_id,source_url,speed,video_type)
                       VALUES (?,?,?,0,'all')""",
                    (route_id, channel_id, channel["source_url"] or ""))

    def update_channel_settings(self, channel_id: str, account_id: int,
                                video_type: str = "all", speed: float = 0.0,
                                follow_account: bool = True,
                                zoom_width_percent: int = 100,
                                zoom_height_percent: int = 100,
                                trim_start_seconds: int = 0,
                                trim_end_seconds: int = 0,
                                skip_hours: str = "",
                                post_weekdays: str = "",
                                old_account_id: int | None = None) -> None:
        self.update_channel_account(channel_id, account_id, old_account_id)
        video_type = video_type if video_type in {"all", "long", "short"} else "all"
        speed = max(0.0, min(4.0, float(speed or 0)))
        zoom_width_percent = max(0, min(300, int(zoom_width_percent)))
        zoom_height_percent = max(0, min(300, int(zoom_height_percent)))
        trim_start_seconds = max(0, int(trim_start_seconds))
        trim_end_seconds = max(0, int(trim_end_seconds))
        skip_hours = normalize_skip_hours(skip_hours)
        post_weekdays = normalize_post_weekdays(post_weekdays)
        with self.database.connect() as connection:
            route = connection.execute(
                "SELECT id FROM channel_routes WHERE account_id=? AND active=1 ORDER BY id LIMIT 1",
                (account_id,),
            ).fetchone()
            route_id = int(route["id"]) if route else None
            connection.execute(
                """UPDATE channel_route_sources SET video_type=?, speed=?,
                     follow_account=?, zoom_width_percent=?, zoom_height_percent=?,
                     trim_start_seconds=?, trim_end_seconds=?, skip_hours=?,
                     post_weekdays=?
                   WHERE channel_id=? AND (? IS NULL OR route_id=?)""",
                (video_type, speed, 1 if follow_account else 0,
                 zoom_width_percent, zoom_height_percent,
                 trim_start_seconds, trim_end_seconds, skip_hours,
                 post_weekdays, channel_id, route_id, route_id),
            )

    def delete_channel(self, channel_id: str, account_id: int | None = None) -> None:
        with self.database.connect() as connection:
            if account_id:
                routes = connection.execute(
                    """SELECT s.route_id FROM channel_route_sources s
                       JOIN channel_routes r ON r.id=s.route_id
                       WHERE s.channel_id=? AND r.account_id=?""",
                    (channel_id, int(account_id)),
                ).fetchall()
            else:
                routes = connection.execute(
                    "SELECT route_id FROM channel_route_sources WHERE channel_id=?", (channel_id,)
                ).fetchall()
            for route in routes:
                connection.execute(
                    "DELETE FROM channel_route_sources WHERE route_id=? AND channel_id=?",
                    (int(route["route_id"]), channel_id))
                connection.execute(
                    """DELETE FROM channel_routes WHERE id=? AND NOT EXISTS (
                         SELECT 1 FROM channel_route_sources WHERE route_id=?)""",
                    (int(route["route_id"]), int(route["route_id"])))
            remaining = connection.execute(
                "SELECT 1 FROM channel_route_sources WHERE channel_id=? LIMIT 1",
                (channel_id,)).fetchone()
            if not remaining:
                connection.execute("DELETE FROM channels WHERE channel_id=?", (channel_id,))
            else:
                self._refresh_channel_active(connection, channel_id)

    def set_channel_active(self, channel_id: str, route_id: int,
                           active: bool) -> None:
        """Pause/resume one account's follow of a shared YouTube channel."""
        with self.database.connect() as connection:
            connection.execute(
                """UPDATE channel_route_sources SET active=?
                   WHERE route_id=? AND channel_id=?""",
                (1 if active else 0, int(route_id), channel_id),
            )
            self._refresh_channel_active(connection, channel_id)

    @staticmethod
    def _refresh_channel_active(connection, channel_id: str) -> None:
        """Channel stays active while at least one account still follows it."""
        connection.execute(
            """UPDATE channels SET active=EXISTS(
                 SELECT 1 FROM channel_route_sources s
                 JOIN channel_routes r ON r.id=s.route_id AND r.active=1
                 WHERE s.channel_id=channels.channel_id AND s.active=1)
               WHERE channel_id=?""",
            (channel_id,),
        )

    def active_channels(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT DISTINCT s.channel_id, s.source_url
                   FROM channel_route_sources s
                   JOIN channel_routes r ON r.id = s.route_id AND r.active=1
                   JOIN channels c ON c.channel_id = s.channel_id AND c.active=1
                   WHERE s.active=1"""
            ).fetchall()
        return [dict(row) for row in rows]

    def list_videos(
        self,
        status: str | None = None,
        channel_id: str | None = None,
        account_id: int | None = None,
        search: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("m.status = ?")
            params.append(status)
        if channel_id:
            clauses.append("m.channel_id = ?")
            params.append(channel_id)
        if account_id:
            clauses.append("t.id = ?")
            params.append(account_id)
        if search:
            clauses.append("(m.title LIKE ? OR m.youtube_video_id LIKE ?)")
            term = f"%{search}%"
            params.extend([term, term])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"""SELECT m.id, m.title, m.youtube_video_id, m.channel_id, m.status,
                          m.caption, m.error_message, m.updated_at, c.title AS channel_title,
                          t.name AS account_name, t.id AS account_id
                   FROM media_items m
                   LEFT JOIN channels c ON c.channel_id = m.channel_id
                   LEFT JOIN tiktok_accounts t ON t.id = COALESCE(
                       m.upload_account_id,
                       (SELECT r2.account_id FROM channel_route_sources s2
                        JOIN channel_routes r2 ON r2.id = s2.route_id AND r2.active = 1
                        WHERE s2.channel_id = m.channel_id
                        ORDER BY r2.id LIMIT 1))
                   {where}
                   ORDER BY m.id DESC LIMIT ?"""
        params.append(limit)
        with self.database.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def list_upload_tasks(self, account_id: int | None = None, limit: int = 500) -> list[dict[str, Any]]:
        """Queue view: upload tasks plus rendered videos that never got a task."""
        task_filter = "WHERE u.account_id = ?" if account_id else ""
        orphan_filter = "AND rt.id = ?" if account_id else ""
        task_params: list[Any] = [account_id] if account_id else []
        orphan_params: list[Any] = [account_id] if account_id else []
        query = f"""SELECT u.id AS id, u.status, u.caption, u.scheduled_at,
                          u.posted_at, u.error_message, u.is_test, a.path,
                          a.segment_index, u.artifact_id, u.media_item_id,
                          u.account_id AS account_id,
                          COALESCE(u.created_at, m.updated_at) AS created_at,
                          m.title AS video_title, t.name AS account_name
                   FROM upload_tasks u
                   JOIN artifacts a ON a.id = u.artifact_id
                   JOIN media_items m ON m.id = u.media_item_id
                   JOIN tiktok_accounts t ON t.id = u.account_id
                   {task_filter}
                   UNION ALL
                   SELECT NULL AS id, 'no_task' AS status, '' AS caption,
                          NULL AS scheduled_at, NULL AS posted_at,
                          NULL AS error_message, 0 AS is_test, a.path,
                          a.segment_index, a.id, a.media_item_id, rt.id,
                          m.updated_at AS created_at,
                          m.title AS video_title, rt.name AS account_name
                   FROM artifacts a
                   JOIN media_items m ON m.id = a.media_item_id
                   LEFT JOIN tiktok_accounts rt ON rt.id = COALESCE(
                       m.upload_account_id,
                       (SELECT r2.account_id FROM channel_route_sources s2
                        JOIN channel_routes r2 ON r2.id = s2.route_id AND r2.active = 1
                        WHERE s2.channel_id = m.channel_id
                        ORDER BY r2.id LIMIT 1))
                   WHERE a.kind = 'rendered'
                     AND NOT EXISTS (SELECT 1 FROM upload_tasks u2
                                     WHERE u2.artifact_id = a.id)
                     {orphan_filter}
                   ORDER BY created_at DESC, video_title
                   LIMIT ?"""
        params = [*task_params, *orphan_params, limit]
        with self.database.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def list_jobs(self, limit: int = 2000) -> list[dict[str, Any]]:
        """Job queue view ordered by the most recently updated job."""
        query = """SELECT j.id, j.kind, j.status, j.attempts, j.max_attempts,
                          j.created_at, j.updated_at,
                          j.error_message, m.title AS video_title
                   FROM jobs j
                   LEFT JOIN media_items m ON m.id = j.media_item_id
                   ORDER BY j.updated_at DESC, j.id DESC LIMIT ?"""
        with self.database.connect() as connection:
            rows = connection.execute(query, (limit,)).fetchall()
        return [dict(row) for row in rows]

    def mark_upload_task_posted(self, task: dict[str, Any]) -> bool:
        """Mark a queue row as posted manually; creates the task if it has none."""
        account_id = task.get("account_id")
        if account_id is None:
            return False
        posted_at = utc_now()
        with self.database.connect() as connection:
            if task["id"] is None:
                connection.execute(
                    """INSERT INTO upload_tasks(
                         media_item_id,artifact_id,account_id,status,posted_at,created_at)
                       VALUES (?,?,?,'completed',?,?)""",
                    (task["media_item_id"], task["artifact_id"], account_id,
                     posted_at, task.get("created_at") or posted_at))
            else:
                connection.execute(
                    "UPDATE upload_tasks SET status='completed',posted_at=? WHERE id=?",
                    (posted_at, task["id"]))
            connection.execute(
                "UPDATE media_items SET status='uploaded',updated_at=? WHERE id=?",
                (posted_at, task["media_item_id"]))
        return True

    def revert_upload_task_posted(self, task: dict[str, Any]) -> bool:
        """Undo a posted mark; removes tasks that only the manual mark created."""
        if task["id"] is None or task["status"] not in {"completed", "posting"}:
            return False
        with self.database.connect() as connection:
            has_job = connection.execute(
                "SELECT 1 FROM jobs WHERE kind='upload' AND idempotency_key=?",
                (f"upload:{task['id']}",),
            ).fetchone()
            if has_job:
                # Stays waiting: Bắt đầu must not auto-post it. The user
                # queues it again with "Thử lại đăng" in the queue.
                connection.execute(
                    "UPDATE upload_tasks SET status='pending',posted_at=NULL WHERE id=?",
                    (task["id"],))
            else:
                connection.execute(
                    "DELETE FROM upload_tasks WHERE id=?", (task["id"],))
            connection.execute(
                """UPDATE media_items SET status='processed',updated_at=?
                   WHERE id=? AND NOT EXISTS (
                     SELECT 1 FROM upload_tasks u
                     JOIN artifacts a ON a.id = u.artifact_id
                     WHERE a.media_item_id=? AND u.status='completed')""",
                (utc_now(), task["media_item_id"], task["media_item_id"]))
        return True

    def retry_upload_task(self, task: dict[str, Any]) -> bool:
        """Queue a waiting/cancelled task's upload job again from the queue page."""
        task_id = task.get("id")
        if task_id is None:
            return False
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT u.status, j.status AS job_status
                   FROM upload_tasks u
                   LEFT JOIN jobs j ON j.idempotency_key='upload:'||u.id
                   WHERE u.id=?""",
                (task_id,),
            ).fetchone()
            if (not row or row["status"] not in {"pending", "cancelled"}
                    or row["job_status"] == "leased"):
                return False
            connection.execute(
                "UPDATE upload_tasks SET status='pending',error_message=NULL WHERE id=?",
                (task_id,))
        self.database.requeue_upload_task(int(task_id))
        return True

    def cancel_upload_task(self, task: dict[str, Any]) -> bool:
        """Cancel a waiting task so the upload never starts unless retried."""
        task_id = task.get("id")
        if task_id is None:
            return False
        now = utc_now()
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE upload_tasks SET status='cancelled' "
                "WHERE id=? AND status='pending'",
                (task_id,))
            if cursor.rowcount == 0:
                return False
            connection.execute(
                """UPDATE jobs SET status='cancelled', error_message=?,
                   lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                   WHERE kind='upload' AND idempotency_key=?""",
                ("Đã hủy đăng trong Hàng đợi", now, f"upload:{task_id}"))
        return True

    def list_events(
        self,
        level: str | None = None,
        search: str | None = None,
        account_id: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if level:
            clauses.append("e.level = ?")
            params.append(level.upper())
        if search:
            clauses.append("e.message LIKE ?")
            params.append(f"%{search}%")
        if account_id:
            clauses.append("COALESCE(ut.id, tt.id, rt.id) = ?")
            params.append(account_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # Account for a log line: upload task account, then test account,
        # then the account routed to the video's YouTube channel.
        query = f"""SELECT e.id, e.job_id, e.level, e.message, e.created_at,
                          COALESCE(ut.name, tt.name, rt.name) AS account_name,
                          COALESCE(ut.id, tt.id, rt.id) AS account_id,
                          COALESCE(ut.region, tt.region, rt.region) AS account_region
                   FROM job_events e
                   LEFT JOIN jobs j ON j.id = e.job_id
                   LEFT JOIN media_items m ON m.id = j.media_item_id
                   LEFT JOIN upload_tasks u ON u.id = CASE WHEN json_valid(j.payload)
                        THEN json_extract(j.payload, '$.task_id') END
                   LEFT JOIN tiktok_accounts ut ON ut.id = u.account_id
                   LEFT JOIN tiktok_accounts tt ON tt.id = CASE WHEN json_valid(j.payload)
                        THEN json_extract(j.payload, '$.test_account_id') END
                   LEFT JOIN tiktok_accounts rt ON rt.id = COALESCE(
                       m.upload_account_id,
                       (SELECT r2.account_id FROM channel_route_sources s2
                        JOIN channel_routes r2 ON r2.id = s2.route_id AND r2.active = 1
                        WHERE s2.channel_id = m.channel_id
                        ORDER BY r2.id LIMIT 1))
                   {where}
                   ORDER BY e.id DESC LIMIT ?"""
        params.append(limit)
        with self.database.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]
