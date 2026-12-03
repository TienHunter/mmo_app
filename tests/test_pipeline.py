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

from PySide6.QtCore import QPoint, QRect, QSize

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

    def tearDown(self):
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
        self.assertEqual(1, payload["is_test"])
        self.assertEqual(account_id, payload["test_account_id"])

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

            def boom(*_args, **_kwargs):
                raise RuntimeError("AI offline")

            ProcessHandler._generate_caption = boom
            self.assertEqual(
                "Caption dự phòng",
                handler._upload_caption("Demo title", 1, account),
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
        media_ids = []
        with self.db.connect() as connection:
            for index in range(4):
                media_ids.append(connection.execute(
                    """INSERT INTO media_items(youtube_video_id,channel_id,title)
                       VALUES (?, 'UCparallel', ?)""",
                    (f"parallel{index:03d}", f"Parallel {index}"),
                ).lastrowid)
        for index, media_id in enumerate(media_ids):
            self.db.enqueue(
                "download", media_id, f"parallel-download-{index}")
        state = {"active": 0, "max": 0}
        state_lock = threading.Lock()

        class FakeDownload:
            def run(self, _job):
                with state_lock:
                    state["active"] += 1
                    state["max"] = max(state["max"], state["active"])
                time.sleep(0.3)
                with state_lock:
                    state["active"] -= 1

        orchestrator = PipelineOrchestrator(self.db, self.settings)
        orchestrator.handlers["download"] = FakeDownload()
        try:
            orchestrator.start()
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
        job_id = self.db.enqueue("download", media_id, "download:logvideo001")
        state = {"done": False}

        class FakeDownload:
            def run(self, _job):
                state["done"] = True

        orchestrator = PipelineOrchestrator(self.db, self.settings)
        orchestrator.handlers["download"] = FakeDownload()
        try:
            orchestrator.start()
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
        self.assertEqual(
            Path("D:/out") / "Demo title_2.mp4",
            ProcessHandler.output_path(Path(options.output_dir), "Demo title", 2),
        )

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

    def test_discover_skips_videos_published_outside_channel_weekdays(self):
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
            "2026-12-02T05:00:00+00:00"))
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
            "2026-12-01T05:00:00+00:00"))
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

    def test_discover_skips_videos_published_in_channel_skip_hours(self):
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
            "2026-12-02T15:30:00+00:00"))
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
            "2026-12-02T05:00:00+00:00"))
        with self.db.connect() as connection:
            jobs = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='download'").fetchone()[0]
        self.assertEqual(1, jobs)

    def test_websub_publish_time_applies_skip_to_early_notification_ingest(self):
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
        self.assertTrue(youtube.discover("night000001", "UCskip2", "Night"))
        self.assertFalse(youtube.discover(
            "night000001", "UCskip2", "Night", "2026-12-02T15:30:00+00:00"))
        with self.db.connect() as connection:
            media = connection.execute(
                "SELECT status FROM media_items WHERE youtube_video_id='night000001'"
            ).fetchone()
            job = connection.execute(
                "SELECT status FROM jobs WHERE kind='download'").fetchone()
        self.assertEqual("skipped", media["status"])
        self.assertEqual("cancelled", job["status"])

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
                if path == "/profiles/stop/profile-3":
                    return {"success": False, "message": "OK"}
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
            ["/profiles/start/profile-3", "/profiles/stop/profile-3", "/profiles/start/profile-3"],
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
                if path == "/profiles/stop/profile-4":
                    return {"success": False, "message": "OK"}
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
            ["/profiles/start/profile-4", "/profiles/stop/profile-4", "/profiles/start/profile-4"],
            calls,
        )
        self.assertEqual(["http://127.0.0.1:57067", "http://127.0.0.1:57068"], wait_calls)
        self.assertTrue(any("CDP http://127.0.0.1:57067 chưa sẵn sàng" in item for item in events))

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

    def test_tiktok_publish_result_accepts_success_toast(self):
        class Alert:
            @property
            def first(self):
                return self

            def inner_text(self, timeout=None):
                return "Video published successfully"

        class Missing:
            @property
            def first(self):
                return self

            def inner_text(self, timeout=None):
                raise RuntimeError("missing")

        class FakePage:
            url = "https://www.tiktok.com/tiktokstudio/content"

            def locator(self, selector):
                return Alert() if selector == '[role="alert"]' else Missing()

            def wait_for_timeout(self, milliseconds):
                pass

        UploadHandler._wait_for_tiktok_publish_result(
            FakePage(), object(), "Demo title (1)\n#tag", None, timeout=1_000)

    def test_tiktok_publish_result_without_signal_becomes_manual_action(self):
        class Missing:
            @property
            def first(self):
                return self

            def inner_text(self, timeout=None):
                raise RuntimeError("missing")

        class FakePage:
            url = "about:blank"

            def locator(self, selector):
                return Missing()

            def wait_for_timeout(self, milliseconds):
                pass

        with self.assertRaisesRegex(ManualAction, "chưa xác nhận"):
            UploadHandler._wait_for_tiktok_publish_result(
                FakePage(), object(), "Demo title (1)\n#tag", None, timeout=300)

    def test_tiktok_publish_result_raises_on_crash(self):
        class Body:
            @property
            def first(self):
                return self

            def inner_text(self, timeout=None):
                return "Aw, Snap! Something went wrong"

        class FakePage:
            url = "https://www.tiktok.com/tiktokstudio/upload"

            def locator(self, selector):
                return Body()

            def wait_for_timeout(self, milliseconds):
                pass

        with self.assertRaises(TikTokBrowserOutOfMemory):
            UploadHandler._wait_for_tiktok_publish_result(
                FakePage(), object(), "Demo title (1)\n#tag", None, timeout=1_000)

    def test_tiktok_caption_match_key_skips_ambiguous_fixed_caption(self):
        self.assertEqual(
            "Demo title (2)",
            UploadHandler._post_caption_match_key("Demo title (2)\n#review"),
        )
        self.assertEqual(
            "Caption cố định (2)",
            UploadHandler._post_caption_match_key("Caption cố định (2)"),
        )
        self.assertEqual(
            "", UploadHandler._post_caption_match_key("Caption\n#tag (2)"))

    def test_tiktok_region_match_is_case_insensitive_and_optional(self):
        self.assertTrue(UploadHandler._region_matches("", "US"))
        self.assertTrue(UploadHandler._region_matches("us", "US"))
        self.assertFalse(UploadHandler._region_matches("MX", "US"))

    def test_tiktok_region_check_fails_closed(self):
        original = UploadHandler._detect_exit_country
        try:
            UploadHandler._detect_exit_country = staticmethod(lambda context, log=None: "")
            with self.assertRaisesRegex(ManualAction, "không xác định được quốc gia"):
                UploadHandler._check_tiktok_region(object(), "MX")
            UploadHandler._detect_exit_country = staticmethod(lambda context, log=None: "US")
            with self.assertRaisesRegex(ManualAction, "sai region"):
                UploadHandler._check_tiktok_region(object(), "MX")
        finally:
            UploadHandler._detect_exit_country = original

    def test_recent_post_matches_caption_for_duplicate_guard(self):
        class Item:
            def __init__(self, text):
                self.text = text

            def inner_text(self, timeout=None):
                return self.text

        class Items:
            def __init__(self, text):
                self.text = text

            def count(self):
                return 1

            def nth(self, index):
                return Item(self.text)

        class FakePage:
            def __init__(self, text):
                self.text = text

            def goto(self, *args, **kwargs):
                pass

            def locator(self, selector):
                if selector == '[data-e2e="post-item"]':
                    return Items(self.text)
                raise RuntimeError("missing")

            def close(self):
                pass

        class FakeContext:
            def __init__(self, text):
                self.text = text

            def new_page(self):
                return FakePage(self.text)

        self.assertTrue(UploadHandler._recent_post_matches_caption(
            FakeContext("Demo title (2) #review"), "Demo title (2)\n#review"))
        self.assertFalse(UploadHandler._recent_post_matches_caption(
            FakeContext("Another video (2)"), "Demo title (2)\n#review"))

    def test_upload_passes_account_region_and_duplicate_guard(self):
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
        self.assertTrue(calls[0]["check_existing"])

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

    def test_tiktok_profile_warmup_opens_blank_tab_and_waits(self):
        class FakePage:
            url = "about:blank"

            def __init__(self):
                self.waited = None
                self.closed = False

            def wait_for_timeout(self, milliseconds):
                self.waited = milliseconds

            def close(self):
                self.closed = True

        class FakeContext:
            def __init__(self):
                self.page = FakePage()

            def new_page(self):
                return self.page

        logs = []
        context = FakeContext()
        UploadHandler._warm_up_tiktok_profile(context, log=logs.append)
        self.assertEqual(UploadHandler.TIKTOK_PROFILE_WARMUP_MS, context.page.waited)
        self.assertTrue(context.page.closed)
        self.assertIn("TikTok: mở tab trống, chờ Chrome nạp extension Proton VPN", logs)

    def test_tiktok_caption_selects_first_hashtag_suggestion(self):
        original_click = UploadHandler._human_click

        class FakeEditor:
            def __init__(self):
                self.typed = []
                self.pressed = []

            def press(self, key):
                self.pressed.append(key)

            def type(self, text, delay=0):
                self.typed.append(text)

        class FakeOption:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                self.wait_kwargs = kwargs

            def click(self):
                self.clicked = True

        class FakePage:
            def __init__(self):
                self.option = FakeOption()
                self.selectors = []

            def locator(self, selector):
                self.selectors.append(selector)
                return self.option

        clicks = []
        try:
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: clicks.append(locator))
            page = FakePage()
            editor = FakeEditor()
            logs = []
            UploadHandler._fill_tiktok_caption(page, editor, "#tik #viral", log=logs.append)
        finally:
            UploadHandler._human_click = original_click
        self.assertEqual(["Control+A", "Backspace"], editor.pressed)
        self.assertEqual(["#tik", " ", "#viral"], editor.typed)
        self.assertIn(".mention-list-popover", page.selectors[0])
        self.assertEqual(2, len(clicks))
        self.assertIn("TikTok: đã chọn hashtag #tik", logs)
        self.assertIn("TikTok: đã chọn hashtag #viral", logs)

    def test_tiktok_caption_types_title_before_hashtags(self):
        original_click = UploadHandler._human_click

        class FakeEditor:
            def __init__(self):
                self.typed = []
                self.pressed = []

            def press(self, key):
                self.pressed.append(key)

            def type(self, text, delay=0):
                self.typed.append(text)

        class FakeOption:
            @property
            def first(self):
                return self

            def wait_for(self, **kwargs):
                pass

        class FakePage:
            def locator(self, selector):
                return FakeOption()

        try:
            UploadHandler._human_click = staticmethod(lambda page, locator, timeout=10_000: None)
            editor = FakeEditor()
            logs = []
            UploadHandler._fill_tiktok_caption(
                FakePage(), editor, "Tiêu đề video\n#tik #viral", log=logs.append)
        finally:
            UploadHandler._human_click = original_click
        self.assertEqual(["Control+A", "Backspace"], editor.pressed[:2])
        self.assertIn("Enter", editor.pressed)
        self.assertEqual(["Tiêu đề video", "#tik", " ", "#viral"], editor.typed)
        self.assertIn("TikTok: đã nhập nội dung caption", logs)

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
        self.assertIn("TikTok: đã set file hidden.mp4", logs)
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
