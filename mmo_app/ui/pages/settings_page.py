from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...application import Application
from ...database import utc_now
from ...regions import COUNTRIES, region_display
from ...services import (
    DOWNLOAD_QUALITY_CHOICES,
    GpmLoginClient,
    delete_artifact_files,
    pipeline_has_active_jobs,
    save_gpm_profiles_cache,
)
from ...settings import DEFAULT_GPM_API_URL
from ..components import show_toast


_DEFAULT_SPLIT_THRESHOLDS = (300, 480, 900, 1080)


class SettingsPage(QWidget):
    binary_versions_checked = Signal(str, object)
    binary_install_finished = Signal(str, bool, str)
    gpm_profiles_loaded = Signal(bool, str)

    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self._build()
        self._load()
        self.binary_versions_checked.connect(
            self._on_binary_versions_checked)
        self.binary_install_finished.connect(
            self._on_binary_install_finished)
        self.gpm_profiles_loaded.connect(self._on_gpm_profiles_loaded)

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
        title = QLabel("Cài đặt")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Tuỳ chọn chung cho theo dõi và hệ thống. Cấu hình xử lý video/đăng TikTok "
            "nằm trong từng tài khoản TikTok.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        save = QPushButton("Lưu cài đặt")
        save.setObjectName("primaryButton")
        save.clicked.connect(self._save)
        header_layout.addWidget(save)
        layout.addWidget(header)

        layout.addWidget(self._build_general())
        layout.addWidget(self._build_split())
        layout.addWidget(self._build_tracking())
        layout.addWidget(self._build_caption())
        layout.addWidget(self._build_telegram())
        layout.addWidget(self._build_gpm())
        layout.addWidget(self._build_system())
        layout.addWidget(self._build_cleanup())
        layout.addStretch()

    def _section(self, title: str) -> tuple[QFrame, QFormLayout]:
        card = QFrame()
        card.setObjectName("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(20, 18, 20, 18)
        box.addWidget(QLabel(title, objectName="pageTitle"))
        form = QFormLayout()
        form.setSpacing(10)
        box.addLayout(form)
        return card, form

    def _build_general(self) -> QFrame:
        card, form = self._section("Chung")
        self.download_dir = QLineEdit()
        download_row = self._path_row(self.download_dir)
        form.addRow("Thư mục tải video", download_row)
        self.output_dir = QLineEdit()
        output_row = self._path_row(self.output_dir)
        form.addRow("Thư mục video mặc định", output_row)
        self.notification_bell_seconds = QSpinBox()
        self.notification_bell_seconds.setRange(1, 300)
        self.notification_bell_seconds.setSuffix(" giây")
        self.notification_bell_seconds.setToolTip(
            "Chuông lặp trong khoảng thời gian này rồi tự tắt; nút Tắt chuông vẫn dừng ngay.")
        form.addRow("Thời gian chuông", self.notification_bell_seconds)
        form.addRow("Cách nhận video mới", QLabel("WebSub (YouTube Push)"))
        return card

    def _build_split(self) -> QFrame:
        card, form = self._section("Cắt video tự động")
        self.split_thresholds: list[QSpinBox] = []
        self.split_averages: list[tuple[QSpinBox, QSpinBox]] = []
        for index, default in enumerate(_DEFAULT_SPLIT_THRESHOLDS):
            parts = index + 2
            threshold = QSpinBox()
            threshold.setRange(10, 21600)
            threshold.setSingleStep(30)
            threshold.setSuffix(" giây")
            threshold.setValue(default)
            self.split_thresholds.append(threshold)

            minutes = QSpinBox()
            minutes.setRange(0, 999)
            minutes.setSuffix(" phút")
            seconds = QSpinBox()
            seconds.setRange(0, 59)
            seconds.setSuffix(" giây")
            self.split_averages.append((minutes, seconds))

            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            row_layout.addWidget(threshold)
            row_layout.addWidget(QLabel("trung bình"))
            row_layout.addWidget(minutes)
            row_layout.addWidget(seconds)
            row_layout.addStretch()
            form.addRow(f"Chia {parts} phần từ", row)
        reset = QPushButton("Mặc định")
        reset.setToolTip("Đặt lại 4 mốc về 300 / 480 / 900 / 1080 giây")
        reset.clicked.connect(self._reset_split_thresholds)
        form.addRow("", reset)
        hint = QLabel(
            "Mốc tính trên thời lượng sau khi áp tốc độ của tài khoản "
            "(thời lượng gốc ÷ speed). Mặc định 300/480/900/1080 giây: dưới 300s "
            "thành 1 phần, từ 300s thành 2, từ 480s thành 3, từ 900s thành 4, "
            "từ 1080s thành 5 phần. Tắt chia phần trong cấu hình tài khoản thì "
            "luôn còn 1 phần. Thời gian trung bình (phút:giây) đặt riêng cho từng "
            "case 2/3/4/5 phần: 0:00 = tắt; khi đặt, tổng giữ lại = giá trị × số "
            "phần (sau speed và cắt đầu/cuối), phần dư cuối video bị bỏ."
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        return card

    def _reset_split_thresholds(self) -> None:
        for box, value in zip(self.split_thresholds, _DEFAULT_SPLIT_THRESHOLDS):
            box.setValue(value)

    def _build_tracking(self) -> QFrame:
        card, form = self._section("Theo dõi YouTube")
        self.public_domain = QLineEdit()
        self.public_domain.setPlaceholderText("https://mmo-webhook.example.com")
        form.addRow("Domain công khai (WebSub)", self.public_domain)
        self.webhook_host = QLineEdit()
        form.addRow("WebSub host", self.webhook_host)
        self.webhook_port = QSpinBox()
        self.webhook_port.setRange(1, 65535)
        form.addRow("WebSub port", self.webhook_port)
        self.webhook_random_port = QCheckBox(
            "Random port mỗi lần Bắt đầu (49152–65535)")
        self.webhook_random_port.setToolTip(
            "Bỏ qua port cố định ở trên; mỗi lần Bắt đầu hoặc lưu thay đổi "
            "WebSub sẽ chọn ngẫu nhiên một port trống từ 49152 đến 65535. "
            "Quick tunnel tự trỏ vào port thật đang lắng nghe.")
        self.webhook_random_port.toggled.connect(
            lambda checked: self.webhook_port.setEnabled(not checked))
        form.addRow("", self.webhook_random_port)
        self.cloudflare_quick_tunnel = QCheckBox(
            "Tự chạy Cloudflare quick tunnel và dùng URL cho WebSub")
        self.cloudflare_quick_tunnel.setToolTip(
            "Không cần tự chạy cloudflared hay nhập domain. URL trycloudflare.com "
            "được tạo mỗi lần bấm Bắt đầu và sẽ thay đổi khi khởi động lại.")
        form.addRow("", self.cloudflare_quick_tunnel)
        self.quick_tunnel_status = QLabel()
        self.quick_tunnel_status.setWordWrap(True)
        self.quick_tunnel_status.setObjectName("muted")
        form.addRow("Quick tunnel hiện tại", self.quick_tunnel_status)
        tunnel_hint = QLabel(
            "Bật mục này để app tự tải cloudflared (nếu chưa có), chạy quick "
            "tunnel và dùng URL công khai cho WebSub. Tắt để dùng domain HTTPS "
            "cố định ở ô phía trên. Thay đổi có hiệu lực sau khi Dừng và Bắt đầu."
        )
        tunnel_hint.setWordWrap(True)
        tunnel_hint.setObjectName("muted")
        form.addRow("", tunnel_hint)
        self.youtube_cookies = QLineEdit()
        self.youtube_cookies.setPlaceholderText("Đường dẫn youtube_cookies.txt (định dạng Netscape)")
        form.addRow("File cookie YouTube", self._file_row(self.youtube_cookies))
        cookie_hint = QLabel(
            "Dùng khi YouTube báo 'Sign in to confirm you're not a bot'. "
            "Để trống nếu không cần cookie."
        )
        cookie_hint.setWordWrap(True)
        cookie_hint.setObjectName("muted")
        form.addRow("", cookie_hint)
        self.download_quality = QComboBox()
        for label, value in DOWNLOAD_QUALITY_CHOICES:
            self.download_quality.addItem(label, value)
        form.addRow("Chất lượng tải video", self.download_quality)
        quality_hint = QLabel(
            "Video luôn được xử lý về 1080×1920. AV1 cho file nhỏ nhất, H.264 "
            "tương thích rộng, Tốt nhất có thể tải 1440p/4K và file rất lớn."
        )
        quality_hint.setWordWrap(True)
        quality_hint.setObjectName("muted")
        form.addRow("", quality_hint)
        self.youtube_notification_watch = QCheckBox(
            "Tải sớm theo thông báo YouTube trên Windows")
        self.youtube_notification_watch.setToolTip(
            "Đọc thông báo YouTube trong Windows Notification (Chrome, Edge, Cốc Cốc) "
            "để tải video ngay khi thông báo tới, kể cả khi WebSub chậm hơn. "
            "Chỉ áp dụng cho kênh đang theo dõi; video trùng với WebSub tự bỏ qua.")
        form.addRow("", self.youtube_notification_watch)
        notify_hint = QLabel(
            "Bật mục này để kiểm tra thông báo YouTube mỗi 3 giây và tải trước "
            "khi WebSub push tới. Trình duyệt cần bật thông báo cho YouTube; "
            "nếu không có thông báo, WebSub vẫn là nguồn chính."
        )
        notify_hint.setWordWrap(True)
        notify_hint.setObjectName("muted")
        form.addRow("", notify_hint)
        return card

    def _build_caption(self) -> QFrame:
        card, form = self._section("Caption mặc định")
        self.caption_mode = QComboBox()
        self.caption_mode.addItem("Caption cố định", "fixed")
        self.caption_mode.addItem("Sinh caption bằng AI", "ai")
        self.caption_mode.currentIndexChanged.connect(self._sync_caption_fields)
        form.addRow("Nguồn caption", self.caption_mode)
        self.caption_text = QPlainTextEdit()
        self.caption_text.setPlaceholderText(
            "Caption cố định, có thể nhiều dòng và kèm hashtag.")
        self.caption_text.setFixedHeight(80)
        form.addRow("Caption cố định", self.caption_text)
        self.ai_api_url = QLineEdit()
        self.ai_api_url.setPlaceholderText("https://api.deepseek.com/chat/completions")
        form.addRow("AI API URL", self.ai_api_url)
        self.ai_api_key = QLineEdit()
        self.ai_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ai_api_key.setPlaceholderText("API key dùng chung cho các tài khoản")
        form.addRow("AI API Key", self.ai_api_key)
        self.ai_model = QLineEdit()
        self.ai_model.setPlaceholderText("deepseek-chat")
        form.addRow("AI Model", self.ai_model)
        self.ai_system_prompt = QPlainTextEdit()
        self.ai_system_prompt.setPlaceholderText(
            "Bạn là trợ lý viết caption TikTok. Trả về caption hoàn chỉnh, có thể kèm hashtag.")
        self.ai_system_prompt.setFixedHeight(80)
        form.addRow("AI System prompt mặc định", self.ai_system_prompt)
        self.region_prompts_box = QWidget()
        region_box = QVBoxLayout(self.region_prompts_box)
        region_box.setContentsMargins(0, 0, 0, 0)
        region_box.setSpacing(8)
        self.region_prompt_rows_layout = QVBoxLayout()
        self.region_prompt_rows_layout.setSpacing(8)
        region_box.addLayout(self.region_prompt_rows_layout)
        add_region = QPushButton("+ Thêm thị trường")
        add_region.clicked.connect(lambda: self._add_region_prompt_row("", ""))
        region_box.addWidget(add_region)
        self._region_prompt_rows: list[dict] = []
        form.addRow("Prompt theo thị trường", self.region_prompts_box)
        region_hint = QLabel(
            "Tài khoản TikTok dùng Region để chọn prompt theo thị trường. "
            "Để trống prompt = thị trường đó dùng prompt mặc định."
        )
        region_hint.setWordWrap(True)
        region_hint.setObjectName("muted")
        form.addRow("", region_hint)
        hint = QLabel(
            "Tài khoản TikTok chọn nguồn caption; caption cố định và cấu hình AI "
            "dùng chung ở đây. Tài khoản để trống nguồn caption sẽ theo mặc định này."
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        return card

    def _build_telegram(self) -> QFrame:
        card, form = self._section("Thông báo Telegram")
        self.telegram_bot_token = QLineEdit()
        self.telegram_bot_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.telegram_bot_token.setPlaceholderText("123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ")
        form.addRow("Bot token", self.telegram_bot_token)
        self.telegram_chat_id = QLineEdit()
        self.telegram_chat_id.setPlaceholderText("Chat ID hoặc @ten_channel")
        form.addRow("Chat ID", self.telegram_chat_id)
        telegram_hint = QLabel(
            "Chỉ tính video đăng sau khi lưu cấu hình này. Gửi tin "
            "\"Thông báo đã đăng\" khi đủ phần của một video, sau 2 giờ 15 phút "
            "gửi \"Thông báo kiểm tra\". Tạm dừng app thì ngừng gửi. Để trống để tắt."
        )
        telegram_hint.setWordWrap(True)
        telegram_hint.setObjectName("muted")
        form.addRow("", telegram_hint)
        return card

    def _add_region_prompt_row(self, code: str = "", prompt: str = "") -> None:
        row = QFrame()
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)
        header = QHBoxLayout()
        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.NoInsert)
        combo.setMaxVisibleItems(12)
        combo.addItem("Chọn thị trường", "")
        for country_code, name in COUNTRIES:
            combo.addItem(region_display(country_code, name), country_code)
        completer = QCompleter(combo.model(), combo)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.setCompletionMode(QCompleter.PopupCompletion)
        combo.setCompleter(completer)
        if combo.lineEdit():
            combo.lineEdit().setPlaceholderText(
                "Tìm theo mã hoặc tên quốc gia")
        header.addWidget(combo, 1)
        delete = QPushButton("Xoá")
        delete.setObjectName("dangerButton")
        delete.clicked.connect(lambda: self._remove_region_prompt_row(row))
        header.addWidget(delete)
        row_layout.addLayout(header)
        editor = QPlainTextEdit()
        editor.setPlaceholderText("Prompt riêng cho thị trường này...")
        editor.setFixedHeight(80)
        row_layout.addWidget(editor)
        self.region_prompt_rows_layout.addWidget(row)
        entry = {"row": row, "combo": combo, "editor": editor}
        self._region_prompt_rows.append(entry)
        if code:
            index = combo.findData(code.upper())
            if index >= 0:
                combo.setCurrentIndex(index)
            else:
                combo.setEditText(code.upper())
        if prompt:
            editor.setPlainText(prompt)

    def _remove_region_prompt_row(self, row: QFrame) -> None:
        entry = next(
            (item for item in self._region_prompt_rows
             if item["row"] is row), None)
        if entry is None:
            return
        if entry["editor"].toPlainText().strip():
            answer = QMessageBox.question(
                self,
                "Xoá prompt thị trường",
                "Xoá prompt đang nhập cho thị trường này?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._region_prompt_rows.remove(entry)
        row.setParent(None)
        row.deleteLater()

    def _set_region_prompts(self, prompts: dict) -> None:
        for entry in list(self._region_prompt_rows):
            entry["row"].setParent(None)
            entry["row"].deleteLater()
        self._region_prompt_rows.clear()
        order = {code: index for index, (code, _name) in enumerate(COUNTRIES)}
        for code in sorted(
                prompts,
                key=lambda value: (order.get(value, len(order)), value)):
            prompt = str(prompts.get(code) or "").strip()
            if prompt:
                self._add_region_prompt_row(code, prompt)

    @staticmethod
    def _region_prompt_code(combo: QComboBox) -> str | None:
        text = combo.currentText().strip()
        if not text:
            return None
        index = combo.findText(text, Qt.MatchFixedString)
        if index >= 0:
            return str(combo.itemData(index) or "") or None
        if len(text) == 2 and text.isalpha():
            return text.upper()
        needle = text.casefold()
        matches = [
            index for index in range(1, combo.count())
            if needle in combo.itemText(index).casefold()
        ]
        if len(matches) == 1:
            return str(combo.itemData(matches[0]) or "") or None
        return None

    def _collect_region_prompts(self) -> tuple[dict[str, str], str]:
        prompts: dict[str, str] = {}
        for entry in self._region_prompt_rows:
            prompt = entry["editor"].toPlainText().strip()
            if not prompt:
                continue
            code = self._region_prompt_code(entry["combo"])
            if code is None:
                return {}, (
                    "Chọn thị trường cho dòng prompt hoặc xoá text của dòng đó.")
            if code in prompts:
                return {}, (
                    f"Thị trường {code} bị lặp; mỗi thị trường chỉ một prompt.")
            prompts[code] = prompt
        return prompts, ""

    def _sync_caption_fields(self) -> None:
        is_fixed = self.caption_mode.currentData() == "fixed"
        self.caption_text.setEnabled(is_fixed)
        for widget in (self.ai_api_url, self.ai_api_key, self.ai_model, self.ai_system_prompt):
            widget.setEnabled(not is_fixed)
        self.region_prompts_box.setEnabled(not is_fixed)

    def _build_gpm(self) -> QFrame:
        card, form = self._section("GPM profile")
        self.gpm_exe_path = QLineEdit()
        self.gpm_exe_path.setPlaceholderText(
            r"C:\Users\<user>\AppData\Local\Programs\GPMLogin\GPMLogin.exe")
        form.addRow("Đường dẫn GPMLogin.exe",
                    self._file_row(self.gpm_exe_path))
        self.gpm_api_url = QLineEdit()
        form.addRow("GPM API URL", self.gpm_api_url)
        self.gpm_reclaim = QCheckBox("Tự đóng/mở lại profile GPM khi đang bận")
        form.addRow("", self.gpm_reclaim)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        self.gpm_load_profiles = QPushButton("Tải danh sách profile")
        self.gpm_load_profiles.clicked.connect(self._load_gpm_profiles)
        row_layout.addWidget(self.gpm_load_profiles)
        row_layout.addStretch()
        form.addRow("", row)
        self.gpm_profiles = QPlainTextEdit()
        self.gpm_profiles.setReadOnly(True)
        self.gpm_profiles.setFixedHeight(110)
        self.gpm_profiles.setPlaceholderText(
            "Danh sách profile (tên — ID) đọc từ GPM Login đang chạy.")
        form.addRow("Danh sách profile", self.gpm_profiles)
        hint = QLabel(
            "Lưu đường dẫn GPMLogin.exe để app tự đọc cổng API thật trong "
            "api_port.dat cạnh file exe và cập nhật GPM API URL. App không tự "
            "mở GPMLogin; hãy mở GPMLogin trước khi tải danh sách profile."
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        return card

    def _load_gpm_profiles(self) -> None:
        api_url = GpmLoginClient.api_url_with_local_port(
            self.gpm_api_url.text().strip() or DEFAULT_GPM_API_URL,
            self.gpm_exe_path.text().strip())
        self.gpm_load_profiles.setEnabled(False)
        if not self.gpm_profiles.toPlainText().strip():
            self.gpm_profiles.setPlainText("Đang tải danh sách profile…")
        threading.Thread(
            target=self._load_gpm_profiles_worker,
            args=(api_url,),
            name="gpm-profiles",
            daemon=True,
        ).start()

    def _load_gpm_profiles_worker(self, api_url: str) -> None:
        try:
            profiles = GpmLoginClient(api_url).list_profiles()
        except Exception as exc:
            self.gpm_profiles_loaded.emit(False, str(exc))
            return
        save_gpm_profiles_cache(self.application.settings, profiles)
        lines = [
            f"{profile.get('name') or '(không tên)'}  —  {profile.get('id') or ''}"
            for profile in profiles
        ]
        self.gpm_profiles_loaded.emit(
            True, "\n".join(lines) if lines else "GPM Login chưa có profile nào.")

    def _on_gpm_profiles_loaded(self, ok: bool, text: str) -> None:
        self.gpm_load_profiles.setEnabled(True)
        if ok:
            self.gpm_profiles.setPlainText(text)
        elif self.gpm_profiles.toPlainText().strip() in {
                "", "Đang tải danh sách profile…"}:
            self.gpm_profiles.setPlainText(
                f"Không tải được danh sách profile: {text}")
        show_toast(
            self, "Đã tải danh sách profile GPM." if ok
            else f"Lỗi tải danh sách GPM: {text}",
            "success" if ok else "error", 6000)

    def _build_system(self) -> QFrame:
        card, form = self._section("Hệ thống")
        self.video_encoder = QComboBox()
        self.video_encoder.addItem("Tự động (GPU nếu có, fallback CPU)", "auto")
        self.video_encoder.addItem("NVIDIA — CUDA CQ23 (chất lượng cao)", "cuda")
        self.video_encoder.addItem("NVIDIA — CUDA CQ27 (file nhỏ hơn)", "cuda_cq27")
        self.video_encoder.addItem("NVIDIA — CUDA CQ27 + max 2.5M (nhỏ nhất)", "cuda_cq27_max")
        self.video_encoder.addItem("CPU — libx264", "cpu")
        self.video_encoder.addItem("Intel — Quick Sync (QSV)", "intel")
        self.video_encoder.addItem("AMD — AMF", "amd")
        form.addRow("Bộ mã hóa video", self.video_encoder)
        encoder_hint = QLabel(
            "3 mức CUDA dùng cùng pipeline GPU, khác CQ/bitrate: CQ23 đẹp nhất, "
            "CQ27 nhỏ hơn, CQ27 + max 2.5 Mbps nhỏ nhất cho upload chậm. "
            "GPU lỗi sẽ tự chạy lại bằng CPU."
        )
        encoder_hint.setWordWrap(True)
        encoder_hint.setObjectName("muted")
        form.addRow("", encoder_hint)
        self.ytdlp_update_mode = QComboBox()
        self._fill_update_modes(self.ytdlp_update_mode)
        form.addRow("Cập nhật yt-dlp", self.ytdlp_update_mode)
        self.cloudflared_update_mode = QComboBox()
        self._fill_update_modes(self.cloudflared_update_mode)
        form.addRow("Cập nhật cloudflared", self.cloudflared_update_mode)
        update_hint = QLabel(
            "Mỗi binary chọn riêng: Tắt, Chỉ kiểm tra và báo, hoặc Tự tải và cài. "
            "Chế độ kiểm tra hiện nút Cập nhật ở thanh trạng thái; không tự cài. "
            "Kiểm tra tối đa 1 lần/ngày (ngày UTC). cloudflared không tự thay "
            "khi quick tunnel đang chạy; nút Cập nhật sẽ dừng tunnel, cài rồi "
            "bật lại."
        )
        update_hint.setWordWrap(True)
        update_hint.setObjectName("muted")
        form.addRow("", update_hint)
        self.binary_version_status: dict[str, QLabel] = {}
        self.binary_check_buttons: dict[str, QPushButton] = {}
        self.binary_install_buttons: dict[str, QPushButton] = {}
        for name in ("yt-dlp", "cloudflared"):
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            status = QLabel("Chưa kiểm tra.")
            status.setWordWrap(True)
            status.setObjectName("muted")
            check = QPushButton("Kiểm tra")
            check.clicked.connect(
                lambda _=False, n=name: self._check_binary_version(n))
            install = QPushButton("Cập nhật ngay")
            install.setObjectName("primaryButton")
            install.setVisible(False)
            install.clicked.connect(
                lambda _=False, n=name: self._install_binary_now(n))
            row_layout.addWidget(status, 1)
            row_layout.addWidget(check)
            row_layout.addWidget(install)
            form.addRow(name, row)
            self.binary_version_status[name] = status
            self.binary_check_buttons[name] = check
            self.binary_install_buttons[name] = install
        self.max_download_workers = QSpinBox()
        self.max_download_workers.setRange(1, 10)
        form.addRow("Số video tải đồng thời", self.max_download_workers)
        self.max_process_workers = QSpinBox()
        self.max_process_workers.setRange(1, 10)
        form.addRow("Số video xử lý đồng thời", self.max_process_workers)
        self.max_upload_workers = QSpinBox()
        self.max_upload_workers.setRange(1, 10)
        form.addRow("Số tài khoản đăng đồng thời", self.max_upload_workers)
        self.failed_job_policy = QComboBox()
        self.failed_job_policy.addItem(
            "Tự thử lại job lỗi (tối đa 3 lần)", "retry")
        self.failed_job_policy.addItem(
            "Dừng job, chờ Thử lại/Bỏ qua", "manual")
        self.failed_job_policy.addItem(
            "Tự hủy job lỗi, chạy job tiếp theo", "skip")
        self.failed_job_policy.setToolTip(
            "Áp dụng khi job lỗi (ví dụ ffmpeg trả mã lỗi). Job lỗi luôn rời "
            "worker ngay; các job khác vẫn tiếp tục chạy.")
        form.addRow("Khi job lỗi", self.failed_job_policy)
        hint = QLabel(
            "Cấu hình xử lý video và đăng TikTok (tốc độ, zoom, cắt phần, "
            "quyền đăng, output, chuông) được quản lý trong từng tài khoản TikTok. "
            "Caption cố định và AI nằm ở mục Caption mặc định phía trên."
        )
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        return card

    def _build_cleanup(self) -> QFrame:
        card, form = self._section("Dọn dẹp file")
        hint = QLabel(
            "Chỉ dùng khi không có job đang chạy hoặc chờ. Hai nút chỉ xóa "
            "file trên đĩa, không xóa lịch sử trong DB.")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        form.addRow("", hint)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        download = QPushButton("Xóa tất cả video gốc đã tải")
        download.setObjectName("dangerButton")
        download.clicked.connect(
            lambda _=False: self._cleanup_files("download"))
        rendered = QPushButton("Xóa tất cả video đã cắt")
        rendered.setObjectName("dangerButton")
        rendered.clicked.connect(
            lambda _=False: self._cleanup_files("rendered"))
        row_layout.addWidget(download)
        row_layout.addWidget(rendered)
        row_layout.addStretch()
        form.addRow("", row)
        return card

    def _cleanup_files(self, kind: str) -> None:
        label = "video gốc đã tải" if kind == "download" else "video đã cắt"
        if (self.application.pipeline.is_alive
                and pipeline_has_active_jobs(self.application.database)):
            show_toast(
                self,
                "Còn job đang chạy hoặc chờ. Chờ pipeline rảnh rồi dọn.",
                "warning", 6000)
            return
        answer = QMessageBox.question(
            self, "Dọn dẹp file",
            f"Xóa tất cả {label} trên đĩa?\n\n"
            "Thao tác này không thể hoàn tác.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        deleted = delete_artifact_files(self.application.database, kind)
        show_toast(self, f"Đã xóa {deleted} file {label}.", "success", 6000)

    @staticmethod
    def _fill_update_modes(combo: QComboBox) -> None:
        combo.addItem("Tắt", "off")
        combo.addItem("Chỉ kiểm tra và báo", "check")
        combo.addItem("Tự tải và cài", "auto")

    def _check_binary_version(self, name: str) -> None:
        self.binary_check_buttons[name].setEnabled(False)
        self.binary_install_buttons[name].setVisible(False)
        self.binary_version_status[name].setText("Đang kiểm tra GitHub…")
        threading.Thread(
            target=self._check_binary_version_worker,
            args=(name,),
            name="binary-version-check",
            daemon=True,
        ).start()

    def _check_binary_version_worker(self, name: str) -> None:
        try:
            results = self.application.check_binary_versions_now([name])
            result = results[0] if results else {
                "name": name, "error": "không có kết quả"}
        except Exception as exc:
            result = {"name": name, "error": str(exc)}
        self.binary_versions_checked.emit(name, result)

    def _on_binary_versions_checked(self, name: str, result: dict) -> None:
        self.binary_check_buttons[name].setEnabled(True)
        install = self.binary_install_buttons[name]
        if result.get("error"):
            self.binary_version_status[name].setText(
                f"Lỗi: {result['error']}")
            install.setVisible(False)
            return
        installed = result.get("installed") or "chưa có binary"
        latest = result.get("latest") or "không rõ"
        self.binary_version_status[name].setText(
            f"hiện tại {installed} · mới nhất {latest}")
        install.setText("Cập nhật ngay")
        install.setEnabled(True)
        install.setVisible(bool(result.get("update_available")))

    def _install_binary_now(self, name: str) -> None:
        button = self.binary_install_buttons[name]
        button.setEnabled(False)
        button.setText("Đang cập nhật…")
        threading.Thread(
            target=self._install_binary_now_worker,
            args=(name,),
            name="binary-install-now",
            daemon=True,
        ).start()

    def _install_binary_now_worker(self, name: str) -> None:
        try:
            ok, message = self.application.install_pending_binary_updates(
                [name])
        except Exception as exc:
            self.binary_install_finished.emit(name, False, str(exc))
        else:
            self.binary_install_finished.emit(name, ok, message)

    def _on_binary_install_finished(self, name: str, ok: bool,
                                    message: str) -> None:
        show_toast(
            self, message or "Đã cập nhật binary.",
            "success" if ok else "error", 6000)
        self.binary_version_status[name].setText(message)
        button = self.binary_install_buttons[name]
        labels = self.application.pending_binary_update_labels([name])
        if labels:
            button.setText("Cập nhật ngay")
            button.setEnabled(True)
            button.setVisible(True)
        else:
            button.setVisible(False)

    def _path_row(self, edit: QLineEdit) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("Chọn…")
        browse.clicked.connect(lambda _=False, e=edit: self._browse(e))
        layout.addWidget(browse)
        return row

    def _file_row(self, edit: QLineEdit) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("Chọn file…")
        browse.clicked.connect(lambda _=False, e=edit: self._browse_file(e))
        layout.addWidget(browse)
        return row

    def _browse(self, edit: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "Chọn thư mục", edit.text())
        if path:
            edit.setText(path)

    def _browse_file(self, edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Chọn file cookie YouTube", edit.text(), "Cookie (*.txt);;Tất cả (*)")
        if path:
            edit.setText(path)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        # Tunnel may have been created or recreated since the page was built.
        self.quick_tunnel_status.setText(
            self.application.tunnel.status_text())

    def _load(self) -> None:
        s = self.application.settings
        self.download_dir.setText(s.download_dir)
        self.output_dir.setText(s.output_dir)
        self.notification_bell_seconds.setValue(int(s.notification_bell_seconds))
        thresholds = list(getattr(s, "split_threshold_seconds", None) or [])
        for index, box in enumerate(self.split_thresholds):
            if index < len(thresholds):
                box.setValue(int(thresholds[index]))
        averages = list(
            getattr(s, "split_average_seconds_by_parts", None) or [])
        for index, (minutes, seconds) in enumerate(self.split_averages):
            total = max(0, int(averages[index] if index < len(averages) else 0))
            minutes.setValue(total // 60)
            seconds.setValue(total % 60)
        self.public_domain.setText(s.public_domain)
        self.webhook_host.setText(s.webhook_host)
        self.webhook_port.setValue(s.webhook_port)
        self.webhook_random_port.setChecked(bool(s.webhook_random_port))
        self.webhook_port.setEnabled(not s.webhook_random_port)
        self.cloudflare_quick_tunnel.setChecked(
            bool(s.cloudflare_quick_tunnel))
        self.quick_tunnel_status.setText(
            s.quick_tunnel_url or "Chưa chạy (bật quick tunnel rồi bấm Bắt đầu)")
        self.ytdlp_update_mode.setCurrentIndex(max(
            0, self.ytdlp_update_mode.findData(s.ytdlp_update_mode)))
        self.cloudflared_update_mode.setCurrentIndex(max(
            0, self.cloudflared_update_mode.findData(
                s.cloudflared_update_mode)))
        self.youtube_cookies.setText(s.youtube_cookies_path)
        self.youtube_notification_watch.setChecked(
            bool(s.youtube_notification_watch))
        self.download_quality.setCurrentIndex(
            max(0, self.download_quality.findData(s.download_quality)))
        self.caption_mode.setCurrentIndex(max(0, self.caption_mode.findData(s.caption_mode)))
        self.caption_text.setPlainText(s.caption_text)
        self.ai_api_url.setText(s.ai_api_url)
        self.ai_api_key.setText(s.ai_api_key)
        self.ai_model.setText(s.ai_model)
        self.ai_system_prompt.setPlainText(s.ai_system_prompt)
        self.telegram_bot_token.setText(s.telegram_bot_token)
        self.telegram_chat_id.setText(s.telegram_chat_id)
        self._set_region_prompts(
            getattr(s, "ai_system_prompts", None) or {})
        self._sync_caption_fields()
        self.video_encoder.setCurrentIndex(max(0, self.video_encoder.findData(s.video_encoder)))
        self.gpm_exe_path.setText(s.gpm_exe_path)
        self.gpm_api_url.setText(s.gpm_api_url)
        self.gpm_reclaim.setChecked(bool(s.gpm_reclaim_profile_in_use))
        self.max_download_workers.setValue(int(s.max_download_workers))
        self.max_process_workers.setValue(int(s.max_process_workers))
        self.max_upload_workers.setValue(s.max_upload_workers)
        self.failed_job_policy.setCurrentIndex(max(
            0, self.failed_job_policy.findData(s.failed_job_policy)))

    def _save(self) -> None:
        s = self.application.settings
        previous_telegram = (
            s.telegram_bot_token, s.telegram_chat_id)
        cookies_path = self.youtube_cookies.text().strip()
        if cookies_path and not Path(cookies_path).is_file():
            show_toast(self, "Không tìm thấy file cookie YouTube.", "error")
            return
        region_prompts, region_error = self._collect_region_prompts()
        if region_error:
            show_toast(self, region_error, "error")
            return
        websub_changed = (
            s.public_domain != self.public_domain.text().strip()
            or s.webhook_host != self.webhook_host.text().strip()
            or s.webhook_port != self.webhook_port.value()
            or s.webhook_random_port != self.webhook_random_port.isChecked()
        )
        s.download_dir = self.download_dir.text().strip()
        s.output_dir = self.output_dir.text().strip()
        s.notification_bell_seconds = self.notification_bell_seconds.value()
        s.split_threshold_seconds = [box.value() for box in self.split_thresholds]
        s.split_average_seconds_by_parts = [
            minutes.value() * 60 + seconds.value()
            for minutes, seconds in self.split_averages]
        s.public_domain = self.public_domain.text().strip().rstrip("/")
        s.webhook_host = self.webhook_host.text().strip() or "127.0.0.1"
        s.webhook_port = self.webhook_port.value()
        s.webhook_random_port = self.webhook_random_port.isChecked()
        s.cloudflare_quick_tunnel = self.cloudflare_quick_tunnel.isChecked()
        s.ytdlp_update_mode = self.ytdlp_update_mode.currentData() or "off"
        s.cloudflared_update_mode = (
            self.cloudflared_update_mode.currentData() or "off")
        s.youtube_cookies_path = cookies_path
        s.youtube_notification_watch = self.youtube_notification_watch.isChecked()
        s.download_quality = self.download_quality.currentData() or "best"
        s.caption_mode = self.caption_mode.currentData() or "fixed"
        s.caption_text = self.caption_text.toPlainText().strip()
        s.ai_api_url = self.ai_api_url.text().strip()
        s.ai_api_key = self.ai_api_key.text().strip()
        s.ai_model = self.ai_model.text().strip()
        s.ai_system_prompt = self.ai_system_prompt.toPlainText().strip()
        s.telegram_bot_token = self.telegram_bot_token.text().strip()
        s.telegram_chat_id = self.telegram_chat_id.text().strip()
        telegram_changed = (
            previous_telegram != (s.telegram_bot_token, s.telegram_chat_id))
        if telegram_changed:
            s.telegram_enabled_at = (
                utc_now() if self.application.telegram.configured else "")
            self.application.telegram.forget_pending()
        s.ai_system_prompts = region_prompts
        s.video_encoder = self.video_encoder.currentData()
        s.gpm_exe_path = self.gpm_exe_path.text().strip()
        api_url = self.gpm_api_url.text().strip() or DEFAULT_GPM_API_URL
        s.gpm_api_url = GpmLoginClient.api_url_with_local_port(
            api_url, s.gpm_exe_path)
        self.gpm_api_url.setText(s.gpm_api_url)
        s.gpm_reclaim_profile_in_use = self.gpm_reclaim.isChecked()
        s.max_download_workers = self.max_download_workers.value()
        s.max_process_workers = self.max_process_workers.value()
        s.max_upload_workers = self.max_upload_workers.value()
        s.failed_job_policy = self.failed_job_policy.currentData() or "retry"
        s.save()
        self.application.refresh_binary_update_schedule()
        self.application.refresh_youtube_notification_watch()
        self.application.refresh_telegram()
        if telegram_changed and self.application.telegram.configured:
            self.application.telegram.send_test()
        if websub_changed and self.application.started:
            self.application.restart_websub()
        show_toast(self, "Đã lưu cài đặt.", "success")
