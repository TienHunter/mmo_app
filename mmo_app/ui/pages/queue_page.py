from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...application import Application
from ...services import UploadHandler
from ..components import CopyableTable, TablePager, TableSorter, show_toast
from ..services.repository import UIRepository, format_local_time


UPLOAD_STATUS_LABELS = {
    "pending": "Chờ đăng",
    "posting": "Đã bấm đăng (chờ xác nhận)",
    "completed": "Đã đăng",
    "cancelled": "Đã hủy đăng",
    "test_ready": "Sẵn sàng đăng tay",
    "no_task": "Chưa xếp lịch",
}


class QueuePage(QWidget):
    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self.repository = UIRepository(application.database)
        self._page_rows: list[dict] = []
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
        title = QLabel("Hàng đợi & lịch đăng")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Video đã xử lý xong, kèm lịch đăng TikTok. Video chưa có lịch "
            "(tài khoản tắt) vẫn hiện với trạng thái Chưa xếp lịch.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        mark = QPushButton("Đánh dấu đã đăng")
        mark.setToolTip(
            "Đánh dấu các dòng đang chọn là đã đăng thủ công ra TikTok.")
        mark.clicked.connect(self._mark_posted)
        header_layout.addWidget(mark)
        revert = QPushButton("Thu hồi đã đăng")
        revert.setToolTip(
            "Đưa các dòng đang chọn về Chờ đăng (hoặc Chưa xếp lịch nếu task "
            "được tạo bởi Đánh dấu đã đăng).")
        revert.clicked.connect(self._revert_posted)
        header_layout.addWidget(revert)
        retry = QPushButton("Thử lại đăng")
        retry.setToolTip(
            "Đưa các dòng đang chọn về Chờ đăng và xếp lại job upload. "
            "Dòng đang đăng dở thì chờ job kết thúc.")
        retry.clicked.connect(self._retry_upload)
        header_layout.addWidget(retry)
        stop = QPushButton("Hủy đăng")
        stop.setToolTip(
            "Hủy các dòng đang chọn: video không được đăng tự động nữa "
            "cho tới khi bấm Thử lại đăng.")
        stop.clicked.connect(self._cancel_upload)
        header_layout.addWidget(stop)
        refresh = QPushButton("Làm mới")
        refresh.clicked.connect(lambda: self.refresh())
        header_layout.addWidget(refresh)
        layout.addWidget(header)

        filters = QHBoxLayout()
        filters.setSpacing(10)
        self.account = QComboBox()
        self.account.addItem("Tất cả tài khoản TikTok", "")
        self.account.currentIndexChanged.connect(lambda: self.refresh())
        filters.addWidget(self.account, 1)
        filters.addStretch()
        layout.addLayout(filters)

        self.table = CopyableTable(0, 7)
        self.table.setHorizontalHeaderLabels([
            "Video", "Tạo lúc", "Tài khoản TikTok", "Trạng thái",
            "Lịch đăng", "Đã đăng", "Đường dẫn",
        ])
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        for index, width in enumerate((200, 170, 145, 140, 120, 120, 360)):
            self.table.setColumnWidth(index, width)
        layout.addWidget(self.table, 1)
        self.pager = TablePager()
        self.pager.page_changed.connect(self._render_page)
        layout.addWidget(self.pager)
        self.sorter = TableSorter(
            self.table, self._sort_text, self._sort_changed)

    def _sort_text(self, task: dict, column: int) -> str:
        if column == 0:
            return task["video_title"] or ""
        if column == 1:
            return format_local_time(task["created_at"])
        if column == 2:
            return task["account_name"] or "Chưa gán"
        if column == 3:
            return UPLOAD_STATUS_LABELS.get(task["status"], task["status"])
        if column == 4:
            return format_local_time(task["scheduled_at"])
        if column == 5:
            return format_local_time(task["posted_at"])
        return task["path"] or ""

    def _sort_changed(self) -> None:
        self.pager.reset()
        self._render_page()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._reload_accounts()
        self.refresh()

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

    def refresh(self, keep_page: bool = False) -> None:
        self._all_rows = self.repository.list_upload_tasks(
            account_id=self.account.currentData() or None)
        if not keep_page:
            self.pager.reset()
        self.pager.set_total(len(self._all_rows))
        self._render_page()

    def _mark_posted(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        marked = 0
        for row in rows:
            if row >= len(self._page_rows):
                continue
            task = self._page_rows[row]
            if task["is_test"] or task["status"] == "completed":
                continue
            if self.repository.mark_upload_task_posted(task):
                UploadHandler.delete_posted_rendered(
                    self.application.database, int(task["account_id"]))
                marked += 1
        if not marked:
            show_toast(
                self,
                "Chọn dòng video đã đăng thủ công (bỏ qua video tạo bằng link và dòng Chưa gán).",
                "warning")
            return
        self.refresh(keep_page=True)
        show_toast(
            self, f"Đã cập nhật {marked} video sang trạng thái Đã đăng.", "success")

    def _revert_posted(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        reverted = 0
        for row in rows:
            if row >= len(self._page_rows):
                continue
            if self.repository.revert_upload_task_posted(self._page_rows[row]):
                reverted += 1
        if not reverted:
            show_toast(
                self,
                "Chọn dòng Đã đăng hoặc Đã bấm đăng (chờ xác nhận) để thu hồi.",
                "warning")
            return
        self.refresh(keep_page=True)
        show_toast(
            self, f"Đã thu hồi {reverted} video về Chờ đăng.", "success")

    def _selected_tasks(self) -> list[dict]:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        return [self._page_rows[row] for row in rows if row < len(self._page_rows)]

    def _retry_upload(self) -> None:
        retried = sum(
            1 for task in self._selected_tasks()
            if self.repository.retry_upload_task(task))
        if not retried:
            show_toast(
                self,
                "Chọn dòng Chờ đăng hoặc Đã hủy đăng để thử lại (dòng đang "
                "đăng dở phải chờ job kết thúc).",
                "warning")
            return
        self.refresh(keep_page=True)
        show_toast(
            self, f"Đã xếp lại upload cho {retried} video.", "success")

    def _cancel_upload(self) -> None:
        cancelled = sum(
            1 for task in self._selected_tasks()
            if self.repository.cancel_upload_task(task))
        if not cancelled:
            show_toast(
                self,
                "Chọn dòng Chờ đăng để hủy. Dòng đã bấm đăng dùng Đánh dấu "
                "đã đăng hoặc Thu hồi đã đăng.",
                "warning")
            return
        self.refresh(keep_page=True)
        show_toast(
            self, f"Đã hủy đăng {cancelled} video; bấm Thử lại đăng để xếp lại.",
            "success")

    def _render_page(self) -> None:
        self.table.setRowCount(0)
        self._page_rows = self.pager.page_rows(
            self.sorter.apply(getattr(self, "_all_rows", [])))
        for task in self._page_rows:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem(task["video_title"] or ""))
            self.table.setItem(row, 1, QTableWidgetItem(format_local_time(task["created_at"])))
            self.table.setItem(row, 2, QTableWidgetItem(task["account_name"] or "Chưa gán"))
            self.table.setItem(row, 3, QTableWidgetItem(UPLOAD_STATUS_LABELS.get(task["status"], task["status"])))
            self.table.setItem(row, 4, QTableWidgetItem(format_local_time(task["scheduled_at"])))
            self.table.setItem(row, 5, QTableWidgetItem(format_local_time(task["posted_at"])))
            self.table.setItem(row, 6, QTableWidgetItem(task["path"] or ""))
        # Fit the two-line caption (title + hashtags) and long paths.
        self.table.resizeRowsToContents()
