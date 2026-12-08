from __future__ import annotations

from PySide6.QtCore import QCollator, QSettings, Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...application import Application
from ...services import post_weekday_names
from ..components import CopyableTable, EmptyState, TablePager, show_toast
from ..dialogs import ChannelDialog
from ..services.repository import UIRepository


ACTIONS_COLUMN = 5
DEFAULT_COLUMN_WIDTHS = (190, 240, 140, 150, 100, 220)


def column_widths_from_setting(raw) -> list[int]:
    """Restore saved widths, falling back to defaults on missing/invalid data."""
    try:
        widths = [int(value) for value in raw]
    except (TypeError, ValueError):
        return list(DEFAULT_COLUMN_WIDTHS)
    if len(widths) != len(DEFAULT_COLUMN_WIDTHS) or min(widths) <= 0:
        return list(DEFAULT_COLUMN_WIDTHS)
    return widths


def _processing_label(channel: dict) -> str:
    if not channel["account_name"]:
        return "Chưa gán"
    follow = channel.get("follow_account")
    follow = True if follow is None else bool(follow)
    if follow:
        speed = float(channel.get("account_speed") or 1.0)
        zoom_width = channel.get("account_zoom_width") or 100
        zoom_height = channel.get("account_zoom_height") or 100
        trim_start = int(channel.get("account_trim_start") or 0)
        trim_end = int(channel.get("account_trim_end") or 0)
    else:
        speed = float(
            channel.get("route_speed") or channel.get("account_speed") or 1.0)
        zoom_width = channel.get("route_zoom_width") or 100
        zoom_height = channel.get("route_zoom_height") or 100
        trim_start = int(channel.get("route_trim_start") or 0)
        trim_end = int(channel.get("route_trim_end") or 0)
    label = f"{speed:g}x · {zoom_width}×{zoom_height}%"
    if trim_start or trim_end:
        label += f" · bỏ {trim_start}/{trim_end}s"
    skip_hours = channel.get("skip_hours") or ""
    if skip_hours:
        label += f" · tránh {skip_hours}"
    post_weekdays = channel.get("post_weekdays") or ""
    if post_weekdays:
        label += f" · nhận {post_weekday_names(post_weekdays)}"
    video_type = channel.get("video_type")
    if video_type == "long":
        label += " · chỉ video dài"
    elif video_type == "short":
        label += " · chỉ Short"
    return label


def _route_active(channel: dict) -> bool:
    value = channel.get("route_active")
    return bool(channel.get("active") if value is None else value)


def _channel_sort_text(channel: dict, column: int) -> str:
    if column == 0:
        return channel["title"] or channel["channel_id"]
    if column == 1:
        return channel["source_url"] or ""
    if column == 2:
        return channel["account_name"] or "Chưa gán"
    if column == 3:
        return _processing_label(channel)
    if column == 4:
        return "Đang theo dõi" if _route_active(channel) else "Đã tạm dừng"
    return ""


def sort_channel_rows(rows: list[dict], column: int, descending: bool) -> list[dict]:
    """Sort the whole channel list by a column, before pagination."""
    collator = QCollator()
    collator.setNumericMode(True)
    return sorted(
        rows,
        key=lambda row: collator.sortKey(_channel_sort_text(row, column)),
        reverse=descending,
    )


