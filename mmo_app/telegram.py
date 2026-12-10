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
RETRY_HEADER = "Thông báo đăng thử lại"
REMIND_HEADER = "Thông báo kiểm tra"
ALERT_HEADER = "Lỗi / Cảnh báo MMO App"
ALERT_MAX_CHARS = 3800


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


def build_message(header: str, name: str, url: str, posted: int, total: int,
                  posted_at: str) -> str:
    verb = "đã đăng thử lại" if header == RETRY_HEADER else "đã đăng"
    if header == REMIND_HEADER:
        channel = f"kênh {name} {url}" if url else f"kênh {name}"
        suffix = " hãy kiểm tra"
    else:
        channel = f"kênh {name}: {url}" if url else f"kênh {name}"
        suffix = ""
    return (f"{header}\n{channel} {verb} {posted}/{total} phần thành công "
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
    """Queue one report per settled wave of a source video and send the outbox.

    Upload and process workers run in parallel and parts finish at different
    times, so the queue is filled by a poller: it reports a video once every
    part has settled (posted, failed or cancelled) and again when retried
    parts are posted later.
    """

    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.alert_event_id: int | None = None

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
        # Only alert on events from now on; old errors are not re-sent.
        self.alert_event_id = self._latest_event_id()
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
                self.queue_alert_events()
                self.send_due()
            except Exception:
                LOGGER.exception("Telegram notification loop failed")
            self.stop_event.wait(POLL_SECONDS)

    def _latest_event_id(self) -> int:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM job_events").fetchone()
        return int(row[0] or 0)

    def queue_alert_events(self) -> int:
        """Queue unseen ERROR/WARNING job events as one Telegram message.

        One combined message per poll keeps a burst of warnings from spamming
        the chat and from hitting the Bot API rate limit.
        """
        if not self.configured:
            return 0
        if self.alert_event_id is None:
            self.alert_event_id = self._latest_event_id()
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT id,level,message,created_at FROM job_events
                   WHERE id > ? AND level IN ('ERROR','WARNING')
                     AND message NOT LIKE 'Gửi tin thử Telegram%'
                   ORDER BY id LIMIT 20""",
                (self.alert_event_id,)).fetchall()
        if not rows:
            return 0
        lines: list[str] = []
        last_id = self.alert_event_id
        for row in rows:
            line = (f"[{row['level']}] {format_local_time(row['created_at'])} "
                    f"{row['message']}")
            if len(line) > 500:
                line = line[:500] + "…"
            body = "\n".join([*lines, line])
            if len(ALERT_HEADER) + 1 + len(body) > ALERT_MAX_CHARS:
                if not lines:
                    lines.append(line)
                    last_id = int(row["id"])
                break
            lines.append(line)
            last_id = int(row["id"])
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO telegram_outbox(
                     media_item_id,account_id,kind,message,due_at,created_at)
                   VALUES (NULL,NULL,'alert',?,?,?)""",
                (ALERT_HEADER + "\n" + "\n".join(lines),
                 utc_now(), utc_now()))
        self.alert_event_id = last_id
        return len(lines)

    def queue_upload_groups(self) -> int:
        """Report a video once every part has settled.

        The message counts posted/total parts, so a failed part shows up as a
        smaller first number. When the user retries and posts it, a follow-up
        "đăng thử lại" message reports the new count; later retries update
        that same message instead of adding more.
        """
        if not self.configured:
            return 0
        since = str(self.settings.telegram_enabled_at or "").strip()
        if not since:
            return 0
        created = 0
        with self.db.connect() as connection:
            candidates = connection.execute(
                """SELECT u.media_item_id,u.account_id,
                          MAX(u.posted_at) AS last_posted
                   FROM upload_tasks u
                   WHERE u.status='completed' AND u.is_test=0
                     AND u.account_id IS NOT NULL
                     AND u.posted_at IS NOT NULL AND u.posted_at >= ?
                   GROUP BY u.media_item_id,u.account_id
                   HAVING MAX(u.posted_at) > COALESCE(
                     (SELECT MAX(o.created_at) FROM telegram_outbox o
                      WHERE o.media_item_id=u.media_item_id
                        AND o.account_id=u.account_id
                        AND o.kind IN ('posted','retry')), '')""",
                (since,)).fetchall()
            for candidate in candidates:
                media_id = int(candidate["media_item_id"])
                account_id = int(candidate["account_id"])
                if not self._uploads_settled(connection, media_id, account_id):
                    continue
                stats = connection.execute(
                    """SELECT COUNT(*) AS total,
                              SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END)
                                AS posted,
                              MAX(posted_at) AS posted_at
                       FROM upload_tasks
                       WHERE media_item_id=? AND account_id=? AND is_test=0""",
                    (media_id, account_id)).fetchone()
                posted = int(stats["posted"] or 0)
                total = int(stats["total"] or 0)
                if posted <= 0 or total <= 0:
                    continue
                account = connection.execute(
                    "SELECT name,tiktok_url FROM tiktok_accounts WHERE id=?",
                    (account_id,)).fetchone()
                if not account:
                    continue
                name = str(account["name"] or "").strip() or "không rõ kênh"
                url = str(account["tiktok_url"] or "").strip()
                posted_at = str(stats["posted_at"] or "")
                existing = connection.execute(
                    """SELECT id,kind,created_at FROM telegram_outbox
                       WHERE media_item_id=? AND account_id=?
                         AND kind IN ('posted','retry')""",
                    (media_id, account_id)).fetchall()
                posted_row = next(
                    (row for row in existing if row["kind"] == "posted"), None)
                retry_row = next(
                    (row for row in existing if row["kind"] == "retry"), None)
                now = utc_now()
                if posted_row is None:
                    remind_at = (
                        datetime.now(timezone.utc)
                        + timedelta(minutes=REMIND_MINUTES)).isoformat()
                    cursor = connection.execute(
                        """INSERT OR IGNORE INTO telegram_outbox(
                             media_item_id,account_id,kind,message,due_at,created_at)
                           VALUES (?,?,'posted',?,?,?)""",
                        (media_id, account_id,
                         build_message(POSTED_HEADER, name, url, posted, total,
                                       posted_at),
                         now, now))
                    created += cursor.rowcount
                    cursor = connection.execute(
                        """INSERT OR IGNORE INTO telegram_outbox(
                             media_item_id,account_id,kind,message,due_at,created_at)
                           VALUES (?,?,'remind',?,?,?)""",
                        (media_id, account_id,
                         build_message(REMIND_HEADER, name, url, posted, total,
                                       posted_at),
                         remind_at, now))
                    created += cursor.rowcount
                elif retry_row is None:
                    cursor = connection.execute(
                        """INSERT OR IGNORE INTO telegram_outbox(
                             media_item_id,account_id,kind,message,due_at,created_at)
                           VALUES (?,?,'retry',?,?,?)""",
                        (media_id, account_id,
                         build_message(RETRY_HEADER, name, url, posted, total,
                                       posted_at),
                         now, now))
                    created += cursor.rowcount
                elif (str(candidate["last_posted"])
                      > str(retry_row["created_at"])):
                    cursor = connection.execute(
                        """UPDATE telegram_outbox
                           SET message=?,due_at=?,sent_at=NULL,attempts=0,
                               error_message=NULL,created_at=?
                           WHERE id=?""",
                        (build_message(RETRY_HEADER, name, url, posted, total,
                                       posted_at),
                         now, now, retry_row["id"]))
                    created += cursor.rowcount
        return created

    @staticmethod
    def _uploads_settled(connection, media_id: int, account_id: int) -> bool:
        """True when no part of the video can still be rendered or uploaded."""
        if connection.execute(
                """SELECT 1 FROM jobs WHERE kind='process' AND media_item_id=?
                   AND status IN ('queued','leased','retry_wait') LIMIT 1""",
                (media_id,)).fetchone():
            return False
        return connection.execute(
            """SELECT 1 FROM jobs j
               JOIN upload_tasks u ON j.idempotency_key='upload:'||u.id
               WHERE j.kind='upload' AND u.is_test=0
                 AND u.media_item_id=? AND u.account_id=?
                 AND j.status IN ('queued','leased','retry_wait') LIMIT 1""",
            (media_id, account_id)).fetchone() is None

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
