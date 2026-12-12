from __future__ import annotations

import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...regions import COUNTRIES, region_display
from ...services import BLUR_BACKGROUND, DOWNLOAD_QUALITY_CHOICES


class AccountDialog(QDialog):
    """Collect one TikTok account, including its processing and posting rules."""

    def __init__(self, account: dict | None = None, defaults: dict | None = None,
                 parent=None, gpm_profiles: list[dict] | None = None):
        super().__init__(parent)
        defaults = defaults or {}
        self._account = account or {}
        self.setWindowTitle("Sửa tài khoản TikTok" if account else "Thêm tài khoản TikTok")
        self.setMinimumSize(620, 680)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        intro = QLabel(
            "Mỗi tài khoản TikTok có cấu hình xử lý video và đăng bài riêng. "
            "Các ô đã được điền sẵn giá trị mặc định từ Cài đặt chung."
        )
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 8, 0)
        body_layout.setSpacing(14)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        def section(title: str) -> QFormLayout:
            card = QFrame()
            card.setObjectName("card")
            box = QVBoxLayout(card)
            box.setContentsMargins(16, 14, 16, 14)
            box.addWidget(QLabel(title, objectName="pageTitle"))
            form = QFormLayout()
            form.setSpacing(10)
            box.addLayout(form)
            body_layout.addWidget(card)
            return form

        account_form = section("Tài khoản")
        self.name = QLineEdit()
        self.name.setPlaceholderText("Ví dụ: TikTok Review Phim")
        account_form.addRow("Tên kênh TikTok", self.name)

        self.tiktok_url = QLineEdit()
        self.tiktok_url.setPlaceholderText("https://www.tiktok.com/@ten_kenh")
        self.tiktok_url.setToolTip(
            "Link kênh TikTok dùng trong tin nhắn báo đã đăng và nhắc kiểm tra.")
        account_form.addRow("Link kênh TikTok", self.tiktok_url)

        self.gpm_profile_id = QComboBox()
        self.gpm_profile_id.setEditable(True)
        self.gpm_profile_id.setInsertPolicy(QComboBox.NoInsert)
        self.gpm_profile_id.setMaxVisibleItems(15)
        for profile in gpm_profiles or []:
            profile_id = str(profile.get("id") or "").strip()
            if not profile_id:
                continue
            profile_name = str(profile.get("name") or "").strip() or "(không tên)"
            self.gpm_profile_id.addItem(
                f"{profile_name} — {profile_id}", profile_id)
        self.gpm_profile_id.setCurrentIndex(-1)
        if self.gpm_profile_id.lineEdit():
            self.gpm_profile_id.lineEdit().setPlaceholderText(
                "Chọn profile GPM có sẵn hoặc dán ID")
        self.gpm_profile_id.setToolTip(
            "Chọn profile đã tải ở tab GPM Profile hoặc Cài đặt; "
            "có thể dán ID trực tiếp.")
        account_form.addRow("GPM Profile", self.gpm_profile_id)

        self.region = QComboBox()
        self.region.setEditable(True)
        self.region.setInsertPolicy(QComboBox.NoInsert)
        self.region.setMaxVisibleItems(12)
        self.region.addItem("Bỏ qua kiểm tra region", "")
        for code, name in COUNTRIES:
            self.region.addItem(region_display(code, name), code)
        completer = QCompleter(self.region.model(), self.region)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.setCompletionMode(QCompleter.PopupCompletion)
        self.region.setCompleter(completer)
        if self.region.lineEdit():
            self.region.lineEdit().setPlaceholderText(
                "Tìm theo mã hoặc tên quốc gia")
        self.region.setToolTip(
            "Chặn đăng nếu exit IP của GPM profile không đúng quốc gia này. "
            "Gõ mã (US, MX, VN…) hoặc tên để lọc; chọn dòng trống để bỏ qua. "
            "Proxy/locale vẫn cấu hình trong GPM Login.")
        account_form.addRow("Region exit IP", self.region)

        self.hashtags = QLineEdit()
        self.hashtags.setPlaceholderText("#review #viral")
        account_form.addRow("Hashtag caption", self.hashtags)

        self.caption_mode = QComboBox()
        self.caption_mode.addItem("Theo Cài đặt chung", "")
        self.caption_mode.addItem("Caption cố định", "fixed")
        self.caption_mode.addItem("Sinh caption bằng AI", "ai")
        account_form.addRow("Nguồn caption", self.caption_mode)
        self.caption_hashtags_only = QCheckBox(
            "Chỉ điền hashtag lên mô tả (bỏ title)")
        self.caption_hashtags_only.setToolTip(
            "Bật: TikTok chỉ nhận hashtag, không nhập title. Nguồn AI thì lấy "
            "hashtag AI sinh; nguồn cố định thì lấy ô \"Hashtag caption\".")
        account_form.addRow("", self.caption_hashtags_only)
        caption_hint = QLabel(
            "Caption cố định và cấu hình AI dùng chung trong Cài đặt. "
            "Chọn \"Theo Cài đặt chung\" để dùng nguồn caption mặc định."
        )
        caption_hint.setWordWrap(True)
        caption_hint.setObjectName("muted")
        account_form.addRow("", caption_hint)

        self.daily_limit = QSpinBox()
        self.daily_limit.setRange(0, 999)
        self.daily_limit.setValue(3)
        self.daily_limit.setToolTip("0 nghĩa là không giới hạn số video đăng mỗi ngày.")
        account_form.addRow("Giới hạn đăng/ngày", self.daily_limit)

        processing_form = section("Xử lý video")
        self.download_quality = QComboBox()
        self.download_quality.addItem("Theo Cài đặt chung", "")
        for label, value in DOWNLOAD_QUALITY_CHOICES:
            self.download_quality.addItem(label, value)
        self.download_quality.setToolTip(
            "Chất lượng tải video cho tài khoản này. Để \"Theo Cài đặt chung\" "
            "dùng lựa chọn ở Cài đặt.")
        processing_form.addRow("Chất lượng tải video", self.download_quality)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.25, 4.0)
        self.speed.setSingleStep(0.05)
        self.speed.setDecimals(2)
        self.speed.setValue(float(defaults.get("speed") or 1.0))
        self.speed.setSuffix("x")
        processing_form.addRow("Tốc độ video", self.speed)

        zoom_row = QWidget()
        zoom_layout = QHBoxLayout(zoom_row)
        zoom_layout.setContentsMargins(0, 0, 0, 0)
        self.zoom_width = QSpinBox()
        self.zoom_width.setRange(0, 300)
        self.zoom_width.setValue(int(defaults.get("zoom_width_percent") or 100))
        self.zoom_width.setSuffix(" %")
        self.zoom_height = QSpinBox()
        self.zoom_height.setRange(0, 300)
        self.zoom_height.setValue(int(defaults.get("zoom_height_percent") or 100))
        self.zoom_height.setSuffix(" %")
        zoom_layout.addWidget(QLabel("Rộng"))
        zoom_layout.addWidget(self.zoom_width)
        zoom_layout.addWidget(QLabel("Cao"))
        zoom_layout.addWidget(self.zoom_height)
        zoom_layout.addStretch()
        processing_form.addRow("Zoom", zoom_row)

        trim_row = QWidget()
        trim_layout = QHBoxLayout(trim_row)
        trim_layout.setContentsMargins(0, 0, 0, 0)
        self.trim_start = QSpinBox()
        self.trim_start.setRange(0, 86400)
        self.trim_start.setSuffix(" giây")
        self.trim_start.setValue(int(defaults.get("trim_start_seconds") or 0))
        self.trim_end = QSpinBox()
        self.trim_end.setRange(0, 86400)
        self.trim_end.setSuffix(" giây")
        self.trim_end.setValue(int(defaults.get("trim_end_seconds") or 0))
        trim_row.setToolTip(
            "Cắt bỏ phần đầu/cuối video gốc trước khi áp tốc độ và chia phần; "
            "0 = giữ nguyên.")
        trim_layout.addWidget(QLabel("Đầu"))
        trim_layout.addWidget(self.trim_start)
        trim_layout.addWidget(QLabel("Cuối"))
        trim_layout.addWidget(self.trim_end)
        trim_layout.addStretch()
        processing_form.addRow("Bỏ đầu/cuối", trim_row)

        self.split_enabled = QCheckBox("Cắt video thành nhiều phần theo mốc thời lượng")
        self.split_enabled.setChecked(bool(defaults.get("split_enabled", True)))
        processing_form.addRow("", self.split_enabled)

        self.overlay_enabled = QCheckBox("Chèn caption (title + Phần) lên video")
        self.overlay_enabled.setChecked(bool(defaults.get("overlay_enabled", False)))
        processing_form.addRow("", self.overlay_enabled)

        self.background_mode = QComboBox()
        self.background_mode.addItem("Nền đen", "")
        self.background_mode.addItem("Nền mờ", BLUR_BACKGROUND)
        self.background_mode.setToolTip(
            "Nền mờ: làm mờ chính video để lấp đầy khung hình.")
        processing_form.addRow("Nền video", self.background_mode)

        posting_form = section("Đăng TikTok")
        self.publish_enabled = QCheckBox("Cho phép app bấm Đăng cho tài khoản này")
        self.publish_enabled.setChecked(bool(defaults.get("publish_enabled", False)))
        posting_form.addRow("", self.publish_enabled)

        self.one_source_per_day = QCheckBox(
            "Mỗi ngày chỉ tự đăng các phần từ 1 video nguồn")
        self.one_source_per_day.setToolTip(
            "Áp dụng cho video nhận tự động qua WebSub/thông báo. Sau khi video "
            "nguồn đầu tiên trong ngày được đăng, các video khác vẫn được tải và "
            "cắt nhưng không tự đăng; vào Hàng đợi bấm Thử lại đăng để đăng tay. "
            "Mốc ngày tính theo timezone của Region tài khoản.")
        posting_form.addRow("", self.one_source_per_day)

        storage_form = section("Lưu trữ & thông báo")
        self.output_dir = QLineEdit()
        self.output_dir.setPlaceholderText(
            "Để trống để dùng thư mục chung"
            + (f": {defaults['output_dir']}" if defaults.get("output_dir") else ""))
        storage_form.addRow(
            "Thư mục video đã cắt", self._path_row(self.output_dir, "dir"))

        self.delete_source_after_cut = QCheckBox("Xóa video gốc sau khi cắt xong")
        self.delete_source_after_cut.setChecked(True)
        self.delete_source_after_cut.setToolTip(
            "Xóa file video tải về sau khi đã cắt xong tất cả các phần.")
        storage_form.addRow("", self.delete_source_after_cut)

        self.delete_rendered_after_upload = QCheckBox(
            "Xóa video đã cắt sau khi đăng xong")
        self.delete_rendered_after_upload.setToolTip(
            "Xóa file video đã cắt của tài khoản này sau khi TikTok đăng xong.")
        storage_form.addRow("", self.delete_rendered_after_upload)

        self.bell_enabled = QCheckBox("Bật chuông khi nhận video mới")
        self.bell_enabled.setChecked(True)
        self.bell_enabled.setToolTip(
            "Tắt để tài khoản này không kêu chuông thông báo khi nhận video mới.")
        storage_form.addRow("", self.bell_enabled)

        self.notification_sound = QLineEdit()
        self.notification_sound.setPlaceholderText("Để trống để dùng âm thanh mặc định của Windows")
        self.notification_sound.setToolTip("Hỗ trợ WAV và MP3; chuông lặp theo thời gian cấu hình ở Cài đặt chung và có nút tắt.")
        storage_form.addRow(
            "Âm thanh chuông", self._path_row(self.notification_sound, "sound"))

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if account:
            self.name.setText(account.get("name") or "")
            self.tiktok_url.setText(account.get("tiktok_url") or "")
            saved_profile = str(account.get("gpm_profile_id") or "").strip()
            profile_index = (
                self.gpm_profile_id.findData(saved_profile)
                if saved_profile else -1)
            if profile_index >= 0:
                self.gpm_profile_id.setCurrentIndex(profile_index)
            else:
                self.gpm_profile_id.setEditText(saved_profile)
            region = str(account.get("region") or "").upper()
            region_index = self.region.findData(region) if region else 0
            if region_index >= 0:
                self.region.setCurrentIndex(region_index)
            else:
                self.region.setEditText(region)
            self.hashtags.setText(account.get("hashtags") or "")
            self.daily_limit.setValue(int(account.get("daily_limit") or 0))
            self.speed.setValue(float(account.get("speed") or 1.0))
            self.zoom_width.setValue(int(account.get("zoom_width_percent") or 100))
            self.zoom_height.setValue(int(account.get("zoom_height_percent") or 100))
            self.trim_start.setValue(int(account.get("trim_start_seconds") or 0))
            self.trim_end.setValue(int(account.get("trim_end_seconds") or 0))
            split_enabled = account.get("split_enabled")
            self.split_enabled.setChecked(
                bool(split_enabled) if split_enabled is not None
                else bool(defaults.get("split_enabled", True)))
            overlay_enabled = account.get("overlay_enabled")
            self.overlay_enabled.setChecked(
                bool(overlay_enabled) if overlay_enabled is not None
                else bool(defaults.get("overlay_enabled", False)))
            self.background_mode.setCurrentIndex(max(0, self.background_mode.findData(
                str(account.get("background_path") or "").strip())))
            publish_enabled = account.get("publish_enabled")
            self.publish_enabled.setChecked(
                bool(publish_enabled) if publish_enabled is not None
                else bool(defaults.get("publish_enabled", False)))
            self.one_source_per_day.setChecked(
                bool(account.get("one_source_per_day")))
            self.caption_mode.setCurrentIndex(
                max(0, self.caption_mode.findData(account.get("caption_mode") or "")))
            self.caption_hashtags_only.setChecked(
                bool(account.get("caption_hashtags_only")))
            self.output_dir.setText(account.get("output_dir") or "")
            bell_enabled = account.get("bell_enabled")
            self.bell_enabled.setChecked(
                bool(bell_enabled) if bell_enabled is not None else True)
            self.notification_sound.setText(account.get("notification_sound") or "")
            self.delete_source_after_cut.setChecked(
                bool(account.get("delete_source_after_cut", 1)))
            self.delete_rendered_after_upload.setChecked(
                bool(account.get("delete_rendered_after_upload", 0)))
            self.download_quality.setCurrentIndex(max(0, self.download_quality.findData(
                str(account.get("download_quality") or ""))))

        # Known profiles: the user picks one. Without any profile list, keep the
        # old behaviour of a fresh uuid so adding accounts still works offline.
        if not self._gpm_profile_value() and not self.gpm_profile_id.count():
            self.gpm_profile_id.setEditText(str(uuid.uuid4()))

    def _gpm_profile_value(self) -> str:
        text = self.gpm_profile_id.currentText().strip()
        index = self.gpm_profile_id.findText(text, Qt.MatchFixedString)
        if index >= 0:
            return str(self.gpm_profile_id.itemData(index) or "").strip()
        return text

    def _path_row(self, edit: QLineEdit, kind: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("Chọn…")
        browse.clicked.connect(lambda _=False: self._browse(edit, kind))
        layout.addWidget(browse)
        return row

    def _browse(self, edit: QLineEdit, kind: str) -> None:
        if kind == "sound":
            path, _ = QFileDialog.getOpenFileName(
                self, "Chọn âm thanh chuông", edit.text(),
                "Âm thanh (*.wav *.mp3);;Tất cả file (*.*)")
        else:
            path = QFileDialog.getExistingDirectory(self, "Chọn thư mục", edit.text())
        if path:
            edit.setText(path)

    def _validate_and_accept(self) -> None:
        name = self.name.text().strip()
        if not name:
            self.name.setFocus()
            return
        if not self._gpm_profile_value():
            self.gpm_profile_id.setFocus()
            return
        region = self._region_code()
        if region is None:
            self.region.setFocus()
            return
        self.accept()

    def _region_code(self) -> str | None:
        text = self.region.currentText().strip()
        if not text:
            return ""
        index = self.region.findText(text, Qt.MatchFixedString)
        if index >= 0:
            return str(self.region.itemData(index) or "")
        if len(text) == 2 and text.isalpha():
            return text.upper()
        needle = text.casefold()
        matches = [
            index for index in range(self.region.count())
            if needle in self.region.itemText(index).casefold()
        ]
        if len(matches) == 1:
            return str(self.region.itemData(matches[0]) or "")
        return None

    def values(self) -> dict:
        return {
            "name": self.name.text().strip(),
            "tiktok_url": self.tiktok_url.text().strip(),
            "mode": "gpm",
            "endpoint": "",
            "gpm_profile_id": self._gpm_profile_value(),
            "region": self._region_code() or "",
            "hashtags": self.hashtags.text().strip(),
            "daily_limit": self.daily_limit.value(),
            "speed": self.speed.value(),
            "zoom_width_percent": self.zoom_width.value(),
            "zoom_height_percent": self.zoom_height.value(),
            "trim_start_seconds": self.trim_start.value(),
            "trim_end_seconds": self.trim_end.value(),
            "split_enabled": self.split_enabled.isChecked(),
            "overlay_enabled": self.overlay_enabled.isChecked(),
            "background_path": self.background_mode.currentData() or "",
            "publish_enabled": self.publish_enabled.isChecked(),
            "one_source_per_day": self.one_source_per_day.isChecked(),
            "caption_mode": self.caption_mode.currentData() or "",
            "caption_text": str(self._account.get("caption_text") or ""),
            "caption_hashtags_only": self.caption_hashtags_only.isChecked(),
            "ai_api_url": str(self._account.get("ai_api_url") or ""),
            "ai_api_key": str(self._account.get("ai_api_key") or ""),
            "ai_model": str(self._account.get("ai_model") or ""),
            "ai_system_prompt": str(self._account.get("ai_system_prompt") or ""),
            "output_dir": self.output_dir.text().strip(),
            "notification_sound": self.notification_sound.text().strip(),
            "bell_enabled": self.bell_enabled.isChecked(),
            "delete_source_after_cut": self.delete_source_after_cut.isChecked(),
            "delete_rendered_after_upload": self.delete_rendered_after_upload.isChecked(),
            "download_quality": str(self.download_quality.currentData() or ""),
        }
