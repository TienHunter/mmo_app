from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator


SCHEMA_VERSION = 20


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def migrate(self) -> None:
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connect() as connection:
            connection.executescript(schema)
            source_table = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='channel_route_sources'"
            ).fetchone()
            if source_table and "UNIQUE(channel_id)" in str(source_table["sql"]):
                # Sharing one YouTube channel between several TikTok accounts
                # needs one source row per account; the old table allowed only
                # one row per channel. Rebuild in one transaction so an app
                # shutdown mid-migration cannot strand the route rows.
                create_sql = re.search(
                    r"CREATE TABLE IF NOT EXISTS channel_route_sources\b.*?;",
                    schema, re.S,
                ).group(0)
                columns = (
                    "route_id,channel_id,source_url,segment_seconds,zoom_percent,"
                    "speed,background_path,video_type,skip_hours,post_weekdays,"
                    "follow_account,zoom_width_percent,zoom_height_percent,"
                    "trim_start_seconds,trim_end_seconds")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "ALTER TABLE channel_route_sources RENAME TO channel_route_sources_old")
                connection.execute(create_sql)
                connection.execute(
                    f"INSERT INTO channel_route_sources({columns}) "
                    f"SELECT {columns} FROM channel_route_sources_old")
                connection.execute("DROP TABLE channel_route_sources_old")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(channels)")}
            additions = {
                "subscription_status": "TEXT NOT NULL DEFAULT 'not_subscribed'",
                "subscribed_at": "TEXT",
                "subscription_expires_at": "TEXT",
                "subscription_error": "TEXT",
                "source_url": "TEXT",
            }
            for name, declaration in additions.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE channels ADD COLUMN {name} {declaration}")
            media_columns = {row["name"] for row in connection.execute("PRAGMA table_info(media_items)")}
            if "caption" not in media_columns:
                connection.execute(
                    "ALTER TABLE media_items ADD COLUMN caption TEXT NOT NULL DEFAULT ''")
            if "upload_account_id" not in media_columns:
                connection.execute(
                    "ALTER TABLE media_items ADD COLUMN upload_account_id INTEGER")
            account_columns = {row["name"] for row in connection.execute("PRAGMA table_info(tiktok_accounts)")}
            account_additions = {
                "tiktok_url": "TEXT NOT NULL DEFAULT ''",
                "mode": "TEXT NOT NULL DEFAULT 'cdp'",
                "endpoint": "TEXT",
                "gpm_profile_id": "TEXT",
                "region": "TEXT NOT NULL DEFAULT ''",
                "active": "INTEGER NOT NULL DEFAULT 1",
                "daily_limit": "INTEGER NOT NULL DEFAULT 3",
                "posts_today": "INTEGER NOT NULL DEFAULT 0",
                "counter_date": "TEXT",
                "status": "TEXT NOT NULL DEFAULT 'idle'",
                "hashtags": "TEXT NOT NULL DEFAULT ''",
                "speed": "REAL NOT NULL DEFAULT 1.0",
                "zoom_width_percent": "INTEGER NOT NULL DEFAULT 100",
                "zoom_height_percent": "INTEGER NOT NULL DEFAULT 100",
                "caption_mode": "TEXT NOT NULL DEFAULT 'fixed'",
                "caption_text": "TEXT NOT NULL DEFAULT ''",
                "caption_hashtags_only": "INTEGER NOT NULL DEFAULT 0",
                "output_dir": "TEXT NOT NULL DEFAULT ''",
                "notification_sound": "TEXT NOT NULL DEFAULT ''",
                "bell_enabled": "INTEGER NOT NULL DEFAULT 1",
                "split_enabled": "INTEGER",
                "overlay_enabled": "INTEGER",
                "background_path": "TEXT NOT NULL DEFAULT ''",
                "publish_enabled": "INTEGER",
                "one_source_per_day": "INTEGER NOT NULL DEFAULT 0",
                "ai_api_url": "TEXT NOT NULL DEFAULT ''",
                "ai_api_key": "TEXT NOT NULL DEFAULT ''",
                "ai_model": "TEXT NOT NULL DEFAULT ''",
                "ai_system_prompt": "TEXT NOT NULL DEFAULT ''",
                "trim_start_seconds": "INTEGER NOT NULL DEFAULT 0",
                "trim_end_seconds": "INTEGER NOT NULL DEFAULT 0",
                "delete_source_after_cut": "INTEGER NOT NULL DEFAULT 1",
                "delete_rendered_after_upload": "INTEGER NOT NULL DEFAULT 0",
                "download_quality": "TEXT NOT NULL DEFAULT ''",
            }
            for name, declaration in account_additions.items():
                if name not in account_columns:
                    connection.execute(f"ALTER TABLE tiktok_accounts ADD COLUMN {name} {declaration}")
            if not connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=18").fetchone():
                # 18: trial phase over; every existing account may let the app
                # press Đăng. A later explicit off is kept (gate runs once).
                connection.execute("UPDATE tiktok_accounts SET publish_enabled=1")
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version) VALUES (18)")
            if not connection.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=19").fetchone():
                # 19: deleting cut videos after posting is opt-in, default off.
                connection.execute(
                    "UPDATE tiktok_accounts SET delete_rendered_after_upload=0")
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version) VALUES (19)")
            source_columns = {row["name"] for row in connection.execute("PRAGMA table_info(channel_route_sources)")}
            had_source_active = "active" in source_columns
            source_additions = {
                "segment_seconds": "INTEGER",
                "zoom_percent": "INTEGER NOT NULL DEFAULT 100",
                "speed": "REAL NOT NULL DEFAULT 0",
                "background_path": "TEXT NOT NULL DEFAULT ''",
                "video_type": "TEXT NOT NULL DEFAULT 'all'",
                "skip_hours": "TEXT NOT NULL DEFAULT ''",
                "post_weekdays": "TEXT NOT NULL DEFAULT ''",
                "follow_account": "INTEGER NOT NULL DEFAULT 1",
                "zoom_width_percent": "INTEGER NOT NULL DEFAULT 100",
                "zoom_height_percent": "INTEGER NOT NULL DEFAULT 100",
                "trim_start_seconds": "INTEGER NOT NULL DEFAULT 0",
                "trim_end_seconds": "INTEGER NOT NULL DEFAULT 0",
                "active": "INTEGER NOT NULL DEFAULT 1",
            }
            if "video_type" not in source_columns:
                # Per-channel speed was unused before this migration; existing
                # default 1.0 rows must inherit the TikTok account speed.
                connection.execute("UPDATE channel_route_sources SET speed=0")
            for name, declaration in source_additions.items():
                if name not in source_columns:
                    connection.execute(f"ALTER TABLE channel_route_sources ADD COLUMN {name} {declaration}")
            if not had_source_active:
                # The old toggle paused the whole YouTube channel; every account
                # following it was paused too, so inherit that state per source.
                connection.execute(
                    """UPDATE channel_route_sources SET active=COALESCE(
                         (SELECT c.active FROM channels c
                          WHERE c.channel_id=channel_route_sources.channel_id),1)""")
            if "follow_account" not in source_columns:
                # Rows with a custom speed used to inherit zoom/trim from the
                # account; snapshot those values so the new flag keeps behavior.
                connection.execute(
                    """UPDATE channel_route_sources SET follow_account=0,
                         zoom_width_percent=COALESCE((SELECT a.zoom_width_percent
                           FROM channel_routes r JOIN tiktok_accounts a ON a.id=r.account_id
                           WHERE r.id=channel_route_sources.route_id),100),
                         zoom_height_percent=COALESCE((SELECT a.zoom_height_percent
                           FROM channel_routes r JOIN tiktok_accounts a ON a.id=r.account_id
                           WHERE r.id=channel_route_sources.route_id),100),
                         trim_start_seconds=COALESCE((SELECT a.trim_start_seconds
                           FROM channel_routes r JOIN tiktok_accounts a ON a.id=r.account_id
                           WHERE r.id=channel_route_sources.route_id),0),
                         trim_end_seconds=COALESCE((SELECT a.trim_end_seconds
                           FROM channel_routes r JOIN tiktok_accounts a ON a.id=r.account_id
                           WHERE r.id=channel_route_sources.route_id),0)
                       WHERE speed > 0""")
            task_columns = {row["name"] for row in connection.execute("PRAGMA table_info(upload_tasks)")}
            if "is_test" not in task_columns:
                connection.execute(
                    "ALTER TABLE upload_tasks ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0")
            if "created_at" not in task_columns:
                connection.execute("ALTER TABLE upload_tasks ADD COLUMN created_at TEXT")
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)", (SCHEMA_VERSION,)
            )

    def recover_expired_leases(self) -> int:
        now = utc_now()
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL,
                   updated_at=? WHERE status='leased' AND lease_expires_at < ?""",
                (now, now),
            )
            return cursor.rowcount

    def enqueue(self, kind: str, media_item_id: int, idempotency_key: str, payload: str = "{}") -> int:
        with self.connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO jobs(kind, media_item_id, idempotency_key, payload)
                   VALUES (?, ?, ?, ?)""",
                (kind, media_item_id, idempotency_key, payload),
            )
            row = connection.execute(
                "SELECT id FROM jobs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            return int(row["id"])

    def requeue_upload_task(self, task_id: int) -> bool:
        """Queue the upload job of a task again, creating it if it is missing."""
        key = f"upload:{task_id}"
        now = utc_now()
        with self.connect() as connection:
            task = connection.execute(
                "SELECT media_item_id FROM upload_tasks WHERE id=?", (task_id,)
            ).fetchone()
            if not task:
                return False
            connection.execute(
                """INSERT OR IGNORE INTO jobs(kind, media_item_id, idempotency_key, payload)
                   VALUES ('upload', ?, ?, ?)""",
                (task["media_item_id"], key, json.dumps({"task_id": task_id})),
            )
            cursor = connection.execute(
                """UPDATE jobs SET status='queued', attempts=0, error_message=NULL,
                   lease_owner=NULL, lease_expires_at=NULL, available_at=?, updated_at=?
                   WHERE idempotency_key=? AND status <> 'queued'""",
                (now, now, key),
            )
            return cursor.rowcount > 0

    def hold_unfinished_jobs(self) -> int:
        """Keep every unfinished job out of the pipeline when Bắt đầu runs.

        Nothing is auto-started from the state found at start time, no matter
        which session queued it; every held job shows up in "Cần bạn xử lý"
        on the dashboard so the user retries or cancels it explicitly. Jobs
        created after the pipeline is running still execute normally.
        """
        upload_message = (
            "Video chờ đăng; bấm Thử lại đăng trong Hàng đợi để đăng")
        resume_message = (
            "Job chờ sẵn; bấm Thử lại để chạy hoặc Bỏ qua để hủy")
        now = utc_now()
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET status='manual_action',
                   error_message=CASE WHEN kind='upload' THEN ? ELSE ? END,
                   lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                   WHERE status IN ('queued','leased','retry_wait')""",
                (upload_message[:4000], resume_message[:4000], now))
            return cursor.rowcount

    def stop_video_uploads(self, media_item_id: int,
                           exclude_job_id: int | None = None,
                           reason: str = "") -> int:
        """Cancel every remaining part of the video whose upload just failed.

        Other videos keep queueing normally; the whole video waits for the
        user to press "Thử lại đăng" again.
        """
        message = (
            "Video lỗi upload; đã hủy các phần còn lại của video"
            + (f": {reason[:1000]}" if reason else "")
            + "; kiểm tra Nhật ký rồi bấm Thử lại đăng để đăng lại"
        )[:4000]
        now = utc_now()
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT id FROM jobs WHERE kind='upload'
                   AND media_item_id=?
                   AND id != COALESCE(?, -1)
                   AND status IN ('queued','leased','retry_wait')""",
                (media_item_id, exclude_job_id),
            ).fetchall()
            if not rows:
                return 0
            ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            connection.execute(
                f"""UPDATE jobs SET status='cancelled', error_message=?,
                    lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                    WHERE id IN ({placeholders})""",
                (message, now, *ids))
            connection.execute(
                """UPDATE upload_tasks SET status='cancelled'
                   WHERE media_item_id=? AND status='pending'""",
                (media_item_id,))
            connection.executemany(
                """INSERT INTO job_events(job_id,level,message,created_at)
                   VALUES (?,'WARNING',?,?)""",
                [(job_id, message, now) for job_id in ids])
            return len(ids)

    def claim(self, worker: str, kinds: tuple[str, ...], lease_seconds: int = 1800):
        if not kinds:
            return None
        now = utc_now()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
        placeholders = ",".join("?" for _ in kinds)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"""SELECT * FROM jobs WHERE kind IN ({placeholders})
                AND status IN ('queued','retry_wait') AND available_at <= ?
                ORDER BY created_at, id LIMIT 1""",
                (*kinds, now),
            ).fetchone()
            if not row:
                return None
            connection.execute(
                """UPDATE jobs SET status='leased', lease_owner=?, lease_expires_at=?,
                attempts=attempts+1, updated_at=? WHERE id=?""",
                (worker, expires, now, row["id"]),
            )
            return connection.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()

    def complete(self, job_id: int) -> bool:
        return self._finish(job_id, "completed", None)

    def fail(self, job_id: int, message: str, retry: bool = True) -> None:
        with self.connect() as connection:
            row = connection.execute("SELECT attempts,max_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
            can_retry = bool(retry and row and row["attempts"] < row["max_attempts"])
            status = "retry_wait" if can_retry else "failed"
            delay = min(3600, 30 * (2 ** max(0, int(row["attempts"]) - 1))) if row else 30
            available = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            # A job cancelled from the UI must not be resurrected by the worker finishing.
            connection.execute(
                """UPDATE jobs SET status=?, error_message=?, available_at=?, lease_owner=NULL,
                lease_expires_at=NULL, updated_at=? WHERE id=? AND status='leased'""",
                (status, message[:4000], available, utc_now(), job_id),
            )

    def manual_action(self, job_id: int, message: str) -> None:
        self._finish(job_id, "manual_action", message)

    def retry_job(self, job_id: int) -> None:
        """Requeue a failed/manual-action job so the pipeline can claim it again."""
        with self.connect() as connection:
            connection.execute(
                """UPDATE jobs SET status='queued', error_message=NULL, lease_owner=NULL,
                lease_expires_at=NULL, available_at=?, updated_at=? WHERE id=?""",
                (utc_now(), utc_now(), job_id),
            )

    def cancel_job(self, job_id: int, message: str = "Đã bỏ qua bởi người dùng") -> None:
        """Cancel a job from the UI without deleting audit history."""
        with self.connect() as connection:
            connection.execute(
                """UPDATE jobs SET status='cancelled', error_message=?, lease_owner=NULL,
                lease_expires_at=NULL, updated_at=? WHERE id=?""",
                (message[:4000], utc_now(), job_id),
            )

    def stop_running_jobs(
        self,
        message: str = "Đã dừng bởi Kill job; bấm Thử lại để chạy lại",
    ) -> int:
        """Stop every job a worker is running right now; returns the count.

        The job becomes manual_action so it shows up in "Cần xử lý" with a
        retry/skip choice instead of silently vanishing.
        """
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id FROM jobs WHERE status='leased'").fetchall()
            if not rows:
                return 0
            now = utc_now()
            connection.execute(
                """UPDATE jobs SET status='manual_action', error_message=?,
                lease_owner=NULL, lease_expires_at=NULL, updated_at=?
                WHERE status='leased'""",
                (message[:4000], now),
            )
            connection.executemany(
                """INSERT INTO job_events(job_id,level,message,created_at)
                   VALUES (?,'WARNING',?,?)""",
                [(int(row["id"]), message[:4000], now) for row in rows],
            )
            return len(rows)

    def event(self, job_id: int | None, level: str, message: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO job_events(job_id,level,message,created_at) VALUES (?,?,?,?)",
                (job_id, level, message, utc_now()),
            )

    def _finish(self, job_id: int, status: str, message: str | None) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET status=?, error_message=?, lease_owner=NULL,
                lease_expires_at=NULL, updated_at=? WHERE id=? AND status='leased'""",
                (status, message, utc_now(), job_id),
            )
            return cursor.rowcount > 0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
