from __future__ import annotations

import tempfile
import unittest
import logging
import time
import hashlib
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import sys
import types
import threading
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

from PySide6.QtCore import QPoint, QRect, QSize, Qt

from mmo_app.application import Application
from mmo_app.database import Database
from mmo_app.desktop import Desktop
from mmo_app.regions import COUNTRIES, region_display
from mmo_app.reporting import build_pipeline_report_rows, export_pipeline_report
from mmo_app.resources import ResourceMonitor
from mmo_app import services
from mmo_app.services import DownloadHandler, GpmLoginClient, ManualAction, PipelineOrchestrator, ProcessHandler, TikTokBrowserOutOfMemory, UploadHandler, YouTubeService
from mmo_app.settings import DEFAULT_GPM_API_URL, Settings
from mmo_app.tunnel import QUICK_TUNNEL_URL, CloudflareQuickTunnel
from mmo_app.updater import (
    CLOUDFLARED,
    YT_DLP,
    BinaryUpdater,
    UpdateDeferred,
    UpdateError,
    parse_sha256sums,
)
from mmo_app.ui.pages.channels_page import (
    DEFAULT_COLUMN_WIDTHS, column_widths_from_setting, sort_channel_rows)
from mmo_app.ui.main_window import clamp_window_geometry
from mmo_app.ui.services.repository import (
    UIRepository,
    format_local_time,
    format_region_time,
)
from mmo_app.websub import WebSubService
from mmo_app import youtube_notifications
from mmo_app.youtube_notifications import (
    YouTubeNotificationWatcher,
    parse_youtube_toast,
    title_matches,
    toast_target,
)


def _toast_payload(channel: str, title: str, launch_tail: str) -> bytes:
    launch = f"0|0|Default|Browser.X|0|https://www.youtube.com/|p#https://www.youtube.com/#1{launch_tail}"
    return (
        f'<toast launch="{launch}"><visual><binding template="ToastGeneric">'
        f"<text>{channel}</text><text>{title}</text>"
        f'<text placement="attribution">www.youtube.com</text>'
        f"</binding></visual></toast>"
    ).encode("utf-8")


