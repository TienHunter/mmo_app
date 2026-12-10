from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from mmo_app.database import Database, utc_now
from mmo_app.settings import Settings
from mmo_app import telegram


class TelegramServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = Settings(
            data_dir=str(root), download_dir=str(root / "downloads"),
            output_dir=str(root / "output"),
            telegram_bot_token="123:abc", telegram_chat_id="999",
            telegram_enabled_at="2020-01-01T00:00:00+00:00")
        self.db = Database(root / "test.db")
        self.db.migrate()
        self.service = telegram.TelegramService(self.db, self.settings)
        self.account_id = self._insert_account()
        self.media_id = self._insert_media()

    def tearDown(self):
        self.temp.cleanup()

    def _insert_account(self) -> int:
        with self.db.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO tiktok_accounts(name,tiktok_url) VALUES (?,?)",
                ("Kênh A", "https://www.tiktok.com/@kenh_a"))
            return int(cursor.lastrowid)

    def _insert_media(self) -> int:
        with self.db.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,status)
                   VALUES ('video-1','UC-test','Video 1','processed')""")
            return int(cursor.lastrowid)

    def _insert_task(self, part: int, status: str = "completed",
                     is_test: int = 0, posted_at: str | None = None) -> int:
        if posted_at is None and status == "completed":
            posted_at = utc_now()
        with self.db.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered',?,?)""",
                (self.media_id, f"part-{part}.mp4", part))
            artifact_id = int(cursor.lastrowid)
            cursor = connection.execute(
                """INSERT INTO upload_tasks(
                     media_item_id,artifact_id,account_id,status,posted_at,is_test)
                   VALUES (?,?,?,?,?,?)""",
                (self.media_id, artifact_id, self.account_id, status,
                 posted_at, is_test))
            return int(cursor.lastrowid)

    def _insert_process_job(self, status: str) -> None:
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('process',?,'process:1',?)""",
                (self.media_id, status))

    def _insert_upload_job(self, task_id: int, status: str) -> None:
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('upload',?,'upload:'||?,?)""",
                (self.media_id, task_id, status))

    def _outbox(self):
        with self.db.connect() as connection:
            return connection.execute(
                "SELECT * FROM telegram_outbox ORDER BY kind").fetchall()

    def test_queues_posted_and_remind_pair(self):
        posted_at = "2026-12-07T03:00:00+00:00"
        self._insert_task(1, posted_at=posted_at)
        self._insert_task(2, posted_at=posted_at)
        self.assertEqual(self.service.queue_upload_groups(), 2)
        rows = self._outbox()
        self.assertEqual([row["kind"] for row in rows], ["posted", "remind"])
        self.assertEqual(
            rows[0]["message"],
            "Thông báo đã đăng\nkênh Kênh A: https://www.tiktok.com/@kenh_a "
            "đã đăng 2/2 phần thành công lúc 10:00 07/12/2026")
        self.assertEqual(
            rows[1]["message"],
            "Thông báo kiểm tra\nkênh Kênh A https://www.tiktok.com/@kenh_a "
            "đã đăng 2/2 phần thành công lúc 10:00 07/12/2026 hãy kiểm tra")
        created = datetime.fromisoformat(rows[0]["created_at"])
        remind = datetime.fromisoformat(rows[1]["due_at"])
        self.assertAlmostEqual(
            (remind - created).total_seconds(), 135 * 60, delta=60)

    def test_waits_for_process_job(self):
        self._insert_process_job("leased")
        self._insert_task(1)
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self.assertEqual(self._outbox(), [])

    def test_waits_for_active_upload_job(self):
        self._insert_task(1)
        task = self._insert_task(2, status="pending", posted_at=None)
        self._insert_upload_job(task, "queued")
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self.assertEqual(self._outbox(), [])

    def test_reports_partial_success_after_failed_part(self):
        self._insert_task(1)
        task = self._insert_task(2, status="pending", posted_at=None)
        self._insert_upload_job(task, "failed")
        self._insert_task(3, status="cancelled", posted_at=None)
        self.assertEqual(self.service.queue_upload_groups(), 2)
        self.assertIn(
            "đã đăng 1/3 phần thành công", self._outbox()[0]["message"])

    def test_reports_pending_part_without_job_as_not_posted(self):
        self._insert_task(1)
        self._insert_task(2, status="pending", posted_at=None)
        self.assertEqual(self.service.queue_upload_groups(), 2)
        self.assertIn(
            "đã đăng 1/2 phần thành công", self._outbox()[0]["message"])

    def test_retry_of_failed_part_sends_retry_message(self):
        self._insert_task(1)
        task = self._insert_task(2, status="pending", posted_at=None)
        self._insert_upload_job(task, "failed")
        self.service.queue_upload_groups()
        with mock.patch.object(telegram, "send_message"):
            self.service.send_due()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='completed',posted_at=? WHERE id=?",
                (utc_now(), task))
        self.assertEqual(self.service.queue_upload_groups(), 1)
        retry = next(row for row in self._outbox() if row["kind"] == "retry")
        self.assertTrue(retry["message"].startswith("Thông báo đăng thử lại\n"))
        self.assertIn(
            "kênh Kênh A: https://www.tiktok.com/@kenh_a đã đăng thử lại "
            "2/2 phần thành công lúc ", retry["message"])
        self.assertEqual(len(self._outbox()), 3)

    def test_later_retry_updates_same_retry_message(self):
        self._insert_task(1)
        task = self._insert_task(2, status="pending", posted_at=None)
        self._insert_upload_job(task, "failed")
        other = self._insert_task(3, status="cancelled", posted_at=None)
        self.service.queue_upload_groups()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='completed',posted_at=? WHERE id=?",
                (utc_now(), task))
        self.service.queue_upload_groups()
        with mock.patch.object(telegram, "send_message"):
            self.service.send_due()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='completed',posted_at=? WHERE id=?",
                (utc_now(), other))
        self.assertEqual(self.service.queue_upload_groups(), 1)
        retries = [row for row in self._outbox() if row["kind"] == "retry"]
        self.assertEqual(len(retries), 1)
        self.assertIsNone(retries[0]["sent_at"])
        self.assertIn(
            "đã đăng thử lại 3/3 phần thành công", retries[0]["message"])

    def test_ignores_test_tasks_and_duplicates(self):
        self._insert_task(1, is_test=1)
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self._insert_task(2)
        self.assertEqual(self.service.queue_upload_groups(), 2)
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self.assertEqual(len(self._outbox()), 2)

    def test_alerts_only_new_error_and_warning_events(self):
        self.db.event(None, "ERROR", "Lỗi cũ")
        self.service.alert_event_id = self.service._latest_event_id()
        self.assertEqual(self.service.queue_alert_events(), 0)
        self.db.event(None, "INFO", "Chỉ INFO")
        self.db.event(None, "WARNING", "Cảnh báo mới")
        self.db.event(None, "ERROR", "Lỗi mới")
        self.assertEqual(self.service.queue_alert_events(), 2)
        rows = self._outbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "alert")
        self.assertIn("Cảnh báo mới", rows[0]["message"])
        self.assertIn("Lỗi mới", rows[0]["message"])
        self.assertNotIn("Lỗi cũ", rows[0]["message"])
        self.assertNotIn("Chỉ INFO", rows[0]["message"])
        self.assertEqual(self.service.queue_alert_events(), 0)

    def test_alerts_skip_telegram_own_failure_events(self):
        self.service.alert_event_id = 0
        self.db.event(None, "WARNING", "Gửi tin thử Telegram lỗi: offline")
        self.assertEqual(self.service.queue_alert_events(), 0)
        self.assertEqual(self._outbox(), [])

    def test_send_due_marks_sent_and_retries_failures(self):
        self._insert_task(1)
        self.service.queue_upload_groups()
        with mock.patch.object(telegram, "send_message") as send:
            self.assertEqual(self.service.send_due(), 1)
        send.assert_called_once()
        rows = self._outbox()
        posted = next(row for row in rows if row["kind"] == "posted")
        remind = next(row for row in rows if row["kind"] == "remind")
        self.assertIsNotNone(posted["sent_at"])
        self.assertIsNone(remind["sent_at"])
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE telegram_outbox SET due_at=? WHERE kind='remind'",
                (utc_now(),))
        with mock.patch.object(
                telegram, "send_message", side_effect=RuntimeError("offline")):
            self.assertEqual(self.service.send_due(), 0)
        remind = next(
            row for row in self._outbox() if row["kind"] == "remind")
        self.assertEqual(remind["attempts"], 1)
        self.assertIn("offline", remind["error_message"])

    def test_skips_tasks_posted_before_enable(self):
        self.settings.telegram_enabled_at = "2026-12-07T00:00:00+00:00"
        self._insert_task(1, posted_at="2026-12-06T00:00:00+00:00")
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self.assertEqual(self._outbox(), [])

    def test_notifies_video_with_post_after_enable_and_counts_all_parts(self):
        self.settings.telegram_enabled_at = "2026-12-07T00:00:00+00:00"
        self._insert_task(1, posted_at="2026-12-06T00:00:00+00:00")
        self._insert_task(2, posted_at="2026-12-07T03:00:00+00:00")
        self.assertEqual(self.service.queue_upload_groups(), 2)
        self.assertIn("đã đăng 2/2 phần thành công", self._outbox()[0]["message"])

    def test_start_records_baseline_when_missing(self):
        self.settings.telegram_enabled_at = ""
        self.service.start()
        self.service.stop()
        self.assertTrue(self.settings.telegram_enabled_at)

    def test_send_test_uses_configured_chat(self):
        with mock.patch.object(telegram, "send_message") as send:
            thread = self.service.send_test()
            thread.join(2)
        send.assert_called_once_with(
            "123:abc", "999", "Đã kết nối thông báo Telegram.")

    def test_send_test_skipped_when_unconfigured(self):
        self.settings.telegram_bot_token = ""
        self.assertIsNone(self.service.send_test())

    def test_purge_stale_drops_messages_for_old_videos(self):
        self.settings.telegram_enabled_at = "2026-12-07T00:00:00+00:00"
        self._insert_task(1, posted_at="2026-12-06T00:00:00+00:00")
        with self.db.connect() as connection:
            for kind in ("posted", "remind"):
                connection.execute(
                    """INSERT INTO telegram_outbox(
                         media_item_id,account_id,kind,message,due_at,created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (self.media_id, self.account_id, kind, "old",
                     utc_now(), utc_now()))
        self.assertEqual(self.service.purge_stale(), 2)
        self.assertEqual(self._outbox(), [])

    def test_purge_stale_keeps_messages_for_new_videos(self):
        self.settings.telegram_enabled_at = "2026-12-07T00:00:00+00:00"
        self._insert_task(1, posted_at="2026-12-07T03:00:00+00:00")
        self.service.queue_upload_groups()
        self.assertEqual(self.service.purge_stale(), 0)
        self.assertEqual(len(self._outbox()), 2)

    def test_forget_pending_drops_unsent_only(self):
        self._insert_task(1)
        self.service.queue_upload_groups()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE telegram_outbox SET sent_at=? WHERE kind='posted'",
                (utc_now(),))
        self.service.forget_pending()
        kinds = [row["kind"] for row in self._outbox()]
        self.assertEqual(kinds, ["posted"])

    def test_unconfigured_service_sends_nothing(self):
        self.settings.telegram_bot_token = ""
        self._insert_task(1)
        self.assertEqual(self.service.queue_upload_groups(), 0)
        self.assertEqual(self._outbox(), [])


if __name__ == "__main__":
    unittest.main()
