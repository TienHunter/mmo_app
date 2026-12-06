from __future__ import annotations

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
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
from ..components import CopyableTable, TablePager, TableSorter, show_toast
from ..services.repository import (
    JOB_KIND_LABELS,
    JOB_STATUS_LABELS,
    UIRepository,
    format_local_time,
)


STATUS_COLORS = {
    "failed": QColor("#DC2626"),
    "manual_action": QColor("#D97706"),
    "cancelled": QColor("#64748B"),
    "completed": QColor("#15803D"),
}


class JobsPage(QWidget):
    """Read-only view of every pipeline job and its current status."""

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
        title = QLabel("Hàng đợi job")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Toàn bộ job tải, xử lý và đăng theo thời điểm cập nhật. "
            "Bấm Làm mới để cập nhật.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        retry = QPushButton("Thử lại")
        retry.setToolTip(
            "Đưa các job đang chọn ở trạng thái Cần xử lý hoặc Lỗi về hàng đợi.")
        retry.clicked.connect(self._retry)
        header_layout.addWidget(retry)
        skip = QPushButton("Bỏ qua")
        skip.setToolTip(
            "Hủy các job đang chọn ở trạng thái Cần xử lý hoặc Lỗi.")
        skip.clicked.connect(self._skip)
        header_layout.addWidget(skip)
        refresh = QPushButton("Làm mới")
        refresh.clicked.connect(lambda: self.refresh(reset_page=False))
        header_layout.addWidget(refresh)
        layout.addWidget(header)

        self.table = CopyableTable(0, 8)
        self.table.setHorizontalHeaderLabels([
            "Mã", "Loại", "Video", "Trạng thái", "Lần thử",
            "Tạo lúc", "Cập nhật", "Lỗi",
        ])
        self.table.verticalHeader().setVisible(False)
        table_header = self.table.horizontalHeader()
        table_header.setSectionResizeMode(QHeaderView.Interactive)
        table_header.setStretchLastSection(False)
        for index, width in enumerate((60, 80, 260, 120, 80, 150, 150, 320)):
            self.table.setColumnWidth(index, width)
        layout.addWidget(self.table, 1)

        self.pager = TablePager()
        self.pager.page_changed.connect(self._render_page)
        layout.addWidget(self.pager)
        self.sorter = TableSorter(
            self.table, self._sort_text, self._sort_changed)

    def _sort_text(self, job: dict, column: int) -> str:
        if column == 0:
            return str(job["id"])
        if column == 1:
            return JOB_KIND_LABELS.get(job["kind"], job["kind"])
        if column == 2:
            return job["video_title"] or ""
        if column == 3:
            return JOB_STATUS_LABELS.get(job["status"], job["status"])
        if column == 4:
            return f"{job['attempts']}/{job['max_attempts']}"
        if column == 5:
            return format_local_time(job["created_at"])
        if column == 6:
            return format_local_time(job["updated_at"])
        return job["error_message"] or ""

    def _sort_changed(self) -> None:
        self.pager.reset()
        self._render_page()

    ACTIONABLE = ("manual_action", "failed")

    def _selected_jobs(self) -> list[dict]:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        return [self._page_rows[row] for row in rows if row < len(self._page_rows)]

    def _retry(self) -> None:
        jobs = [job for job in self._selected_jobs()
                if job["status"] in self.ACTIONABLE]
        if not jobs:
            show_toast(
                self,
                "Chọn job ở trạng thái Cần xử lý hoặc Lỗi để thử lại.",
                "warning")
            return
        for job in jobs:
            self.repository.retry_job(int(job["id"]))
        self.refresh(reset_page=False)
        show_toast(self, f"Đã đưa {len(jobs)} job trở lại hàng đợi.", "success")

    def _skip(self) -> None:
        jobs = [job for job in self._selected_jobs()
                if job["status"] in self.ACTIONABLE]
        if not jobs:
            show_toast(
                self,
                "Chọn job ở trạng thái Cần xử lý hoặc Lỗi để bỏ qua.",
                "warning")
            return
        for job in jobs:
            self.repository.cancel_job(int(job["id"]))
        self.refresh(reset_page=False)
        show_toast(self, f"Đã bỏ qua {len(jobs)} job.", "success")

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self.refresh(reset_page=False)

    def refresh(self, reset_page: bool = True) -> None:
        self._all_rows = self.repository.list_jobs()
        if reset_page:
            self.pager.reset()
        self.pager.set_total(len(self._all_rows))
        self._render_page()

    def _render_page(self) -> None:
        self.table.setRowCount(0)
        self._page_rows = self.pager.page_rows(
            self.sorter.apply(getattr(self, "_all_rows", [])))
        for job in self._page_rows:
            row = self.table.rowCount()
            self.table.insertRow(row)
            status = JOB_STATUS_LABELS.get(job["status"], job["status"])
            values = [
                str(job["id"]),
                JOB_KIND_LABELS.get(job["kind"], job["kind"]),
                job["video_title"] or "",
                status,
                f"{job['attempts']}/{job['max_attempts']}",
                format_local_time(job["created_at"]),
                format_local_time(job["updated_at"]),
                job["error_message"] or "",
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column == 3:
                    color = STATUS_COLORS.get(job["status"])
                    if color is not None:
                        item.setForeground(color)
                self.table.setItem(row, column, item)