class PipelineDatabaseTests(unittest.TestCase):
    def setUp(self):
        logging.shutdown()
        for handler in logging.getLogger().handlers[:]:
            logging.getLogger().removeHandler(handler)
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.settings = Settings(data_dir=str(root), download_dir=str(root / "downloads"), output_dir=str(root / "output"))
        self.db = Database(root / "test.db"); self.db.migrate()
        # Discovery rings the assigned account's bell; tests must not play audio.
        self._bell_patch = mock.patch.object(
            services, "play_notification_bell", return_value=True)
        self._bell_patch.start()

    def tearDown(self):
        self._bell_patch.stop()
        logging.shutdown()
        self.temp.cleanup()

    def test_discovery_and_claim_are_idempotent(self):
        service = YouTubeService(self.db, self.settings)
        self.assertTrue(service.discover("abcdefghijk", "UCtest", "Demo"))
        self.assertFalse(service.discover("abcdefghijk", "UCtest", "Demo"))
        job = self.db.claim("test", ("download",))
        self.assertEqual("download", job["kind"])
        self.assertIsNone(self.db.claim("test2", ("download",)))

    def test_log_time_is_displayed_in_local_timezone(self):
        self.assertEqual("2026-07-26 20:53:02", Desktop.format_log_time("2026-07-26T13:53:02+00:00"))
        self.assertEqual("2026-07-26 20:53:02", Desktop.format_log_time("2026-07-26 13:53:02"))

    def test_ui_time_is_displayed_in_utc_plus_7(self):
        self.assertEqual(
            "2026-07-26 20:53:02",
            format_local_time("2026-07-26T13:53:02+00:00"),
        )
        self.assertEqual(
            "20:53:02",
            format_local_time("2026-07-26T13:53:02+00:00", include_date=False),
        )
        self.assertEqual(
            "2026-07-26 20:53:02",
            format_local_time("2026-07-26 13:53:02"),
        )
        self.assertEqual("", format_local_time(None))

    def test_default_pipeline_worker_counts(self):
        self.assertEqual(2, self.settings.max_download_workers)
        self.assertEqual(1, self.settings.max_process_workers)
        self.assertEqual(1, self.settings.max_upload_workers)

    def test_retry_and_recovery(self):
        service = YouTubeService(self.db, self.settings); service.discover("12345678901", "UCtest", "Demo")
        job = self.db.claim("test", ("download",), lease_seconds=-1)
        self.assertEqual(1, self.db.recover_expired_leases())
        again = self.db.claim("test", ("download",)); self.db.fail(again["id"], "boom")
        with self.db.connect() as connection:
            row = connection.execute("SELECT status FROM jobs WHERE id=?", (again["id"],)).fetchone()
        self.assertEqual("retry_wait", row["status"])

    def test_start_holds_unfinished_jobs_until_manual_retry(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Active')").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Upload video')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'rendered','upload_1.mp4')""", (media_id,)).lastrowid
            task_id = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""", (media_id, artifact_id, account_id)).lastrowid
        job_id = self.db.enqueue(
            "upload", media_id, f"upload:{task_id}", json.dumps({"task_id": task_id}))
        download_id = self.db.enqueue("download", media_id, "download:old")
        process_id = self.db.enqueue("process", media_id, "process:old")
        self.assertEqual(3, self.db.hold_unfinished_jobs())
        self.assertEqual(0, self.db.hold_unfinished_jobs())
        with self.db.connect() as connection:
            job = connection.execute(
                "SELECT status,error_message FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual("manual_action", job["status"])
            self.assertIn("Thử lại đăng", job["error_message"])
            self.assertEqual(
                "pending",
                connection.execute(
                    "SELECT status FROM upload_tasks WHERE id=?", (task_id,)
                ).fetchone()["status"])
            for other_id in (download_id, process_id):
                row = connection.execute(
                    "SELECT status,error_message FROM jobs WHERE id=?",
                    (other_id,)).fetchone()
                self.assertEqual("manual_action", row["status"])
                self.assertIn("Job chờ sẵn", row["error_message"])
        self.assertIsNone(self.db.claim("worker", ("upload", "download", "process")))
        self.assertTrue(UIRepository(self.db).retry_upload_task({"id": task_id}))
        self.assertEqual("upload", self.db.claim("worker", ("upload",))["kind"])

    def test_queue_cancel_and_retry_upload_task(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Queue')").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Queue video')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'rendered','queue_1.mp4')""", (media_id,)).lastrowid
            task_id = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""", (media_id, artifact_id, account_id)).lastrowid
        job_id = self.db.enqueue(
            "upload", media_id, f"upload:{task_id}", json.dumps({"task_id": task_id}))
        repository = UIRepository(self.db)
        task = repository.list_upload_tasks()[0]
        self.assertTrue(repository.cancel_upload_task(task))
        with self.db.connect() as connection:
            self.assertEqual(
                "cancelled",
                connection.execute(
                    "SELECT status FROM upload_tasks WHERE id=?", (task_id,)
                ).fetchone()["status"])
            self.assertEqual(
                "cancelled",
                connection.execute(
                    "SELECT status FROM jobs WHERE id=?", (job_id,)
                ).fetchone()["status"])
        self.assertTrue(repository.retry_upload_task(task))
        with self.db.connect() as connection:
            self.assertEqual(
                "pending",
                connection.execute(
                    "SELECT status FROM upload_tasks WHERE id=?", (task_id,)
                ).fetchone()["status"])
            self.assertEqual(
                "queued",
                connection.execute(
                    "SELECT status FROM jobs WHERE id=?", (job_id,)
                ).fetchone()["status"])
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='posting' WHERE id=?", (task_id,))
        self.assertFalse(repository.retry_upload_task(task))

    def test_revert_posted_waits_for_manual_retry(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Revert')").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Revert video')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'rendered','revert_1.mp4')""", (media_id,)).lastrowid
            task_id = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""", (media_id, artifact_id, account_id)).lastrowid
        job_id = self.db.enqueue(
            "upload", media_id, f"upload:{task_id}", json.dumps({"task_id": task_id}))
        self.db.claim("worker", ("upload",))
        self.db.complete(job_id)
        with self.db.connect() as connection:
            connection.execute(
                """UPDATE upload_tasks SET status='completed',posted_at='x'
                   WHERE id=?""", (task_id,))
        repository = UIRepository(self.db)
        task = repository.list_upload_tasks()[0]
        self.assertTrue(repository.revert_upload_task_posted(task))
        with self.db.connect() as connection:
            self.assertEqual(
                "pending",
                connection.execute(
                    "SELECT status FROM upload_tasks WHERE id=?", (task_id,)
                ).fetchone()["status"])
            self.assertEqual(
                "completed",
                connection.execute(
                    "SELECT status FROM jobs WHERE id=?", (job_id,)
                ).fetchone()["status"])
            self.assertEqual("", connection.execute(
                "SELECT COALESCE(posted_at,'') FROM upload_tasks WHERE id=?",
                (task_id,)).fetchone()[0])
        self.assertIsNone(self.db.claim("worker-2", ("upload",)))
        self.assertTrue(repository.retry_upload_task(task))
        self.assertEqual("upload", self.db.claim("worker-3", ("upload",))["kind"])

    def test_failed_job_policy_controls_job_outcome(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Demo')").lastrowid
        pipeline = PipelineOrchestrator(self.db, self.settings)
        expected = {"retry": "retry_wait", "manual": "manual_action", "skip": "cancelled"}
        for policy, status in expected.items():
            self.settings.failed_job_policy = policy
            self.db.enqueue("process", media_id, f"process:policy-{policy}")
            job = self.db.claim(f"worker-{policy}", ("process",))
            pipeline._handle_job_error(job["id"], "boom")
            with self.db.connect() as connection:
                row = connection.execute(
                    "SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
            self.assertEqual(status, row["status"], policy)

    def test_upload_error_cancels_only_the_whole_failed_video(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Upload')").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Upload fail')").lastrowid
            other_media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Other video')").lastrowid
            task_ids = []
            for index in (1, 2):
                artifact_id = connection.execute(
                    """INSERT INTO artifacts(media_item_id,kind,path)
                       VALUES (?,'rendered',?)""",
                    (media_id, f"fail_{index}.mp4")).lastrowid
                task_ids.append(connection.execute(
                    """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                       VALUES (?,?,?)""",
                    (media_id, artifact_id, account_id)).lastrowid)
            other_artifact = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'rendered','other_1.mp4')""",
                (other_media_id,)).lastrowid
            other_task = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""",
                (other_media_id, other_artifact, account_id)).lastrowid
        job_ids = [
            self.db.enqueue(
                "upload", media_id, f"upload:{task_id}",
                json.dumps({"task_id": task_id}))
            for task_id in task_ids
        ]
        other_job = self.db.enqueue(
            "upload", other_media_id, f"upload:{other_task}",
            json.dumps({"task_id": other_task}))
        job = self.db.claim("worker", ("upload",))
        self.assertEqual(job_ids[0], job["id"])
        pipeline = PipelineOrchestrator(self.db, self.settings)
        self.settings.failed_job_policy = "retry"
        pipeline._handle_job_error(job["id"], "TikTok: lỗi chọn file", "upload")
        pipeline._stop_video_uploads_after_failure(job, "TikTok: lỗi chọn file")
        with self.db.connect() as connection:
            first = connection.execute(
                "SELECT status FROM jobs WHERE id=?", (job_ids[0],)).fetchone()
            second = connection.execute(
                "SELECT status FROM jobs WHERE id=?", (job_ids[1],)).fetchone()
            other = connection.execute(
                "SELECT status FROM jobs WHERE id=?", (other_job,)).fetchone()
            task_statuses = [
                connection.execute(
                    "SELECT status FROM upload_tasks WHERE id=?", (task_id,)
                ).fetchone()["status"]
                for task_id in (*task_ids, other_task)
            ]
        self.assertEqual("failed", first["status"])
        self.assertEqual("cancelled", second["status"])
        self.assertEqual("queued", other["status"])
        self.assertEqual(["cancelled", "cancelled", "pending"], task_statuses)
        self.assertEqual(other_job, self.db.claim("worker-2", ("upload",))["id"])

    def test_kill_and_pause_close_every_open_gpm_profile(self):
        pipeline = PipelineOrchestrator(self.db, self.settings)
        with mock.patch.object(
                UploadHandler, "close_all_profiles") as close:
            pipeline.kill_running_jobs()
            deadline = time.time() + 2
            while not close.called and time.time() < deadline:
                time.sleep(0.01)
        close.assert_called_once_with(self.db, self.settings)

        app = Application(self.settings)
        with mock.patch.object(
                UploadHandler, "close_all_profiles") as close:
            app.pause()
        close.assert_called_once_with(app.database, self.settings)

    def test_cookie_download_error_does_not_retry(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Cookie')").lastrowid
        pipeline = PipelineOrchestrator(self.db, self.settings)
        self.settings.failed_job_policy = "retry"
        self.db.enqueue("download", media_id, "download:cookie-error")
        job = self.db.claim("worker-cookie", ("download",))
        pipeline._handle_job_error(
            job["id"], "Sign in to confirm you're not a bot. Use --cookies", job["kind"])
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual("failed", row["status"])

    def test_download_passes_ffmpeg_location_to_ytdlp(self):
        captured_options = {}
        output_path = Path(self.settings.download_dir) / "UCtest" / "Downloaded [ffmpeg00001].mp4"
        self.settings.ffmpeg_path = str(Path(self.temp.name) / "ffmpeg.exe")

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, url, download=True):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mp4")
                return {"id": "ffmpeg00001", "title": "Downloaded", "ext": "mp4"}

            def prepare_filename(self, info):
                return str(output_path)

        original_module = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        try:
            with self.db.connect() as connection:
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('ffmpeg00001','UCtest','Downloaded','https://www.youtube.com/watch?v=ffmpeg00001')"""
                ).lastrowid
            DownloadHandler(self.db, self.settings).run({"media_item_id": media_id})
        finally:
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module

        self.assertEqual(self.settings.ffmpeg_path, captured_options["ffmpeg_location"])

    def test_download_handler_uses_updater_binary_when_present(self):
        binary = Path(self.settings.data_dir) / "bin" / "yt-dlp.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"binary")
        output_path = (
            Path(self.settings.download_dir) / "UCbin" /
            "Downloaded [bin0000001].mp4")
        calls = []

        def fake_run(args, timeout=None):
            calls.append(list(args))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"mp4")
            return services.subprocess.CompletedProcess(
                args, 0, stdout=f"{output_path}\n", stderr="")

        original_run = DownloadHandler._run_ytdlp_binary
        original_bell = services.play_notification_bell
        try:
            DownloadHandler._run_ytdlp_binary = staticmethod(fake_run)
            services.play_notification_bell = lambda *_args, **_kwargs: True
            with self.db.connect() as connection:
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('bin0000001','UCbin','Downloaded',
                               'https://www.youtube.com/watch?v=bin0000001')"""
                ).lastrowid
            DownloadHandler(self.db, self.settings).run(
                {"media_item_id": media_id})
        finally:
            DownloadHandler._run_ytdlp_binary = staticmethod(original_run)
            services.play_notification_bell = original_bell
        download_args = calls[-1]
        self.assertIn("--ignore-config", download_args)
        self.assertIn("-f", download_args)
        self.assertIn("--print", download_args)
        self.assertIn("after_move:filepath", download_args)
        # Windows cp1252 stdout garbles non-ASCII paths; force UTF-8.
        self.assertEqual("utf-8", download_args[download_args.index("--encoding") + 1])
        with self.db.connect() as connection:
            status = connection.execute(
                "SELECT status FROM media_items WHERE id=?", (media_id,)
            ).fetchone()["status"]
            process_jobs = connection.execute(
                "SELECT COUNT(*) AS total FROM jobs WHERE kind='process'"
            ).fetchone()["total"]
        self.assertEqual("downloaded", status)
        self.assertEqual(1, process_jobs)

    def test_download_quality_follows_account_override(self):
        binary = Path(self.settings.data_dir) / "bin" / "yt-dlp.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"binary")
        output_path = (
            Path(self.settings.download_dir) / "UCquality" /
            "Downloaded [q720000001].mp4")
        calls = []

        def fake_run(args, timeout=None):
            calls.append(list(args))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"mp4")
            return services.subprocess.CompletedProcess(
                args, 0, stdout=f"{output_path}\n", stderr="")

        original_run = DownloadHandler._run_ytdlp_binary
        try:
            DownloadHandler._run_ytdlp_binary = staticmethod(fake_run)
            with self.db.connect() as connection:
                account_id = connection.execute(
                    """INSERT INTO tiktok_accounts(name,download_quality)
                       VALUES ('Quality','h264_720')""").lastrowid
                media_id = connection.execute(
                    """INSERT INTO media_items(
                         youtube_video_id,channel_id,title,source_url,
                         upload_account_id)
                       VALUES ('q720000001','UCquality','Downloaded',
                               'https://www.youtube.com/watch?v=q720000001',?)""",
                    (account_id,)).lastrowid
            DownloadHandler(self.db, self.settings).run(
                {"media_item_id": media_id})
        finally:
            DownloadHandler._run_ytdlp_binary = staticmethod(original_run)
        download_args = calls[-1]
        fmt = download_args[download_args.index("-f") + 1]
        self.assertEqual(services.DOWNLOAD_FORMATS["h264_720"], fmt)
        self.assertIn("avc1", fmt)
        self.assertIn("height<=720", fmt)

    def test_download_propagates_test_payload_to_process_job(self):
        output_path = Path(self.settings.download_dir) / "test-account" / "Downloaded [testjob0001].mp4"

        class FakeYoutubeDL:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, url, download=True):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mp4")
                return {"id": "testjob0001", "title": "Downloaded", "ext": "mp4"}

            def prepare_filename(self, info):
                return str(output_path)

        original_module = sys.modules.get("yt_dlp")
        original_bell = services.play_notification_bell
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        services.play_notification_bell = lambda *_args, **_kwargs: True
        try:
            with self.db.connect() as connection:
                account_id = connection.execute(
                    "INSERT INTO tiktok_accounts(name) VALUES ('Test')").lastrowid
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('testjob0001','test_account_1','Downloaded','https://www.youtube.com/watch?v=testjob0001')"""
                ).lastrowid
            job_id = self.db.enqueue(
                "download", media_id, "download:testjob0001",
                json.dumps({"test_account_id": account_id, "is_test": 1}))
            with self.db.connect() as connection:
                job = connection.execute(
                    "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            DownloadHandler(self.db, self.settings).run(job)
        finally:
            services.play_notification_bell = original_bell
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module
        with self.db.connect() as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE kind='process' ORDER BY id DESC LIMIT 1").fetchone()
        payload = json.loads(job["payload"])
        self.assertEqual(1, payload["is_test"])
        self.assertEqual(account_id, payload["test_account_id"])
        self.assertIn("artifact_id", payload)

    def test_download_uses_cookiefile_when_configured(self):
        captured_options = {}
        output_path = Path(self.settings.download_dir) / "UCtest" / "Downloaded [cookie00001].mp4"
        cookies_path = Path(self.temp.name) / "cookies.txt"
        cookies_path.write_text("dummy", encoding="utf-8")
        self.settings.youtube_cookies_path = str(cookies_path)

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, url, download=True):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mp4")
                return {"id": "cookie00001", "title": "Downloaded", "ext": "mp4"}

            def prepare_filename(self, info):
                return str(output_path)

        original_module = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        try:
            with self.db.connect() as connection:
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('cookie00001','UCtest','Downloaded','https://www.youtube.com/watch?v=cookie00001')"""
                ).lastrowid
            DownloadHandler(self.db, self.settings).run({"media_item_id": media_id})
        finally:
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module

        self.assertEqual(str(cookies_path), captured_options["cookiefile"])

    def test_download_quality_options_map_to_formats(self):
        self.assertIn("av01", DownloadHandler.download_format("av1_1080"))
        self.assertIn("avc1", DownloadHandler.download_format("h264_1080"))
        self.assertIn("height<=720", DownloadHandler.download_format("av1_720"))
        self.assertIn("bv*+ba", DownloadHandler.download_format("unknown"))

    def test_download_rejects_missing_cookie_file(self):
        self.settings.youtube_cookies_path = str(Path(self.temp.name) / "missing.txt")
        with self.db.connect() as connection:
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('cookiemiss1','UCtest','Missing','https://www.youtube.com/watch?v=cookiemiss1')"""
            ).lastrowid
        with self.assertRaisesRegex(RuntimeError, "Không tìm thấy file cookies YouTube"):
            DownloadHandler(self.db, self.settings).run({"media_item_id": media_id})

    def test_download_js_runtime_prefers_deno_then_node(self):
        def which(name):
            return "/usr/bin/deno" if name == "deno" else None
        with mock.patch("mmo_app.services.shutil.which", side_effect=which):
            self.assertEqual({"deno": {}}, DownloadHandler.js_runtime_options())
        def which_node(name):
            return "/usr/bin/node" if name == "node" else None
        with mock.patch("mmo_app.services.shutil.which", side_effect=which_node):
            self.assertEqual({"node": {}}, DownloadHandler.js_runtime_options())
        with mock.patch("mmo_app.services.shutil.which", return_value=None):
            self.assertEqual({}, DownloadHandler.js_runtime_options())

    def test_video_kind_classifies_shorts_and_long_videos(self):
        self.assertEqual("short", services.video_kind(30, (1080, 1920)))
        self.assertEqual("short", services.video_kind(180, (1080, 1080)))
        self.assertEqual("long", services.video_kind(181, (1080, 1920)))
        self.assertEqual("long", services.video_kind(30, (1920, 1080)))
        self.assertEqual("long", services.video_kind(None, (1080, 1920)))

    def test_elapsed_duration_is_formatted_for_logs(self):
        self.assertEqual("0 giây", services.format_elapsed_seconds(0))
        self.assertEqual("45 giây", services.format_elapsed_seconds(45.4))
        self.assertEqual("2 phút 5 giây", services.format_elapsed_seconds(125))
        self.assertEqual("1 giờ 2 phút", services.format_elapsed_seconds(3720))

    def test_table_sort_rows_uses_numeric_aware_column_text(self):
        from mmo_app.ui.components.table_sort import sort_rows
        rows = [{"n": 10}, {"n": 2}, {"n": 100}]
        text = lambda row, _column: row["n"]
        self.assertEqual(
            [2, 10, 100],
            [row["n"] for row in sort_rows(rows, 0, False, text)])
        self.assertEqual(
            [100, 10, 2],
            [row["n"] for row in sort_rows(rows, 0, True, text)])

    def test_table_sorter_third_click_clears_sort(self):
        from mmo_app.ui.components.table_sort import TableSorter

        class Signal:
            def connect(self, callback):
                self.callback = callback

        class Header:
            def __init__(self):
                self.sectionClicked = Signal()
                self.shown = None

            def setSectionsClickable(self, _value):
                pass

            def setSortIndicatorShown(self, value):
                self.shown = value

            def setSortIndicator(self, _column, _order):
                pass

        class Table:
            def __init__(self):
                self.header = Header()

            def horizontalHeader(self):
                return self.header

        table = Table()
        sorter = TableSorter(table, lambda row, column: row[column])
        rows = [{"n": 2}, {"n": 10}]
        sorter.sort_by(0)
        self.assertEqual(0, sorter.column)
        self.assertEqual(Qt.AscendingOrder, sorter.order)
        self.assertTrue(table.header.shown)
        sorter.sort_by(0)
        self.assertEqual(Qt.DescendingOrder, sorter.order)
        self.assertTrue(table.header.shown)
        sorter.sort_by(0)
        self.assertEqual(-1, sorter.column)
        self.assertFalse(table.header.shown)
        self.assertIs(rows, sorter.apply(rows))

    def test_download_skips_video_when_channel_filter_does_not_match(self):
        extract_calls = []

        class FakeYoutubeDL:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, _url, download=True):
                extract_calls.append(download)
                if download:
                    raise AssertionError("Không được tải video khi bộ lọc kênh không khớp")
                return {
                    "id": "longfilter1", "title": "Long", "ext": "mp4",
                    "duration": 600, "width": 1080, "height": 1920,
                }

            def prepare_filename(self, _info):
                raise AssertionError("Không được chuẩn bị filename khi đã skip trước tải")

        original_module = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        try:
            with self.db.connect() as connection:
                connection.execute("INSERT INTO channels(channel_id) VALUES ('UClong')")
                account_id = connection.execute(
                    "INSERT INTO tiktok_accounts(name) VALUES ('TikTok')").lastrowid
                route_id = connection.execute(
                    "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                    (account_id,)).lastrowid
                connection.execute(
                    """INSERT INTO channel_route_sources(
                         route_id,channel_id,source_url,video_type)
                       VALUES (?,?,?,'short')""",
                    (route_id, "UClong", "https://youtube.com/@long"),
                )
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('longfilter1','UClong','Long',
                               'https://www.youtube.com/watch?v=longfilter1')"""
                ).lastrowid
                job_id = connection.execute(
                    """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                       VALUES ('download',?,'download:longfilter1','leased')""",
                    (media_id,),
                ).lastrowid
            DownloadHandler(self.db, self.settings).run(
                {"id": job_id, "media_item_id": media_id})
        finally:
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module

        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status,error_message FROM media_items WHERE id=?",
                (media_id,)).fetchone()
            process_jobs = connection.execute(
                "SELECT COUNT(*) count FROM jobs WHERE kind='process'").fetchone()["count"]
        self.assertEqual("skipped", media["status"])
        self.assertIn("chỉ tải video short", media["error_message"])
        self.assertEqual(0, process_jobs)
        self.assertEqual([False], extract_calls)

    def test_download_skips_video_when_orientation_filter_does_not_match(self):
        self.settings.source_orientation_filter = "portrait"
        extract_calls = []

        class FakeYoutubeDL:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, _url, download=True):
                extract_calls.append(download)
                if download:
                    raise AssertionError("Không được tải video khi metadata đã biết không đúng hướng")
                return {"id": "orient00001", "title": "Landscape", "ext": "mp4", "width": 1920, "height": 1080}

            def prepare_filename(self, _info):
                raise AssertionError("Không được chuẩn bị filename khi đã skip trước tải")

        original_module = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        try:
            with self.db.connect() as connection:
                connection.execute("INSERT INTO channels(channel_id) VALUES ('UCvertical')")
                account_id = connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok')").lastrowid
                route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)).lastrowid
                connection.execute(
                    "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                    (route_id, "UCvertical", "https://youtube.com/@vertical"),
                )
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('orient00001','UCvertical','Landscape','https://www.youtube.com/watch?v=orient00001')"""
                ).lastrowid
                job_id = connection.execute(
                    """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                       VALUES ('download',?,'download:orient00001','leased')""",
                    (media_id,),
                ).lastrowid
            DownloadHandler(self.db, self.settings).run({"id": job_id, "media_item_id": media_id})
        finally:
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module

        with self.db.connect() as connection:
            media = connection.execute("SELECT status,error_message FROM media_items WHERE id=?", (media_id,)).fetchone()
            process_jobs = connection.execute("SELECT COUNT(*) count FROM jobs WHERE kind='process'").fetchone()["count"]
            event = connection.execute("SELECT message FROM job_events ORDER BY id DESC LIMIT 1").fetchone()["message"]
        self.assertEqual("skipped", media["status"])
        self.assertIn("chỉ video dọc", media["error_message"])
        self.assertEqual(0, process_jobs)
        self.assertIn("bỏ qua video", event)
        self.assertEqual([False], extract_calls)

    def test_download_falls_back_to_local_probe_when_metadata_has_no_dimensions(self):
        self.settings.source_orientation_filter = "portrait"
        output_path = Path(self.settings.download_dir) / "UCfallback" / "Landscape [fallback01].mp4"
        extract_calls = []

        class FakeYoutubeDL:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, _url, download=True):
                extract_calls.append(download)
                if not download:
                    return {"id": "fallback01", "title": "Landscape", "ext": "mp4"}
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mp4")
                return {"id": "fallback01", "title": "Landscape", "ext": "mp4"}

            def prepare_filename(self, _info):
                return str(output_path)

        original_module = sys.modules.get("yt_dlp")
        original_dimensions = DownloadHandler._dimensions
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        try:
            DownloadHandler._dimensions = lambda _handler, _path: (1920, 1080)
            with self.db.connect() as connection:
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('fallback01','UCfallback','Landscape','https://www.youtube.com/watch?v=fallback01')"""
                ).lastrowid
                job_id = connection.execute(
                    """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                       VALUES ('download',?,'download:fallback01','leased')""",
                    (media_id,),
                ).lastrowid
            DownloadHandler(self.db, self.settings).run({"id": job_id, "media_item_id": media_id})
        finally:
            DownloadHandler._dimensions = original_dimensions
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module

        with self.db.connect() as connection:
            media = connection.execute("SELECT status,error_message FROM media_items WHERE id=?", (media_id,)).fetchone()
            events = [row["message"] for row in connection.execute("SELECT message FROM job_events ORDER BY id").fetchall()]
            process_jobs = connection.execute("SELECT COUNT(*) count FROM jobs WHERE kind='process'").fetchone()["count"]
        self.assertEqual([False, True], extract_calls)
        self.assertEqual("skipped", media["status"])
        self.assertIn("file đã tải", media["error_message"])
        self.assertEqual(0, process_jobs)
        self.assertTrue(any("sẽ tải rồi kiểm tra bằng ffprobe" in event for event in events))

    def test_websub_notification_is_primary_ingest(self):
        youtube = YouTubeService(self.db, self.settings)
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title,source_url) VALUES ('UCdemo','Demo Channel','https://www.youtube.com/@demo')"
            )
        websub = WebSubService(self.db, self.settings, youtube)
        body = b'''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
        <entry><yt:videoId>websub00001</yt:videoId><yt:channelId>UCdemo</yt:channelId>
        <title>Realtime</title><published>2026-07-07T00:00:00Z</published></entry></feed>'''
        self.assertEqual(1, websub.receive_notification(body))
        self.assertEqual(0, websub.receive_notification(body))
        with self.db.connect() as connection:
            job = connection.execute("SELECT kind,status FROM jobs").fetchone()
            events = [row["message"] for row in connection.execute("SELECT message FROM job_events ORDER BY id").fetchall()]
        self.assertEqual(("download", "queued"), (job["kind"], job["status"]))
        self.assertTrue(any("WebSub đã nhận thông báo video mới: Realtime" in event for event in events))
        self.assertTrue(any("Demo Channel" in event and "https://www.youtube.com/watch?v=websub00001" in event for event in events))
        self.assertTrue(any("WebSub nhận thông báo video đã có trong hệ thống nên bỏ qua" in event for event in events))

    def test_websub_ignores_notifications_from_paused_channel(self):
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title,active) VALUES ('UCpaused','Paused Channel',0)"
            )
        websub = WebSubService(self.db, self.settings, YouTubeService(self.db, self.settings))
        body = b'''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
        <entry><yt:videoId>paused00001</yt:videoId><yt:channelId>UCpaused</yt:channelId>
        <title>Paused video</title><published>2026-07-07T00:00:00Z</published></entry></feed>'''
        self.assertEqual(0, websub.receive_notification(body))
        with self.db.connect() as connection:
            self.assertIsNone(connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='paused00001'").fetchone())
            self.assertIsNone(connection.execute(
                "SELECT id FROM jobs WHERE kind='download'").fetchone())
            events = [row["message"] for row in connection.execute(
                "SELECT message FROM job_events ORDER BY id").fetchall()]
        self.assertTrue(any("bỏ qua video mới vì kênh đang tạm dừng" in event for event in events))

    def test_websub_verification_marks_channel_subscribed(self):
        channel_id = "UCverify000000000000000001"
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id,title) VALUES (?,?)", (channel_id, "Verify Channel"))
        websub = WebSubService(self.db, self.settings, YouTubeService(self.db, self.settings))
        websub.record_verification(
            "subscribe",
            f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}",
            "3600",
        )
        with self.db.connect() as connection:
            channel = connection.execute("SELECT subscription_status,subscribed_at,subscription_expires_at FROM channels WHERE channel_id=?", (channel_id,)).fetchone()
            event = connection.execute("SELECT message FROM job_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("subscribed", channel["subscription_status"])
        self.assertTrue(channel["subscribed_at"])
        self.assertTrue(channel["subscription_expires_at"])
        self.assertIn("WebSub đã subscribe thành công kênh YouTube: Verify Channel", event["message"])

    def test_websub_renew_due_does_not_subscribe_same_channel_twice(self):
        self.settings.public_domain = "https://example.com"
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id,active) VALUES ('UCrenew1',1)")
            connection.execute("INSERT INTO channels(channel_id,active) VALUES ('UCrenew2',1)")
        websub = WebSubService(self.db, self.settings, YouTubeService(self.db, self.settings))
        websub.youtube.sync_channels = lambda: None
        calls = []
        websub.subscribe = lambda channel_id: calls.append(channel_id)
        self.assertEqual(2, websub.renew_due(force=True))
        self.assertEqual(0, websub.renew_due(force=True))
        self.assertEqual({"UCrenew1", "UCrenew2"}, set(calls))

    def test_mobile_aspect_ratio_filters_fit_without_cropping(self):
        self.assertEqual("", ProcessHandler.video_filter("original"))
        self.assertEqual(
            "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
            ProcessHandler.video_filter("9:16"),
        )
        self.assertIn("pad=1080:1350", ProcessHandler.video_filter("4:5"))
        self.assertNotIn("crop=", ProcessHandler.video_filter("9:16"))

    def test_zoom_in_filter_crops_excess_and_pads_missing_space(self):
        filter_text = ProcessHandler.video_filter("9:16", 150)
        self.assertIn("scale=1620:2880:force_original_aspect_ratio=decrease", filter_text)
        self.assertIn(r"crop=min(iw\,1080):min(ih\,1920):(iw-ow)/2:(ih-oh)/2", filter_text)
        self.assertIn("pad=1080:1920", filter_text)
        box = ProcessHandler.scaled_video_box((1920, 1080), "9:16", 150)
        self.assertEqual(1080, box.video_width)
        self.assertEqual(910, box.video_height)

    def test_independent_height_zoom_stretches_vertical_only(self):
        filter_text = ProcessHandler.video_filter("9:16", 100, 140)
        self.assertIn(
            "scale=1080:1920:force_original_aspect_ratio=decrease,"
            "scale=trunc(iw*1/2)*2:trunc(ih*1.4/2)*2",
            filter_text,
        )
        box = ProcessHandler.scaled_video_box((1920, 1080), "9:16", 100, 140)
        self.assertEqual(1080, box.video_width)
        self.assertGreater(box.video_height, 606)
        self.assertLess(box.video_height, 1920)
        width_box = ProcessHandler.scaled_video_box((1920, 1080), "9:16", 150, 100)
        self.assertEqual(606, width_box.video_height)
        self.assertGreaterEqual(width_box.video_width, 1080)

    def test_caption_above_video_uses_rounded_font(self):
        handler = ProcessHandler(self.db, self.settings)
        font = handler.caption_font("Tiêu đề tiếng Việt", 56)
        self.assertIsNotNone(font)

    def test_zoom_factor_can_go_down_to_zero(self):
        filter_text = ProcessHandler.video_filter("9:16", 0)
        self.assertIn("scale=2:2:force_original_aspect_ratio=decrease", filter_text)
        self.settings.video_zoom_percent = 0
        options = ProcessHandler(self.db, self.settings)._processing_options(None)
        self.assertEqual(0, options.zoom_percent)

    def test_download_start_plays_account_notification_sound(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCbell')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,notification_sound) VALUES ('TikTok','bell.wav')"
            ).lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)
            ).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCbell", "https://youtube.com/@bell"),
            )
        played = []
        original = services.play_notification_bell
        try:
            services.play_notification_bell = (
                lambda path="", ffmpeg_binary="ffmpeg", duration_seconds=None:
                played.append((path, duration_seconds)) or True)
            DownloadHandler(self.db, self.settings)._notify_download_started(None, "UCbell", "Bell demo")
        finally:
            services.play_notification_bell = original
        self.assertEqual([("bell.wav", self.settings.notification_bell_seconds)], played)

    def test_download_start_skips_bell_when_account_bell_disabled(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCnobell')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,notification_sound,bell_enabled) "
                "VALUES ('TikTok','bell.wav',0)"
            ).lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)
            ).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCnobell", "https://youtube.com/@nobell"),
            )
        played = []
        original = services.play_notification_bell
        try:
            services.play_notification_bell = (
                lambda *_args, **_kwargs: played.append(True) or True)
            DownloadHandler(self.db, self.settings)._notify_download_started(
                None, "UCnobell", "No bell demo")
        finally:
            services.play_notification_bell = original
        self.assertEqual([], played)

    def test_notification_bell_stops_on_demand(self):
        bell = services.NotificationBell(duration_seconds=30)
        with mock.patch("winsound.MessageBeep"), mock.patch("winsound.PlaySound"):
            self.assertTrue(bell.play("", "ffmpeg"))
            self.assertTrue(bell.is_playing)
            bell.stop()
            self.assertFalse(bell.is_playing)
            time.sleep(0.05)

    def test_part_count_uses_speed_adjusted_duration_thresholds(self):
        expected = {
            299.9: 1,
            300.0: 2,
            479.9: 2,
            480.0: 3,
            899.9: 3,
            900.0: 4,
            1079.9: 4,
            1080.0: 5,
            3600.0: 5,
        }
        for duration, parts in expected.items():
            self.assertEqual(parts, ProcessHandler.part_count_for_duration(duration))

    def test_part_count_uses_configured_split_thresholds(self):
        thresholds = [60, 120, 180, 240]
        self.assertEqual(1, ProcessHandler.part_count_for_duration(59, thresholds))
        self.assertEqual(2, ProcessHandler.part_count_for_duration(60, thresholds))
        self.assertEqual(3, ProcessHandler.part_count_for_duration(120, thresholds))
        self.assertEqual(4, ProcessHandler.part_count_for_duration(180, thresholds))
        self.assertEqual(5, ProcessHandler.part_count_for_duration(240, thresholds))
        self.assertEqual(2, ProcessHandler.part_count_for_duration(90, [120, 60, 180, 240]))

    def test_parts_have_slight_length_difference_and_absorb_remainder(self):
        ranges = ProcessHandler.segment_ranges_for_parts(1000.0, 4)
        self.assertEqual(4, len(ranges))
        lengths = [length for _, length in ranges]
        self.assertAlmostEqual(1000.0, sum(lengths), places=6)
        self.assertGreater(len(set(round(length, 3) for length in lengths)), 1)
        self.assertEqual(4, len(set(round(length, 3) for length in lengths)))
        for length in lengths:
            self.assertGreaterEqual(length, 250.0 * 0.9)
            self.assertLessEqual(length, 250.0 * 1.1)
        self.assertAlmostEqual(ranges[-1][0], sum(lengths[:-1]), places=6)
        self.assertEqual([(0.0, 42.0)], ProcessHandler.segment_ranges_for_parts(42.0, 1))

    def test_process_splits_after_applying_speed_timeline(self):
        self.settings.video_speed = 2.0
        self.settings.split_enabled = True
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("speed000001", "UCspeed", "Speed demo")
        with self.db.connect() as connection:
            media_id = connection.execute("SELECT id FROM media_items WHERE youtube_video_id='speed000001'").fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)", (media_id, str(source))
            ).lastrowid
            job = {"id": 1, "media_item_id": media_id, "payload": json.dumps({"artifact_id": artifact_id})}

        calls = []
        original_duration = ProcessHandler._duration
        original_render = ProcessHandler._render
        original_route_uploads = ProcessHandler._route_uploads
        try:
            ProcessHandler._duration = lambda _handler, _source: 600.0

            def fake_render(handler, _source, destination, start, length, title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
                calls.append((start, length, part, total_parts))

            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._render = original_render
            ProcessHandler._route_uploads = original_route_uploads

        self.assertEqual(2, len(calls))
        self.assertEqual((0.0, 291.0, 1, 2), calls[0])
        self.assertAlmostEqual(291.0, calls[1][0], places=2)
        self.assertAlmostEqual(309.0, calls[1][1], places=2)
        with self.db.connect() as connection:
            messages = [row["message"] for row in connection.execute(
                "SELECT message FROM job_events ORDER BY id").fetchall()]
        self.assertTrue(any("Xử lý xong phần 1/2" in message for message in messages))
        self.assertTrue(any("Xử lý xong phần 2/2" in message for message in messages))

    def test_process_starts_upload_for_part_before_rendering_next(self):
        self.settings.split_enabled = True
        source = Path(self.temp.name) / "partial_source.mp4"
        source.write_bytes(b"video")
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCpartial')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Partial')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                "VALUES (?,?,?)",
                (route_id, "UCpartial", "https://youtube.com/@partial"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,status)
                   VALUES ('partial0001','UCpartial','Partial demo',
                           'https://www.youtube.com/watch?v=partial0001','downloaded')"""
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            job = {"id": None, "media_item_id": media_id,
                   "payload": json.dumps({"artifact_id": artifact_id})}
        upload_counts = []
        original_duration = ProcessHandler._duration
        original_render = ProcessHandler._render
        try:
            ProcessHandler._duration = lambda _handler, _source: 600.0

            def fake_render(handler, _source, destination, start, length,
                            title="", part=1, total_parts=1, options=None):
                with self.db.connect() as connection:
                    upload_counts.append(connection.execute(
                        "SELECT COUNT(*) FROM jobs WHERE kind='upload'"
                    ).fetchone()[0])
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")

            ProcessHandler._render = fake_render
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._render = original_render
        self.assertGreater(len(upload_counts), 1)
        self.assertEqual(list(range(len(upload_counts))), upload_counts)
        with self.db.connect() as connection:
            tasks = connection.execute(
                "SELECT COUNT(*) FROM upload_tasks").fetchone()[0]
            uploads = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='upload'").fetchone()[0]
        self.assertEqual(len(upload_counts), tasks)
        self.assertEqual(len(upload_counts), uploads)

    def test_upload_task_marked_posting_is_counted_as_posted(self):
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='posting' WHERE id=?", (task_id,))
        calls = []
        original = UploadHandler._playwright_upload
        try:
            UploadHandler._playwright_upload = staticmethod(
                lambda *args, **kwargs: calls.append(True))
            UploadHandler(self.db, self.settings).run(
                {"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._playwright_upload = original
        self.assertEqual([], calls)
        with self.db.connect() as connection:
            task = connection.execute(
                "SELECT status,posted_at FROM upload_tasks WHERE id=?",
                (task_id,)).fetchone()
            account = connection.execute(
                "SELECT posts_today FROM tiktok_accounts WHERE id=?",
                (account_id,)).fetchone()
            media = connection.execute(
                """SELECT m.status FROM media_items m
                   JOIN upload_tasks u ON u.media_item_id=m.id WHERE u.id=?""",
                (task_id,)).fetchone()
        self.assertEqual("completed", task["status"])
        self.assertTrue(task["posted_at"])
        self.assertEqual(1, account["posts_today"])
        self.assertEqual("uploaded", media["status"])

    def test_start_finishes_posting_tasks_left_from_previous_run(self):
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='posting' WHERE id=?", (task_id,))
        finished = UploadHandler(
            self.db, self.settings).finish_posting_tasks()
        self.assertEqual(1, finished)
        with self.db.connect() as connection:
            task = connection.execute(
                "SELECT status FROM upload_tasks WHERE id=?", (task_id,)).fetchone()
            account = connection.execute(
                "SELECT posts_today FROM tiktok_accounts WHERE id=?",
                (account_id,)).fetchone()
            media = connection.execute(
                """SELECT m.status FROM media_items m
                   JOIN upload_tasks u ON u.media_item_id=m.id WHERE u.id=?""",
                (task_id,)).fetchone()
        self.assertEqual("completed", task["status"])
        self.assertEqual(1, account["posts_today"])
        self.assertEqual("uploaded", media["status"])

    def test_tiktok_content_tab_is_reused_between_parts(self):
        class FakePage:
            def __init__(self, url: str, closed: bool = False):
                self.url = url
                self.closed = closed

            def is_closed(self) -> bool:
                return self.closed

        class FakeContext:
            def __init__(self, pages):
                self.pages = pages

        content = FakePage("https://www.tiktok.com/tiktokstudio")
        upload = FakePage("https://www.tiktok.com/tiktokstudio/upload")
        closed = FakePage("https://www.tiktok.com/tiktokstudio", closed=True)
        self.assertFalse(UploadHandler._is_tiktok_content_page(upload))
        self.assertIs(
            content,
            UploadHandler._find_tiktok_content_page(
                FakeContext([upload, closed, content])))
        self.assertIsNone(
            UploadHandler._find_tiktok_content_page(FakeContext([upload])))

    def test_average_part_duration_caps_total_and_drops_tail(self):
        self.settings.split_enabled = True
        self.settings.split_average_seconds_by_parts = [150, 0, 0, 0]
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("avg00000001", "UCavg", "Average demo")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='avg00000001'"
            ).fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            job = {"id": 1, "media_item_id": media_id,
                   "payload": json.dumps({"artifact_id": artifact_id})}
        calls = []
        original_duration = ProcessHandler._duration
        original_render = ProcessHandler._render
        original_route_uploads = ProcessHandler._route_uploads
        try:
            ProcessHandler._duration = lambda _handler, _source: 420.0

            def fake_render(handler, _source, destination, start, length,
                            title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
                calls.append((start, length, part, total_parts))

            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._render = original_render
            ProcessHandler._route_uploads = original_route_uploads

        self.assertEqual(2, len(calls))
        self.assertAlmostEqual(145.5, calls[0][1], places=2)
        self.assertAlmostEqual(154.5, calls[1][1], places=2)
        self.assertAlmostEqual(300.0, sum(call[1] for call in calls), places=2)
        with self.db.connect() as connection:
            messages = [row["message"] for row in connection.execute(
                "SELECT message FROM job_events ORDER BY id").fetchall()]
        self.assertTrue(any("bỏ 120.0s cuối video" in message for message in messages))
        self.assertTrue(any("giới hạn trung bình=300.0s" in message for message in messages))

    def test_account_trim_removes_head_and_tail_before_split(self):
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("trim0000001", "UCtrim", "Trim demo")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='trim0000001'").fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,trim_start_seconds,trim_end_seconds) VALUES ('Trim',10,20)"
            ).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCtrim')")
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)", (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCtrim", "https://youtube.com/@trim"))
            job = {"id": 1, "media_item_id": media_id, "payload": json.dumps({"artifact_id": artifact_id})}
        options = ProcessHandler(self.db, self.settings)._processing_options("UCtrim")
        self.assertEqual((10, 20), (options.trim_start_seconds, options.trim_end_seconds))
        calls = []
        original_duration = ProcessHandler._duration
        original_render = ProcessHandler._render
        original_route_uploads = ProcessHandler._route_uploads
        try:
            ProcessHandler._duration = lambda _handler, _source: 600.0

            def fake_render(handler, _source, destination, start, length, title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
                calls.append((start, length, part, total_parts))

            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._render = original_render
            ProcessHandler._route_uploads = original_route_uploads
        self.assertEqual(3, len(calls))
        self.assertAlmostEqual(10.0, calls[0][0], places=2)
        self.assertAlmostEqual(184.3, calls[0][1], places=2)
        self.assertAlmostEqual(194.3, calls[1][0], places=2)
        self.assertAlmostEqual(199.5, calls[1][1], places=2)
        self.assertAlmostEqual(393.8, calls[2][0], places=2)
        self.assertAlmostEqual(186.2, calls[2][1], places=2)

    def test_youtube_notification_toast_parsing_and_title_match(self):
        channel_id = "UC" + "a" * 22
        payload = _toast_payload("Kênh Demo", "Video mới nhất", channel_id)
        self.assertEqual(
            ("Kênh Demo", "Video mới nhất", f"0|0|Default|Browser.X|0|https://www.youtube.com/|p#https://www.youtube.com/#1{channel_id}"),
            parse_youtube_toast(payload),
        )
        self.assertEqual(("channel", channel_id), toast_target(parse_youtube_toast(payload)[2]))
        video_payload = _toast_payload("Kênh Demo", "Video", "abcdefghijk")
        self.assertEqual(
            ("video", "abcdefghijk"),
            toast_target(parse_youtube_toast(video_payload)[2]),
        )
        self.assertTrue(title_matches("Video mới nhấ", "Video mới nhất của tôi"))
        self.assertFalse(title_matches("Video", "Video khác hoàn toàn"))

    def test_youtube_notification_watcher_ingests_followed_channel_only(self):
        channel_id = "UC" + "a" * 22
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title,active) VALUES (?,?,1)",
                (channel_id, "Kênh Theo Dõi"))
        youtube = YouTubeService(self.db, self.settings)
        watcher = YouTubeNotificationWatcher(self.db, self.settings, youtube)

        def unexpected_resolve(_video_id):
            raise AssertionError("Không được gọi mạng cho kênh không theo dõi")

        watcher._resolve_video = unexpected_resolve
        self.assertFalse(watcher.handle_payload(
            _toast_payload("Kênh Khác", "Video lạ", "abcdefghijk")))

        watcher._resolve_video = lambda _video_id: ("Tên video đầy đủ", channel_id, "", "")
        payload = _toast_payload("Kênh Theo Dõi", "Tên video", "abcdefghijk")
        self.assertTrue(watcher.handle_payload(payload))
        self.assertFalse(watcher.handle_payload(payload))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT title,channel_id FROM media_items WHERE youtube_video_id='abcdefghijk'"
            ).fetchone()
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual(("Tên video đầy đủ", channel_id), (media["title"], media["channel_id"]))
        self.assertEqual(1, jobs)

        watcher._find_channel_video = lambda _channel_id, _title: ("zyxwvutsrqp", "Video thứ hai", "")
        self.assertTrue(watcher.handle_payload(
            _toast_payload("Kênh Theo Dõi", "Video thứ ha", channel_id)))
        with self.db.connect() as connection:
            second = connection.execute(
                "SELECT title FROM media_items WHERE youtube_video_id='zyxwvutsrqp'").fetchone()
        self.assertEqual("Video thứ hai", second["title"])

    def test_youtube_notification_poll_reads_new_toasts_once(self):
        channel_id = "UC" + "a" * 22
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title,active) VALUES (?,?,1)",
                (channel_id, "Kênh Theo Dõi"))
        path = Path(self.temp.name) / "wpndatabase.db"
        arrival = youtube_notifications.filetime_now() + 10_000_000
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE Notification(Payload BLOB, ArrivalTime INTEGER)")
            connection.execute(
                "INSERT INTO Notification VALUES (?,?)",
                (_toast_payload("Kênh Theo Dõi", "Video mới", "abcdefghijk"), arrival))
            connection.execute(
                "INSERT INTO Notification VALUES (?,?)",
                (b"<toast><text>Other app</text></toast>", arrival + 1))
            connection.execute(
                "INSERT INTO Notification VALUES (?,?)",
                (_toast_payload("Kênh Theo Dõi", "Video cũ", "zyxwvutsrqp"), arrival - 10_000_000))
        connection.close()
        watcher = YouTubeNotificationWatcher(
            self.db, self.settings, YouTubeService(self.db, self.settings))
        watcher.watermark = arrival - 1
        watcher._resolve_video = lambda _video_id: ("Video mới đầy đủ", channel_id, "", "")
        with mock.patch.object(
                youtube_notifications, "notification_database_path", return_value=path):
            self.assertEqual(1, watcher.poll_once())
            self.assertEqual(0, watcher.poll_once())
        with self.db.connect() as connection:
            ids = [row["youtube_video_id"] for row in connection.execute(
                "SELECT youtube_video_id FROM media_items ORDER BY id")]
        self.assertEqual(["abcdefghijk"], ids)

    def test_account_split_disabled_forces_single_part(self):
        self.settings.split_enabled = True
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("nosplit0001", "UCnosplit", "No split")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='nosplit0001'").fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,split_enabled) VALUES ('No split',0)").lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCnosplit')")
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)", (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCnosplit", "https://youtube.com/@nosplit"))
            job = {"id": 1, "media_item_id": media_id, "payload": json.dumps({"artifact_id": artifact_id})}
        calls = []
        original_duration = ProcessHandler._duration
        original_render = ProcessHandler._render
        original_route_uploads = ProcessHandler._route_uploads
        try:
            ProcessHandler._duration = lambda _handler, _source: 1200.0

            def fake_render(handler, _source, destination, start, length, title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
                calls.append((start, length, part, total_parts))

            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._render = original_render
            ProcessHandler._route_uploads = original_route_uploads
        self.assertEqual([(0.0, None, 1, 1)], calls)

    def test_youtube_video_url_extracts_video_id(self):
        expected = "dQw4w9WgXcQ"
        for url in (
            f"https://www.youtube.com/watch?v={expected}",
            f"https://youtube.com/watch?v={expected}&t=42",
            f"https://youtu.be/{expected}?si=abc",
            f"https://www.youtube.com/shorts/{expected}",
            f"https://www.youtube.com/live/{expected}",
        ):
            self.assertEqual(expected, YouTubeService.video_id_from_url(url))
        with self.assertRaises(ValueError):
            YouTubeService.video_id_from_url("https://example.com/watch?v=dQw4w9WgXcQ")
        with self.assertRaises(ValueError):
            YouTubeService.video_id_from_url("https://www.youtube.com/watch?v=short")

    def test_video_link_creates_download_job_for_account(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Test account')").lastrowid
        original = YouTubeService.resolve_video_url
        try:
            YouTubeService.resolve_video_url = lambda _self, _url: (
                "dQw4w9WgXcQ", "Test video title", "UCtestchannel")
            media_id = YouTubeService(self.db, self.settings).queue_video_link(
                "https://youtu.be/dQw4w9WgXcQ", account_id)
            # Re-adding the same link repairs a placeholder channel.
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE media_items SET channel_id='test_account_7' WHERE id=?",
                    (media_id,))
            self.assertEqual(
                media_id,
                YouTubeService(self.db, self.settings).queue_video_link(
                    "https://youtu.be/dQw4w9WgXcQ", account_id))
        finally:
            YouTubeService.resolve_video_url = original
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
            job = connection.execute(
                "SELECT * FROM jobs WHERE kind='download' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual("dQw4w9WgXcQ", media["youtube_video_id"])
        self.assertEqual("Test video title", media["title"])
        self.assertEqual("UCtestchannel", media["channel_id"])
        payload = json.loads(job["payload"])
        self.assertNotIn("is_test", payload)
        self.assertEqual(account_id, payload["test_account_id"])
        self.assertTrue(str(job["idempotency_key"]).startswith("link:"))

    def test_video_link_routes_to_selected_account_without_upload_job(self):
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("test0000001", "UCtest", "Test route")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='test0000001'").fetchone()["id"]
            connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','test.mp4',1)",
                (media_id,))
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,caption_text) VALUES ('Test account','Caption')").lastrowid
        ProcessHandler(self.db, self.settings)._route_uploads(
            media_id, "Test route", account_id=account_id, is_test=True)
        with self.db.connect() as connection:
            task = connection.execute("SELECT * FROM upload_tasks").fetchone()
            upload_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='upload'").fetchone()["c"]
        self.assertEqual(account_id, task["account_id"])
        self.assertEqual(1, task["is_test"])
        self.assertEqual("test_ready", task["status"])
        self.assertEqual(0, upload_jobs)

    def test_link_route_creates_pending_upload_when_account_active(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,caption_text) VALUES ('Link active','Caption')").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('linkactive1','UClink','Link active','https://www.youtube.com/watch?v=linkactive1')"""
            ).lastrowid
            connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','active.mp4',1)",
                (media_id,))
        ProcessHandler(self.db, self.settings)._route_uploads(
            media_id, "Link active", account_id=account_id)
        with self.db.connect() as connection:
            task = connection.execute("SELECT * FROM upload_tasks").fetchone()
            upload_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='upload'").fetchone()["c"]
        self.assertEqual(account_id, task["account_id"])
        self.assertEqual(0, task["is_test"])
        self.assertEqual("pending", task["status"])
        self.assertEqual(1, upload_jobs)

    def test_region_day_bounds_use_account_region_timezone(self):
        now = datetime(2026, 1, 1, 3, 30, tzinfo=timezone.utc)
        self.assertEqual(
            ("2025-12-31T17:00:00+00:00", "2026-01-01T17:00:00+00:00"),
            services.region_day_bounds("VN", now))
        self.assertEqual(
            ("2025-12-31T05:00:00+00:00", "2026-01-01T05:00:00+00:00"),
            services.region_day_bounds("US", now))
        self.assertEqual(
            ("2025-12-31T17:00:00+00:00", "2026-01-01T17:00:00+00:00"),
            services.region_day_bounds("", now))

    def test_websub_auto_upload_keeps_to_one_source_video_per_region_day(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,region,publish_enabled,one_source_per_day)
                   VALUES ('One source','VN',1,1)""").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Daily',?)",
                (account_id,)).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCdaily')")
            connection.execute(
                """INSERT INTO channel_route_sources(route_id,channel_id,source_url)
                   VALUES (?,?,?)""",
                (route_id, "UCdaily", "https://youtube.com/@daily"))
            media_ids = []
            for video_id in ("daily000001", "daily000002"):
                media_id = connection.execute(
                    """INSERT INTO media_items(
                         youtube_video_id,channel_id,title,source_url)
                       VALUES (?,?,?,?)""",
                    (video_id, "UCdaily", video_id,
                     f"https://www.youtube.com/watch?v={video_id}")).lastrowid
                media_ids.append(media_id)
            for media_id in media_ids:
                for part in (1, 2) if media_id == media_ids[0] else (1,):
                    connection.execute(
                        """INSERT INTO artifacts(
                             media_item_id,kind,path,segment_index)
                           VALUES (?,'rendered',?,?)""",
                        (media_id, f"part{media_id}_{part}.mp4", part))
        handler = ProcessHandler(self.db, self.settings)
        handler._route_uploads(media_ids[0], "Video A")
        handler._route_uploads(media_ids[1], "Video B")

        def upload_jobs(media_id: int) -> int:
            with self.db.connect() as connection:
                return connection.execute(
                    """SELECT COUNT(*) AS c FROM jobs j
                       JOIN upload_tasks u ON j.idempotency_key='upload:'||u.id
                       WHERE j.kind='upload' AND u.media_item_id=?""",
                    (media_id,)).fetchone()["c"]

        with self.db.connect() as connection:
            held_events = connection.execute(
                """SELECT COUNT(*) AS c FROM job_events
                   WHERE message LIKE '%không tự đăng%'""").fetchone()["c"]
        self.assertEqual(2, upload_jobs(media_ids[0]))
        self.assertEqual(0, upload_jobs(media_ids[1]))
        self.assertEqual(1, held_events)
        # A manual run (Dùng link video) with an explicit account is allowed.
        handler._route_uploads(media_ids[1], "Video B", account_id=account_id)
        self.assertEqual(1, upload_jobs(media_ids[1]))

    def test_link_route_skips_upload_task_when_account_inactive(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,active) VALUES ('Link paused',0)").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('linkpaused1','UClink','Link paused','https://www.youtube.com/watch?v=linkpaused1')"""
            ).lastrowid
            connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','paused.mp4',1)",
                (media_id,))
        ProcessHandler(self.db, self.settings)._route_uploads(
            media_id, "Link paused", account_id=account_id)
        with self.db.connect() as connection:
            tasks = connection.execute(
                "SELECT COUNT(*) AS c FROM upload_tasks").fetchone()["c"]
            upload_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='upload'").fetchone()["c"]
        self.assertEqual(0, tasks)
        self.assertEqual(0, upload_jobs)

    def test_link_download_keeps_target_account_for_process(self):
        output_path = Path(self.settings.download_dir) / "UClink" / "Linked [linkprop001].mp4"
        class FakeYoutubeDL:
            def __init__(self, options):
                pass
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc, tb):
                return False
            def extract_info(self, url, download=True):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"mp4")
                return {"id": "linkprop001", "title": "Linked", "ext": "mp4"}
            def prepare_filename(self, info):
                return str(output_path)
        original_module = sys.modules.get("yt_dlp")
        original_bell = services.play_notification_bell
        sys.modules["yt_dlp"] = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        services.play_notification_bell = lambda *_args, **_kwargs: True
        try:
            with self.db.connect() as connection:
                account_id = connection.execute(
                    "INSERT INTO tiktok_accounts(name) VALUES ('Link target')").lastrowid
                media_id = connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                       VALUES ('linkprop001','UClink','Linked','https://www.youtube.com/watch?v=linkprop001')"""
                ).lastrowid
            job_id = self.db.enqueue(
                "download", media_id, "link:1:linkprop001:1",
                json.dumps({"test_account_id": account_id}))
            with self.db.connect() as connection:
                job = connection.execute(
                    "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            DownloadHandler(self.db, self.settings).run(job)
        finally:
            services.play_notification_bell = original_bell
            if original_module is None:
                sys.modules.pop("yt_dlp", None)
            else:
                sys.modules["yt_dlp"] = original_module
        with self.db.connect() as connection:
            job = connection.execute(
                "SELECT * FROM jobs WHERE kind='process' ORDER BY id DESC LIMIT 1").fetchone()
        payload = json.loads(job["payload"])
        self.assertNotIn("is_test", payload)
        self.assertEqual(account_id, payload["test_account_id"])

    def test_video_link_reuses_rendered_files_and_caption(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Link resume')").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url,caption)
                   VALUES ('linkresume1','UClink','Linked resume',
                           'https://www.youtube.com/watch?v=linkresume1','Linked resume\n#tag')"""
            ).lastrowid
            rendered = Path(self.temp.name) / "rendered_resume.mp4"
            rendered.write_bytes(b"mp4")
            connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered',?,1)""", (media_id, str(rendered)))
        original = YouTubeService.resolve_video_url
        try:
            YouTubeService.resolve_video_url = lambda _self, _url: (
                "linkresume1", "Linked resume", "UClink")
            self.assertEqual(
                media_id,
                YouTubeService(self.db, self.settings).queue_video_link(
                    "https://youtu.be/linkresume1", account_id))
        finally:
            YouTubeService.resolve_video_url = original
        with self.db.connect() as connection:
            pipeline_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind IN ('download','process')").fetchone()["c"]
            task = connection.execute("SELECT * FROM upload_tasks").fetchone()
            upload_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='upload'").fetchone()["c"]
        self.assertEqual(0, pipeline_jobs)
        self.assertEqual(1, upload_jobs)
        self.assertEqual("Linked resume\n#tag", task["caption"])

    def test_video_link_reuses_downloaded_file_and_enqueues_process(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Link processed')").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('linkfile01','UClink','Linked file',
                           'https://www.youtube.com/watch?v=linkfile01')"""
            ).lastrowid
            source = Path(self.temp.name) / "downloaded_resume.mp4"
            source.write_bytes(b"mp4")
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'download',?)",
                (media_id, str(source))).lastrowid
        original = YouTubeService.resolve_video_url
        try:
            YouTubeService.resolve_video_url = lambda _self, _url: (
                "linkfile01", "Linked file", "UClink")
            YouTubeService(self.db, self.settings).queue_video_link(
                "https://youtu.be/linkfile01", account_id)
        finally:
            YouTubeService.resolve_video_url = original
        with self.db.connect() as connection:
            download_jobs = connection.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE kind='download'").fetchone()["c"]
            job = connection.execute(
                "SELECT * FROM jobs WHERE kind='process' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(0, download_jobs)
        payload = json.loads(job["payload"])
        self.assertEqual(artifact_id, payload["artifact_id"])
        self.assertEqual(account_id, payload["test_account_id"])

    def test_upload_handler_never_posts_a_test_task(self):
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET is_test=1 WHERE id=?", (task_id,))
        calls = []
        original_start = UploadHandler._start_gpm_profile
        try:
            UploadHandler._start_gpm_profile = lambda *_args, **_kwargs: calls.append("start")
            UploadHandler(self.db, self.settings).run(
                {"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._start_gpm_profile = original_start
        with self.db.connect() as connection:
            status = connection.execute(
                "SELECT status FROM upload_tasks WHERE id=?", (task_id,)).fetchone()["status"]
        self.assertEqual([], calls)
        self.assertEqual("test_ready", status)

    def test_youtube_channel_url_can_resolve_direct_channel_id_without_network(self):
        service = YouTubeService(self.db, self.settings)
        channel_id = "UC8YTaII3UJzSDRpt3JS7LpQ"
        resolved, title, url = service.resolve_channel_url(
            f"https://www.youtube.com/channel/{channel_id}/videos?view=0"
        )
        self.assertEqual(channel_id, resolved)
        self.assertEqual("", title)
        self.assertEqual(f"https://www.youtube.com/channel/{channel_id}/videos", url)
        with self.assertRaises(ValueError):
            service.resolve_channel_url("https://example.com/channel/test")

    def test_processed_video_routes_to_tiktok_account_from_its_layout(self):
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("route000001", "UCroute", "Route demo")
        with self.db.connect() as connection:
            media_id = connection.execute("SELECT id FROM media_items WHERE youtube_video_id='route000001'").fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','demo.mp4')", (media_id,)
            ).lastrowid
            account_id = connection.execute("INSERT INTO tiktok_accounts(name,endpoint) VALUES ('TikTok B','http://127.0.0.1:9222')").lastrowid
            route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout B',?)", (account_id,)).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCroute')")
            connection.execute("INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)", (route_id, "UCroute", "https://youtube.com/@route"))
        ProcessHandler(self.db, self.settings)._route_uploads(media_id, "caption")
        with self.db.connect() as connection:
            task = connection.execute("SELECT account_id,artifact_id FROM upload_tasks").fetchone()
        self.assertEqual((account_id, artifact_id), (task["account_id"], task["artifact_id"]))

    def test_route_uploads_reuses_prepared_caption_for_all_parts(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('prep0000001','UCprep','Prepared','https://www.youtube.com/watch?v=prep0000001')"""
            ).lastrowid
            connection.execute(
                "INSERT INTO tiktok_accounts(name,active) VALUES ('Prepared account',1)")
            for index in (1, 2):
                connection.execute(
                    "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered',?,?)",
                    (media_id, f"part{index}.mp4", index))
        ProcessHandler(self.db, self.settings)._route_uploads(
            media_id, "Prepared", base_caption="Base", title_based=True)
        with self.db.connect() as connection:
            captions = [row["caption"] for row in connection.execute(
                "SELECT caption FROM upload_tasks ORDER BY id").fetchall()]
        self.assertEqual(["Base (1)", "Base (2)"], captions)

    def test_upload_caption_uses_youtube_title_index_and_hashtags(self):
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("parts000001", "UCparts", "Demo title")
        with self.db.connect() as connection:
            media_id = connection.execute("SELECT id FROM media_items WHERE youtube_video_id='parts000001'").fetchone()["id"]
            connection.execute("INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','part1.mp4',1)", (media_id,))
            connection.execute("INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','part2.mp4',2)", (media_id,))
            account_id = connection.execute("INSERT INTO tiktok_accounts(name,endpoint,hashtags) VALUES ('TikTok','http://127.0.0.1:9222','viral, #review')").lastrowid
            route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCparts')")
            connection.execute("INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)", (route_id, "UCparts", "https://youtube.com/@parts"))
        ProcessHandler(self.db, self.settings)._route_uploads(media_id, "Demo title")
        with self.db.connect() as connection:
            captions = [row["caption"] for row in connection.execute("SELECT caption FROM upload_tasks ORDER BY artifact_id")]
        self.assertEqual(
            ["Demo title (1)\n#viral #review", "Demo title (2)\n#viral #review"],
            captions,
        )

    def test_single_part_caption_is_title_without_index(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok')")
            account = connection.execute("SELECT * FROM tiktok_accounts").fetchone()
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual(
            "Demo title",
            handler._upload_caption("Demo title", 1, account, total_parts=1),
        )

    def test_fixed_account_caption_uses_caption_text_and_part_suffix(self):
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO tiktok_accounts(name,caption_mode,caption_text,hashtags)
                   VALUES ('TikTok','fixed','Caption cố định','#ignored')"""
            )
            account = connection.execute("SELECT * FROM tiktok_accounts").fetchone()
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual(
            "Caption cố định (2)",
            handler._upload_caption("Demo title", 2, account, total_parts=2),
        )

    def test_ai_account_caption_uses_generated_text_and_falls_back(self):
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO tiktok_accounts(name,caption_mode,caption_text)
                   VALUES ('TikTok','ai','Caption dự phòng')"""
            )
            account = connection.execute("SELECT * FROM tiktok_accounts").fetchone()
        handler = ProcessHandler(self.db, self.settings)
        original = ProcessHandler._generate_caption
        try:
            ProcessHandler._generate_caption = lambda _self, title, part=1, account=None, total_parts=1: f"AI caption cho {title}"
            self.assertEqual(
                "Demo title (3)\nAI caption cho Demo title",
                handler._upload_caption("Demo title", 3, account, total_parts=3),
            )

            ProcessHandler._generate_caption = (
                lambda _self, title, part=1, account=None, total_parts=1:
                    f"#TagA #POV\nBody cho {title}\n#TagB")
            self.assertEqual(
                "Demo title (3)\nBody cho Demo title\n#TagA #POV #TagB",
                handler._upload_caption("Demo title", 3, account, total_parts=3),
            )

            def boom(*_args, **_kwargs):
                raise RuntimeError("AI offline")

            ProcessHandler._generate_caption = boom
            self.assertEqual(
                "Caption dự phòng",
                handler._upload_caption("Demo title", 1, account),
            )
        finally:
            ProcessHandler._generate_caption = original

    def test_hashtags_only_account_skips_title_and_caption_text(self):
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,caption_mode,caption_text,hashtags,caption_hashtags_only)
                   VALUES ('TikTok','fixed','Caption cố định','viral, #review',1)"""
            )
            account = connection.execute(
                "SELECT * FROM tiktok_accounts").fetchone()
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual(
            "#viral #review",
            handler._upload_caption("Demo title", 2, account, total_parts=2),
        )

    def test_hashtags_only_ai_uses_ai_hashtags_then_default(self):
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,caption_mode,hashtags,caption_hashtags_only)
                   VALUES ('TikTok','ai','#viral #review',1)"""
            )
            account = connection.execute(
                "SELECT * FROM tiktok_accounts").fetchone()
        handler = ProcessHandler(self.db, self.settings)
        original = ProcessHandler._generate_caption
        try:
            ProcessHandler._generate_caption = (
                lambda _self, title, part=1, account=None, total_parts=1:
                    f"Mô tả cho {title}\n#TagA #POV")
            self.assertEqual(
                "#TagA #POV",
                handler._upload_caption("Demo title", 2, account, total_parts=2),
            )
            ProcessHandler._generate_caption = (
                lambda _self, title, part=1, account=None, total_parts=1:
                    "Không có hashtag")
            self.assertEqual(
                "#viral #review",
                handler._upload_caption("Demo title", 2, account, total_parts=2),
            )
        finally:
            ProcessHandler._generate_caption = original

    def test_processor_output_group_uses_mapped_tiktok_channel_name(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCfolder')")
            account_id = connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok: Main/01')").lastrowid
            route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)).lastrowid
            connection.execute("INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)", (route_id, 'UCfolder', 'https://youtube.com/@folder'))
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual("TikTok_ Main_01", handler._output_group("UCfolder"))
        self.assertEqual("UCunmapped", handler._output_group("UCunmapped"))

    def test_channel_can_be_reassigned_and_deleted(self):
        with self.db.connect() as connection:
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('First')").lastrowid
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Second')").lastrowid
        repository = UIRepository(self.db)
        repository.save_channel_route(
            "UCedit", "Edit channel", "https://youtube.com/@edit", first)
        repository.update_channel_account("UCedit", second)
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT r.account_id FROM channel_route_sources s
                   JOIN channel_routes r ON r.id=s.route_id
                   WHERE s.channel_id='UCedit'"""
            ).fetchone()
        self.assertEqual(second, row["account_id"])
        repository.delete_channel("UCedit")
        with self.db.connect() as connection:
            channel = connection.execute(
                "SELECT 1 FROM channels WHERE channel_id='UCedit'").fetchone()
            source = connection.execute(
                "SELECT 1 FROM channel_route_sources WHERE channel_id='UCedit'").fetchone()
        self.assertIsNone(channel)
        self.assertIsNone(source)

    def test_shared_channel_pause_applies_to_one_account_only(self):
        with self.db.connect() as connection:
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Toggle A')").lastrowid
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Toggle B')").lastrowid
        repository = UIRepository(self.db)
        repository.save_channel_route(
            "UCtoggle", "Toggle channel", "https://youtube.com/@toggle", first)
        repository.save_channel_route(
            "UCtoggle", "Toggle channel", "https://youtube.com/@toggle", second)
        rows = {
            row["account_id"]: row for row in repository.list_channels()
            if row["channel_id"] == "UCtoggle"}
        repository.set_channel_active(
            "UCtoggle", int(rows[first]["route_id"]), False)
        rows = {
            row["account_id"]: row for row in repository.list_channels()
            if row["channel_id"] == "UCtoggle"}
        self.assertFalse(rows[first]["route_active"])
        self.assertTrue(rows[second]["route_active"])
        with self.db.connect() as connection:
            self.assertEqual(
                1, connection.execute(
                    "SELECT active FROM channels WHERE channel_id='UCtoggle'"
                ).fetchone()["active"])
            following = [
                row["id"] for row in services.channel_accounts(
                    connection, "UCtoggle")]
        self.assertEqual([second], following)
        self.assertEqual(
            ["UCtoggle"], [row["channel_id"] for row in repository.active_channels()])
        repository.set_channel_active(
            "UCtoggle", int(rows[second]["route_id"]), False)
        with self.db.connect() as connection:
            self.assertEqual(
                0, connection.execute(
                    "SELECT active FROM channels WHERE channel_id='UCtoggle'"
                ).fetchone()["active"])
        self.assertEqual([], repository.active_channels())
        repository.set_channel_active(
            "UCtoggle", int(rows[second]["route_id"]), True)
        with self.db.connect() as connection:
            self.assertEqual(
                1, connection.execute(
                    "SELECT active FROM channels WHERE channel_id='UCtoggle'"
                ).fetchone()["active"])

    def test_migration_rebuilds_old_unique_channel_route_table(self):
        path = Path(self.temp.name) / "old_routes.db"
        raw = sqlite3.connect(path)
        raw.executescript(
            """
