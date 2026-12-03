from __future__ import annotations

import csv

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...application import Application
from ..components import CopyableTable, TablePager, TableSorter, show_toast
from ..services.repository import (
    UIRepository,
    format_local_time,
    format_region_time,
)


LEVEL_COLORS = {
    "INFO": QColor("#64748B"),
    "WARNING": QColor("#D97706"),
    "ERROR": QColor("#DC2626"),
}


class LogsPage(QWidget):
    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self.repository = UIRepository(application.database)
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
        title = QLabel("Nhật ký")
        title.setObjectName("pageTitle")
        subtitle = QLabel("Lịch sử hoạt động của hệ thống; bấm Làm mới để cập nhật.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        refresh = QPushButton("Làm mới")
        refresh.clicked.connect(lambda: self.refresh(reset_page=False))
        header_layout.addWidget(refresh)
        export = QPushButton("Xuất ra file")
        export.clicked.connect(self._export)
        header_layout.addWidget(export)
        layout.addWidget(header)

        filters = QHBoxLayout()
        filters.setSpacing(10)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Tìm trong nội dung nhật ký…")
        self.search.returnPressed.connect(lambda: self.refresh(reset_page=True))
        filters.addWidget(self.search, 2)

        self.level = QComboBox()
        self.level.addItem("Tất cả mức độ", "")
        self.level.addItem("Thông tin", "INFO")
        self.level.addItem("Cảnh báo", "WARNING")
        self.level.addItem("Lỗi", "ERROR")
        self.level.currentIndexChanged.connect(
            lambda: self.refresh(reset_page=True))
        filters.addWidget(self.level, 1)

        self.account = QComboBox()
        self.account.addItem("Tất cả tài khoản TikTok", "")
        self.account.currentIndexChanged.connect(
            lambda: self.refresh(reset_page=True))
        filters.addWidget(self.account, 1)
        layout.addLayout(filters)

        self.table = CopyableTable(0, 5)
        self.table.setObjectName("logsTable")
        self.table.setHorizontalHeaderLabels(
            ["Thời gian (UTC+7)", "Giờ vùng", "Mức độ", "Tài khoản TikTok", "Nội dung"])
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        for index, width in enumerate((150, 190, 80, 130, 410)):
            self.table.setColumnWidth(index, width)
        layout.addWidget(self.table, 1)
        self.pager = TablePager()
        self.pager.page_changed.connect(self._render_page)
        layout.addWidget(self.pager)
        self.sorter = TableSorter(
            self.table, self._sort_text, self._sort_changed)
        self._rows_signature = None

    def _sort_text(self, event: dict, column: int) -> str:
        if column == 0:
            return format_local_time(event["created_at"])
        if column == 1:
            return format_region_time(event["created_at"], event.get("account_region") or "")
        if column == 2:
            return event["level"] or ""
        if column == 3:
            return event["account_name"] or ""
        return event["message"] or ""

    def _sort_changed(self) -> None:
        self.pager.reset()
        self._render_page()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._reload_accounts()
        self.refresh(reset_page=False)
        # Row heights measured while the table was hidden can be wrong; remeasure now.
        self.table.resizeRowsToContents()

    def _reload_accounts(self) -> None:
        current = self.account.currentData()
        self.account.blockSignals(True)
        self.account.clear()
        self.account.addItem("Tất cả tài khoản TikTok", "")
        for account in self.repository.list_accounts():
            self.account.addItem(account["name"], int(account["id"]))
        index = self.account.findData(current)
        if index >= 0:
            self.account.setCurrentIndex(index)
        self.account.blockSignals(False)

    def refresh(self, reset_page: bool = True) -> None:
        self._all_rows = self.repository.list_events(
            level=self.level.currentData() or None,
            search=self.search.text().strip() or None,
            account_id=self.account.currentData() or None,
        )
        signature = tuple(
            (event["id"], event["level"], event["created_at"], event["message"],
             event.get("account_region"))
            for event in self._all_rows)
        if reset_page:
            self.pager.reset()
        self.pager.set_total(len(self._all_rows))
        if not reset_page and signature == self._rows_signature:
            return
        self._rows_signature = signature
        self._render_page()

    def _render_page(self) -> None:
        self.table.setRowCount(0)
        rows = self.sorter.apply(getattr(self, "_all_rows", []))
        for event in self.pager.page_rows(rows):
            row = self.table.rowCount()
            self.table.insertRow(row)
            time_item = QTableWidgetItem(format_local_time(event["created_at"]))
            region_time = format_region_time(
                event["created_at"], event.get("account_region") or "")
            level = event["level"] or ""
            level_item = QTableWidgetItem(level)
            level_item.setForeground(LEVEL_COLORS.get(level, QColor("#64748B")))
            self.table.setItem(row, 0, time_item)
            self.table.setItem(row, 1, QTableWidgetItem(region_time))
            self.table.setItem(row, 2, level_item)
            self.table.setItem(
                row, 3, QTableWidgetItem(event["account_name"] or ""))
            message = event["message"] or ""
            self.table.setItem(row, 4, QTableWidgetItem(message))
        # Fit multi-line messages and any app font size change.
        self.table.resizeRowsToContents()

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Xuất nhật ký", "mmo_app_logs.csv", "CSV (*.csv)")
        if not path:
            return
        events = self.repository.list_events(
            level=self.level.currentData() or None,
            search=self.search.text().strip() or None,
            account_id=self.account.currentData() or None,
            limit=10000,
        )
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(
                    ["time", "region", "region_time", "level", "account", "message"])
                for event in events:
                    writer.writerow([
                        format_local_time(event["created_at"]),
                        event.get("account_region") or "",
                        format_region_time(
                            event["created_at"], event.get("account_region") or ""),
                        event["level"], event["account_name"] or "",
                        event["message"],
                    ])
        except OSError as exc:
            show_toast(self, f"Không ghi được file: {exc}", "error")
            return
        show_toast(self, f"Đã xuất {len(events)} dòng nhật ký.", "success")
