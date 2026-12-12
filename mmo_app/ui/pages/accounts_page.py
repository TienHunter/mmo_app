from __future__ import annotations

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...application import Application
from ...services import BLUR_BACKGROUND, UploadHandler, YouTubeService, load_gpm_profiles_cache, local_today
from ..components import EmptyState, StatusBadge, show_toast
from ..dialogs import AccountDialog, TestUploadDialog
from ..services.repository import UIRepository


def _flag(value, fallback: bool) -> bool:
    return fallback if value is None else bool(value)


class _VideoLinkSignals(QObject):
    finished = Signal(int, str)
    failed = Signal(str)


class _VideoLinkWorker(QRunnable):
    def __init__(self, youtube: YouTubeService, url: str, account_id: int, account_name: str):
        super().__init__()
        self.youtube = youtube
        self.url = url
        self.account_id = account_id
        self.account_name = account_name
        self.signals = _VideoLinkSignals()

    def run(self) -> None:
        try:
            media_id = self.youtube.queue_video_link(self.url, self.account_id)
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        else:
            self.signals.finished.emit(media_id, self.account_name)


class _TestUploadSignals(QObject):
    finished = Signal(str, bool)
    failed = Signal(str)


class _TestUploadWorker(QRunnable):
    def __init__(self, database, settings, account: dict, values: dict):
        super().__init__()
        self.database = database
        self.settings = settings
        self.account = account
        self.values = values
        self.signals = _TestUploadSignals()

    def run(self) -> None:
        try:
            UploadHandler(self.database, self.settings).manual_upload_file(
                self.values["path"],
                "",
                "gpm",
                gpm_profile_id=str(self.account.get("gpm_profile_id") or ""),
                account_id=int(self.account["id"]),
                publish=bool(self.values["publish"]),
                title=str(self.values["title"]),
                hashtags=str(self.values["hashtags"]),
            )
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        else:
            self.signals.finished.emit(
                str(self.account.get("name") or ""),
                bool(self.values["publish"]))