CREATE TABLE channels(channel_id TEXT PRIMARY KEY, title TEXT, source_url TEXT,
 active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE tiktok_accounts(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE channel_routes(id INTEGER PRIMARY KEY, name TEXT, account_id INTEGER);
CREATE TABLE channel_route_sources(route_id INTEGER NOT NULL,
 channel_id TEXT NOT NULL, source_url TEXT NOT NULL, segment_seconds INTEGER,
 zoom_percent INTEGER NOT NULL DEFAULT 100, speed REAL NOT NULL DEFAULT 0,
 background_path TEXT NOT NULL DEFAULT '', video_type TEXT NOT NULL DEFAULT 'all',
 skip_hours TEXT NOT NULL DEFAULT '', post_weekdays TEXT NOT NULL DEFAULT '',
 follow_account INTEGER NOT NULL DEFAULT 1,
 zoom_width_percent INTEGER NOT NULL DEFAULT 100,
 zoom_height_percent INTEGER NOT NULL DEFAULT 100,
 trim_start_seconds INTEGER NOT NULL DEFAULT 0,
 trim_end_seconds INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(route_id,channel_id), UNIQUE(channel_id));
INSERT INTO channels(channel_id,title) VALUES ('UCold','Old');
INSERT INTO tiktok_accounts(id,name) VALUES (1,'A');
INSERT INTO channel_routes(id,name,account_id) VALUES (1,'R',1);
INSERT INTO channel_route_sources(route_id,channel_id,source_url,skip_hours)
 VALUES (1,'UCold','u','22:00-06:00');
"""
        )
        raw.commit()
        raw.close()
        Database(path).migrate()
        Database(path).migrate()
        with Database(path).connect() as connection:
            table_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='channel_route_sources'"
            ).fetchone()["sql"]
            rows = connection.execute(
                "SELECT route_id,channel_id,skip_hours FROM channel_route_sources"
            ).fetchall()
            connection.execute(
                "INSERT INTO channel_routes(id,name,account_id) VALUES (2,'R2',1)")
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                "VALUES (2,'UCold','u')")
            shared = connection.execute(
                "SELECT COUNT(*) FROM channel_route_sources WHERE channel_id='UCold'"
            ).fetchone()[0]
        self.assertNotIn("UNIQUE(channel_id)", table_sql)
        self.assertEqual(1, len(rows))
        self.assertEqual("22:00-06:00", rows[0]["skip_hours"])
        self.assertEqual(2, shared)

    def test_migration_inherits_paused_channel_state_per_source(self):
        path = Path(self.temp.name) / "paused_routes.db"
        raw = sqlite3.connect(path)
        raw.executescript(
            """
CREATE TABLE channels(channel_id TEXT PRIMARY KEY, title TEXT, source_url TEXT,
 active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE tiktok_accounts(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE channel_routes(id INTEGER PRIMARY KEY, name TEXT, account_id INTEGER);
CREATE TABLE channel_route_sources(route_id INTEGER NOT NULL,
 channel_id TEXT NOT NULL, source_url TEXT NOT NULL,
 speed REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(route_id,channel_id));
INSERT INTO channels(channel_id,active) VALUES ('UCpaused',0);
INSERT INTO tiktok_accounts(id,name) VALUES (1,'A');
INSERT INTO channel_routes(id,name,account_id) VALUES (1,'R',1);
INSERT INTO channel_route_sources(route_id,channel_id,source_url)
 VALUES (1,'UCpaused','u');
"""
        )
        raw.commit()
        raw.close()
        Database(path).migrate()
        with Database(path).connect() as connection:
            active = connection.execute(
                "SELECT active FROM channel_route_sources").fetchone()["active"]
        self.assertEqual(0, active)

    def test_migration_enables_publish_for_existing_accounts_once(self):
        path = Path(self.temp.name) / "publish_default.db"
        raw = sqlite3.connect(path)
        raw.executescript(
            """
CREATE TABLE tiktok_accounts(id INTEGER PRIMARY KEY, name TEXT, publish_enabled INTEGER);
INSERT INTO tiktok_accounts(id,name,publish_enabled) VALUES (1,'A',0),(2,'B',NULL);
"""
        )
        raw.commit()
        raw.close()
        Database(path).migrate()
        with Database(path).connect() as connection:
            values = [row[0] for row in connection.execute(
                "SELECT publish_enabled FROM tiktok_accounts ORDER BY id")]
        self.assertEqual([1, 1], values)
        with Database(path).connect() as connection:
            connection.execute("UPDATE tiktok_accounts SET publish_enabled=0 WHERE id=1")
        Database(path).migrate()
        with Database(path).connect() as connection:
            values = [row[0] for row in connection.execute(
                "SELECT publish_enabled FROM tiktok_accounts ORDER BY id")]
        self.assertEqual([0, 1], values)

    def test_channel_can_be_shared_by_two_accounts(self):
        with self.db.connect() as connection:
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Shared A')").lastrowid
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Shared B')").lastrowid
        repository = UIRepository(self.db)
        repository.save_channel_route(
            "UCshared", "Shared channel", "https://youtube.com/@shared", first)
        repository.save_channel_route(
            "UCshared", "Shared channel", "https://youtube.com/@shared", second,
            skip_hours="22:00-06:00", post_weekdays="1")
        rows = [
            row for row in repository.list_channels()
            if row["channel_id"] == "UCshared"]
        self.assertEqual(2, len(rows))
        self.assertEqual({first, second}, {row["account_id"] for row in rows})
        second_row = next(row for row in rows if row["account_id"] == second)
        self.assertEqual("22:00-06:00", second_row["skip_hours"])
        self.assertEqual("1", second_row["post_weekdays"])
        repository.update_channel_settings(
            "UCshared", first, "long", 0, skip_hours="01:00-02:00",
            old_account_id=first)
        rows = [
            row for row in repository.list_channels()
            if row["channel_id"] == "UCshared"]
        by_account = {row["account_id"]: row for row in rows}
        self.assertEqual("long", by_account[first]["video_type"])
        self.assertEqual("01:00-02:00", by_account[first]["skip_hours"])
        self.assertEqual("all", by_account[second]["video_type"])
        self.assertEqual("22:00-06:00", by_account[second]["skip_hours"])
        repository.delete_channel("UCshared", second)
        rows = [
            row for row in repository.list_channels()
            if row["channel_id"] == "UCshared"]
        self.assertEqual(1, len(rows))
        with self.db.connect() as connection:
            self.assertIsNotNone(connection.execute(
                "SELECT 1 FROM channels WHERE channel_id='UCshared'").fetchone())
        repository.delete_channel("UCshared", first)
        with self.db.connect() as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM channels WHERE channel_id='UCshared'").fetchone())

    def test_shared_channel_routes_pick_first_accepting_account(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCshare')")
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Share A')").lastrowid
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Share B')").lastrowid
            first_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('A',?)",
                (first,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (first_route, "UCshare", "https://youtube.com/@share"))
            second_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('B',?)",
                (second,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'06:00-12:00')""",
                (second_route, "UCshare", "https://youtube.com/@share"))
            youtube = YouTubeService(self.db, self.settings)
            # 03:00 UTC+7: account A skips, account B wins.
            at_three = "2026-12-02T20:00:00+00:00"
            selected = services.select_channel_account(
                connection, "UCshare", at_three)
            self.assertEqual(second, selected["id"])
            self.assertEqual("", youtube._skip_message(
                connection, "UCshare", at_three))
            # 08:00 UTC+7: both accept, account A wins by route order.
            at_eight = "2026-12-03T01:00:00+00:00"
            selected = services.select_channel_account(
                connection, "UCshare", at_eight)
            self.assertEqual(first, selected["id"])
            connection.execute(
                "UPDATE channel_route_sources SET skip_hours='22:00-06:00' "
                "WHERE channel_id='UCshare'")
            # 23:00 UTC+7: every account rejects, video is skipped.
            at_night = "2026-12-03T16:00:00+00:00"
            self.assertIsNone(services.select_channel_account(
                connection, "UCshare", at_night))
            self.assertIn("22:00-06:00", youtube._skip_message(
                connection, "UCshare", at_night))

    def test_download_assigns_the_account_that_accepts_the_video(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCassign')")
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Assign A')").lastrowid
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Assign B')").lastrowid
            first_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('A',?)",
                (first,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (first_route, "UCassign", "https://youtube.com/@assign"))
            second_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('B',?)",
                (second,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                "VALUES (?,?,?)",
                (second_route, "UCassign", "https://youtube.com/@assign"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,published_at,
                     status,created_at)
                   VALUES ('assign00001','UCassign','Assign',
                           'https://www.youtube.com/watch?v=assign00001',
                           '2026-12-02T20:00:00+00:00','discovered',
                           '2026-12-02T20:00:00+00:00')"""
            ).lastrowid
        video = Path(self.temp.name) / "assign.mp4"
        video.write_bytes(b"video")
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        with mock.patch.object(services, "play_notification_bell", return_value=True):
            DownloadHandler(self.db, self.settings)._finish_download(
                {"id": None, "media_item_id": media_id}, media, {}, video, "both")
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT status,upload_account_id FROM media_items WHERE id=?",
                (media_id,)).fetchone()
            process_jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='process'").fetchone()[0]
        self.assertEqual("downloaded", row["status"])
        self.assertEqual(second, row["upload_account_id"])
        self.assertEqual(1, process_jobs)

    def test_download_skip_hours_skips_video_without_missing_helper(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCskip')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Skip account')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Skip',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (route_id, "UCskip", "https://youtube.com/@skip"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,
                     status,created_at)
                   VALUES ('skip0000001','UCskip','Skip',
                           'https://www.youtube.com/watch?v=skip0000001',
                           'discovered','2026-12-02T20:00:00+00:00')"""
            ).lastrowid
        video = Path(self.temp.name) / "skip.mp4"
        video.write_bytes(b"video")
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        DownloadHandler(self.db, self.settings)._finish_download(
            {"id": None, "media_item_id": media_id}, media, {}, video, "both")
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT status,error_message FROM media_items WHERE id=?",
                (media_id,)).fetchone()
            process_jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='process'").fetchone()[0]
        self.assertEqual("skipped", row["status"])
        self.assertIn("bỏ qua khung giờ 00:00-06:00", row["error_message"])
        self.assertEqual(0, process_jobs)

    def test_download_link_ignores_channel_skip_hours(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UClink')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Link account')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Link',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (route_id, "UClink", "https://youtube.com/@link"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,
                     status,created_at)
                   VALUES ('link0000001','UClink','Link',
                           'https://www.youtube.com/watch?v=link0000001',
                           'discovered','2026-12-02T20:00:00+00:00')"""
            ).lastrowid
        video = Path(self.temp.name) / "link.mp4"
        video.write_bytes(b"video")
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        DownloadHandler(self.db, self.settings)._finish_download(
            {"id": None, "media_item_id": media_id}, media,
            {"test_account_id": account_id}, video, "both")
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT status FROM media_items WHERE id=?", (media_id,)
            ).fetchone()
            process = connection.execute(
                "SELECT payload FROM jobs WHERE kind='process'").fetchone()
        self.assertEqual("downloaded", row["status"])
        self.assertEqual(account_id, json.loads(process["payload"])["test_account_id"])

    def test_processing_options_follow_the_assigned_account(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCassigned')")
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name,speed) VALUES ('First',1.0)").lastrowid
            second = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,speed,zoom_width_percent,zoom_height_percent)
                   VALUES ('Second',1.8,120,130)"""
            ).lastrowid
            for account_id, name in ((first, 'A'), (second, 'B')):
                route_id = connection.execute(
                    "INSERT INTO channel_routes(name,account_id) VALUES (?,?)",
                    (name, account_id)).lastrowid
                connection.execute(
                    "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                    "VALUES (?,?,?)",
                    (route_id, "UCassigned", "https://youtube.com/@assigned"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,upload_account_id)
                   VALUES ('assigned001','UCassigned','Assigned',
                           'https://www.youtube.com/watch?v=assigned001',?)""",
                (second,)).lastrowid
        options = ProcessHandler(self.db, self.settings)._processing_options(
            "UCassigned", media_id=media_id)
        self.assertEqual(second, options.account_id)
        self.assertEqual(1.8, options.speed)
        self.assertEqual((120, 130), options.zoom_pair())

    def test_queue_lists_processed_video_without_upload_task(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,active) VALUES ('Queue account',0)").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Queue route',?)",
                (account_id,)).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCqueue')")
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCqueue", "https://youtube.com/@queue"))
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url,status)
                   VALUES ('queue000001','UCqueue','Queue video',
                           'https://www.youtube.com/watch?v=queue000001','processed')"""
            ).lastrowid
            connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered','queue_1.mp4',1)""", (media_id,))
        rows = UIRepository(self.db).list_upload_tasks()
        self.assertEqual(1, len(rows))
        self.assertEqual("no_task", rows[0]["status"])
        self.assertEqual("Queue account", rows[0]["account_name"])
        self.assertTrue(rows[0]["created_at"])

    def test_log_events_resolve_and_filter_by_tiktok_account(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,region) VALUES ('Log account','VN')").lastrowid
            other_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,region) VALUES ('Other account','US')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Log route',?)",
                (account_id,)).lastrowid
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UClogs')")
            connection.execute(
                """INSERT INTO channel_route_sources(route_id,channel_id,source_url)
                   VALUES (?,?,?)""",
                (route_id, "UClogs", "https://youtube.com/@logs"))
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title)
                   VALUES ('logs0000001','UClogs','Log video')"""
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','log_1.mp4')",
                (media_id,)).lastrowid
            task_id = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""", (media_id, artifact_id, other_id)).lastrowid
        download_job = self.db.enqueue("download", media_id, "logs:download")
        upload_job = self.db.enqueue(
            "upload", media_id, "logs:upload", json.dumps({"task_id": task_id}))
        self.db.event(download_job, "INFO", "download log")
        self.db.event(upload_job, "INFO", "upload log")
        repository = UIRepository(self.db)
        by_message = {row["message"]: row for row in repository.list_events()}
        self.assertEqual("Log account", by_message["download log"]["account_name"])
        self.assertEqual(account_id, by_message["download log"]["account_id"])
        self.assertEqual("VN", by_message["download log"]["account_region"])
        self.assertEqual("Other account", by_message["upload log"]["account_name"])
        self.assertEqual("US", by_message["upload log"]["account_region"])
        filtered = repository.list_events(account_id=other_id)
        self.assertEqual(["upload log"], [row["message"] for row in filtered])

    def test_format_region_time_maps_account_region(self):
        stamp = "2026-01-15T12:00:00+00:00"
        self.assertEqual(
            "2026-01-15 07:00:00 (US)", format_region_time(stamp, "US"))
        self.assertEqual(
            "2026-01-15 06:00:00 (MX)", format_region_time(stamp, "mx"))
        self.assertEqual(
            "2026-01-15 19:00:00 (VN)", format_region_time(stamp, "VN"))
        self.assertEqual("", format_region_time(stamp, ""))
        self.assertEqual("", format_region_time(stamp, "ZZ"))

    def test_pipeline_runs_downloads_in_parallel(self):
        self.settings.max_download_workers = 2
        self.settings.max_process_workers = 1
        self.settings.max_upload_workers = 1
        self.settings.worker_poll_seconds = 0.05
        media_ids = []
        with self.db.connect() as connection:
            for index in range(4):
                media_ids.append(connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title)
                       VALUES (?, 'UCparallel', ?)""",
                    (f"parallel{index:03d}", f"Parallel {index}"),
                ).lastrowid)
        state = {"active": 0, "max": 0}
        state_lock = threading.Lock()
        both_running = threading.Barrier(2, timeout=2)

        class FakeDownload:
            def run(self, _job):
                with state_lock:
                    state["active"] += 1
                    state["max"] = max(state["max"], state["active"])
                both_running.wait()
                with state_lock:
                    state["active"] -= 1

        orchestrator = PipelineOrchestrator(self.db, self.settings)
        orchestrator.handlers["download"] = FakeDownload()
        try:
            orchestrator.start()
            for index, media_id in enumerate(media_ids):
                self.db.enqueue(
                    "download", media_id, f"parallel-download-{index}")
            deadline = time.time() + 6
            while time.time() < deadline:
                with self.db.connect() as connection:
                    completed = connection.execute(
                        "SELECT COUNT(*) AS c FROM jobs WHERE kind='download' AND status='completed'"
                    ).fetchone()["c"]
                if completed >= 4:
                    break
                time.sleep(0.05)
        finally:
            orchestrator.stop()
        self.assertEqual(4, completed)
        self.assertEqual(2, state["max"])

    def test_pipeline_logs_include_video_and_channel(self):
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title) VALUES ('UClog','Kênh Log')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('TikTok Log')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('Log route',?)",
                (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UClog", "https://youtube.com/@log"))
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('logvideo001','UClog','Video Log','https://www.youtube.com/watch?v=logvideo001')"""
            ).lastrowid
        state = {"done": False}

        class FakeDownload:
            def run(self, _job):
                state["done"] = True

        orchestrator = PipelineOrchestrator(self.db, self.settings)
        orchestrator.handlers["download"] = FakeDownload()
        try:
            orchestrator.start()
            job_id = self.db.enqueue("download", media_id, "download:logvideo001")
            deadline = time.time() + 4
            while time.time() < deadline and not state["done"]:
                time.sleep(0.05)
            time.sleep(0.05)
        finally:
            orchestrator.stop()
        with self.db.connect() as connection:
            messages = [
                row["message"] for row in connection.execute(
                    "SELECT message FROM job_events WHERE job_id=? ORDER BY id",
                    (job_id,))
            ]
        self.assertTrue(any("Bắt đầu tải video: Video Log" in m for m in messages))
        self.assertTrue(any("Tài khoản TikTok: TikTok Log" in m for m in messages))
        self.assertTrue(any("Kênh: Kênh Log" in m for m in messages))
        self.assertTrue(any(
            "Link: https://www.youtube.com/watch?v=logvideo001" in m
            for m in messages))
        self.assertTrue(any("Hoàn tất tải video: Video Log" in m for m in messages))

    def test_job_log_prefers_test_tiktok_account(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('TikTok Test Log')").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title)
                   VALUES ('testlog0001','UCtestlog','Test Log')"""
            ).lastrowid
        self.db.enqueue(
            "download", media_id, "test:log",
            json.dumps({"test_account_id": account_id, "is_test": 1}))
        job = self.db.claim("test", ("download",))
        details = PipelineOrchestrator(self.db, self.settings)._job_details(job)
        self.assertIn("Tài khoản TikTok: TikTok Test Log", details)
        self.assertIn("Kênh: UCtestlog", details)

    def test_pipeline_activity_estimates_remaining_time(self):
        def stamp(seconds_ago: int) -> str:
            return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()

        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('eta00000001','UCx','ETA')"
            ).lastrowid
            completed_id = connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('download',?,'eta-completed','completed')""",
                (media_id,),
            ).lastrowid
            connection.execute(
                "INSERT INTO job_events(job_id,level,message,created_at) VALUES (?, 'INFO', 'Bắt đầu download', ?)",
                (completed_id, stamp(200)))
            connection.execute(
                "INSERT INTO job_events(job_id,level,message,created_at) VALUES (?, 'INFO', 'Hoàn tất', ?)",
                (completed_id, stamp(100)))
            running_id = connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('download',?,'eta-running','leased')""",
                (media_id,),
            ).lastrowid
            connection.execute(
                "INSERT INTO job_events(job_id,level,message,created_at) VALUES (?, 'INFO', 'Bắt đầu download', ?)",
                (running_id, stamp(20)))
            second_running = connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('download',?,'eta-running-2','leased')""",
                (media_id,),
            ).lastrowid
            connection.execute(
                "INSERT INTO job_events(job_id,level,message,created_at) VALUES (?, 'INFO', 'Bắt đầu download', ?)",
                (second_running, stamp(10)))
        activity = UIRepository(self.db).pipeline_activity()
        download = next(
            stage for stage in activity["stages"] if stage["kind"] == "download")
        self.assertEqual("running", download["state"])
        self.assertIsNotNone(download["eta_seconds"])
        self.assertGreaterEqual(download["eta_seconds"], 70)
        self.assertLessEqual(download["eta_seconds"], 90)
        self.assertEqual(2, len(download["tasks"]))
        self.assertEqual("ETA", download["tasks"][0]["title"])

    def test_pipeline_activity_reports_live_stage_states(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('activity001','UCx','Video')"
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','x.mp4')",
                (media_id,),
            ).lastrowid
            connection.execute(
                "INSERT INTO jobs(kind,media_item_id,idempotency_key,status) VALUES ('download',?,'activity-d','completed')",
                (media_id,),
            )
            connection.execute(
                "INSERT INTO jobs(kind,media_item_id,idempotency_key,status) VALUES ('process',?,'activity-p','leased')",
                (media_id,),
            )
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status,error_message)
                   VALUES ('upload',?,'activity-u','failed','upload boom')""",
                (media_id,),
            )
            connection.execute(
                "INSERT INTO job_events(job_id,level,message) VALUES (2,'INFO','Đang xử lý')")
            connection.execute(
                "INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption) VALUES (?,?,NULL,'x')",
                (media_id, artifact_id),
            )
        activity = UIRepository(self.db).pipeline_activity()
        stages = {stage["kind"]: stage for stage in activity["stages"]}
        self.assertEqual("success", stages["download"]["state"])
        self.assertEqual("running", stages["process"]["state"])
        self.assertEqual("failed", stages["upload"]["state"])
        self.assertIn("upload boom", stages["upload"]["detail"])
        self.assertEqual(1, activity["pending_uploads"])
        self.assertTrue(activity["events"])

    def test_pipeline_activity_reports_waiting_count_while_running(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('waitcount01','UCx','Waiting')"
            ).lastrowid
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('download',?,'wait-running','leased')""",
                (media_id,),
            )
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status)
                   VALUES ('download',?,'wait-queued','queued')""",
                (media_id,),
            )
        activity = UIRepository(self.db).pipeline_activity()
        download = next(stage for stage in activity["stages"] if stage["kind"] == "download")
        self.assertEqual("running", download["state"])
        self.assertEqual(1, download["waiting"])

    def test_pipeline_activity_does_not_report_expired_leases_as_running(self):
        stale = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('stalel00001','UCx','Stale')"
            ).lastrowid
            connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,status,lease_expires_at)
                   VALUES ('process',?,'stale-process','leased',?)""",
                (media_id, stale),
            )
        activity = UIRepository(self.db).pipeline_activity()
        process = next(stage for stage in activity["stages"] if stage["kind"] == "process")
        self.assertEqual("waiting", process["state"])
        self.assertEqual([], process["tasks"])

    def test_pipeline_report_exports_excel_rows(self):
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title,source_url) VALUES ('UCreport','YouTube A','https://youtube.com/@a')"
            )
            media_id = connection.execute(
                """INSERT INTO media_items(youtube_video_id,channel_id,title,source_url)
                   VALUES ('report00001','UCreport','Report title','https://www.youtube.com/watch?v=report00001')"""
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','001.mp4',1)",
                (media_id,),
            ).lastrowid
            account_id = connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok A')").lastrowid
            route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout A',?)", (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCreport", "https://youtube.com/@a"),
            )
            task_id = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption,status)
                   VALUES (?,?,?,'#report','completed')""",
                (media_id, artifact_id, account_id),
            ).lastrowid
            job_id = connection.execute(
                """INSERT INTO jobs(kind,media_item_id,idempotency_key,payload,status)
                   VALUES ('upload',?,?,?, 'completed')""",
                (media_id, f"upload:{task_id}", f'{{"task_id": {task_id}}}'),
            ).lastrowid
            connection.execute("INSERT INTO job_events(job_id,level,message) VALUES (?,'INFO','Hoàn tất')", (job_id,))
        rows = build_pipeline_report_rows(self.db)
        self.assertEqual(1, len(rows))
        self.assertEqual("YouTube A", rows[0].youtube_channel)
        self.assertEqual("https://youtube.com/@a", rows[0].youtube_channel_url)
        self.assertEqual("TikTok A", rows[0].tiktok_channel)
        self.assertEqual("Report title", rows[0].title)
        self.assertEqual("001.mp4", rows[0].rendered_video_path)
        self.assertEqual("Có", rows[0].has_tiktok_upload)
        self.assertEqual("Có", rows[0].upload_success)
        destination = Path(self.temp.name) / "report.xlsx"
        export_pipeline_report(self.db, destination)
        with ZipFile(destination) as workbook:
            sheet = workbook.read("xl/worksheets/sheet1.xml").decode("utf-8")
            rels = workbook.read("xl/worksheets/_rels/sheet1.xml.rels").decode("utf-8")
        self.assertIn("Kênh YouTube", sheet)
        self.assertIn("Path video đã tách", sheet)
        self.assertIn('hyperlink ref="A2"', sheet)
        self.assertIn("Report title", sheet)
        self.assertIn("001.mp4", sheet)
        self.assertIn("TikTok A", sheet)
        self.assertIn("https://youtube.com/@a", rels)

    def test_caption_overlay_is_white_plate_with_black_text_on_top_of_video(self):
        self.settings.overlay_text_enabled = True
        self.settings.overlay_font_size = 64
        destination = Path(self.temp.name) / "001.mp4"
        video_box = services.VideoBox(1080, 1920, 1080, 608, 0, 656)
        handler = ProcessHandler(self.db, self.settings)
        text = handler.caption_overlay_text("Tiêu đề tiếng Việt", 2, 3)
        self.assertEqual("Tiêu đề tiếng Việt (2)", text)
        image_path, x, y = handler.caption_overlay_image(destination, text, "9:16", video_box)
        self.assertTrue(image_path.is_file())
        self.assertGreater(image_path.stat().st_size, 0)
        self.assertGreaterEqual(x, 0)
        from PIL import Image
        with Image.open(image_path) as plate:
            plate_height = plate.height
        self.assertEqual(max(307, 656 - plate_height - 8), y)
        self.assertLess(y, 656)
        filters, files = handler.overlay_filters(destination, "Tiêu đề tiếng Việt", 2, 3, video_box)
        self.assertEqual(1, len(filters))
        self.assertIn("fontcolor=black", filters[0])
        self.assertIn("fontsize=64", filters[0])
        self.assertIn("box=1", filters[0])
        self.assertIn("boxcolor=white", filters[0])
        self.assertIn("boxborderw=8", filters[0])
        self.assertIn(r"y=max(307\,656-text_h-8)", filters[0])
        self.assertEqual("Tiêu đề tiếng Việt (2)", files[0].read_text(encoding="utf-8"))

    def test_scaled_video_box_tracks_original_video_inside_vertical_canvas(self):
        box = ProcessHandler.scaled_video_box((1920, 1080), "9:16", 100)
        self.assertEqual((1080, 1920), (box.canvas_width, box.canvas_height))
        self.assertEqual(1080, box.video_width)
        self.assertEqual(606, box.video_height)
        self.assertEqual(657, box.video_y)
        self.assertEqual(1263, box.video_bottom)

    def test_existing_output_is_rerendered_when_overlay_enabled(self):
        self.settings.overlay_text_enabled = True
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "001.mp4"
        source.write_bytes(b"source")
        destination.write_bytes(b"old")
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(source, destination, 0, 60, "Title", 2, 2)
        finally:
            services.run_tracked = original
        ffmpeg_calls = [command for command in calls if any("caption.png" in str(item) for item in command)]
        self.assertEqual(1, len(ffmpeg_calls))
        command_text = ",".join(ffmpeg_calls[0])
        self.assertIn("-filter_complex", command_text)
        self.assertIn(".caption.png", command_text)
        self.assertIn("overlay=", command_text)
        self.assertFalse(any(".caption.png" in str(item) for item in Path(self.temp.name).glob("*")))

    def test_existing_output_without_filters_is_skipped(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "001.mp4"
        source.write_bytes(b"source")
        destination.write_bytes(b"old")
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source, destination, 0, None, "Title", 1, 1,
                services.ProcessingOptions(60, "original", 100, 1.0, ""),
            )
        finally:
            services.run_tracked = original
        self.assertEqual([], calls)

    def test_blur_background_fills_frame_with_blurred_copy_of_video(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "001.mp4"
        source.write_bytes(b"source")
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source, destination, 0, 60, "Title", 1, 1,
                services.ProcessingOptions(
                    60, "9:16", 100, 1.0, services.BLUR_BACKGROUND),
            )
        finally:
            services.run_tracked = original
        self.assertEqual(1, len(calls))
        command_text = ",".join(calls[0])
        self.assertIn("[0:v]split=2[bg0][fg0]", command_text)
        self.assertIn("gblur", command_text)
        self.assertNotIn("[1:v]", command_text)
        self.assertNotIn("pad=", command_text)

    def test_account_processing_options_drive_speed_zoom_and_output(self):
        self.settings.video_zoom_percent = 91
        self.settings.video_speed = 1.75
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCoptions')")
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,speed,zoom_width_percent,zoom_height_percent,caption_mode,caption_text,
                     output_dir,notification_sound,split_enabled,overlay_enabled,
                     background_path,publish_enabled,ai_api_url,ai_model)
                   VALUES ('TikTok',1.5,82,70,'ai','fixed caption','D:/out','bell.wav',
                           1,1,'account-bg.mp4',1,'https://ai.example/v1/chat','gpt-test')"""
            ).lastrowid
            route_id = connection.execute("INSERT INTO channel_routes(name,account_id) VALUES ('Layout',?)", (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(route_id,channel_id,source_url,segment_seconds,zoom_percent,speed,background_path)
                VALUES (?,?,?,?,?,?,?)""",
                (route_id, "UCoptions", "https://youtube.com/@options", 45, 82, 1.5, "bg.mp4"),
            )
        options = ProcessHandler(self.db, self.settings)._processing_options("UCoptions")
        self.assertEqual("9:16", options.aspect_ratio)
        self.assertEqual(1.5, options.speed)
        self.assertEqual((82, 70), options.zoom_pair())
        self.assertEqual("account-bg.mp4", options.background_path)
        self.assertEqual(account_id, options.account_id)
        self.assertEqual("D:/out", options.output_dir)
        self.assertEqual("ai", options.caption_mode)
        self.assertEqual("fixed caption", options.caption_text)
        self.assertEqual("bell.wav", options.notification_sound)
        self.assertTrue(options.split_enabled)
        self.assertTrue(options.overlay_enabled)
        self.assertTrue(options.delete_source_after_cut)
        self.assertEqual(
            Path("D:/out") / "Demo title_2.mp4",
            ProcessHandler.output_path(Path(options.output_dir), "Demo title", 2),
        )

    def test_delete_source_after_cut_waits_for_last_process_job(self):
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Source')").lastrowid
        self.db.enqueue("process", media_id, "process:first")
        other_id = self.db.enqueue("process", media_id, "process:second")
        job = self.db.claim("worker", ("process",))
        handler = ProcessHandler(self.db, self.settings)
        handler._delete_source_after_cut(job, media_id, source)
        self.assertTrue(source.is_file())
        self.db.cancel_job(other_id)
        handler._delete_source_after_cut(job, media_id, source)
        self.assertFalse(source.exists())

    def test_upload_deletes_cut_file_only_when_no_task_waits(self):
        cut = Path(self.temp.name) / "part_1.mp4"
        cut.write_bytes(b"video")
        with self.db.connect() as connection:
            done_account = connection.execute(
                """INSERT INTO tiktok_accounts(name,delete_rendered_after_upload)
                   VALUES ('Done',1)""").lastrowid
            waiting_account = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Waiting')").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Cut')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered',?,1)""",
                (media_id, str(cut))).lastrowid
            task_id = connection.execute(
                """INSERT INTO upload_tasks(
                     media_item_id,artifact_id,account_id,status)
                   VALUES (?,?,?,'completed')""",
                (media_id, artifact_id, done_account)).lastrowid
            waiting_id = connection.execute(
                """INSERT INTO upload_tasks(
                     media_item_id,artifact_id,account_id)
                   VALUES (?,?,?)""",
                (media_id, artifact_id, waiting_account)).lastrowid
        handler = UploadHandler(self.db, self.settings)
        handler.delete_posted_rendered(self.db, done_account)
        self.assertTrue(cut.is_file())
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE upload_tasks SET status='completed' WHERE id=?",
                (waiting_id,))
        handler.delete_posted_rendered(self.db, done_account)
        self.assertFalse(cut.exists())

    def test_delete_rendered_after_post_respects_account_flag(self):
        cut = Path(self.temp.name) / "keep_1.mp4"
        cut.write_bytes(b"video")
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,delete_rendered_after_upload)
                   VALUES ('Keep',0)""").lastrowid
            default_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Default')").lastrowid
            self.assertEqual(
                0,
                connection.execute(
                    """SELECT delete_rendered_after_upload
                       FROM tiktok_accounts WHERE id=?""",
                    (default_id,)).fetchone()[0])
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Keep')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered',?,1)""",
                (media_id, str(cut))).lastrowid
            connection.execute(
                """INSERT INTO upload_tasks(
                     media_item_id,artifact_id,account_id,status)
                   VALUES (?,?,?,'completed')""",
                (media_id, artifact_id, account_id))
        UploadHandler.delete_posted_rendered(self.db, account_id)
        self.assertTrue(cut.is_file())

    def test_delete_rendered_after_post_waits_for_profile_close(self):
        cut = Path(self.temp.name) / "closed_1.mp4"
        cut.write_bytes(b"video")
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,gpm_profile_id,delete_rendered_after_upload)
                   VALUES ('Closed','profile-test',1)""").lastrowid
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Closed')").lastrowid
            artifact_id = connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path,segment_index)
                   VALUES (?,'rendered',?,1)""",
                (media_id, str(cut))).lastrowid
            connection.execute(
                """INSERT INTO upload_tasks(
                     media_item_id,artifact_id,account_id,status)
                   VALUES (?,?,?,'completed')""",
                (media_id, artifact_id, account_id))
        with mock.patch.object(
                UploadHandler, "_open_profile_ids", {"profile-test"}):
            UploadHandler.delete_posted_rendered(self.db, account_id)
        self.assertTrue(cut.is_file())
        with mock.patch.object(UploadHandler, "_open_profile_ids", set()):
            UploadHandler.delete_posted_rendered(self.db, account_id)
        self.assertFalse(cut.exists())

    def test_manual_cleanup_only_runs_when_idle_and_by_kind(self):
        source = Path(self.temp.name) / "source.mp4"
        cut = Path(self.temp.name) / "cut_1.mp4"
        source.write_bytes(b"video")
        cut.write_bytes(b"video")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Cleanup')").lastrowid
            connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'download',?)""", (media_id, str(source)))
            connection.execute(
                """INSERT INTO artifacts(media_item_id,kind,path)
                   VALUES (?,'rendered',?)""", (media_id, str(cut)))
        self.assertFalse(services.pipeline_has_active_jobs(self.db))
        job_id = self.db.enqueue("download", media_id, "download:cleanup")
        self.assertTrue(services.pipeline_has_active_jobs(self.db))
        self.db.cancel_job(job_id)
        self.assertFalse(services.pipeline_has_active_jobs(self.db))
        self.assertEqual(1, services.delete_artifact_files(self.db, "rendered"))
        self.assertFalse(cut.exists())
        self.assertTrue(source.is_file())
        self.assertEqual(1, services.delete_artifact_files(self.db, "download"))
        self.assertFalse(source.exists())
        self.assertEqual(0, services.delete_artifact_files(self.db, "download"))

    def test_channel_speed_override_wins_and_empty_inherits_account(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCchanspeed')")
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,speed,zoom_width_percent,zoom_height_percent,
                     trim_start_seconds,trim_end_seconds)
                   VALUES ('TikTok',1.3,110,120,5,6)"""
            ).lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,speed)
                   VALUES (?,?,?,0)""",
                (route_id, "UCchanspeed", "https://youtube.com/@chanspeed"),
            )
        handler = ProcessHandler(self.db, self.settings)
        options = handler._processing_options("UCchanspeed")
        self.assertEqual(1.3, options.speed)
        self.assertEqual((110, 120), options.zoom_pair())
        self.assertEqual((5, 6), (options.trim_start_seconds, options.trim_end_seconds))
        with self.db.connect() as connection:
            connection.execute(
                """UPDATE channel_route_sources SET follow_account=0, speed=1.75,
                     zoom_width_percent=90, zoom_height_percent=120,
                     trim_start_seconds=2, trim_end_seconds=3
                   WHERE channel_id='UCchanspeed'""")
        options = handler._processing_options("UCchanspeed")
        self.assertEqual(1.75, options.speed)
        self.assertEqual((90, 120), options.zoom_pair())
        self.assertEqual((2, 3), (options.trim_start_seconds, options.trim_end_seconds))

    def test_channel_route_stores_video_filter_and_speed(self):
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Filter')").lastrowid
        repository = UIRepository(self.db)
        repository.save_channel_route(
            "UCfilters", "Filter channel", "https://youtube.com/@filters",
            account_id, video_type="short", speed=1.25, follow_account=False,
            zoom_width_percent=90, zoom_height_percent=115,
            trim_start_seconds=2, trim_end_seconds=3,
            skip_hours="22:00-06:00, 12:00-13:30",
            post_weekdays=" 5, 1,5 ")
        row = next(
            channel for channel in repository.list_channels()
            if channel["channel_id"] == "UCfilters")
        self.assertEqual("short", row["video_type"])
        self.assertEqual(1.25, row["route_speed"])
        self.assertEqual(0, row["follow_account"])
        self.assertEqual((90, 115), (row["route_zoom_width"], row["route_zoom_height"]))
        self.assertEqual((2, 3), (row["route_trim_start"], row["route_trim_end"]))
        self.assertEqual("22:00-06:00, 12:00-13:30", row["skip_hours"])
        self.assertEqual("1,5", row["post_weekdays"])
        repository.update_channel_settings(
            "UCfilters", account_id, "long", 0, post_weekdays="0")
        row = next(
            channel for channel in repository.list_channels()
            if channel["channel_id"] == "UCfilters")
        self.assertEqual("long", row["video_type"])
        self.assertEqual(0, row["route_speed"])
        self.assertEqual(1, row["follow_account"])
        self.assertEqual("0", row["post_weekdays"])

    def test_skip_hours_parse_normalize_and_match_local_time(self):
        self.assertEqual(
            "22:00-06:00, 12:00-13:30",
            services.normalize_skip_hours(" 22:00 - 06:00,12:00-13:30 "))
        with self.assertRaises(ValueError):
            services.normalize_skip_hours("25:00-06:00")
        with self.assertRaises(ValueError):
            services.normalize_skip_hours("10:00-10:00")
        # 15:30 UTC = 22:30 UTC+7, inside the wrap-around range.
        self.assertTrue(services.published_in_skip_hours(
            "2026-12-02T15:30:00+00:00", "22:00-06:00"))
        self.assertFalse(services.published_in_skip_hours(
            "2026-12-02T04:00:00+00:00", "22:00-06:00"))
        # 05:00 UTC = 12:00 UTC+7, start of the no-wrap range.
        self.assertTrue(services.published_in_skip_hours(
            "2026-12-02T05:00:00+00:00", "12:00-13:30"))

    def test_post_weekdays_parse_normalize_and_match_local_time(self):
        self.assertEqual("1,5", services.normalize_post_weekdays(" 5, 1,5 "))
        self.assertEqual("", services.normalize_post_weekdays(""))
        self.assertEqual("Thứ 3, Thứ 7", services.post_weekday_names("1,5"))
        with self.assertRaises(ValueError):
            services.normalize_post_weekdays("7")
        with self.assertRaises(ValueError):
            services.normalize_post_weekdays("thu2")
        # 2026-12-02 is a Wednesday (weekday 2), 15:30 UTC = 22:30 UTC+7.
        self.assertFalse(services.published_outside_post_weekdays(
            "2026-12-02T15:30:00+00:00", "2"))
        self.assertTrue(services.published_outside_post_weekdays(
            "2026-12-02T15:30:00+00:00", "1,3"))
        self.assertFalse(services.published_outside_post_weekdays(
            "2026-12-02T15:30:00+00:00", ""))

    def test_discover_skips_videos_received_outside_channel_weekdays(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCday')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Day')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,post_weekdays)
                   VALUES (?,?,?,?)""",
                (route_id, "UCday", "https://youtube.com/@day", "1"))
        youtube = YouTubeService(self.db, self.settings)
        self.assertTrue(youtube.discover(
            "day00000001", "UCday", "Video thứ 4",
            received_at="2026-12-02T05:00:00+00:00"))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status,error_message FROM media_items WHERE youtube_video_id='day00000001'"
            ).fetchone()
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual("skipped", media["status"])
        self.assertIn("Thứ 3", media["error_message"])
        self.assertEqual(0, jobs)
        self.assertTrue(youtube.discover(
            "day00000002", "UCday", "Video thứ 3",
            received_at="2026-12-01T05:00:00+00:00"))
        with self.db.connect() as connection:
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual(1, jobs)

    def test_posting_trend_filters_by_account(self):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Trend')").lastrowid
            artifacts = [
                connection.execute(
                    "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'final',?)",
                    (media_id, f"trend-{index}.mp4")).lastrowid
                for index in range(3)
            ]
            account_a = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Trend A')").lastrowid
            account_b = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Trend B')").lastrowid
            posted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for artifact_id, account_id in zip(
                    artifacts, (account_a, account_a, account_b)):
                connection.execute(
                    """INSERT INTO upload_tasks(
                           media_item_id,artifact_id,account_id,status,posted_at)
                       VALUES (?,?,?,'completed',?)""",
                    (media_id, artifact_id, account_id, posted_at))
        repository = UIRepository(self.db)
        self.assertEqual(3, repository.posting_trend(7)[-1]["count"])
        filtered = repository.posting_trend(7, account_a)
        self.assertEqual(7, len(filtered))
        self.assertEqual(2, filtered[-1]["count"])
        self.assertEqual(14, len(repository.posting_trend(14, account_a)))

    def test_discover_skips_videos_received_in_channel_skip_hours(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCskip')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Skip')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,?)""",
                (route_id, "UCskip", "https://youtube.com/@skip", "22:00-06:00"))
        youtube = YouTubeService(self.db, self.settings)
        self.assertTrue(youtube.discover(
            "skip0000001", "UCskip", "Video ban đêm",
            received_at="2026-12-02T15:30:00+00:00"))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status,error_message FROM media_items WHERE youtube_video_id='skip0000001'"
            ).fetchone()
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual("skipped", media["status"])
        self.assertIn("22:00-06:00", media["error_message"])
        self.assertEqual(0, jobs)
        self.assertTrue(youtube.discover(
            "allow000001", "UCskip", "Video ban ngày",
            received_at="2026-12-02T05:00:00+00:00"))
        with self.db.connect() as connection:
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual(1, jobs)

    def test_websub_publish_time_does_not_change_received_time_skip(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCskip2')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Skip2')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,?)""",
                (route_id, "UCskip2", "https://youtube.com/@skip2", "22:00-06:00"))
        youtube = YouTubeService(self.db, self.settings)
        self.assertTrue(youtube.discover(
            "night000001", "UCskip2", "Night",
            received_at="2026-12-02T05:00:00+00:00"))
        self.assertFalse(youtube.discover(
            "night000001", "UCskip2", "Night", "2026-12-02T15:30:00+00:00"))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status FROM media_items WHERE youtube_video_id='night000001'"
            ).fetchone()
            job = connection.execute(
                "SELECT status FROM jobs WHERE kind='download'").fetchone()
        self.assertEqual("discovered", media["status"])
        self.assertEqual("queued", job["status"])

    def test_discovery_assigns_account_and_defers_prewarm_until_download(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCearly')")
            first = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Early A')").lastrowid
            first_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('A',?)",
                (first,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (first_route, "UCearly", "https://youtube.com/@early"))
            second = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Early B')").lastrowid
            second_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('B',?)",
                (second,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                "VALUES (?,?,?)",
                (second_route, "UCearly", "https://youtube.com/@early"))
        bells, warmed = [], []
        original_notify = DownloadHandler._notify_download_started
        original_prewarm = UploadHandler.prewarm_for_account
        try:
            DownloadHandler._notify_download_started = (
                lambda self, job_id, channel_id, title, account_id=None:
                    bells.append(account_id))
            UploadHandler.prewarm_for_account = classmethod(
                lambda cls, database, settings, account:
                    warmed.append(int(account["id"])))
            self.assertTrue(YouTubeService(self.db, self.settings).discover(
                "early0000001", "UCearly", "Early",
                received_at="2026-12-02T20:00:00+00:00"))
        finally:
            DownloadHandler._notify_download_started = original_notify
            UploadHandler.prewarm_for_account = original_prewarm
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT upload_account_id FROM media_items "
                "WHERE youtube_video_id='early0000001'").fetchone()
            downloads = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual(second, media["upload_account_id"])
        self.assertEqual(1, downloads)
        self.assertEqual([second], bells)
        self.assertEqual([], warmed)

    def test_discovery_skips_video_rejected_by_every_video_type(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCtypeskip')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Type')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,video_type)
                   VALUES (?,?,?,'short')""",
                (route_id, "UCtypeskip", "https://youtube.com/@typeskip"))
        with mock.patch.object(
                DownloadHandler, "fetch_metadata",
                return_value=(600.0, (1920, 1080))):
            self.assertTrue(YouTubeService(self.db, self.settings).discover(
                "typeskip0001", "UCtypeskip", "Long video",
                received_at="2026-12-02T05:00:00+00:00"))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status,error_message FROM media_items "
                "WHERE youtube_video_id='typeskip0001'").fetchone()
            downloads = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual("skipped", media["status"])
        self.assertIn("chỉ tải video short", media["error_message"])
        self.assertEqual(0, downloads)

    def test_short_video_skips_caption_overlay(self):
        source = Path(self.temp.name) / "short_source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("short000001", "UCshort", "Short demo")
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCshort')")
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='short000001'"
            ).fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,overlay_enabled) VALUES ('Short',1)"
            ).lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCshort", "https://youtube.com/@short"))
            job = {"id": 1, "media_item_id": media_id,
                   "payload": json.dumps({"artifact_id": artifact_id})}
        calls = []
        original_duration = ProcessHandler._duration
        original_dimensions = ProcessHandler._dimensions
        original_render = ProcessHandler._render
        original_route_uploads = ProcessHandler._route_uploads
        try:
            ProcessHandler._duration = lambda _handler, _source: 30.0
            ProcessHandler._dimensions = lambda _handler, _source: (1080, 1920)

            def fake_render(handler, _source, destination, start, length,
                            title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
                calls.append(options)

            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            ProcessHandler._duration = original_duration
            ProcessHandler._dimensions = original_dimensions
            ProcessHandler._render = original_render
            ProcessHandler._route_uploads = original_route_uploads
        self.assertEqual(1, len(calls))
        self.assertFalse(calls[0].overlay_enabled)
        with self.db.connect() as connection:
            messages = [row["message"] for row in connection.execute(
                "SELECT message FROM job_events ORDER BY id").fetchall()]
        self.assertTrue(any("không chèn caption overlay" in message
                            for message in messages))

    def test_inactive_account_still_drives_processing_but_not_uploads(self):
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCpaused')")
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,active,speed,output_dir)
                   VALUES ('Paused',0,1.4,'D:/paused-out')"""
            ).lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)", (account_id,)
            ).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCpaused", "https://youtube.com/@paused"))
        options = ProcessHandler(self.db, self.settings)._processing_options("UCpaused")
        self.assertEqual(account_id, options.account_id)
        self.assertEqual(1.4, options.speed)
        self.assertEqual("D:/paused-out", options.output_dir)
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('paused00001','UCpaused','Paused')"
            ).lastrowid
            connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path,segment_index) VALUES (?,'rendered','paused.mp4',1)",
                (media_id,))
        ProcessHandler(self.db, self.settings)._route_uploads(media_id, "Paused")
        with self.db.connect() as connection:
            tasks = connection.execute(
                "SELECT COUNT(*) AS c FROM upload_tasks").fetchone()["c"]
        self.assertEqual(0, tasks)

    def test_null_account_flags_inherit_global_settings(self):
        self.settings.split_enabled = False
        self.settings.overlay_text_enabled = True
        with self.db.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id) VALUES ('UCinherit')")
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name) VALUES ('Inherit')").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)", (account_id,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) VALUES (?,?,?)",
                (route_id, "UCinherit", "https://youtube.com/@inherit"))
        options = ProcessHandler(self.db, self.settings)._processing_options("UCinherit")
        self.assertFalse(options.split_enabled)
        self.assertTrue(options.overlay_enabled)

    def test_global_ai_config_wins_and_account_is_fallback(self):
        self.settings.ai_api_url = "https://global.example/v1/chat"
        self.settings.ai_api_key = "global-key"
        self.settings.ai_model = "global-model"
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,ai_api_url,ai_api_key,ai_model)
                   VALUES ('AI','https://account.example/v1/chat','','account-model')"""
            ).lastrowid
            account = connection.execute(
                "SELECT * FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual("https://global.example/v1/chat", handler._ai_value(account, "ai_api_url"))
        self.assertEqual("global-key", handler._ai_value(account, "ai_api_key"))
        self.assertEqual("global-model", handler._ai_value(account, "ai_model"))
        self.settings.ai_model = ""
        self.assertEqual("account-model", handler._ai_value(account, "ai_model"))

    def test_ai_system_prompt_uses_account_region_then_global(self):
        self.settings.ai_system_prompt = "global prompt"
        self.settings.ai_system_prompts = {"FR": "french prompt"}
        handler = ProcessHandler(self.db, self.settings)
        self.assertEqual(
            "french prompt", handler._system_prompt_for({"region": "fr"}))
        self.assertEqual(
            "global prompt", handler._system_prompt_for({"region": "MX"}))
        self.assertEqual(
            "global prompt", handler._system_prompt_for({"region": ""}))
        self.settings.ai_system_prompt = ""
        self.assertEqual(
            "Bạn là trợ lý viết caption TikTok. Trả về caption hoàn chỉnh, có thể kèm hashtag.",
            handler._system_prompt_for(None))

    def test_account_without_caption_source_uses_global_caption(self):
        self.settings.caption_mode = "fixed"
        self.settings.caption_text = "Global caption"
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,caption_mode,caption_text) VALUES ('Inherit','','')"
            ).lastrowid
            account = connection.execute(
                "SELECT * FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
        caption, used_ai, title_based = ProcessHandler(
            self.db, self.settings)._base_upload_caption("Demo title", account)
        self.assertEqual("Global caption", caption)
        self.assertFalse(used_ai)
        self.assertFalse(title_based)

    def test_process_logs_ai_caption_below_video_title(self):
        source = Path(self.temp.name) / "source.mp4"
        source.write_bytes(b"video")
        youtube = YouTubeService(self.db, self.settings)
        youtube.discover("aicaption01", "UCai", "Demo title")
        with self.db.connect() as connection:
            media_id = connection.execute(
                "SELECT id FROM media_items WHERE youtube_video_id='aicaption01'").fetchone()["id"]
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'downloaded',?)",
                (media_id, str(source))).lastrowid
            connection.execute(
                "INSERT INTO tiktok_accounts(name,active) VALUES ('AI account',1)")
            job = {"id": 1, "media_item_id": media_id,
                   "payload": json.dumps({"artifact_id": artifact_id})}
        originals = (ProcessHandler._duration, ProcessHandler._render,
                     ProcessHandler._route_uploads, ProcessHandler._base_upload_caption)
        try:
            ProcessHandler._duration = lambda _handler, _source: 60.0
            def fake_render(handler, _source, destination, start, length, title="", part=1, total_parts=1, options=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"rendered")
            ProcessHandler._render = fake_render
            ProcessHandler._route_uploads = lambda *_args, **_kwargs: None
            ProcessHandler._base_upload_caption = lambda _self, _title, _account: (
                "AI caption\n#tag", True, False)
            ProcessHandler(self.db, self.settings).run(job)
        finally:
            (ProcessHandler._duration, ProcessHandler._render,
             ProcessHandler._route_uploads, ProcessHandler._base_upload_caption) = originals
        with self.db.connect() as connection:
            messages = [row["message"] for row in connection.execute(
                "SELECT message FROM job_events ORDER BY id").fetchall()]
            stored_caption = connection.execute(
                "SELECT caption FROM media_items WHERE id=?", (media_id,)).fetchone()["caption"]
        self.assertTrue(any(
            "AI đã sinh caption/hashtag cho video: Demo title\nAI caption\n#tag" == message
            for message in messages))
        self.assertEqual("AI caption\n#tag", stored_caption)

    def test_zoom_out_and_speed_are_applied_to_ffmpeg_command(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "001.mp4"
        source.write_bytes(b"source")
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                90,
                "Title",
                1,
                1,
                services.ProcessingOptions(60, "9:16", 80, 1.25, ""),
            )
        finally:
            services.run_tracked = original
        command = calls[0]
        command_text = ",".join(command)
        self.assertIn("scale=864:1536:force_original_aspect_ratio=decrease", command_text)
        self.assertIn("setpts=PTS/1.25", command_text)
        self.assertIn("atempo=1.25", command_text)
        self.assertEqual(1, command.count("-vf"))

    def test_gpu_encoder_selection_changes_ffmpeg_codec(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "gpu.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda_cq27_max"
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                30,
                "Title",
                1,
                1,
                services.ProcessingOptions(60, "9:16", 100, 1.0, ""),
            )
        finally:
            services.run_tracked = original
        command = calls[0]
        self.assertIn("h264_nvenc", command)
        self.assertIn("-cq", command)
        self.assertIn("27", command)
        self.assertIn("-maxrate", command)
        self.assertIn("2.5M", command)
        self.assertNotIn("libx264", command)

    def test_cuda_encoder_builds_full_gpu_filter_pipeline(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "cuda.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda"
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                30,
                "Title",
                1,
                1,
                services.ProcessingOptions(60, "9:16", 120, 1.0, ""),
            )
        finally:
            services.run_tracked = original
        command = calls[0]
        text = " ".join(command)
        self.assertIn("-hwaccel cuda", text)
        self.assertIn("scale_cuda=1296:2304", text)
        self.assertIn("hwdownload", text)
        self.assertIn("hwupload_cuda", text)
        self.assertIn("h264_nvenc", text)
        self.assertNotIn("libx264", text)

    def test_cuda_independent_zoom_uses_single_scale_cuda(self):
        filter_text = ProcessHandler.cuda_video_filter("9:16", 100, 140)
        self.assertEqual(1, filter_text.count("scale_cuda="))
        self.assertIn("hwdownload", filter_text)
        self.assertIn("scale=trunc(iw*1/2)*2:trunc(ih*1.4/2)*2", filter_text)
        self.assertIn("hwupload_cuda", filter_text)

    def test_cuda_video_filter_without_pad_keeps_fitted_frame(self):
        filter_text = ProcessHandler.cuda_video_filter("9:16", 100, pad=False)
        self.assertIn(
            "scale_cuda=1080:1920:force_original_aspect_ratio=decrease",
            filter_text)
        self.assertNotIn("pad_cuda", filter_text)
        self.assertNotIn("pad=", filter_text)

    def test_cuda_blur_graph_places_caption_with_overlay_cuda(self):
        graph = ProcessHandler.cuda_blur_video_filter(
            services.ProcessingOptions(
                60, "9:16", 100, 1.0, services.BLUR_BACKGROUND),
            caption=True, caption_x=12, caption_y=345)
        self.assertIn("[1:v]format=nv12,hwupload_cuda[cap]", graph)
        self.assertIn("[base][cap]overlay_cuda=12:345[v]", graph)

    def test_cuda_blur_uses_tiny_cpu_blur_and_cuda_overlay(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "blur-cuda.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda"
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source, destination, 0, 30, "Title", 1, 1,
                services.ProcessingOptions(
                    60, "9:16", 100, 1.0, services.BLUR_BACKGROUND),
            )
        finally:
            services.run_tracked = original
        self.assertEqual(1, len(calls))
        text = " ".join(calls[0])
        self.assertIn("-hwaccel cuda", text)
        self.assertIn(
            "scale_cuda=134:240:force_original_aspect_ratio=increase", text)
        self.assertIn("hwdownload,format=nv12,crop=134:240", text)
        self.assertIn("gblur=sigma=3.97", text)
        self.assertIn(
            "scale_cuda=1080:1920:interp_algo=bilinear,hwdownload,format=nv12,hwupload_cuda",
            text)
        self.assertIn("format=nv12,hwupload_cuda", text)
        self.assertIn("overlay_cuda=(W-w)/2:(H-h)/2", text)
        self.assertIn("h264_nvenc", text)
        self.assertEqual(3, text.count("scale_cuda="))
        self.assertNotIn("pad_cuda", text)
        self.assertNotIn("pad=", text)

    def test_cuda_blur_failure_falls_back_to_cpu_blur(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "blur-fallback.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda"
        calls = []
        original = services.run_tracked

        def fake_run(command, **kwargs):
            calls.append(command)
            if len(calls) == 1:
                raise services.subprocess.CalledProcessError(1, command)

        try:
            services.run_tracked = fake_run
            ProcessHandler(self.db, self.settings)._render(
                source, destination, 0, 30, "Title", 1, 1,
                services.ProcessingOptions(
                    60, "9:16", 100, 1.0, services.BLUR_BACKGROUND),
            )
        finally:
            services.run_tracked = original
        self.assertEqual(2, len(calls))
        self.assertIn("overlay_cuda", " ".join(calls[0]))
        self.assertIn("h264_nvenc", " ".join(calls[0]))
        self.assertIn("gblur", " ".join(calls[1]))
        self.assertIn("libx264", calls[1])
        self.assertNotIn("-hwaccel", " ".join(calls[1]))

    def test_cuda_failure_falls_back_to_cpu_render(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "fallback.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda"
        calls = []
        original = services.run_tracked

        def fake_run(command, **kwargs):
            calls.append(command)
            if len(calls) == 1:
                raise services.subprocess.CalledProcessError(1, command)

        try:
            services.run_tracked = fake_run
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                30,
                "Title",
                1,
                1,
                services.ProcessingOptions(60, "9:16", 120, 1.0, ""),
            )
        finally:
            services.run_tracked = original
        self.assertEqual(2, len(calls))
        self.assertIn("h264_nvenc", " ".join(calls[0]))
        self.assertIn("libx264", calls[1])

    def test_cuda_hang_times_out_and_falls_back_to_cpu_render(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "hang.mp4"
        source.write_bytes(b"source")
        self.settings.video_encoder = "cuda"
        calls = []
        original = services.run_tracked

        def fake_run(command, **kwargs):
            calls.append(command)
            if len(calls) == 1:
                destination.write_bytes(b"partial")
                raise services.subprocess.TimeoutExpired(command, kwargs.get("timeout"))

        try:
            services.run_tracked = fake_run
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                30,
                "Title",
                1,
                1,
                services.ProcessingOptions(60, "9:16", 120, 1.0, ""),
            )
        finally:
            services.run_tracked = original
        self.assertEqual(2, len(calls))
        self.assertIn("h264_nvenc", " ".join(calls[0]))
        self.assertIn("libx264", calls[1])

    def test_trim_duration_is_applied_to_source_before_speed_filter(self):
        source = Path(self.temp.name) / "source.mp4"
        destination = Path(self.temp.name) / "001.mp4"
        source.write_bytes(b"source")
        calls = []
        original = services.run_tracked
        try:
            services.run_tracked = lambda command, **kwargs: calls.append(command)
            ProcessHandler(self.db, self.settings)._render(
                source,
                destination,
                0,
                33,
                "Title",
                1,
                1,
                services.ProcessingOptions(30, "9:16", 100, 1.1, ""),
            )
        finally:
            services.run_tracked = original
        command = calls[0]
        self.assertLess(command.index("-t"), command.index("-i"))
        self.assertIn("setpts=PTS/1.1", ",".join(command))

    def test_application_does_not_start_without_saved_routes(self):
        app = Application(self.settings)
        self.assertFalse(app.is_running)
        with self.assertRaisesRegex(RuntimeError, "Chưa có layout"):
            app.start()
        self.assertFalse(app.is_running)
        app.shutdown()

    def test_application_start_forces_websub_resubscribe(self):
        self.settings.public_domain = "https://example.com"
        app = Application(self.settings)
        with app.database.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id,active,subscription_status) VALUES ('UCforce',1,'subscribed')")
            account_id = connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok')").lastrowid
            connection.execute("INSERT INTO channel_routes(name,account_id,active) VALUES ('Layout',?,1)", (account_id,))

        class FakeWebSub:
            def __init__(self):
                self.calls = []

            def start(self):
                self.calls.append(("start", None))

            def renew_due(self, force=False):
                self.calls.append(("renew_due", force))
                return 1

            def stop(self):
                self.calls.append(("stop", None))

        class FakePipeline:
            def __init__(self):
                self.pause_event = type("Pause", (), {"is_set": lambda _self: False})()
                self.thread = type("Thread", (), {"is_alive": lambda _self: True})()

            def start(self):
                pass

            def stop(self):
                pass

        fake_websub = FakeWebSub()
        app.websub = fake_websub
        app.pipeline = FakePipeline()
        app.start()
        deadline = time.time() + 2
        while ("renew_due", True) not in fake_websub.calls and time.time() < deadline:
            time.sleep(0.01)
        self.assertIn(("start", None), fake_websub.calls)
        self.assertIn(("renew_due", True), fake_websub.calls)
        app.shutdown()

    def test_application_does_not_spawn_duplicate_websub_subscribe_threads(self):
        self.settings.public_domain = "https://example.com"
        app = Application(self.settings)
        with app.database.connect() as connection:
            connection.execute("INSERT INTO channels(channel_id,active,subscription_status) VALUES ('UCforce',1,'subscribed')")
            account_id = connection.execute("INSERT INTO tiktok_accounts(name) VALUES ('TikTok')").lastrowid
            connection.execute("INSERT INTO channel_routes(name,account_id,active) VALUES ('Layout',?,1)", (account_id,))

        release = threading.Event()

        class FakeWebSub:
            def __init__(self):
                self.renew_calls = 0
                self.force_calls = 0

            def start(self):
                pass

            def renew_due(self, force=False):
                self.renew_calls += 1
                if force:
                    self.force_calls += 1
                release.wait(1)
                return 1

            def stop(self):
                pass

        class FakePipeline:
            def __init__(self):
                self.pause_event = type("Pause", (), {"is_set": lambda _self: False})()
                self.thread = type("Thread", (), {"is_alive": lambda _self: True})()

            def start(self):
                pass

            def stop(self):
                pass

        app.websub = FakeWebSub()
        app.pipeline = FakePipeline()
        try:
            app.start()
            app.start()
            time.sleep(0.05)
            self.assertEqual(1, app.websub.force_calls)
        finally:
            release.set()
            app.shutdown()

    def test_gpm_cdp_url_is_extracted_from_common_api_shapes(self):
        self.assertEqual(
            "http://127.0.0.1:34567",
            GpmLoginClient._extract_cdp_url({"success": True, "data": {"remote_debugging_address": "127.0.0.1:34567"}}),
        )
        self.assertEqual(
            "http://127.0.0.1:45678",
            GpmLoginClient._extract_cdp_url({"data": {"remote_debugging_port": 45678}}),
        )
        self.assertEqual(
            "http://127.0.0.1:56789",
            GpmLoginClient._extract_cdp_url({"data": {"browserWSEndpoint": "ws://127.0.0.1:56789/devtools/browser/demo"}}),
        )
        self.assertEqual(
            "http://127.0.0.1:40444",
            GpmLoginClient._extract_cdp_url({"data": {"websocket_debugging_url": "ws://127.0.0.1:40444/devtools/browser/abc-123"}}),
        )
        self.assertEqual(
            "ws://10.0.0.5:40444/devtools/browser/abc-123",
            GpmLoginClient._extract_cdp_url({"data": {"websocket_debugging_url": "ws://10.0.0.5:40444/devtools/browser/abc-123"}}),
        )

    def test_gpm_profiles_url_uses_v3_api(self):
        self.assertEqual(
            "http://127.0.0.1:12554/api/v3/profiles",
            GpmLoginClient.api_profiles_url("http://127.0.0.1:12554/api/v1"),
        )

    def test_gpm_api_port_is_read_next_to_exe(self):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / "GPMLogin.exe"
            exe.write_bytes(b"")
            (Path(folder) / "api_port.dat").write_text("12554", encoding="utf-8")
            self.assertEqual(
                "http://127.0.0.1:12554/api/v1",
                GpmLoginClient.api_url_with_local_port(
                    "http://127.0.0.1:9495/api/v1", str(exe)))
            self.assertEqual(
                "https://gpm.example.com/api/v1",
                GpmLoginClient.api_url_with_local_port(
                    "https://gpm.example.com/api/v1", str(exe)))
            self.assertEqual(
                "http://127.0.0.1:9495/api/v1",
                GpmLoginClient.api_url_with_local_port(
                    "http://127.0.0.1:9495/api/v1",
                    str(Path(folder) / "empty" / "GPMLogin.exe")))

    def test_gpm_profile_in_use_can_reuse_returned_or_running_cdp(self):
        client = GpmLoginClient(DEFAULT_GPM_API_URL)
        original_get_json = client._get_json
        original_find = GpmLoginClient.find_running_profile_cdp
        original_wait = client._wait_for_cdp_endpoint
        try:
            client._wait_for_cdp_endpoint = lambda cdp_url, timeout=60: cdp_url
            client._get_json = lambda _path: {"success": False, "message": "ProfileInUse", "data": {"remote_debugging_port": 40001}}
            self.assertEqual("http://127.0.0.1:40001", client.start_profile("profile-1"))

            client._get_json = lambda _path: {"success": False, "message": "ProfileInUse"}
            GpmLoginClient.find_running_profile_cdp = classmethod(lambda cls, profile_id: f"http://127.0.0.1:40002" if profile_id == "profile-2" else "")
            self.assertEqual("http://127.0.0.1:40002", client.start_profile("profile-2"))
        finally:
            client._get_json = original_get_json
            client._wait_for_cdp_endpoint = original_wait
            GpmLoginClient.find_running_profile_cdp = original_find

    def test_gpm_profile_in_use_can_be_reclaimed_by_stop_then_start(self):
        client = GpmLoginClient(DEFAULT_GPM_API_URL, reclaim_profile_in_use=True, reclaim_wait_seconds=0)
        original_get_json = client._get_json
        original_find = GpmLoginClient.find_running_profile_cdp
        original_wait = client._wait_for_cdp_endpoint
        calls = []
        try:
            GpmLoginClient.find_running_profile_cdp = classmethod(lambda cls, profile_id: "")
            client._wait_for_cdp_endpoint = lambda cdp_url, timeout=60: cdp_url

            def fake_get_json(path):
                calls.append(path)
                if path == "/profiles/start/profile-3" and calls.count(path) == 1:
                    return {"success": False, "message": "ProfileInUse"}
                if path == "/profiles/close/profile-3":
                    return {"success": True, "message": "OK"}
                if path == "/profiles/start/profile-3":
                    return {"success": True, "data": {"remote_debugging_port": 40003}}
                raise AssertionError(path)

            client._get_json = fake_get_json
            self.assertEqual("http://127.0.0.1:40003", client.start_profile("profile-3"))
        finally:
            client._get_json = original_get_json
            client._wait_for_cdp_endpoint = original_wait
            GpmLoginClient.find_running_profile_cdp = original_find
        self.assertEqual(
            ["/profiles/start/profile-3", "/profiles/close/profile-3", "/profiles/start/profile-3"],
            calls,
        )

    def test_gpm_stale_returned_cdp_can_be_reclaimed_by_stop_then_start(self):
        events = []
        client = GpmLoginClient(
            DEFAULT_GPM_API_URL,
            reclaim_profile_in_use=True,
            reclaim_wait_seconds=0,
            event_callback=events.append,
        )
        original_get_json = client._get_json
        original_wait = client._wait_for_cdp_endpoint
        calls = []
        wait_calls = []
        try:
            def fake_get_json(path):
                calls.append(path)
                if path == "/profiles/start/profile-4" and calls.count(path) == 1:
                    return {"success": True, "data": {"remote_debugging_port": 57067}}
                if path == "/profiles/close/profile-4":
                    return {"success": True, "message": "OK"}
                if path == "/profiles/start/profile-4":
                    return {"success": True, "data": {"remote_debugging_port": 57068}}
                raise AssertionError(path)

            def fake_wait(cdp_url, timeout=60):
                wait_calls.append(cdp_url)
                if cdp_url.endswith(":57067"):
                    raise ManualAction("stale cdp")
                return cdp_url

            client._get_json = fake_get_json
            client._wait_for_cdp_endpoint = fake_wait
            self.assertEqual("http://127.0.0.1:57068", client.start_profile("profile-4"))
        finally:
            client._get_json = original_get_json
            client._wait_for_cdp_endpoint = original_wait
        self.assertEqual(
            ["/profiles/start/profile-4", "/profiles/close/profile-4", "/profiles/start/profile-4"],
            calls,
        )
        self.assertEqual(["http://127.0.0.1:57067", "http://127.0.0.1:57068"], wait_calls)
        self.assertTrue(any("CDP http://127.0.0.1:57067 chưa sẵn sàng" in item for item in events))

    def test_gpm_stop_closes_browser_and_falls_back_to_stop(self):
        client = GpmLoginClient(DEFAULT_GPM_API_URL)
        calls = []

        def fake_get_json(path):
            calls.append(path)
            if path.startswith("/profiles/close/"):
                raise ManualAction("HTTP 404")
            return {"success": True, "message": "OK"}

        client._get_json = fake_get_json
        client.stop_profile("profile-5")
        self.assertEqual(
            ["/profiles/close/profile-5", "/profiles/stop/profile-5"], calls)

        calls.clear()

        def close_ok(path):
            calls.append(path)
            return {"success": True, "message": "OK"}

        client._get_json = close_ok
        client.stop_profile("profile-6")
        self.assertEqual(["/profiles/close/profile-6"], calls)

    def test_gpm_default_api_url_matches_current_local_api_docs(self):
        self.assertEqual("http://127.0.0.1:9495/api/v1", DEFAULT_GPM_API_URL)

    def test_gpm_upload_mode_starts_profile_then_uses_playwright_cdp(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('gpm00000001','UCgpm','GPM demo')"
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','demo.mp4')", (media_id,)
            ).lastrowid
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,mode,gpm_profile_id) VALUES ('TikTok GPM','gpm','profile-1')"
            ).lastrowid
            task_id = connection.execute(
                "INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption) VALUES (?,?,?,'Caption')",
                (media_id, artifact_id, account_id),
            ).lastrowid
        job = {"payload": f'{{"task_id": {task_id}}}'}
        calls = []
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: calls.append(("start", profile_id, account_id)) or "http://127.0.0.1:34567"
            UploadHandler._playwright_upload = staticmethod(lambda path, caption, cdp_url, log=None, **kwargs: calls.append(("upload", str(path), caption, cdp_url)))
            UploadHandler(self.db, self.settings).run(job)
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
        self.assertEqual(("start", "profile-1", account_id), calls[0])
        self.assertEqual(("upload", "demo.mp4", "Caption", "http://127.0.0.1:34567"), calls[1])
        with self.db.connect() as connection:
            task = connection.execute("SELECT status FROM upload_tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual("completed", task["status"])

    def test_manual_tiktok_upload_uses_layout_config_and_logs(self):
        video = Path(self.temp.name) / "manual.mp4"
        video.write_bytes(b"demo")
        with self.db.connect() as connection:
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,mode,gpm_profile_id,hashtags) VALUES ('TikTok Manual','gpm','profile-manual','viral, #review')"
            ).lastrowid
        calls = []
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: calls.append(("start", profile_id, account_id)) or "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(lambda path, caption, cdp_url, log=None, **kwargs: calls.append(("upload", str(path), caption, cdp_url)) or (log and log("TikTok: fake upload ok")))
            UploadHandler(self.db, self.settings).manual_upload_file(
                video,
                "viral, #review",
                "gpm",
                gpm_profile_id="profile-manual",
                account_id=account_id,
            )
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
        self.assertEqual(("start", "profile-manual", account_id), calls[0])
        self.assertEqual(("upload", str(video), "#viral #review", "http://127.0.0.1:45678"), calls[1])
        with self.db.connect() as connection:
            account = connection.execute("SELECT posts_today,status FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
            events = [row["message"] for row in connection.execute("SELECT message FROM job_events ORDER BY id")]
        self.assertEqual(1, account["posts_today"])
        self.assertEqual("idle", account["status"])
        self.assertTrue(any("TikTok manual upload: bắt đầu file" in item for item in events))
        self.assertTrue(any("TikTok: fake upload ok" in item for item in events))
        self.assertTrue(any("TikTok manual upload: hoàn tất" in item for item in events))

    def test_manual_tiktok_upload_dry_run_skips_post_and_closes_profile(self):
        video = Path(self.temp.name) / "dry.mp4"
        video.write_bytes(b"demo")
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,gpm_profile_id)
                   VALUES ('TikTok Dry','gpm','profile-dry')""").lastrowid
        calls, stops = [], []
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        original_stop = GpmLoginClient.stop_profile
        UploadHandler._mark_profile_open("profile-dry")
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(
                lambda path, caption, cdp_url, log=None, **kwargs:
                    calls.append((caption, kwargs)))
            GpmLoginClient.stop_profile = lambda client, profile_id: stops.append(profile_id)
            UploadHandler(self.db, self.settings).manual_upload_file(
                video,
                "",
                "gpm",
                gpm_profile_id="profile-dry",
                account_id=account_id,
                publish=False,
                title="Demo title",
                hashtags="viral, #review",
            )
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
            GpmLoginClient.stop_profile = original_stop
            UploadHandler._mark_profile_closed("profile-dry")
        self.assertEqual("Demo title\n#viral #review", calls[0][0])
        self.assertFalse(calls[0][1]["publish"])
        self.assertEqual(["profile-dry"], stops)
        with self.db.connect() as connection:
            account = connection.execute(
                "SELECT posts_today FROM tiktok_accounts WHERE id=?",
                (account_id,)).fetchone()
        self.assertEqual(0, account["posts_today"])

    def test_manual_caption_moves_title_hashtags_to_last_line(self):
        self.assertEqual(
            "Demo title\n#POV #viral",
            UploadHandler._manual_caption("Demo #POV title", "viral"))

    def test_manual_upload_timeout_is_written_to_logs(self):
        video = Path(self.temp.name) / "timeout.mp4"
        video.write_bytes(b"demo")
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,gpm_profile_id)
                   VALUES ('TikTok Timeout','gpm','profile-timeout')""").lastrowid
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        original_stop = GpmLoginClient.stop_profile
        UploadHandler._mark_profile_open("profile-timeout")

        def fail_upload(*_args, **_kwargs):
            raise RuntimeError(
                "TikTok: hết 150s chờ video xử lý xong và nút Post sẵn sàng")

        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(fail_upload)
            GpmLoginClient.stop_profile = lambda client, profile_id: None
            with self.assertRaisesRegex(RuntimeError, "150s"):
                UploadHandler(self.db, self.settings).manual_upload_file(
                    video,
                    "",
                    "gpm",
                    gpm_profile_id="profile-timeout",
                    account_id=account_id,
                    publish=False,
                )
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
            GpmLoginClient.stop_profile = original_stop
            UploadHandler._mark_profile_closed("profile-timeout")
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT level,message FROM job_events
                   WHERE level='ERROR' ORDER BY id DESC LIMIT 1""").fetchone()
        self.assertEqual("ERROR", row["level"])
        self.assertIn("TikTok manual upload lỗi", row["message"])
        self.assertIn("150s", row["message"])

    def _insert_upload_task(self, daily_limit=3, posts_today=0, counter_date=None):
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('upl00000001','UCup','Upload demo')"
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','demo.mp4')", (media_id,)
            ).lastrowid
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,endpoint,daily_limit,posts_today,counter_date)
                   VALUES ('TikTok','cdp','http://127.0.0.1:9222',?,?,?)""",
                (daily_limit, posts_today, counter_date),
            ).lastrowid
            task_id = connection.execute(
                "INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption) VALUES (?,?,?,'Caption')",
                (media_id, artifact_id, account_id),
            ).lastrowid
        return task_id, account_id

    def test_zero_daily_limit_means_unlimited_uploads(self):
        self.settings.tiktok_publish_enabled = True
        task_id, account_id = self._insert_upload_task(daily_limit=0, posts_today=99, counter_date=None)
        original = UploadHandler._playwright_upload
        original_start = UploadHandler._start_gpm_profile
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(lambda path, caption, cdp_url, log=None, **kwargs: None)
            UploadHandler(self.db, self.settings).run({"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._playwright_upload = original
            UploadHandler._start_gpm_profile = original_start
        with self.db.connect() as connection:
            account = connection.execute("SELECT posts_today,counter_date FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
        self.assertEqual(1, account["posts_today"])
        self.assertTrue(account["counter_date"])

    def test_daily_limit_counter_resets_on_new_day(self):
        self.settings.tiktok_publish_enabled = True
        task_id, account_id = self._insert_upload_task(daily_limit=1, posts_today=1, counter_date="2000-01-01")
        original = UploadHandler._playwright_upload
        original_start = UploadHandler._start_gpm_profile
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(lambda path, caption, cdp_url, log=None, **kwargs: None)
            UploadHandler(self.db, self.settings).run({"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._playwright_upload = original
            UploadHandler._start_gpm_profile = original_start
        with self.db.connect() as connection:
            account = connection.execute("SELECT posts_today,counter_date FROM tiktok_accounts WHERE id=?", (account_id,)).fetchone()
        self.assertEqual(1, account["posts_today"])
        self.assertNotEqual("2000-01-01", account["counter_date"])

    def test_account_publish_flag_overrides_global(self):
        self.settings.tiktok_publish_enabled = False
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET publish_enabled=1,gpm_profile_id='p' WHERE id=?",
                (account_id,),
            )
        original = UploadHandler._playwright_upload
        original_start = UploadHandler._start_gpm_profile
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(lambda path, caption, cdp_url, log=None, **kwargs: None)
            UploadHandler(self.db, self.settings).run({"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._playwright_upload = original
            UploadHandler._start_gpm_profile = original_start
        with self.db.connect() as connection:
            status = connection.execute(
                "SELECT status FROM upload_tasks WHERE id=?", (task_id,)).fetchone()["status"]
        self.assertEqual("completed", status)

    def test_account_publish_disabled_blocks_global_true(self):
        self.settings.tiktok_publish_enabled = True
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET publish_enabled=0 WHERE id=?", (account_id,))
        with self.assertRaisesRegex(ManualAction, "Cho phép đăng TikTok"):
            UploadHandler(self.db, self.settings).run(
                {"payload": f'{{"task_id": {task_id}}}'})

    def test_download_prewarms_and_rings_bell_for_assigned_account(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title) VALUES ('UCprewarm','Prewarm')")
            first = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,gpm_profile_id,publish_enabled)
                   VALUES ('Prewarm A','gpm','profile-pre-a',1)""").lastrowid
            first_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('A',?)",
                (first,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(
                     route_id,channel_id,source_url,skip_hours)
                   VALUES (?,?,?,'00:00-06:00')""",
                (first_route, "UCprewarm", "https://youtube.com/@prewarm"))
            second = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,gpm_profile_id,publish_enabled)
                   VALUES ('Prewarm B','gpm','profile-pre-b',1)""").lastrowid
            second_route = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('B',?)",
                (second,)).lastrowid
            connection.execute(
                "INSERT INTO channel_route_sources(route_id,channel_id,source_url) "
                "VALUES (?,?,?)",
                (second_route, "UCprewarm", "https://youtube.com/@prewarm"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,published_at,
                     created_at)
                   VALUES ('prewarm0001','UCprewarm','Prewarm demo',
                           'https://www.youtube.com/watch?v=prewarm0001',
                           '2026-12-02T20:00:00+00:00',
                           '2026-12-02T20:00:00+00:00')"""
            ).lastrowid
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        video = Path(self.temp.name) / "prewarm.mp4"
        video.write_bytes(b"video")
        calls, bells = [], []
        original_worker = UploadHandler._prewarm_profile_worker
        original_notify = DownloadHandler._notify_download_started
        try:
            UploadHandler._prewarm_profile_worker = classmethod(
                lambda cls, database, settings, account_id, account_name,
                       profile_id, expected_region="":
                    calls.append((account_id, profile_id)))
            DownloadHandler._notify_download_started = (
                lambda self, job_id, channel_id, title, account_id=None:
                    bells.append(account_id))
            DownloadHandler(self.db, self.settings)._finish_download(
                {"id": 1, "media_item_id": media_id}, media, {}, video, "both")
            for _ in range(100):
                if calls:
                    break
                time.sleep(0.01)
        finally:
            UploadHandler._prewarm_profile_worker = original_worker
            DownloadHandler._notify_download_started = original_notify
            UploadHandler._mark_profile_closed("profile-pre-a")
            UploadHandler._mark_profile_closed("profile-pre-b")
        self.assertEqual([(second, "profile-pre-b")], calls)
        self.assertEqual([second], bells)

    def test_download_skips_prewarm_when_account_cannot_publish(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title) VALUES ('UCnopub','No publish')")
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(name,mode,gpm_profile_id,publish_enabled)
                   VALUES ('No publish','gpm','profile-off',0)""").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(route_id,channel_id,source_url)
                   VALUES (?,?,?)""",
                (route_id, "UCnopub", "https://youtube.com/@nopub"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url)
                   VALUES ('nopub000001','UCnopub','No publish demo',
                           'https://www.youtube.com/watch?v=nopub000001')"""
            ).lastrowid
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        video = Path(self.temp.name) / "nopub.mp4"
        video.write_bytes(b"video")
        calls = []
        original_worker = UploadHandler._prewarm_profile_worker
        original_notify = DownloadHandler._notify_download_started
        try:
            UploadHandler._prewarm_profile_worker = classmethod(
                lambda cls, database, settings, account_id, account_name,
                       profile_id, expected_region="":
                    calls.append(profile_id))
            DownloadHandler._notify_download_started = (
                lambda self, job_id, channel_id, title, account_id=None: None)
            DownloadHandler(self.db, self.settings)._finish_download(
                {"id": 1, "media_item_id": media_id}, media, {}, video, "both")
            time.sleep(0.05)
        finally:
            UploadHandler._prewarm_profile_worker = original_worker
            DownloadHandler._notify_download_started = original_notify
        self.assertEqual([], calls)
        self.assertNotIn("profile-off", UploadHandler._open_profile_ids)

    def test_download_prewarms_preassigned_account(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO channels(channel_id,title) VALUES ('UCassigned','Assigned')")
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,mode,gpm_profile_id,publish_enabled,region)
                   VALUES ('Assigned','gpm','profile-assigned',1,'US')""").lastrowid
            route_id = connection.execute(
                "INSERT INTO channel_routes(name,account_id) VALUES ('R',?)",
                (account_id,)).lastrowid
            connection.execute(
                """INSERT INTO channel_route_sources(route_id,channel_id,source_url)
                   VALUES (?,?,?)""",
                (route_id, "UCassigned", "https://youtube.com/@assigned"))
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url,upload_account_id)
                   VALUES ('assigned0001','UCassigned','Assigned demo',
                           'https://www.youtube.com/watch?v=assigned0001',?)""",
                (account_id,)).lastrowid
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        video = Path(self.temp.name) / "assigned.mp4"
        video.write_bytes(b"video")
        calls = []
        original_worker = UploadHandler._prewarm_profile_worker
        try:
            UploadHandler._prewarm_profile_worker = classmethod(
                lambda cls, database, settings, account_id, account_name,
                       profile_id, expected_region="":
                    calls.append((account_id, profile_id, expected_region)))
            DownloadHandler(self.db, self.settings)._finish_download(
                {"id": 1, "media_item_id": media_id}, media, {}, video, "both")
            for _ in range(100):
                if calls:
                    break
                time.sleep(0.01)
        finally:
            UploadHandler._prewarm_profile_worker = original_worker
            UploadHandler._mark_profile_closed("profile-assigned")
        self.assertEqual([(account_id, "profile-assigned", "US")], calls)

    def test_download_skips_prewarm_when_account_is_inactive(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,active,mode,gpm_profile_id,publish_enabled)
                   VALUES ('Paused','0','gpm','profile-paused',1)""").lastrowid
            media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url)
                   VALUES ('pausedprew01','UClink','Paused prewarm',
                           'https://www.youtube.com/watch?v=pausedprew01')"""
            ).lastrowid
            media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (media_id,)).fetchone()
        video = Path(self.temp.name) / "paused.mp4"
        video.write_bytes(b"video")
        calls = []
        original_worker = UploadHandler._prewarm_profile_worker
        try:
            UploadHandler._prewarm_profile_worker = classmethod(
                lambda cls, database, settings, account_id, account_name,
                       profile_id, expected_region="":
                    calls.append(profile_id))
            DownloadHandler(self.db, self.settings)._finish_download(
                {"media_item_id": media_id}, media,
                {"test_account_id": account_id}, video, "both")
            time.sleep(0.05)
        finally:
            UploadHandler._prewarm_profile_worker = original_worker
        self.assertEqual([], calls)
        self.assertNotIn("profile-paused", UploadHandler._open_profile_ids)

    def test_link_download_prewarms_account_unless_is_test(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            account_id = connection.execute(
                """INSERT INTO tiktok_accounts(
                     name,mode,gpm_profile_id,publish_enabled,region)
                   VALUES ('Link prewarm','gpm','profile-link',1,'US')""").lastrowid
            link_media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url)
                   VALUES ('linkpre0001','UClink','Link prewarm',
                           'https://www.youtube.com/watch?v=linkpre0001')"""
            ).lastrowid
            link_media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (link_media_id,)).fetchone()
            test_media_id = connection.execute(
                """INSERT INTO media_items(
                     youtube_video_id,channel_id,title,source_url)
                   VALUES ('linktest0001','UClink','Link test',
                           'https://www.youtube.com/watch?v=linktest0001')"""
            ).lastrowid
            test_media = connection.execute(
                "SELECT * FROM media_items WHERE id=?", (test_media_id,)).fetchone()
        video = Path(self.temp.name) / "link.mp4"
        video.write_bytes(b"video")
        calls = []
        original_worker = UploadHandler._prewarm_profile_worker
        try:
            UploadHandler._prewarm_profile_worker = classmethod(
                lambda cls, database, settings, account_id, account_name,
                       profile_id, expected_region="":
                    calls.append((account_id, profile_id)))
            DownloadHandler(self.db, self.settings)._finish_download(
                {"media_item_id": link_media_id}, link_media,
                {"test_account_id": account_id}, video, "both")
            DownloadHandler(self.db, self.settings)._finish_download(
                {"media_item_id": test_media_id}, test_media,
                {"test_account_id": account_id, "is_test": 1}, video, "both")
            for _ in range(100):
                if calls:
                    break
                time.sleep(0.01)
            time.sleep(0.05)
        finally:
            UploadHandler._prewarm_profile_worker = original_worker
            UploadHandler._mark_profile_closed("profile-link")
        self.assertEqual([(account_id, "profile-link")], calls)

    def test_prewarm_worker_checks_region_and_preloads_studio(self):
        calls = []
        original_start = GpmLoginClient.start_profile
        original_preload = UploadHandler._preload_tiktok_studio
        original_stop = UploadHandler._stop_profile_if_idle
        original_pending = UploadHandler._account_has_pending_uploads
        try:
            GpmLoginClient.start_profile = (
                lambda client, profile_id: "http://127.0.0.1:45678")
            UploadHandler._preload_tiktok_studio = staticmethod(
                lambda cdp_url, expected_region="", emit=None:
                    calls.append((cdp_url, expected_region)))
            UploadHandler._stop_profile_if_idle = classmethod(
                lambda *args, **kwargs: None)
            UploadHandler._account_has_pending_uploads = staticmethod(
                lambda *args, **kwargs: True)
            UploadHandler._prewarm_profile_worker(
                self.db, self.settings, 7, "Acc", "profile-load", "US")
        finally:
            GpmLoginClient.start_profile = original_start
            UploadHandler._preload_tiktok_studio = original_preload
            UploadHandler._stop_profile_if_idle = original_stop
            UploadHandler._account_has_pending_uploads = original_pending
            UploadHandler._mark_profile_closed("profile-load")
        self.assertEqual(
            [("http://127.0.0.1:45678", "US")], calls)

    def test_upload_closes_idle_profile_after_posting(self):
        self.settings.tiktok_publish_enabled = True
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET gpm_profile_id='profile-close' WHERE id=?",
                (account_id,))
        UploadHandler._mark_profile_open("profile-close")
        stops = []
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        original_stop = GpmLoginClient.stop_profile
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(lambda *args, **kwargs: None)
            GpmLoginClient.stop_profile = lambda client, profile_id: stops.append(profile_id)
            UploadHandler(self.db, self.settings).run(
                {"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
            GpmLoginClient.stop_profile = original_stop
            UploadHandler._mark_profile_closed("profile-close")
        self.assertEqual(["profile-close"], stops)
        self.assertNotIn("profile-close", UploadHandler._open_profile_ids)

    def test_pending_upload_job_keeps_profile_open(self):
        task_id, account_id = self._insert_upload_task()
        self.assertFalse(
            UploadHandler._account_has_pending_uploads(self.db, account_id))
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(title) VALUES ('Next')").lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','next.mp4')",
                (media_id,)).lastrowid
            next_task = connection.execute(
                """INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption)
                   VALUES (?,?,?,'Next')""",
                (media_id, artifact_id, account_id)).lastrowid
        self.db.enqueue(
            "upload", media_id, f"upload:{next_task}",
            json.dumps({"task_id": next_task}))
        self.assertTrue(
            UploadHandler._account_has_pending_uploads(self.db, account_id))

    def test_failed_job_closes_prewarmed_profile(self):
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET gpm_profile_id='profile-fail' WHERE id=?",
                (account_id,))
            media_id = connection.execute(
                "SELECT media_item_id FROM upload_tasks WHERE id=?",
                (task_id,)).fetchone()["media_item_id"]
        self.db.enqueue(
            "upload", media_id, f"upload:{task_id}",
            json.dumps({"task_id": task_id}))
        job = self.db.claim("worker", ("upload",))
        UploadHandler._mark_profile_open("profile-fail")
        stops = []
        original_stop = GpmLoginClient.stop_profile
        try:
            GpmLoginClient.stop_profile = lambda client, profile_id: stops.append(profile_id)
            self.db.fail(job["id"], "boom")
            UploadHandler.close_idle_profile_for_job(
                self.db, self.settings, job)
        finally:
            GpmLoginClient.stop_profile = original_stop
            UploadHandler._mark_profile_closed("profile-fail")
        self.assertEqual(["profile-fail"], stops)
        self.assertNotIn("profile-fail", UploadHandler._open_profile_ids)

    def test_tiktok_secondary_post_confirmation_is_accepted(self):
        original_click = UploadHandler._human_click

        class FakeButton:
            def __init__(self):
                self.clicked = False

            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

            def click(self):
                self.clicked = True

        class FakePage:
            def __init__(self):
                self.button = FakeButton()

            def get_by_role(self, role, name):
                self.role = role
                self.name = name
                return self.button

        try:
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: locator.click())
            page = FakePage()
            self.assertTrue(UploadHandler._confirm_tiktok_post_if_needed(page))
        finally:
            UploadHandler._human_click = original_click
        self.assertEqual("button", page.role)
        self.assertTrue(page.name.search("Post now"))
        self.assertTrue(page.button.clicked)

    def test_tiktok_secondary_post_confirmation_uses_tux_modal_fallback(self):
        original_click = UploadHandler._human_click

        class MissingRoleButton:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                raise RuntimeError("role selector unavailable")

        class FakeLocator:
            def __init__(self):
                self.clicked = False

            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

            def click(self):
                self.clicked = True

        class FakePage:
            def __init__(self):
                self.role_button = MissingRoleButton()
                self.locator_button = FakeLocator()
                self.selectors = []

            def get_by_role(self, role, name):
                return self.role_button

            def locator(self, selector):
                self.selectors.append(selector)
                return self.locator_button

        try:
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: locator.click())
            page = FakePage()
            self.assertTrue(UploadHandler._confirm_tiktok_post_if_needed(page))
        finally:
            UploadHandler._human_click = original_click
        self.assertTrue(any(
            "Continue to post?" in selector and "Post now" in selector
            for selector in page.selectors))
        self.assertTrue(page.locator_button.clicked)

    def test_tiktok_confirm_dialog_uses_structural_fallback_for_spanish(self):
        original_click = UploadHandler._human_click
        clicked = []

        class Missing:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                raise RuntimeError("missing")

        class Primary:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                pass

            def click(self):
                clicked.append("primary")

        class Dialog:
            @property
            def first(self):
                return self

            def is_visible(self, timeout=None):
                return True

            def inner_text(self, timeout=None):
                return "Publicar ahora"

            def locator(self, selector):
                return Primary()

        class FakePage:
            def get_by_role(self, role, name):
                return Missing()

            def locator(self, selector):
                if selector == 'div.TUXModal[role="dialog"]':
                    return Dialog()
                return Missing()

        try:
            UploadHandler._human_click = staticmethod(
                lambda page, locator, timeout=10_000: locator.click())
            self.assertTrue(
                UploadHandler._confirm_tiktok_post_if_needed(FakePage(), timeout=100))
        finally:
            UploadHandler._human_click = original_click
        self.assertEqual(["primary"], clicked)

    def test_tiktok_confirm_dialog_absent_does_not_click(self):
        clicked = []

        class Missing:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                raise RuntimeError("missing")

            def is_visible(self, timeout=None):
                return False

        class FakePage:
            def get_by_role(self, role, name):
                return Missing()

            def locator(self, selector):
                return Missing()

        self.assertFalse(
            UploadHandler._confirm_tiktok_post_if_needed(FakePage(), timeout=100))
        self.assertEqual([], clicked)

    def test_tiktok_post_dialog_returns_when_no_dialog(self):
        class Missing:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                raise RuntimeError("missing")

            def is_visible(self, timeout=None):
                return False

        class FakePage:
            def get_by_role(self, role, name):
                return Missing()

            def locator(self, selector):
                return Missing()

            def wait_for_timeout(self, milliseconds):
                pass

        UploadHandler._confirm_tiktok_post_dialog(FakePage(), timeout=100)

    def test_tiktok_region_match_is_case_insensitive_and_optional(self):
        self.assertTrue(UploadHandler._region_matches("", "US"))
        self.assertTrue(UploadHandler._region_matches("us", "US"))
        self.assertFalse(UploadHandler._region_matches("MX", "US"))

    def test_tiktok_region_check_fails_closed(self):
        original = UploadHandler._detect_exit_country
        try:
            UploadHandler._detect_exit_country = staticmethod(lambda context, log=None: "")
            with self.assertRaisesRegex(ManualAction, "không xác định được quốc gia"):
                UploadHandler._check_tiktok_region(object(), "MX", delays=())
            UploadHandler._detect_exit_country = staticmethod(lambda context, log=None: "US")
            with self.assertRaisesRegex(ManualAction, "sai region"):
                UploadHandler._check_tiktok_region(object(), "MX", delays=())
            UploadHandler._check_tiktok_region(object(), "", delays=(0,))
            UploadHandler._detect_exit_country = staticmethod(lambda context, log=None: "")
            with self.assertRaisesRegex(ManualAction, "không xác định được quốc gia"):
                UploadHandler._check_tiktok_region(object(), "", delays=())
        finally:
            UploadHandler._detect_exit_country = original

    def test_region_verification_is_reused_for_open_profile(self):
        UploadHandler._mark_profile_closed("profile-region-test")
        self.assertFalse(
            UploadHandler._region_verified_recently("profile-region-test", "MX"))
        UploadHandler._mark_region_verified("profile-region-test", "MX")
        self.assertTrue(
            UploadHandler._region_verified_recently("profile-region-test", "MX"))
        self.assertFalse(
            UploadHandler._region_verified_recently("profile-region-test", "US"))
        UploadHandler._mark_profile_closed("profile-region-test")
        self.assertFalse(
            UploadHandler._region_verified_recently("profile-region-test", "MX"))

    def test_upload_passes_account_region_without_caption_duplicate_guard(self):
        self.settings.tiktok_publish_enabled = True
        with self.db.connect() as connection:
            media_id = connection.execute(
                "INSERT INTO media_items(youtube_video_id,channel_id,title) VALUES ('region00001','UCregion','Region demo')"
            ).lastrowid
            artifact_id = connection.execute(
                "INSERT INTO artifacts(media_item_id,kind,path) VALUES (?,'rendered','demo.mp4')", (media_id,)
            ).lastrowid
            account_id = connection.execute(
                "INSERT INTO tiktok_accounts(name,mode,gpm_profile_id,region) VALUES ('TikTok Region','gpm','profile-r','mx')"
            ).lastrowid
            task_id = connection.execute(
                "INSERT INTO upload_tasks(media_item_id,artifact_id,account_id,caption) VALUES (?,?,?,'Caption')",
                (media_id, artifact_id, account_id),
            ).lastrowid
        calls = []
        original_start = UploadHandler._start_gpm_profile
        original_upload = UploadHandler._playwright_upload
        try:
            UploadHandler._start_gpm_profile = lambda handler, profile_id, account_id, job_id=None: "http://127.0.0.1:45678"
            UploadHandler._playwright_upload = staticmethod(
                lambda path, caption, cdp_url, log=None, **kwargs: calls.append(kwargs))
            UploadHandler(self.db, self.settings).run(
                {"payload": f'{{"task_id": {task_id}}}'})
        finally:
            UploadHandler._start_gpm_profile = original_start
            UploadHandler._playwright_upload = original_upload
        self.assertEqual("mx", calls[0]["expected_region"])
        self.assertNotIn("check_existing", calls[0])

    def test_tiktok_set_file_uses_cdp_set_file_input_files(self):
        calls = []

        class FakeSession:
            def send(self, method, params):
                calls.append((method, params))
                if method == "Runtime.evaluate":
                    return {"result": {"objectId": "obj-1"}}
                if method == "DOM.describeNode":
                    return {"node": {"backendNodeId": 42}}
                return {}

            def detach(self):
                calls.append(("detach", None))

        class FakeContext:
            def new_cdp_session(self, page):
                return FakeSession()

        class FakePage:
            context = FakeContext()

        self.assertTrue(
            UploadHandler._set_tiktok_file_via_cdp(
                FakePage(), Path("demo.mp4")))
        self.assertIn(
            ("DOM.setFileInputFiles",
             {"files": ["demo.mp4"], "backendNodeId": 42}),
            calls)
        self.assertIn(("detach", None), calls)

    def test_tiktok_upload_can_use_select_video_button_filechooser(self):
        original = UploadHandler._find_tiktok_file_input
        original_click = UploadHandler._human_click

        class FakeButton:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

            def click(self):
                self.clicked = True

        class FakeChooser:
            def __init__(self):
                self.path = None

            def set_files(self, path):
                self.path = path

        class FakeChooserContext:
            def __init__(self, chooser):
                self.value = chooser

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class FakePage:
            def __init__(self):
                self.button = FakeButton()
                self.chooser = FakeChooser()
                self.selectors = []

            def locator(self, selector):
                self.selectors.append(selector)
                return self.button

            def expect_file_chooser(self, **kwargs):
                self.chooser_kwargs = kwargs
                return FakeChooserContext(self.chooser)

        try:
            UploadHandler._find_tiktok_file_input = staticmethod(lambda page, timeout=45_000: (_ for _ in ()).throw(RuntimeError("no input yet")))
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: locator.click())
            page = FakePage()
            UploadHandler._select_tiktok_upload_file(page, Path("demo.mp4"), timeout=45_000)
        finally:
            UploadHandler._find_tiktok_file_input = original
            UploadHandler._human_click = original_click
        self.assertEqual('button[aria-label="Select video"]', page.selectors[0])
        self.assertTrue(page.button.clicked)
        self.assertEqual("demo.mp4", page.chooser.path)

    def test_human_click_moves_mouse_to_dom_element_center(self):
        class FakeLocator:
            def __init__(self):
                self.clicked = False

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

            def scroll_into_view_if_needed(self, **kwargs):
                self.scrolled = True

            def bounding_box(self, **kwargs):
                return {"x": 10, "y": 20, "width": 100, "height": 50}

            def click(self):
                self.clicked = True

        class FakeMouse:
            def __init__(self):
                self.moves = []
                self.clicks = []

            def move(self, x, y, steps=1):
                self.moves.append((x, y, steps))

            def click(self, x, y):
                self.clicks.append((x, y))

        class FakePage:
            def __init__(self):
                self.mouse = FakeMouse()

            def wait_for_timeout(self, timeout):
                self.timeout = timeout

        page = FakePage()
        locator = FakeLocator()
        UploadHandler._human_click(page, locator)
        self.assertEqual([(60.0, 45.0, 8)], page.mouse.moves)
        self.assertEqual([(60.0, 45.0)], page.mouse.clicks)
        self.assertFalse(locator.clicked)

    def test_tiktok_wait_video_ready_accepts_check_circle_then_post_button(self):
        class FakePost:
            def __init__(self):
                self.calls = 0

            def wait_for(self, **kwargs):
                self.calls += 1
                if self.calls < 2:
                    raise RuntimeError("post not ready yet")

            def is_enabled(self, **kwargs):
                return True

            def get_attribute(self, name, **kwargs):
                if name in {"aria-disabled", "data-disabled", "data-loading"}:
                    return "false"
                return None

        class FakeIcon:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakePage:
            def __init__(self):
                self.icon = FakeIcon()
                self.selectors = []

            def locator(self, selector):
                self.selectors.append(selector)
                if selector == '[data-testid="CheckCircleFill"]':
                    return self.icon
                raise RuntimeError("not visible")

            def wait_for_timeout(self, timeout):
                self.timeout = timeout

        logs = []
        page = FakePage()
        post = FakePost()
        self.assertTrue(UploadHandler._wait_for_tiktok_video_ready(page, post, timeout=2_000, log=logs.append))
        self.assertEqual('[data-testid="CheckCircleFill"]', page.selectors[0])
        self.assertIn("TikTok: video đã xử lý xong (CheckCircleFill), đang chờ nút Post sẵn sàng", logs)
        self.assertIn("TikTok: video đã xử lý xong và nút Post đã sẵn sàng", logs)

    def test_tiktok_wait_video_ready_detects_browser_out_of_memory(self):
        class FakePost:
            def wait_for(self, **kwargs):
                raise RuntimeError("post not ready")

        class FakeBody:
            def inner_text(self, **kwargs):
                return "Aw, Snap! Something went wrong while displaying this webpage. Out of memory."

        class FakePage:
            url = "https://www.tiktok.com/tiktokstudio/upload"

            def locator(self, selector):
                return FakeBody()

        with self.assertRaises(TikTokBrowserOutOfMemory):
            UploadHandler._wait_for_tiktok_video_ready(FakePage(), FakePost(), timeout=1_000)

    def test_tiktok_crash_monitor_marks_page_crash(self):
        callbacks = {}

        class FakePage:
            def on(self, event, callback):
                callbacks[event] = callback

        logs = []
        state = UploadHandler._attach_tiktok_crash_monitor(FakePage(), log=logs.append)
        callbacks["crash"]()
        self.assertTrue(state["crashed"])
        self.assertTrue(UploadHandler._page_has_tiktok_browser_oom(FakePage(), state))
        self.assertIn("TikTok: Chrome báo page crash, app sẽ reload tab upload", logs)

    def test_tiktok_post_button_prefers_data_e2e_selector(self):
        class FakeButton:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakePage:
            def __init__(self):
                self.button = FakeButton()
                self.selectors = []

            def locator(self, selector):
                self.selectors.append(selector)
                return self.button

        page = FakePage()
        self.assertIs(page.button, UploadHandler._find_tiktok_post_button(page))
        self.assertEqual('button[data-e2e="post_video_button"][data-disabled="false"]', page.selectors[0])

    def test_tiktok_upload_closes_only_stale_upload_pages(self):
        class FakePage:
            def __init__(self, url):
                self.url = url
                self.closed = False
                self.blank = False

            def goto(self, url, **kwargs):
                self.blank = url == "about:blank"

            def close(self):
                self.closed = True

            def is_closed(self):
                return self.closed

        class FakeContext:
            def __init__(self):
                self.pages = [
                    FakePage("https://www.tiktok.com/tiktokstudio/upload"),
                    FakePage("https://www.tiktok.com/@demo"),
                    FakePage("https://www.tiktok.com/upload"),
                ]

        logs = []
        context = FakeContext()
        self.assertEqual(2, UploadHandler._close_stale_tiktok_upload_pages(context, log=logs.append))
        self.assertTrue(context.pages[0].closed)
        self.assertTrue(context.pages[0].blank)
        self.assertFalse(context.pages[1].closed)
        self.assertTrue(context.pages[2].closed)
        self.assertIn("TikTok: đã dọn 2 tab upload cũ để tránh lỗi out of memory", logs)

    def test_tiktok_oom_retry_closes_all_tiktok_tabs(self):
        class FakePage:
            def __init__(self, url):
                self.url = url
                self.closed = False

            def goto(self, url, **kwargs):
                pass

            def close(self):
                self.closed = True

            def is_closed(self):
                return self.closed

        class FakeContext:
            def __init__(self):
                self.pages = [
                    FakePage("https://www.tiktok.com/@demo"),
                    FakePage("https://www.tiktok.com/tiktokstudio/upload"),
                    FakePage("https://www.google.com/"),
                ]

        logs = []
        context = FakeContext()
        self.assertEqual(2, UploadHandler._close_all_tiktok_pages(
            context, log=logs.append))
        self.assertTrue(context.pages[0].closed)
        self.assertTrue(context.pages[1].closed)
        self.assertFalse(context.pages[2].closed)
        self.assertIn("TikTok: đã đóng 2 tab TikTok để giải phóng bộ nhớ", logs)

    def test_force_close_profile_ignores_pending_uploads(self):
        task_id, account_id = self._insert_upload_task()
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE tiktok_accounts SET gpm_profile_id='profile-force' WHERE id=?",
                (account_id,))
            media_id = connection.execute(
                "SELECT media_item_id FROM upload_tasks WHERE id=?",
                (task_id,)).fetchone()["media_item_id"]
        self.db.enqueue(
            "upload", media_id, f"upload:{task_id}",
            json.dumps({"task_id": task_id}))
        self.assertTrue(
            UploadHandler._account_has_pending_uploads(self.db, account_id))
        UploadHandler._mark_profile_open("profile-force")
        stops = []
        original_stop = GpmLoginClient.stop_profile
        try:
            GpmLoginClient.stop_profile = lambda client, profile_id: stops.append(profile_id)
            UploadHandler._stop_profile_if_idle(
                self.db, self.settings, "profile-force", account_id,
                force=True)
        finally:
            GpmLoginClient.stop_profile = original_stop
            UploadHandler._mark_profile_closed("profile-force")
        self.assertEqual(["profile-force"], stops)

    def test_tiktok_upload_page_waits_for_document_and_form(self):
        class FakeLocator:
            def __init__(self, page):
                self.page = page

            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                if self.page.state != "complete":
                    raise RuntimeError("not ready")
                self.page.form_waited = True

        class FakePage:
            def __init__(self):
                self.state = "loading"
                self.form_waited = False

            def evaluate(self, script):
                self.state = "complete"
                return self.state

            def locator(self, selector):
                return FakeLocator(self)

            def wait_for_timeout(self, milliseconds):
                pass

        logs = []
        page = FakePage()
        UploadHandler._wait_for_tiktok_upload_page_ready(
            page, timeout=5_000, log=logs.append)
        self.assertTrue(page.form_waited)
        self.assertTrue(any(
            "đã thấy nút chọn video sẵn sàng" in item for item in logs))

    def test_tiktok_caption_clicks_only_the_matching_hashtag_popup(self):
        original_click = UploadHandler._human_click

        class FakeKeyboard:
            def __init__(self, editor):
                self.editor = editor
                self.inserted = []

            def insert_text(self, text):
                self.inserted.append(text)
                self.editor.text += text

        class FakeEditor:
            def __init__(self):
                self.text = "old caption"
                self.pressed = []

            def press(self, key):
                self.pressed.append(key)
                if key == "Backspace":
                    self.text = ""
                elif key == "Enter":
                    self.text += "\n"

            def inner_text(self, timeout=None):
                return self.text

        class Option:
            def __init__(self, text):
                self.text = text

            def inner_text(self, timeout=None):
                return self.text

        class Options:
            def __init__(self):
                self.items = [
                    Option("#tiktok 12.3M"),
                    Option("#tik 450K"),
                    Option("#viral 9.1M"),
                ]

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class FakePage:
            def __init__(self, editor):
                self.keyboard = FakeKeyboard(editor)

            def locator(self, selector):
                return Options()

        clicks = []
        try:
            UploadHandler._human_click = staticmethod(
                lambda page, locator, timeout=10_000: clicks.append(locator.text))
            editor = FakeEditor()
            page = FakePage(editor)
            logs = []
            UploadHandler._fill_tiktok_caption(
                page, editor, "Tiêu đề video\n#tik #viral", log=logs.append)
        finally:
            UploadHandler._human_click = original_click
        self.assertEqual(["Control+A", "Backspace"], editor.pressed[:2])
        self.assertEqual(1, editor.pressed.count("Backspace"))
        self.assertIn("Enter", editor.pressed)
        self.assertIn("Escape", editor.pressed)
        self.assertEqual(
            ["Tiêu đề video", "#tik", " ", "#viral"], page.keyboard.inserted)
        self.assertEqual(["#tik 450K", "#viral 9.1M"], clicks)
        self.assertIn("TikTok: đã nhập caption và hashtag (2/2 hashtag)", logs)

    def test_tiktok_hashtag_retry_letter_opens_suggestion_popup(self):
        original_click = UploadHandler._human_click
        original_select = UploadHandler._select_hashtag_suggestion

        class FakeKeyboard:
            def __init__(self, editor):
                self.editor = editor
                self.inserted = []

            def insert_text(self, text):
                self.inserted.append(text)
                self.editor.text += text

        class FakeEditor:
            def __init__(self):
                self.text = ""

            def press(self, key):
                if key == "Backspace":
                    self.text = ""

            def inner_text(self, timeout=None):
                return self.text

        class Option:
            def __init__(self, text):
                self.text = text

            def inner_text(self, timeout=None):
                return self.text

        class Options:
            def __init__(self, items):
                self.items = items

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class FakePage:
            def __init__(self, editor):
                self.editor = editor
                self.keyboard = FakeKeyboard(editor)

            def locator(self, selector):
                # TikTok only offers the exact tag after the retry letter;
                # the first lookup has a longer variant only.
                if self.editor.text.endswith("s"):
                    return Options([Option("#DéveloppementPersonnel 1.2M")])
                return Options([Option("#DéveloppementPersonnels 5K")])

            def wait_for_timeout(self, milliseconds):
                pass

        clicks = []

        def fake_click(page, locator, timeout=10_000):
            clicks.append(locator.text)
            page.editor.text = page.editor.text[:-1]

        try:
            UploadHandler._human_click = staticmethod(fake_click)
            UploadHandler._select_hashtag_suggestion = staticmethod(
                lambda page, tag, timeout=5_000: original_select(
                    page, tag, timeout=10))
            editor = FakeEditor()
            page = FakePage(editor)
            logs = []
            UploadHandler._fill_tiktok_caption(
                page, editor, "#DéveloppementPersonnel", log=logs.append)
        finally:
            UploadHandler._human_click = original_click
            UploadHandler._select_hashtag_suggestion = original_select
        self.assertEqual(
            ["#DéveloppementPersonnel", "s"], page.keyboard.inserted)
        self.assertEqual(["#DéveloppementPersonnel 1.2M"], clicks)
        self.assertEqual("#DéveloppementPersonnel", editor.text)
        self.assertIn("TikTok: đã nhập caption và hashtag (1/1 hashtag)", logs)
        self.assertFalse(any(
            "không khớp nội dung cần đăng" in item for item in logs))

    def test_tiktok_content_page_waits_for_load_event(self):
        class FakePage:
            url = "https://www.tiktok.com/tiktokstudio/content"

            def __init__(self):
                self.calls = 0

            def evaluate(self, script):
                self.calls += 1
                return "complete" if self.calls >= 3 else "loading"

            def wait_for_timeout(self, milliseconds):
                pass

        page = FakePage()
        UploadHandler._wait_for_tiktok_content_ready(page, timeout=5_000)
        self.assertEqual(3, page.calls)

        class StuckPage(FakePage):
            def evaluate(self, script):
                return "loading"

        with self.assertRaisesRegex(RuntimeError, "chưa tải xong"):
            UploadHandler._wait_for_tiktok_content_ready(
                StuckPage(), timeout=1)

    def test_tiktok_post_redirect_keeps_content_tab(self):
        class FakePage:
            def __init__(self):
                self.url = ("https://www.tiktok.com/tiktokstudio/upload"
                            "?from=creator_center&tab=video")
                self.waits = 0

            def wait_for_timeout(self, milliseconds):
                self.waits += 1
                if self.waits >= 3:
                    self.url = "https://www.tiktok.com/tiktokstudio/content"

            def is_closed(self):
                return False

        logs = []
        page = FakePage()
        self.assertTrue(
            UploadHandler._wait_for_tiktok_post_redirect(
                page, timeout=5_000, log=logs.append))
        self.assertEqual(3, page.waits)
        self.assertIn(
            "TikTok: tab đã về trang nội dung sau khi đăng, "
            "giữ tab cho phần tiếp theo", logs)

        class StuckPage(FakePage):
            def wait_for_timeout(self, milliseconds):
                self.waits += 1

        self.assertFalse(
            UploadHandler._wait_for_tiktok_post_redirect(
                StuckPage(), timeout=1))
        crashed = FakePage()
        self.assertFalse(
            UploadHandler._wait_for_tiktok_post_redirect(
                crashed, timeout=5_000, crash_state={"crashed": True}))
        self.assertEqual(0, crashed.waits)

    def test_tiktok_caption_mismatch_logs_warning_and_still_posts(self):
        class FakeKeyboard:
            def insert_text(self, text):
                pass

        class FakeEditor:
            def press(self, key):
                pass

            def type(self, text, delay=0):
                pass

            def evaluate(self, script):
                pass

            def inner_text(self, timeout=None):
                return "r cada MICROSEGUNDO? (2) ¿Y SI ganaras"

        class EmptyOptions:
            def count(self):
                return 0

        class FakePage:
            keyboard = FakeKeyboard()

            def locator(self, selector):
                return EmptyOptions()

            def wait_for_timeout(self, milliseconds):
                pass

        original_settle = UploadHandler.TIKTOK_CAPTION_SETTLE_SECONDS
        original_verify = UploadHandler.TIKTOK_CAPTION_VERIFY_SECONDS
        UploadHandler.TIKTOK_CAPTION_SETTLE_SECONDS = 0.001
        UploadHandler.TIKTOK_CAPTION_VERIFY_SECONDS = 0
        logs = []
        try:
            UploadHandler._fill_tiktok_caption(
                FakePage(), FakeEditor(), "Tiêu đề video\n#tik #viral",
                log=logs.append)
        finally:
            UploadHandler.TIKTOK_CAPTION_SETTLE_SECONDS = original_settle
            UploadHandler.TIKTOK_CAPTION_VERIFY_SECONDS = original_verify
        self.assertTrue(any(
            "caption sau khi nhập không khớp nội dung cần đăng" in item
            for item in logs))
        self.assertTrue(any("Vẫn đăng video" in item for item in logs))

    def test_tiktok_caption_verify_retries_until_editor_settles(self):
        class Editor:
            def __init__(self):
                self.calls = 0

            def inner_text(self, timeout=None):
                self.calls += 1
                return (
                    "Tiêu đề video\n#tik #viral"
                    if self.calls >= 2 else "Tiêu đề video")

        self.assertTrue(UploadHandler._verify_tiktok_caption(
            Editor(), "Tiêu đề video\n#tik #viral"))

    def test_tiktok_upload_prefers_hidden_video_file_input(self):
        class FakeInput:
            def __init__(self):
                self.path = None

            def set_input_files(self, path):
                self.path = path

        class FakeEditor:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakePage:
            def __init__(self):
                self.input = FakeInput()
                self.editor = FakeEditor()
                self.button_requested = False

            def locator(self, selector):
                if "contenteditable" in selector:
                    return self.editor
                self.button_requested = True
                raise RuntimeError("button fallback should not be used")

        original = UploadHandler._find_tiktok_file_input
        try:
            UploadHandler._find_tiktok_file_input = staticmethod(lambda page, timeout=45_000: page.input)
            page = FakePage()
            logs = []
            UploadHandler._select_tiktok_upload_file(page, Path("hidden.mp4"), timeout=45_000, log=logs.append)
        finally:
            UploadHandler._find_tiktok_file_input = original
        self.assertEqual("hidden.mp4", page.input.path)
        self.assertFalse(page.button_requested)
        self.assertIn("TikTok: đã tìm thấy input[type=file]", logs)
        self.assertTrue(any(
            item.startswith("TikTok: đã set file hidden.mp4")
            for item in logs))
        self.assertIn("TikTok: file đã được gửi vào TikTok, tiếp tục chờ ô caption để nhập song song lúc video xử lý", logs)

    def test_tiktok_upload_reports_file_input_set_failure(self):
        class FakeInput:
            def set_input_files(self, path):
                raise RuntimeError("browser target crashed")

        original = UploadHandler._find_tiktok_file_input
        try:
            UploadHandler._find_tiktok_file_input = staticmethod(lambda page, timeout=45_000: FakeInput())
            logs = []
            with self.assertRaisesRegex(RuntimeError, r"set file thất bại|set file tháº¥t báº¡i"):
                UploadHandler._select_tiktok_upload_file(object(), Path("hidden.mp4"), timeout=45_000, log=logs.append)
        finally:
            UploadHandler._find_tiktok_file_input = original
        self.assertIn("TikTok: đã tìm thấy input[type=file]", logs)
        self.assertTrue(any("TikTok: đang set file" in item for item in logs))

    def test_tiktok_upload_waits_for_caption_form_after_hidden_file_input(self):
        class FakeInput:
            def __init__(self):
                self.path = None

            def set_input_files(self, path):
                self.path = path

        class FakeEditor:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakePage:
            def __init__(self):
                self.input = FakeInput()
                self.editor = FakeEditor()
                self.selectors = []

            def locator(self, selector):
                self.selectors.append(selector)
                if "contenteditable" in selector:
                    return self.editor
                raise RuntimeError("unexpected selector")

        original = UploadHandler._find_tiktok_file_input
        try:
            UploadHandler._find_tiktok_file_input = staticmethod(lambda page, timeout=45_000: page.input)
            page = FakePage()
            UploadHandler._select_tiktok_upload_file(page, Path("hidden.mp4"), timeout=45_000)
        finally:
            UploadHandler._find_tiktok_file_input = original
        self.assertEqual("hidden.mp4", page.input.path)
        self.assertEqual("hidden.mp4", page.input.path)

    def test_tiktok_file_select_fallback_accepts_already_visible_caption_form(self):
        original_input = UploadHandler._find_tiktok_file_input
        original_click = UploadHandler._human_click

        class FakeButton:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakeEditor:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

        class FakePage:
            def __init__(self):
                self.button = FakeButton()
                self.editor = FakeEditor()

            def locator(self, selector):
                if "contenteditable" in selector:
                    return self.editor
                return self.button

            def expect_file_chooser(self, **kwargs):
                raise RuntimeError("file chooser closed after file was already accepted")

        try:
            UploadHandler._find_tiktok_file_input = staticmethod(lambda page, timeout=45_000: (_ for _ in ()).throw(RuntimeError("no input")))
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: None)
            UploadHandler._select_tiktok_upload_file(FakePage(), Path("accepted.mp4"), timeout=45_000)
        finally:
            UploadHandler._find_tiktok_file_input = original_input
            UploadHandler._human_click = original_click


class ChannelSortTests(unittest.TestCase):
    def test_sort_channel_rows_by_display_text(self):
        rows = [
            {"channel_id": "c10", "title": "Kênh 10", "source_url": "",
             "active": 1, "account_name": None},
            {"channel_id": "c2", "title": "Kênh 2", "source_url": "",
             "active": 0, "account_name": "Beta"},
            {"channel_id": "c1", "title": "alpha", "source_url": "",
             "active": 1, "account_name": "Alpha"},
        ]
        self.assertEqual(
            [row["title"] for row in sort_channel_rows(rows, 0, False)],
            ["alpha", "Kênh 2", "Kênh 10"])
        self.assertEqual(
            [row["title"] for row in sort_channel_rows(rows, 0, True)],
            ["Kênh 10", "Kênh 2", "alpha"])
        self.assertEqual(
            [row["channel_id"] for row in sort_channel_rows(rows, 2, False)],
            ["c1", "c2", "c10"])


class ChannelWidthTests(unittest.TestCase):
    def test_column_widths_from_setting(self):
        self.assertEqual(
            column_widths_from_setting([10, 20, 30, 40, 50, 60]),
            [10, 20, 30, 40, 50, 60])
        self.assertEqual(
            column_widths_from_setting([]), list(DEFAULT_COLUMN_WIDTHS))
        self.assertEqual(
            column_widths_from_setting([1, 2]), list(DEFAULT_COLUMN_WIDTHS))
        self.assertEqual(
            column_widths_from_setting("bad"), list(DEFAULT_COLUMN_WIDTHS))


class BinaryUpdaterTests(unittest.TestCase):
    def setUp(self):
        logging.shutdown()
        for handler in logging.getLogger().handlers[:]:
            logging.getLogger().removeHandler(handler)
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.settings = Settings(
            data_dir=str(self.data_dir),
            download_dir=str(self.data_dir / "downloads"),
            output_dir=str(self.data_dir / "output"),
        )

    def tearDown(self):
        logging.shutdown()
        for handler in logging.getLogger().handlers[:]:
            logging.getLogger().removeHandler(handler)
        self.temp.cleanup()

    @staticmethod
    def _release(data, tag="2026.11.23", asset="yt-dlp.exe",
                 repo="yt-dlp/yt-dlp", sums=None, digest=True,
                 checksum_name="SHA2-256SUMS"):
        url = f"https://github.com/{repo}/releases/download/{tag}/{asset}"
        assets = [{
            "name": asset,
            "browser_download_url": url,
            "digest": (
                "sha256:" + hashlib.sha256(data).hexdigest()
                if digest else ""),
        }]
        files = {url: data}
        if sums is not None:
            sums_url = (
                f"https://github.com/{repo}/releases/download/{tag}/"
                f"{checksum_name}")
            assets.append({
                "name": checksum_name,
                "browser_download_url": sums_url,
            })
            files[sums_url] = (
                sums.encode("utf-8") if isinstance(sums, str) else sums)
        return {"tag_name": tag, "assets": assets}, files

    class FakeHttp:
        def __init__(self, release, files, fail=False):
            self.release = release
            self.files = files
            self.fail = fail
            self.downloads = []

        def get_json(self, url):
            if self.fail:
                raise OSError("offline")
            return self.release

        def get_bytes(self, url):
            self.downloads.append(url)
            return self.files[url]

    def test_binary_updater_rejects_bad_sha_and_keeps_old(self):
        data = b"new-binary"
        release, files = self._release(
            data, sums="0" * 64 + "  yt-dlp.exe\n")
        destination = self.data_dir / "bin" / "yt-dlp.exe"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files),
            verify=lambda path: "2026.11.23")
        with self.assertRaisesRegex(UpdateError, "SHA-256"):
            updater.update(YT_DLP)
        self.assertEqual(b"old", destination.read_bytes())
        self.assertFalse((destination.parent / "yt-dlp.exe.tmp").exists())

    def test_binary_updater_network_error_keeps_old(self):
        release, files = self._release(b"new-binary")
        destination = self.data_dir / "bin" / "yt-dlp.exe"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files, fail=True))
        with self.assertRaises(OSError):
            updater.update(YT_DLP)
        self.assertEqual(b"old", destination.read_bytes())

    def test_binary_updater_replaces_atomically_and_records_state(self):
        data = b"new-binary"
        release, files = self._release(
            data, sums=hashlib.sha256(data).hexdigest() + "  yt-dlp.exe\n")
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files),
            verify=lambda path: "2026.11.23")
        message = updater.update(YT_DLP)
        destination = self.data_dir / "bin" / "yt-dlp.exe"
        self.assertIn("2026.11.23", message)
        self.assertEqual(data, destination.read_bytes())
        state = json.loads(
            (self.data_dir / "bin" / "binaries.json").read_text("utf-8"))
        self.assertEqual("2026.11.23", state["targets"]["yt-dlp"]["tag"])
        self.assertFalse((destination.parent / "yt-dlp.exe.tmp").exists())
        self.assertFalse((destination.parent / "yt-dlp.exe.bak").exists())

    def test_binary_updater_skips_update_while_job_running(self):
        data = b"new-binary"
        release, files = self._release(
            data, sums=hashlib.sha256(data).hexdigest() + "  yt-dlp.exe\n")
        http = self.FakeHttp(release, files)
        destination = self.data_dir / "bin" / "yt-dlp.exe"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"old")
        updater = BinaryUpdater(
            self.data_dir, http=http, verify=lambda path: "2026.11.23")
        with self.assertRaises(UpdateDeferred):
            updater.update(YT_DLP, can_update=lambda: False)
        self.assertEqual([], http.downloads)
        self.assertEqual(b"old", destination.read_bytes())

    def test_binary_updater_uses_github_digest_for_cloudflared(self):
        data = b"cloudflared"
        release, files = self._release(
            data, asset="cloudflared-windows-amd64.exe",
            repo="cloudflare/cloudflared", sums=None)
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files),
            verify=lambda path: "cloudflared version 2026.11.2")
        updater.update(CLOUDFLARED)
        destination = self.data_dir / "bin" / "cloudflared.exe"
        self.assertEqual(data, destination.read_bytes())

    def test_ensure_cloudflared_uses_direct_latest_download(self):
        data = b"x" * 1_000_001
        url = (
            "https://github.com/cloudflare/cloudflared/releases/latest/"
            "download/cloudflared-windows-amd64.exe")
        updater = BinaryUpdater(
            self.data_dir,
            http=self.FakeHttp({}, {url: data}),
            verify=lambda path: "cloudflared version 2026.11.2",
            verify_signature=lambda path: None,
        )
        destination = updater.ensure(CLOUDFLARED)
        self.assertEqual(data, destination.read_bytes())
        state = json.loads(
            (self.data_dir / "bin" / "binaries.json").read_text("utf-8"))
        self.assertEqual("2026.11.2", state["targets"]["cloudflared"]["tag"])

    def test_binary_updater_does_not_downgrade(self):
        first = b"newer"
        release, files = self._release(
            first, tag="2027.01.01",
            sums=hashlib.sha256(first).hexdigest() + "  yt-dlp.exe\n")
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files),
            verify=lambda path: "2027.01.01")
        updater.update(YT_DLP)
        older = b"older"
        release, files = self._release(
            older, tag="2026.11.23",
            sums=hashlib.sha256(older).hexdigest() + "  yt-dlp.exe\n")
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp(release, files),
            verify=lambda path: "2026.11.23")
        message = updater.update(YT_DLP)
        self.assertIn("bỏ qua", message)
        self.assertEqual(first, (self.data_dir / "bin" / "yt-dlp.exe").read_bytes())

    def test_binary_updater_daily_check(self):
        updater = BinaryUpdater(
            self.data_dir, http=self.FakeHttp({}, {}), today=lambda: "2026-11-28")
        self.assertTrue(updater.should_check_today())
        updater.mark_checked()
        self.assertFalse(updater.should_check_today())

    def test_binary_updater_available_version_without_download(self):
        data = b"binary"
        release, files = self._release(data)
        http = self.FakeHttp(release, files)
        updater = BinaryUpdater(self.data_dir, http=http)
        self.assertEqual("2026.11.23", updater.available_version(YT_DLP))
        self.assertEqual([], http.downloads)
        destination = self.data_dir / "bin" / "yt-dlp.exe"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(data)
        updater.mark_checked()
        state = json.loads(
            (self.data_dir / "bin" / "binaries.json").read_text("utf-8"))
        state.setdefault("targets", {})["yt-dlp"] = {"tag": "2026.11.23"}
        (self.data_dir / "bin" / "binaries.json").write_text(
            json.dumps(state), encoding="utf-8")
        self.assertIsNone(updater.available_version(YT_DLP))

    def test_binary_updater_version_info_reports_installed_and_latest(self):
        data = b"binary"
        release, files = self._release(data)
        http = self.FakeHttp(release, files)
        updater = BinaryUpdater(
            self.data_dir, http=http, verify=lambda path: "2026.11.23")
        info = updater.version_info(YT_DLP)
        self.assertEqual("", info["installed"])
        self.assertEqual("2026.11.23", info["latest"])
        self.assertTrue(info["update_available"])
        self.assertEqual([], http.downloads)
        updater.update(YT_DLP)
        info = updater.version_info(YT_DLP)
        self.assertEqual("2026.11.23", info["installed"])
        self.assertFalse(info["update_available"])

    def test_application_update_modes_are_per_binary(self):
        app = Application(self.settings)
        app.settings.ytdlp_update_mode = "auto"
        app.settings.cloudflared_update_mode = "check"
        try:
            targets = app._update_targets()
        finally:
            app.shutdown()
        self.assertEqual(["yt-dlp", "cloudflared"],
                         [target.name for target in targets])
        self.assertEqual("auto", app._update_mode(YT_DLP))
        self.assertEqual("check", app._update_mode(CLOUDFLARED))

    def test_application_manual_version_check_queues_update(self):
        app = Application(self.settings)
        calls = []
        data_dir = self.data_dir

        class FakeUpdater:
            def version_info(self, target):
                calls.append(("version_info", target.name))
                return {
                    "installed": "2026.11.22",
                    "latest": "2026.11.23",
                    "update_available": True,
                }

            def binary_path(self, target):
                return data_dir / "bin" / target.filename

            def update(self, target, can_update=None):
                raise AssertionError("manual check must not install")

        app.updater = FakeUpdater()
        try:
            results = app.check_binary_versions_now()
        finally:
            app.shutdown()
        self.assertEqual("2026.11.23", results[0]["latest"])
        self.assertTrue(results[0]["update_available"])
        self.assertEqual(["yt-dlp 2026.11.23"],
                         app.pending_binary_update_labels())
        self.assertEqual([("version_info", "yt-dlp")], calls)

    def test_application_check_mode_notifies_and_installs_on_request(self):
        app = Application(self.settings)
        app.settings.ytdlp_update_mode = "check"
        calls = []

        class FakeUpdater:
            def should_check_today(self):
                calls.append("should_check")
                return True

            def mark_checked(self):
                calls.append("marked")

            def available_version(self, target):
                calls.append(("check", target.name))
                return "2026.11.23"

            def update(self, target, can_update=None):
                calls.append(("update", target.name))
                return f"{target.name}: đã cập nhật 2026.11.23"

        app.updater = FakeUpdater()
        try:
            app._prepare_binaries_before_start()
            self.assertEqual(["yt-dlp 2026.11.23"],
                             app.pending_binary_update_labels())
            self.assertNotIn(("update", "yt-dlp"), calls)
            ok, message = app.install_pending_binary_updates()
        finally:
            app.shutdown()
        self.assertTrue(ok)
        self.assertIn(("update", "yt-dlp"), calls)
        self.assertIn("đã cập nhật", message)
        self.assertEqual([], app.pending_binary_update_labels())

    def test_parse_sha256sums(self):
        digest = "a" * 64
        self.assertEqual(
            digest,
            parse_sha256sums(f"{digest} *yt-dlp.exe\n", "yt-dlp.exe"))
        self.assertEqual("", parse_sha256sums("bad line", "yt-dlp.exe"))

    def test_download_handler_prefers_managed_ytdlp_binary(self):
        binary = self.data_dir / "bin" / "yt-dlp.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"binary")
        self.assertEqual(str(binary), DownloadHandler.yt_dlp_binary(self.settings))

    def test_gpm_profiles_cache_keeps_last_loaded_list(self):
        self.assertEqual([], services.load_gpm_profiles_cache(self.settings))
        profiles = [
            {"id": "profile-1", "name": "Main", "raw_proxy": "1.2.3.4:80"},
            "not-a-dict",
        ]
        services.save_gpm_profiles_cache(self.settings, profiles)
        self.assertEqual(
            [{"id": "profile-1", "name": "Main", "raw_proxy": "1.2.3.4:80"}],
            services.load_gpm_profiles_cache(self.settings))

    def test_quick_tunnel_domain_overrides_public_domain(self):
        self.settings.public_domain = "https://fixed.example.com"
        self.assertEqual(
            "https://fixed.example.com", self.settings.websub_public_domain)
        self.settings.cloudflare_quick_tunnel = True
        self.assertEqual("", self.settings.websub_public_domain)
        self.settings.quick_tunnel_url = "https://demo.trycloudflare.com/"
        self.assertEqual(
            "https://demo.trycloudflare.com",
            self.settings.websub_public_domain)

    def test_quick_tunnel_rate_limit_fails_fast_with_clear_error(self):
        class FakeProcess:
            returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir))

        def fake_launch(can_update=None):
            tunnel.process = FakeProcess()
            tunnel._lines.append(
                "ERR quick tunnel provisioning failed with status 429: "
                "[10000] Tunnelstore request failed")

        tunnel._launch = fake_launch
        started = time.monotonic()
        with self.assertRaises(RuntimeError) as caught:
            tunnel.start()
        self.assertIn("429", str(caught.exception))
        self.assertLess(time.monotonic() - started, 5)

    def test_quick_tunnel_url_parser_and_binary_path(self):
        line = "INF |  https://demo-words.trycloudflare.com  |"
        self.assertEqual(
            "https://demo-words.trycloudflare.com",
            QUICK_TUNNEL_URL.search(line).group(0))
        binary = self.data_dir / "bin" / "cloudflared.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"binary")
        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir))
        self.assertEqual(binary, tunnel.binary_path())

    def test_quick_tunnel_health_check_reads_health_endpoint(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/health"
        try:
            self.assertTrue(CloudflareQuickTunnel._health_ok(url, 2))
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(CloudflareQuickTunnel._health_ok(url, 0.5))

    def test_quick_tunnel_health_and_restart_backoff_schedule(self):
        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir))
        self.assertEqual(
            [300.0, 600.0, 1200.0, 1200.0],
            [tunnel._health_delay(index) for index in range(4)])
        steps = []
        backoff = tunnel.restart_backoff
        for _ in range(5):
            steps.append(backoff)
            backoff = tunnel._next_backoff(backoff)
        self.assertEqual([30, 60, 120, 150, 150], steps)

    def test_quick_tunnel_start_requires_stable_health(self):
        class FakeProcess:
            returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir))
        tunnel.stability_timeout = 0.05

        def fake_launch(can_update=None):
            self.settings.quick_tunnel_url = (
                "https://unstable.trycloudflare.com")
            tunnel.process = FakeProcess()
            tunnel._url_ready.set()

        tunnel._launch = fake_launch
        with mock.patch.object(
                CloudflareQuickTunnel, "_health_ok", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "chưa ổn định"):
                tunnel.start()
        self.assertFalse(tunnel.running)

    def test_quick_tunnel_start_health_checks_follow_schedule(self):
        class FakeProcess:
            def poll(self):
                return None

        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir))
        tunnel.start_health_checks = (0.01, 0.02, 0.03)
        tunnel.stability_timeout = 0.04
        tunnel.process = FakeProcess()
        self.settings.quick_tunnel_url = "https://schedule.trycloudflare.com"
        results = iter([False, False, True])
        calls = []

        def fake_health(_url, _timeout):
            calls.append(1)
            return next(results)

        with mock.patch.object(
                CloudflareQuickTunnel, "_health_ok", side_effect=fake_health):
            self.assertTrue(tunnel.wait_until_stable())
        self.assertEqual(3, len(calls))

    def test_quick_tunnel_monitor_recreates_tunnel_on_health_failure(self):
        recovered = threading.Event()
        recovered_url = {}

        def on_recovered():
            recovered_url["url"] = self.settings.quick_tunnel_url
            recovered.set()

        urls = iter([
            "https://first.trycloudflare.com",
            "https://second.trycloudflare.com",
        ])

        class FakeProcess:
            returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        tunnel = CloudflareQuickTunnel(
            self.settings, BinaryUpdater(self.data_dir),
            on_recovered=on_recovered)
        tunnel.health_intervals = (0.02,)
        tunnel.health_failures_before_restart = 1
        tunnel.restart_backoff = 0.02
        tunnel.restart_backoff_max = 0.04
        tunnel.health_timeout = 0.05
        tunnel.stability_timeout = 0

        def fake_launch(can_update=None):
            self.settings.quick_tunnel_url = next(
                urls, "https://second.trycloudflare.com")
            tunnel.process = FakeProcess()
            tunnel._url_ready.set()

        tunnel._launch = fake_launch
        with mock.patch.object(
                CloudflareQuickTunnel, "_health_ok", return_value=False):
            self.assertEqual(
                "https://first.trycloudflare.com", tunnel.start())
            deadline = time.time() + 5
            while time.time() < deadline and not recovered.is_set():
                time.sleep(0.02)
            tunnel.stop()
        self.assertTrue(recovered.is_set())
        self.assertEqual(
            "https://second.trycloudflare.com", recovered_url.get("url"))


class WindowGeometryTests(unittest.TestCase):
    def test_oversized_offscreen_window_is_clamped(self):
        size, position = clamp_window_geometry(
            QSize(2000, 1200), QPoint(0, 0), QRect(0, 0, 1920, 1040))
        self.assertEqual(QSize(1904, 1024), size)
        self.assertEqual(QPoint(8, 8), position)

    def test_saved_negative_position_is_clamped(self):
        size, position = clamp_window_geometry(
            QSize(1200, 800), QPoint(-200, -100), QRect(0, 0, 1920, 1040))
        self.assertEqual(QSize(1200, 800), size)
        self.assertEqual(QPoint(8, 8), position)

    def test_window_is_centered_without_saved_position(self):
        _size, position = clamp_window_geometry(
            QSize(1000, 700), None, QRect(0, 0, 1920, 1040))
        self.assertEqual(QPoint(460, 170), position)


class RegionDataTests(unittest.TestCase):
    def test_country_codes_are_unique_iso2(self):
        codes = [code for code, _name in COUNTRIES]
        self.assertEqual(249, len(codes))
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue(all(len(code) == 2 and code.isupper() for code in codes))
        for expected in ("US", "MX", "VN", "GB", "JP"):
            self.assertIn(expected, codes)

    def test_region_display_contains_code_and_name(self):
        self.assertEqual("MX — Mexico", region_display("MX", "Mexico"))


class ResourceMonitorTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows process APIs only")
    def test_system_cpu_and_memory_are_in_range(self):
        monitor = ResourceMonitor()
        time.sleep(0.2)
        cpu = monitor.system_cpu_percent()
        self.assertGreaterEqual(cpu, 0.0)
        self.assertLessEqual(cpu, 100.0)
        used, total = monitor.system_memory()
        self.assertGreater(total, 0.0)
        self.assertGreaterEqual(used, 0.0)
        self.assertLessEqual(used, total)

    def test_disk_free_reads_space_and_tolerates_bad_path(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertGreater(ResourceMonitor.disk_free_gb(folder), 0.0)
        self.assertEqual(-1.0, ResourceMonitor.disk_free_gb(r"Z:\khong-ton-tai"))

    @unittest.skipUnless(sys.platform == "win32", "nvidia-smi only on Windows")
    def test_gpu_is_none_or_usage_triple(self):
        gpu = ResourceMonitor().gpu()
        if gpu is not None:
            percent, used, total = gpu
            self.assertGreaterEqual(percent, 0.0)
            self.assertGreaterEqual(used, 0.0)
            self.assertGreater(total, 0.0)

    @unittest.skipUnless(sys.platform == "win32", "Windows process APIs only")
    def test_process_usage_counts_own_process_and_ranges(self):
        monitor = ResourceMonitor()
        self.assertIn(os.getpid(), monitor._process_tree())
        _cpu, ram_mb, count = monitor.process_usage()
        self.assertGreater(ram_mb, 0.0)
        self.assertGreaterEqual(count, 1)
        time.sleep(0.2)
        cpu, ram_mb, count = monitor.process_usage()
        self.assertGreaterEqual(cpu, 0.0)
        self.assertLessEqual(cpu, 100.0)
        self.assertGreater(ram_mb, 0.0)
        self.assertGreaterEqual(count, 1)


if __name__ == "__main__": unittest.main()
