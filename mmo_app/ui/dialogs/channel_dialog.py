from __future__ import annotations

import re
from collections.abc import Callable

from PySide6.QtCore import (
    QObject,
    QRectF,
    QRunnable,
    QSettings,
    QThreadPool,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...services import (
    WEEKDAY_NAMES,
    normalize_post_weekdays,
    normalize_skip_hours,
    parse_post_weekdays,
    parse_skip_hours,
)
from ..theme.tokens import TOKENS, ThemeMode


def _theme_tokens() -> dict[str, str]:
    mode = QSettings("MMOApp", "MMOApp").value("ui/theme", ThemeMode.LIGHT.value)
    try:
        return TOKENS[ThemeMode(mode)]
    except ValueError:
        return TOKENS[ThemeMode.LIGHT]


def _minutes_text(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_text(text: str) -> int | None:
    match = re.fullmatch(r"(\d{2}):(\d{2})", text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


class _TimeEdit(QLineEdit):
    def __init__(self, minutes: int):
        super().__init__(_minutes_text(minutes))
        self.setInputMask("00:00;_")
        self.setAlignment(Qt.AlignCenter)
        self.setFixedWidth(70)
        self.setMinimumHeight(self.sizeHint().height())
        self._fresh_focus = False

    def focusInEvent(self, event) -> None:  # type: ignore[override]
        super().focusInEvent(event)
        self._fresh_focus = True
        self.selectAll()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        # First click selects the whole HH:MM so typing replaces it.
        if self._fresh_focus:
            self._fresh_focus = False
            self.selectAll()
            event.accept()
            return
        super().mousePressEvent(event)


class _SkipHourRow(QWidget):
    changed = Signal()

    def __init__(self, start: int, end: int):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.start = _TimeEdit(start)
        self.end = _TimeEdit(end)
        self.start.setAccessibleName("Giờ bắt đầu khung bỏ qua")
        self.end.setAccessibleName("Giờ kết thúc khung bỏ qua")
        self.overnight = QLabel("qua đêm")
        self.overnight.setObjectName("muted")
        self.remove = QPushButton("✕")
        self.remove.setObjectName("tableActionButton")
        self.remove.setFixedSize(24, 24)
        self.remove.setToolTip("Xóa khung giờ này")
        self.remove.setAccessibleName("Xóa khung giờ bỏ qua")
        layout.addWidget(QLabel("Từ"))
        layout.addWidget(self.start)
        layout.addWidget(QLabel("đến"))
        layout.addWidget(self.end)
        layout.addWidget(self.overnight)
        layout.addStretch()
        layout.addWidget(self.remove)
        self.start.textChanged.connect(self._sync)
        self.end.textChanged.connect(self._sync)
        self._sync()

    def _sync(self, *_args) -> None:
        minutes = self.minutes()
        self.overnight.setVisible(minutes is not None and minutes[1] < minutes[0])
        for edit, valid in ((self.start, _parse_text(self.start.text()) is not None),
                            (self.end, _parse_text(self.end.text()) is not None)):
            edit.setProperty("invalid", not valid)
            edit.style().unpolish(edit)
            edit.style().polish(edit)
        self.changed.emit()

    def minutes(self) -> tuple[int, int] | None:
        start = _parse_text(self.start.text())
        end = _parse_text(self.end.text())
        if start is None or end is None:
            return None
        return start, end

    def text(self) -> str | None:
        minutes = self.minutes()
        if minutes is None:
            return None
        return f"{_minutes_text(minutes[0])}-{_minutes_text(minutes[1])}"


class _DayStrip(QWidget):
    """24-hour preview with blocked ranges filled in the primary color."""

    def __init__(self):
        super().__init__()
        self._ranges: list[tuple[int, int]] = []
        self.setFixedHeight(34)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_ranges(self, ranges: list[tuple[int, int]]) -> None:
        self._ranges = list(ranges)
        self.update()

    def _blocked(self, minute: int) -> bool:
        for start, end in self._ranges:
            if start == end:
                continue
            if start < end:
                if start <= minute < end:
                    return True
            elif minute >= start or minute < end:
                return True
        return False

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        tokens = _theme_tokens()
        width = self.width()
        bar_height = 16
        cell = width / 48
        painter.setPen(Qt.NoPen)
        for index in range(48):
            color = tokens["primary"] if self._blocked(index * 30 + 15) else tokens["surface_alt"]
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(
                QRectF(index * cell + 0.5, 0, max(1.0, cell - 1.0), bar_height), 2, 2)
        painter.setPen(QColor(tokens["muted"]))
        font = painter.font()
        font.setPointSizeF(max(6.0, font.pointSizeF() - 2))
        painter.setFont(font)
        for hour in (0, 6, 12, 18, 24):
            x = hour / 24 * width
            if hour == 0:
                rect, align = QRectF(0, bar_height + 1, 40, 14), Qt.AlignLeft
            elif hour == 24:
                rect, align = QRectF(x - 40, bar_height + 1, 40, 14), Qt.AlignRight
            else:
                rect, align = QRectF(x - 20, bar_height + 1, 40, 14), Qt.AlignHCenter
            painter.drawText(rect, align | Qt.AlignVCenter, f"{hour:02d}")
        painter.end()


class SkipHoursEditor(QWidget):
    """One row per skip range; stores the canonical HH:MM-HH:MM string."""

    def __init__(self):
        super().__init__()
        self.setMinimumWidth(300)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self._placeholder = QLabel("Không chặn khung giờ nào.")
        self._placeholder.setObjectName("muted")
        outer.addWidget(self._placeholder)

        self._rows_host = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(6)
        outer.addWidget(self._rows_host)

        self._add_button = QPushButton("+ Thêm khung")
        self._add_button.clicked.connect(lambda: self._add_row(*self._next_range()))
        outer.addWidget(self._add_button)

        self._strip = _DayStrip()
        outer.addWidget(self._strip)

        self._rows: list[_SkipHourRow] = []
        self.setToolTip(
            "Video nhận được (WebSub/thông báo) trong các khung giờ này "
            "(UTC+7) sẽ bị bỏ qua, không tải. Khung qua nửa đêm như "
            "22:00-06:00 tính từ 22:00 hôm nay đến 06:00 hôm sau.")
        self._sync_state()

    def set_hours(self, raw: str) -> None:
        for row in list(self._rows):
            self._remove_row(row)
        try:
            ranges = parse_skip_hours(raw)
        except ValueError:
            ranges = []
        for start, end in ranges:
            self._add_row(start, end)
        self._sync_state()

    def hours_text(self) -> str:
        parts: list[str] = []
        for row in self._rows:
            text = row.text()
            if text is None:
                raise ValueError(
                    "Khung giờ không hợp lệ. Nhập giờ dạng HH:MM, từ 00:00 đến 23:59.")
            parts.append(text)
        return normalize_skip_hours(", ".join(parts))

    def focus_invalid(self) -> None:
        for row in self._rows:
            minutes = row.minutes()
            if minutes is None or minutes[0] == minutes[1]:
                row.start.setFocus()
                return
        (self._rows[0].start if self._rows else self._add_button).setFocus()

    def _next_range(self) -> tuple[int, int]:
        for row in reversed(self._rows):
            minutes = row.minutes()
            if minutes is not None:
                return minutes[1], (minutes[1] + 60) % 1440
        return 0, 60

    def _add_row(self, start: int, end: int) -> None:
        row = _SkipHourRow(start, end)
        row.changed.connect(self._sync_state)
        row.remove.clicked.connect(lambda *_: self._remove_row(row))
        self._rows.append(row)
        self._rows_layout.addWidget(row)
        self._sync_state()

    def _remove_row(self, row: _SkipHourRow) -> None:
        self._rows.remove(row)
        self._rows_layout.removeWidget(row)
        row.deleteLater()
        self._sync_state()

    def _sync_state(self) -> None:
        has_rows = bool(self._rows)
        self._placeholder.setVisible(not has_rows)
        self._rows_host.setVisible(has_rows)
        self._strip.set_ranges(
            minutes for row in self._rows if (minutes := row.minutes()) is not None)


class _WorkerSignals(QObject):
    resolved = Signal(str, str, str)
    failed = Signal(str)


class _ResolveWorker(QRunnable):
    def __init__(self, resolver: Callable[[str], tuple[str, str, str]], url: str):
        super().__init__()
        self.resolver = resolver
        self.url = url
        self.signals = _WorkerSignals()

    def run(self) -> None:
        try:
            channel_id, title, normalized_url = self.resolver(self.url)
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        else:
            self.signals.resolved.emit(channel_id, title, normalized_url)


class WeekdayPicker(QWidget):
    """Tick the YouTube publish weekdays to accept; none ticked means every day."""

    SHORT_LABELS = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")

    def __init__(self):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self._boxes: list[QCheckBox] = []
        for index, (short, full) in enumerate(zip(self.SHORT_LABELS, WEEKDAY_NAMES)):
            box = QCheckBox(short)
            box.setToolTip(f"Chỉ nhận video nhận được vào {full}")
            box.setAccessibleName(f"Nhận video nhận được {full}")
            layout.addWidget(box)
            self._boxes.append(box)
        layout.addStretch()
        self.setToolTip(
            "Tích các thứ được nhận video; bỏ trống = nhận mọi ngày. "
            "Ngày tính theo giờ nhận video (UTC+7).")

    def set_days(self, raw: str) -> None:
        try:
            days = set(parse_post_weekdays(raw))
        except ValueError:
            days = set()
        for index, box in enumerate(self._boxes):
            box.setChecked(index in days)

    def days_text(self) -> str:
        return normalize_post_weekdays(",".join(
            str(index) for index, box in enumerate(self._boxes) if box.isChecked()))


class ChannelDialog(QDialog):
    """Paste a YouTube channel URL, resolve it, and link it to a TikTok account."""

    def __init__(self, accounts: list[dict], resolver: Callable[[str], tuple[str, str, str]],
                 parent=None, channel: dict | None = None):
        super().__init__(parent)
        self.resolver = resolver
        self._account_id: int | None = None
        self._segment_seconds = None
        self._editing = channel is not None
        self._channel = channel or {}
        self._account_rows = {int(account["id"]): account for account in accounts}
        self.setWindowTitle("Sửa kênh YouTube" if self._editing else "Thêm kênh YouTube")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        intro = QLabel(
            "Chỉnh tài khoản TikTok nhận video, loại video tải về và cấu hình "
            "xử lý (tốc độ, zoom, bỏ đầu/cuối) riêng cho kênh này."
            if self._editing else
            "Dán link kênh YouTube (dạng @tên hoặc /channel/UC...). "
            "App sẽ tự tìm Channel ID và gán kênh này vào tài khoản TikTok bạn chọn."
        )
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        layout.addWidget(intro)

        form = QFormLayout()
        form.setSpacing(10)
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://www.youtube.com/@tien5140")
        form.addRow("Link kênh YouTube", self.url)

        self.account = QComboBox()
        for account in accounts:
            self.account.addItem(account["name"], int(account["id"]))
        form.addRow("Tài khoản TikTok đăng", self.account)

        self.video_type = QComboBox()
        self.video_type.addItem("Tất cả video", "all")
        self.video_type.addItem("Chỉ video dài", "long")
        self.video_type.addItem("Chỉ video Short", "short")
        self.video_type.setToolTip(
            "Video Short là video dọc/vuông tối đa 3 phút. Video Short không bị "
            "chèn caption lên hình.")
        form.addRow("Video tải về", self.video_type)

        self.skip_hours = SkipHoursEditor()
        form.addRow("Khung giờ bỏ qua", self.skip_hours)

        self.post_weekdays = WeekdayPicker()
        form.addRow("Nhận video thứ trong tuần", self.post_weekdays)

        self.follow_account = QCheckBox("Theo tài khoản TikTok")
        self.follow_account.setToolTip(
            "Tích để dùng tốc độ, zoom và bỏ đầu/cuối của tài khoản TikTok đang "
            "chọn; bỏ tích để đặt riêng cho kênh này.")
        self.follow_account.setChecked(True)
        form.addRow(self.follow_account)

        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.25, 4.0)
        self.speed.setSingleStep(0.05)
        self.speed.setDecimals(2)
        self.speed.setSuffix("x")
        self.speed.setValue(1.0)
        form.addRow("Tốc độ video", self.speed)

        zoom_row = QWidget()
        zoom_layout = QHBoxLayout(zoom_row)
        zoom_layout.setContentsMargins(0, 0, 0, 0)
        self.zoom_width = QSpinBox()
        self.zoom_width.setRange(0, 300)
        self.zoom_width.setSuffix(" %")
        self.zoom_width.setValue(100)
        self.zoom_height = QSpinBox()
        self.zoom_height.setRange(0, 300)
        self.zoom_height.setSuffix(" %")
        self.zoom_height.setValue(100)
        zoom_layout.addWidget(QLabel("Rộng"))
        zoom_layout.addWidget(self.zoom_width)
        zoom_layout.addWidget(QLabel("Cao"))
        zoom_layout.addWidget(self.zoom_height)
        zoom_layout.addStretch()
        form.addRow("Zoom", zoom_row)

        trim_row = QWidget()
        trim_layout = QHBoxLayout(trim_row)
        trim_layout.setContentsMargins(0, 0, 0, 0)
        self.trim_start = QSpinBox()
        self.trim_start.setRange(0, 86400)
        self.trim_start.setSuffix(" giây")
        self.trim_end = QSpinBox()
        self.trim_end.setRange(0, 86400)
        self.trim_end.setSuffix(" giây")
        trim_layout.addWidget(QLabel("Đầu"))
        trim_layout.addWidget(self.trim_start)
        trim_layout.addWidget(QLabel("Cuối"))
        trim_layout.addWidget(self.trim_end)
        trim_layout.addStretch()
        form.addRow("Bỏ đầu/cuối", trim_row)

        self._processing_widgets = (
            self.speed, self.zoom_width, self.zoom_height,
            self.trim_start, self.trim_end,
        )
        layout.addLayout(form)

        self.status = QLabel("")
        self.status.setObjectName("muted")
        layout.addWidget(self.status)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self._submit)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        self.follow_account.toggled.connect(self._apply_follow_state)
        self.account.currentIndexChanged.connect(self._account_changed)
        if channel:
            self.url.setText(channel.get("source_url") or "")
            self.url.setEnabled(False)
            account_id = channel.get("account_id")
            index = self.account.findData(int(account_id)) if account_id else -1
            if index >= 0:
                self.account.setCurrentIndex(index)
            video_index = self.video_type.findData(channel.get("video_type") or "all")
            if video_index >= 0:
                self.video_type.setCurrentIndex(video_index)
            self.skip_hours.set_hours(channel.get("skip_hours") or "")
            self.post_weekdays.set_days(channel.get("post_weekdays") or "")
            follow = channel.get("follow_account")
            self.follow_account.setChecked(True if follow is None else bool(follow))
            self.speed.setValue(float(channel.get("route_speed") or 0) or self.speed.value())
            self.zoom_width.setValue(int(channel.get("route_zoom_width") or 100))
            self.zoom_height.setValue(int(channel.get("route_zoom_height") or 100))
            self.trim_start.setValue(int(channel.get("route_trim_start") or 0))
            self.trim_end.setValue(int(channel.get("route_trim_end") or 0))
            self._result = (
                channel.get("channel_id") or "",
                channel.get("title") or "",
                channel.get("source_url") or "",
            )
        self._apply_follow_state()

        if not accounts:
            self.status.setText("Cần tạo ít nhất một tài khoản TikTok trước khi thêm kênh.")
            self.buttons.button(QDialogButtonBox.Save).setEnabled(False)

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        # Enter while editing must not trigger Save; only the button saves.
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            event.ignore()
            return
        super().keyPressEvent(event)

    def _selected_account(self) -> dict | None:
        return self._account_rows.get(int(self.account.currentData() or 0))

    def _account_changed(self, *_args) -> None:
        if self.follow_account.isChecked():
            self._apply_follow_state()

    def _apply_follow_state(self, *_args) -> None:
        following = self.follow_account.isChecked()
        account = self._selected_account()
        if following and account:
            self.speed.setValue(float(account.get("speed") or 1.0))
            self.zoom_width.setValue(int(account.get("zoom_width_percent") or 100))
            self.zoom_height.setValue(int(account.get("zoom_height_percent") or 100))
            self.trim_start.setValue(int(account.get("trim_start_seconds") or 0))
            self.trim_end.setValue(int(account.get("trim_end_seconds") or 0))
        for widget in self._processing_widgets:
            widget.setEnabled(not following)

    def _validated_skip_hours(self) -> str | None:
        try:
            return self.skip_hours.hours_text()
        except ValueError as exc:
            self.status.setText(str(exc))
            self.skip_hours.focus_invalid()
            return None

    @Slot()
    def _submit(self) -> None:
        if self._validated_skip_hours() is None:
            return
        if self._editing:
            self._account_id = (
                int(self.account.currentData()) if self.account.count() else None)
            self.accept()
            return
        url = self.url.text().strip()
        if not url:
            self.url.setFocus()
            return
        if self.account.count() == 0:
            return
        self._account_id = int(self.account.currentData())
        self._segment_seconds = None
        self.status.setText("Đang lấy thông tin kênh…")
        self.buttons.button(QDialogButtonBox.Save).setEnabled(False)
        worker = _ResolveWorker(self.resolver, url)
        worker.signals.resolved.connect(self._on_resolved)
        worker.signals.failed.connect(self._on_failed)
        QThreadPool.globalInstance().start(worker)

    @Slot(str, str, str)
    def _on_resolved(self, channel_id: str, title: str, normalized_url: str) -> None:
        self._result = (channel_id, title, normalized_url)
        self.accept()

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self.status.setText(message)
        self.buttons.button(QDialogButtonBox.Save).setEnabled(True)

    def result_values(self) -> dict:
        channel_id, title, normalized_url = self._result
        return {
            "channel_id": channel_id,
            "title": title,
            "source_url": normalized_url,
            "account_id": self._account_id,
            "segment_seconds": self._segment_seconds,
            "video_type": self.video_type.currentData() or "all",
            "speed": float(self.speed.value()),
            "follow_account": self.follow_account.isChecked(),
            "zoom_width_percent": int(self.zoom_width.value()),
            "zoom_height_percent": int(self.zoom_height.value()),
            "trim_start_seconds": int(self.trim_start.value()),
            "trim_end_seconds": int(self.trim_end.value()),
            "skip_hours": self.skip_hours.hours_text(),
            "post_weekdays": self.post_weekdays.days_text(),
        }