class ChannelsPage(QWidget):
    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self.repository = UIRepository(application.database)
        self._preferences = QSettings("MMOApp", "MMOApp")
        self._sort_column, self._sort_order = self._load_sort()
        self._build()
        self.refresh()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        header = QFrame()
        header.setObjectName("pageHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 16, 20, 16)
        words = QVBoxLayout()
        title = QLabel("Kênh theo dõi")
        title.setObjectName("pageTitle")
        subtitle = QLabel("Thêm kênh YouTube và chọn tài khoản TikTok sẽ nhận video của kênh đó.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        refresh = QPushButton("Làm mới")
        refresh.clicked.connect(self.refresh)
        header_layout.addWidget(refresh)
        add = QPushButton("Thêm kênh")
        add.setObjectName("primaryButton")
        add.clicked.connect(self._add_channel)
        header_layout.addWidget(add)
        layout.addWidget(header)

        self.table = CopyableTable(0, ACTIONS_COLUMN + 1)
        self.table.setHorizontalHeaderLabels([
            "Kênh", "Link", "Tài khoản TikTok", "Cấu hình xử lý",
            "Theo dõi", "Thao tác",
        ])
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        for index, width in enumerate(self._load_widths()):
            self.table.setColumnWidth(index, width)
        header.setSectionsClickable(True)
        if self._sort_column >= 0:
            header.setSortIndicatorShown(True)
            header.setSortIndicator(self._sort_column, self._sort_order)
        else:
            header.setSortIndicatorShown(False)
        header.sectionClicked.connect(self._sort_by_column)
        header.sectionResized.connect(self._save_widths)
        layout.addWidget(self.table, 1)
        self.pager = TablePager()
        self.pager.page_changed.connect(self._render_page)
        layout.addWidget(self.pager)

    def _load_sort(self) -> tuple[int, Qt.SortOrder]:
        try:
            column, descending = str(
                self._preferences.value("ui/channels_sort", "0:0")).split(":")
            column = int(column)
            if column < 0:
                return -1, Qt.AscendingOrder
            return (
                max(0, min(ACTIONS_COLUMN - 1, column)),
                Qt.DescendingOrder if int(descending) else Qt.AscendingOrder,
            )
        except ValueError:
            return 0, Qt.AscendingOrder

    def _load_widths(self) -> list[int]:
        return column_widths_from_setting(
            self._preferences.value("ui/channels_widths", []))

    def _save_widths(self, *_args) -> None:
        header = self.table.horizontalHeader()
        self._preferences.setValue(
            "ui/channels_widths",
            [header.sectionSize(index) for index in range(ACTIONS_COLUMN + 1)])

    def _sort_by_column(self, column: int) -> None:
        if column >= ACTIONS_COLUMN:
            return
        if column != self._sort_column:
            self._sort_column = column
            self._sort_order = Qt.AscendingOrder
        elif self._sort_order == Qt.AscendingOrder:
            self._sort_order = Qt.DescendingOrder
        else:
            # Third click clears the sort and returns to SQL order.
            self._sort_column = -1
        header = self.table.horizontalHeader()
        if self._sort_column < 0:
            header.setSortIndicatorShown(False)
        else:
            header.setSortIndicatorShown(True)
            header.setSortIndicator(self._sort_column, self._sort_order)
        self._preferences.setValue(
            "ui/channels_sort",
            f"{self._sort_column}:{1 if self._sort_order == Qt.DescendingOrder else 0}")
        self.pager.reset()
        self._render_page()

    def refresh(self) -> None:
        self._all_rows = self.repository.list_channels()
        self.pager.reset()
        self.pager.set_total(len(self._all_rows))
        self._render_page()

    def _render_page(self) -> None:
        self.table.setRowCount(0)
        all_rows = getattr(self, "_all_rows", [])
        rows = (all_rows if self._sort_column < 0 else sort_channel_rows(
            all_rows, self._sort_column,
            self._sort_order == Qt.DescendingOrder))
        for channel in self.pager.page_rows(rows):
            row = self.table.rowCount()
            self.table.insertRow(row)
            name_item = QTableWidgetItem(channel["title"] or channel["channel_id"])
            name_item.setData(Qt.UserRole, channel["channel_id"])
            active = _route_active(channel)
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, QTableWidgetItem(channel["source_url"] or ""))
            self.table.setItem(row, 2, QTableWidgetItem(channel["account_name"] or "Chưa gán"))
            self.table.setItem(row, 3, QTableWidgetItem(_processing_label(channel)))
            self.table.setItem(row, 4, QTableWidgetItem("Đang theo dõi" if active else "Đã tạm dừng"))
            actions = QWidget()
            actions_layout = QHBoxLayout(actions)
            actions_layout.setContentsMargins(2, 2, 2, 2)
            actions_layout.setSpacing(4)
            edit_button = QPushButton("Sửa")
            edit_button.setObjectName("editActionButton")
            edit_button.clicked.connect(
                lambda _=False, c=channel: self._edit_channel(c))
            toggle_button = QPushButton("Tạm dừng" if active else "Bật")
            toggle_button.setObjectName("toggleActionButton")
            toggle_button.clicked.connect(
                lambda _=False, c=channel: self._toggle_channel(c))
            delete_button = QPushButton("Xóa")
            delete_button.setObjectName("dangerActionButton")
            delete_button.clicked.connect(
                lambda _=False, c=channel: self._delete_channel(c))
            actions_layout.addWidget(edit_button)
            actions_layout.addWidget(toggle_button)
            actions_layout.addWidget(delete_button)
            self.table.setItem(row, 5, QTableWidgetItem(""))
            self.table.setCellWidget(row, 5, actions)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self.refresh()

    def _add_channel(self) -> None:
        accounts = self.repository.list_accounts()
        if not accounts:
            show_toast(self, "Hãy thêm tài khoản TikTok trước.", "warning")
            return
        dialog = ChannelDialog(accounts, self.application.youtube.resolve_channel_url, self)
        if dialog.exec() != ChannelDialog.Accepted:
            return
        values = dialog.result_values()
        self.repository.save_channel_route(
            values["channel_id"],
            values["title"],
            values["source_url"],
            values["account_id"],
            segment_seconds=values["segment_seconds"],
            video_type=values["video_type"],
            speed=values["speed"],
            follow_account=values["follow_account"],
            zoom_width_percent=values["zoom_width_percent"],
            zoom_height_percent=values["zoom_height_percent"],
            trim_start_seconds=values["trim_start_seconds"],
            trim_end_seconds=values["trim_end_seconds"],
            skip_hours=values["skip_hours"],
            post_weekdays=values["post_weekdays"],
        )
        self._sync_settings_channels()
        self.application.refresh_websub_subscriptions()
        self.refresh()
        show_toast(self, "Đã thêm kênh và gán vào tài khoản TikTok.", "success")

    def _edit_channel(self, channel: dict) -> None:
        accounts = self.repository.list_accounts()
        if not accounts:
            show_toast(self, "Chưa có tài khoản TikTok để gán.", "warning")
            return
        dialog = ChannelDialog(
            accounts, self.application.youtube.resolve_channel_url, self,
            channel=channel)
        if dialog.exec() != ChannelDialog.Accepted:
            return
        values = dialog.result_values()
        label = channel["title"] or channel["channel_id"]
        try:
            self.repository.update_channel_settings(
                channel["channel_id"], int(values["account_id"]),
                values["video_type"], values["speed"],
                follow_account=values["follow_account"],
                zoom_width_percent=values["zoom_width_percent"],
                zoom_height_percent=values["zoom_height_percent"],
                trim_start_seconds=values["trim_start_seconds"],
                trim_end_seconds=values["trim_end_seconds"],
                skip_hours=values["skip_hours"],
                post_weekdays=values["post_weekdays"],
                old_account_id=(
                    int(channel["account_id"]) if channel.get("account_id") else None))
        except (TypeError, ValueError) as exc:
            show_toast(self, str(exc), "error")
            return
        self.refresh()
        show_toast(self, f"Đã cập nhật cấu hình kênh {label}.", "success")

    def _delete_channel(self, channel: dict) -> None:
        label = channel["title"] or channel["channel_id"]
        account = channel.get("account_name")
        target = f"kênh {label} của tài khoản {account}" if account else f"kênh {label}"
        if QMessageBox.question(
            self, "Xóa kênh theo dõi",
            f"Xóa theo dõi {target}?\nVideo đã tải/xử lý vẫn được giữ lại.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self.repository.delete_channel(
            channel["channel_id"],
            int(channel["account_id"]) if channel.get("account_id") else None)
        self._sync_settings_channels()
        self.refresh()
        show_toast(self, f"Đã xóa kênh {label}.", "success")

    def _toggle_channel(self, channel: dict) -> None:
        route_id = channel.get("route_id")
        if route_id is None:
            return
        self.repository.set_channel_active(
            channel["channel_id"], int(route_id), not _route_active(channel))
        self._sync_settings_channels()
        self.application.refresh_websub_subscriptions()
        self.refresh()

    def _sync_settings_channels(self) -> None:
        rows = self.repository.active_channels()
        self.application.settings.channel_ids = [row["channel_id"] for row in rows]
        self.application.settings.youtube_channel_urls = [row["source_url"] for row in rows]
        self.application.settings.save()
