from __future__ import annotations

import json
import logging
import threading
import urllib.request
from datetime import datetime, timedelta, timezone

from .database import Database, utc_now
from .settings import Settings

LOGGER = logging.getLogger(__name__)

LOCAL_TZ = timezone(timedelta(hours=7))
API_URL = "https://api.telegram.org/bot{token}/sendMessage"
POLL_SECONDS = 30
REMIND_MINUTES = 135
POSTED_HEADER = "Thông báo đã đăng"
REMIND_HEADER = "Thông báo kiểm tra"
ACTIVE_JOB_STATUSES = ("queued", "leased", "retry_wait")
ACTIVE_TASK_STATUSES = ("pending", "posting")


def format_local_time(value: str) -> str:
    """Stored UTC timestamp -> UTC+7 text for the Telegram message."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(LOCAL_TZ).strftime("%H:%M %d/%m/%Y")


def build_message(header: str, name: str, url: str, count: int,
                  posted_at: str) -> str:
    if header == REMIND_HEADER:
        channel = f"kênh {name} {url}" if url else f"kênh {name}"
        suffix = " hãy kiểm tra"
    else:
        channel = f"kênh {name}: {url}" if url else f"kênh {name}"
        suffix = ""
    return (f"{header}\n{channel} đã đăng {count} video "
            f"lúc {format_local_time(posted_at)}{suffix}")


def send_message(token: str, chat_id: str, text: str) -> None:
    """POST to the Telegram Bot API; raises on any failure."""
    request = urllib.request.Request(
        API_URL.format(token=token),
        data=json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(
            f"Telegram trả lỗi: {payload.get('description') or payload}")


class TelegramService:
    """Queue one notification per uploaded source video and send the outbox.

    Upload and process workers run in parallel, so the queue is filled by a
    poller instead of a completion hook: every part of a video is rendered
    before its upload task exists, and the last upload may finish first.
    """

    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        return bool(
            str(self.settings.telegram_bot_token or "").strip()
            and str(self.settings.telegram_chat_id or "").strip())

    def start(self) -> None:
        if not self.configured:
            return
        if not str(self.settings.telegram_enabled_at or "").strip():
            # First run after enabling: never notify videos posted earlier.
            self.settings.telegram_enabled_at = utc_now()
            self.settings.save()
        self.purge_stale()
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(
            target=self._loop, name="telegram", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(3)
        self.thread = None

    def forget_pending(self) -> None:
        """Drop unsent messages when the bot/chat configuration changes."""
        with self.db.connect() as connection:
            connection.execute(
                "DELETE FROM telegram_outbox WHERE sent_at IS NULL")

    def purge_stale(self) -> int:
        """Drop queued messages that no longer match the enable timestamp.

        Rows queued before the timestamp existed would otherwise be sent after
        upgrade, one batch of "Thông báo kiểm tra" for old videos.
        """
        since = str(self.settings.telegram_enabled_at or "").strip()
        if not since:
            return 0
        with self.db.connect() as connection:
            cursor = connection.execute(
                """DELETE FROM telegram_outbox
                   WHERE sent_at IS NULL AND media_item_id IS NOT NULL
                     AND NOT EXISTS (
                       SELECT 1 FROM upload_tasks u
                       WHERE u.media_item_id=telegram_outbox.media_item_id
                         AND u.account_id=telegram_outbox.account_id
                         AND u.status='completed' AND u.is_test=0
                         AND u.posted_at IS NOT NULL AND u.posted_at >= ?)""",
                (since,))
            return cursor.rowcount

    def send_test(self) -> threading.Thread | None:
        """Send one confirmation message after the settings are saved."""
        if not self.configured:
            return None
        thread = threading.Thread(
            target=self._send_test,
            args=(str(self.settings.telegram_bot_token or "").strip(),
                  str(self.settings.telegram_chat_id or "").strip()),
            name="telegram-test", daemon=True)
        thread.start()
        return thread

    def _send_test(self, token: str, chat_id: str) -> None:
        try:
            send_message(token, chat_id, "Đã kết nối thông báo Telegram.")
        except Exception as exc:
            LOGGER.warning("Telegram test message failed: %s", exc)
            self.db.event(
                None, "WARNING", f"Gửi tin thử Telegram lỗi: {exc}")
        else:
            self.db.event(None, "INFO", "Đã gửi tin thử Telegram.")

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.queue_upload_groups()
                self.send_due()
            except Exception:
                LOGGER.exception("Telegram notification loop failed")
            self.stop_event.wait(POLL_SECONDS)

    def queue_upload_groups(self) -> int:
        """Create the notification pair once a source video is fully posted."""
        if not self.configured:
            return 0
        since = str(self.settings.telegram_enabled_at or "").strip()
        if not since:
            return 0
        created = 0
        with self.db.connect() as connection:
            candidates = connection.execute(
                """SELECT DISTINCT u.media_item_id,u.account_id
                   FROM upload_tasks u
                   WHERE u.status='completed' AND u.is_test=0
                     AND u.account_id IS NOT NULL
                     AND u.posted_at IS NOT NULL AND u.posted_at >= ?
                     AND NOT EXISTS (
                       SELECT 1 FROM telegram_outbox o
                       WHERE o.media_item_id=u.media_item_id
                         AND o.account_id=u.account_id AND o.kind='posted')""",
                (since,)
            ).fetchall()
            for candidate in candidates:
                media_id = int(candidate["media_item_id"])
                account_id = int(candidate["account_id"])
                if connection.execute(
                        """SELECT 1 FROM jobs WHERE kind='process'
                           AND media_item_id=? AND status IN (?,?,?) LIMIT 1""",
                        (media_id, *ACTIVE_JOB_STATUSES)).fetchone():
                    continue
                if connection.execute(
                        """SELECT 1 FROM upload_tasks WHERE media_item_id=?
                           AND account_id=? AND status IN (?,?) AND is_test=0
                           LIMIT 1""",
                        (media_id, account_id, *ACTIVE_TASK_STATUSES)).fetchone():
                    continue
                stats = connection.execute(
                    """SELECT COUNT(*) AS count,MAX(posted_at) AS posted_at
                       FROM upload_tasks
                       WHERE media_item_id=? AND account_id=?
                         AND status='completed' AND is_test=0
                         AND posted_at IS NOT NULL AND posted_at >= ?""",
                    (media_id, account_id, since)).fetchone()
                count = int(stats["count"] or 0)
                if count <= 0:
                    continue
                account = connection.execute(
                    "SELECT name,tiktok_url FROM tiktok_accounts WHERE id=?",
                    (account_id,)).fetchone()
                if not account:
                    continue
                name = str(account["name"] or "").strip() or "không rõ kênh"
                url = str(account["tiktok_url"] or "").strip()
                posted_at = str(stats["posted_at"] or "")
                now = utc_now()
                remind_at = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=REMIND_MINUTES)).isoformat()
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO telegram_outbox(
                         media_item_id,account_id,kind,message,due_at,created_at)
                       VALUES (?,?,'posted',?,?,?)""",
                    (media_id, account_id,
                     build_message(POSTED_HEADER, name, url, count, posted_at),
                     now, now))
                created += cursor.rowcount
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO telegram_outbox(
                         media_item_id,account_id,kind,message,due_at,created_at)
                       VALUES (?,?,'remind',?,?,?)""",
                    (media_id, account_id,
                     build_message(REMIND_HEADER, name, url, count, posted_at),
                     remind_at, now))
                created += cursor.rowcount
        return created

    def send_due(self) -> int:
        """Send every message whose due time has passed; retry failures later."""
        if not self.configured:
            return 0
        token = str(self.settings.telegram_bot_token or "").strip()
        chat_id = str(self.settings.telegram_chat_id or "").strip()
        sent = 0
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT id,message FROM telegram_outbox
                   WHERE sent_at IS NULL AND due_at <= ?
                   ORDER BY due_at,id LIMIT 20""",
                (utc_now(),)).fetchall()
        for row in rows:
            try:
                send_message(token, chat_id, row["message"])
            except Exception as exc:
                LOGGER.warning("Telegram send failed: %s", exc)
                with self.db.connect() as connection:
                    connection.execute(
                        """UPDATE telegram_outbox
                           SET attempts=attempts+1,error_message=? WHERE id=?""",
                        (str(exc)[:1000], row["id"]))
                continue
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE telegram_outbox SET sent_at=?,error_message=NULL WHERE id=?",
                    (utc_now(), row["id"]))
            sent += 1
        return sent