class AccountsPage(QWidget):
    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self.repository = UIRepository(application.database)
        self._video_link_workers: list[_VideoLinkWorker] = []
        self._test_upload_workers: list[_TestUploadWorker] = []
        self._build()
        self.refresh()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)
        scroll.setWidget(body)

        header = QFrame()
        header.setObjectName("pageHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 16, 20, 16)
        words = QVBoxLayout()
        title = QLabel("Tài khoản TikTok")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Mỗi kênh TikTok có riêng profile, cấu hình xử lý video và quy tắc đăng bài.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        add = QPushButton("Thêm tài khoản")
        add.setObjectName("primaryButton")
        add.clicked.connect(self._add_account)
        header_layout.addWidget(add)
        layout.addWidget(header)

        self.cards_layout = QVBoxLayout()
        self.cards_layout.setSpacing(12)
        layout.addLayout(self.cards_layout)
        layout.addStretch()

    def refresh(self) -> None:
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        accounts = self.repository.list_accounts()
        if not accounts:
            self.cards_layout.addWidget(
                EmptyState(
                    "Chưa có tài khoản TikTok",
                    "Thêm tài khoản đầu tiên để app biết đăng video vào kênh nào.",
                    action_text="Thêm tài khoản",
                )
            )
            self.cards_layout.itemAt(self.cards_layout.count() - 1).widget().findChild(QPushButton).clicked.connect(
                self._add_account
            )
            return
        for account in accounts:
            self.cards_layout.addWidget(self._account_card(account))

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self.refresh()

    def _account_card(self, account: dict) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        top = QHBoxLayout()
        name = QLabel(account["name"] or "Chưa đặt tên")
        name.setStyleSheet("font-size: 12pt; font-weight: 700;")
        top.addWidget(name)
        top.addStretch()
        active = bool(account["active"])
        top.addWidget(StatusBadge("Đang bật" if active else "Đã tạm dừng", "good" if active else "neutral"))
        layout.addLayout(top)

        posts_today = (
            int(account["posts_today"] or 0)
            if account.get("counter_date") == local_today() else 0
        )
        detail = QLabel(
            f"GPM Profile: {account['gpm_profile_id'] or 'Chưa đặt'}  ·  "
            f"Region: {account.get('region') or 'bỏ qua'}  ·  "
            f"Đã đăng hôm nay: {posts_today}/{account['daily_limit'] or '∞'}"
        )
        detail.setObjectName("muted")
        layout.addWidget(detail)

        mode = account.get("caption_mode") or ""
        if mode:
            caption_label = "AI" if mode == "ai" else "cố định"
        else:
            global_mode = self.application.settings.caption_mode
            caption_label = f"theo chung ({'AI' if global_mode == 'ai' else 'cố định'})"
        trim_start = int(account.get("trim_start_seconds") or 0)
        trim_end = int(account.get("trim_end_seconds") or 0)
        trim_note = (
            f"Bỏ đầu {trim_start}s · Bỏ cuối {trim_end}s · "
            if trim_start or trim_end else "")
        processing = QLabel(
            f"{trim_note}"
            f"Tốc độ {float(account.get('speed') or 1.0):g}x  ·  "
            f"Zoom {account.get('zoom_width_percent', 100)}×{account.get('zoom_height_percent', 100)}%  ·  "
            f"Nền: {'mờ' if (account.get('background_path') or '').strip() == BLUR_BACKGROUND else 'đen'}  ·  "
            f"Caption {caption_label}  ·  "
            f"Output: {account.get('output_dir') or 'thư mục chung'}"
        )
        processing.setObjectName("muted")
        layout.addWidget(processing)

        flags = QLabel(
            f"Cắt phần: {'Bật' if _flag(account.get('split_enabled'), True) else 'Tắt'}  ·  "
            f"Caption trên video: {'Bật' if _flag(account.get('overlay_enabled'), False) else 'Tắt'}  ·  "
            f"Quyền đăng: {'Bật' if _flag(account.get('publish_enabled'), False) else 'Tắt'}  ·  "
            f"1 video nguồn/ngày: {'Bật' if account.get('one_source_per_day') else 'Tắt'}  ·  "
            f"Chuông: {'Bật' if _flag(account.get('bell_enabled'), True) else 'Tắt'}"
        )
        flags.setObjectName("muted")
        layout.addWidget(flags)

        if account["hashtags"] or account.get("caption_text"):
            caption = QLabel(account.get("caption_text") or account["hashtags"])
            caption.setObjectName("muted")
            layout.addWidget(caption)

        controls = QHBoxLayout()
        controls.addStretch()
        link = QPushButton("Dùng link video")
        link.setToolTip("Dán link YouTube để tải và xử lý video vào đúng thư mục của tài khoản này.")
        link.clicked.connect(lambda _=False, a=account: self._queue_video_link(a))
        controls.addWidget(link)
        test_upload = QPushButton("Test đăng video")
        test_upload.setToolTip(
            "Chạy thử luồng đăng TikTok với một file có sẵn. Mặc định dừng "
            "trước khi bấm đăng và đóng profile.")
        test_upload.clicked.connect(
            lambda _=False, a=account: self._test_upload(a))
        controls.addWidget(test_upload)
        edit = QPushButton("Sửa")
        edit.clicked.connect(lambda _=False, a=account: self._edit_account(a))
        controls.addWidget(edit)
        clone = QPushButton("Nhân bản")
        clone.setToolTip("Tạo tài khoản mới từ toàn bộ cấu hình tài khoản này.")
        clone.clicked.connect(lambda _=False, a=account: self._clone_account(a))
        controls.addWidget(clone)
        toggle = QPushButton("Tạm dừng" if active else "Bật lại")
        toggle.clicked.connect(lambda _=False, a=account: self._toggle_account(a))
        controls.addWidget(toggle)
        layout.addLayout(controls)
        return card

    def _account_defaults(self) -> dict:
        settings = self.application.settings
        return {
            "speed": float(settings.video_speed or 1.0),
            "zoom_width_percent": int(settings.video_zoom_percent or 100),
            "zoom_height_percent": int(settings.video_zoom_percent or 100),
            "split_enabled": bool(settings.split_enabled),
            "overlay_enabled": bool(settings.overlay_text_enabled),
            "publish_enabled": True,
            "output_dir": settings.output_dir,
        }

    def _gpm_profiles(self) -> list[dict]:
        """Last loaded GPM profile list, so the dialog works while GPM is closed."""
        return load_gpm_profiles_cache(self.application.settings)

    def _add_account(self) -> None:
        dialog = AccountDialog(
            defaults=self._account_defaults(), parent=self,
            gpm_profiles=self._gpm_profiles())
        if dialog.exec() != AccountDialog.Accepted:
            return
        values = dialog.values()
        self._create_account(values)
        self.refresh()
        show_toast(self, f"Đã thêm tài khoản {values['name']}.", "success")

    def _create_account(self, values: dict) -> int:
        return self.repository.add_account(
            values["name"],
            values["mode"],
            values["endpoint"],
            values["gpm_profile_id"],
            values["region"],
            values["hashtags"],
            values["daily_limit"],
            values["speed"],
            values["zoom_width_percent"],
            values["zoom_height_percent"],
            values["caption_mode"],
            values["caption_text"],
            values["output_dir"],
            values["notification_sound"],
            values["bell_enabled"],
            values["split_enabled"],
            values["overlay_enabled"],
            values["background_path"],
            values["publish_enabled"],
            values["one_source_per_day"],
            values["ai_api_url"],
            values["ai_api_key"],
            values["ai_model"],
            values["ai_system_prompt"],
            values["trim_start_seconds"],
            values["trim_end_seconds"],
            values["caption_hashtags_only"],
            values["tiktok_url"],
            values["delete_source_after_cut"],
            values["delete_rendered_after_upload"],
            values["download_quality"],
        )

    def _clone_account(self, account: dict) -> None:
        copied = dict(account)
        copied["name"] = f"{account.get('name') or 'TikTok'} (bản sao)"
        copied["gpm_profile_id"] = ""
        dialog = AccountDialog(
            copied, self._account_defaults(), self,
            gpm_profiles=self._gpm_profiles())
        if dialog.exec() != AccountDialog.Accepted:
            return
        values = dialog.values()
        new_id = self._create_account(values)
        self.repository.set_account_active(new_id, False)
        self.refresh()
        show_toast(
            self,
            f"Đã nhân bản thành {values['name']}. Nhập GPM Profile ID và bật lại khi sẵn sàng.",
            "success",
        )

    def _edit_account(self, account: dict) -> None:
        dialog = AccountDialog(
            account, self._account_defaults(), self,
            gpm_profiles=self._gpm_profiles())
        if dialog.exec() != AccountDialog.Accepted:
            return
        values = dialog.values()
        self.repository.update_account(
            int(account["id"]),
            values["name"],
            values["mode"],
            values["endpoint"],
            values["gpm_profile_id"],
            values["hashtags"],
            values["daily_limit"],
            values["speed"],
            values["zoom_width_percent"],
            values["zoom_height_percent"],
            values["caption_mode"],
            values["caption_text"],
            values["output_dir"],
            values["notification_sound"],
            values["bell_enabled"],
            values["split_enabled"],
            values["overlay_enabled"],
            values["background_path"],
            values["publish_enabled"],
            values["one_source_per_day"],
            values["ai_api_url"],
            values["ai_api_key"],
            values["ai_model"],
            values["ai_system_prompt"],
            values["region"],
            values["trim_start_seconds"],
            values["trim_end_seconds"],
            values["caption_hashtags_only"],
            values["tiktok_url"],
            values["delete_source_after_cut"],
            values["delete_rendered_after_upload"],
            values["download_quality"],
        )
        self.refresh()
        show_toast(self, f"Đã cập nhật tài khoản {values['name']}.", "success")

    def _queue_video_link(self, account: dict) -> None:
        url, accepted = QInputDialog.getText(
            self,
            f"Dùng link video – {account['name']}",
            "Dán link video YouTube:",
        )
        if not accepted or not url.strip():
            return
        try:
            YouTubeService.video_id_from_url(url)
        except ValueError as exc:
            show_toast(self, str(exc), "warning")
            return
        worker = _VideoLinkWorker(
            self.application.youtube, url.strip(), int(account["id"]),
            account["name"] or "")
        worker.signals.finished.connect(self._video_link_queued)
        worker.signals.failed.connect(self._video_link_failed)
        self._video_link_workers.append(worker)
        QThreadPool.globalInstance().start(worker)

    @Slot(int, str)
    def _video_link_queued(self, _media_id: int, account_name: str) -> None:
        message = f"Đã thêm video từ link cho {account_name} vào hàng đợi."
        if not self.application.is_running:
            message += " Bấm Bắt đầu để pipeline xử lý."
        show_toast(self, message, "success")

    @Slot(str)
    def _video_link_failed(self, message: str) -> None:
        show_toast(self, message, "error")

    def _test_upload(self, account: dict) -> None:
        dialog = TestUploadDialog(account, self)
        if dialog.exec() != TestUploadDialog.Accepted:
            return
        worker = _TestUploadWorker(
            self.application.database, self.application.settings,
            account, dialog.values())
        worker.signals.finished.connect(self._test_upload_finished)
        worker.signals.failed.connect(self._test_upload_failed)
        self._test_upload_workers.append(worker)
        show_toast(
            self,
            f"Đang chạy test đăng video cho {account['name']}. "
            "Xem chi tiết ở trang Nhật ký.",
            "info", 5000)
        QThreadPool.globalInstance().start(worker)

    @Slot(str, bool)
    def _test_upload_finished(self, account_name: str, published: bool) -> None:
        show_toast(
            self,
            ("Test đăng video hoàn tất: đã bấm đăng cho "
             if published else
             "Test đăng video hoàn tất: video đã xử lý xong, nút Đăng active; "
             "dừng trước bấm đăng cho ")
            + account_name,
            "success", 6000)
        self.refresh()

    @Slot(str)
    def _test_upload_failed(self, message: str) -> None:
        show_toast(
            self,
            f"Test đăng video lỗi: {message}\n"
            "Xem chi tiết trong trang Nhật ký.",
            "error", 15000)

    def _toggle_account(self, account: dict) -> None:
        self.repository.set_account_active(int(account["id"]), not bool(account["active"]))
        self.refresh()
