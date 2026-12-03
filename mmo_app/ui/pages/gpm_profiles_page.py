from __future__ import annotations

import threading

from PySide6.QtCore import Signal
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
from ...services import (
    GpmLoginClient,
    load_gpm_profiles_cache,
    save_gpm_profiles_cache,
)
from ..components import CopyableTable, TableSorter


class GpmProfilesPage(QWidget):
    """Read-only list of GPM Login profiles from the local GPM API."""

    profiles_loaded = Signal(object, str)

    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self._loading = False
        self._profiles: list[dict] = []
        self._build()
        self.profiles_loaded.connect(self._on_profiles_loaded)

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        header = QFrame()
        header.setObjectName("pageHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 16, 20, 16)
        words = QVBoxLayout()
        title = QLabel("GPM Profile")
        title.setObjectName("pageTitle")
        subtitle = QLabel(
            "Danh sách profile đọc từ GPM Login đang chạy. Mở GPM Login trước "
            "rồi bấm Làm mới; danh sách gần nhất vẫn được hiển thị và dùng để "
            "chọn profile trong tài khoản TikTok khi GPM không phản hồi.")
        subtitle.setObjectName("pageSubtitle")
        words.addWidget(title)
        words.addWidget(subtitle)
        header_layout.addLayout(words, 1)
        header_layout.addStretch()
        refresh = QPushButton("Làm mới")
        refresh.clicked.connect(self.refresh)
        header_layout.addWidget(refresh)
        layout.addWidget(header)

        self.status = QLabel("Chưa tải danh sách profile.")
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.table = CopyableTable(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Tên", "ID", "Trình duyệt", "Proxy", "Ghi chú"])
        self.table.verticalHeader().setVisible(False)
        table_header = self.table.horizontalHeader()
        table_header.setSectionResizeMode(QHeaderView.Interactive)
        table_header.setStretchLastSection(False)
        for index, width in enumerate((180, 300, 150, 220, 200)):
            self.table.setColumnWidth(index, width)
        layout.addWidget(self.table, 1)
        self.sorter = TableSorter(
            self.table, self._sort_text, self._sort_changed)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        if self._loading:
            return
        self._loading = True
        settings = self.application.settings
        api_url = GpmLoginClient.api_url_with_local_port(
            settings.gpm_api_url, settings.gpm_exe_path)
        self.status.setText("Đang tải danh sách profile…")
        threading.Thread(
            target=self._load_worker,
            args=(api_url,),
            name="gpm-profiles-page",
            daemon=True,
        ).start()

    def _load_worker(self, api_url: str) -> None:
        try:
            profiles = GpmLoginClient(api_url).list_profiles()
        except Exception as exc:
            self.profiles_loaded.emit([], str(exc))
        else:
            save_gpm_profiles_cache(self.application.settings, profiles)
            self.profiles_loaded.emit(profiles, "")

    def _render_profiles(self, profiles: list[dict]) -> None:
        self._profiles = profiles
        self.table.setRowCount(0)
        for profile in self.sorter.apply(profiles):
            row = self.table.rowCount()
            self.table.insertRow(row)
            for column, value in enumerate(self._profile_values(profile)):
                self.table.setItem(row, column, QTableWidgetItem(str(value)))

    @staticmethod
    def _profile_values(profile: dict) -> list[str]:
        browser = " ".join(
            part for part in (
                str(profile.get("browser_type") or ""),
                str(profile.get("browser_version") or ""),
            ) if part
        )
        return [
            profile.get("name") or "",
            profile.get("id") or "",
            browser,
            profile.get("raw_proxy") or "",
            profile.get("note") or "",
        ]

    def _sort_text(self, profile: dict, column: int) -> str:
        return self._profile_values(profile)[column]

    def _sort_changed(self) -> None:
        self._render_profiles(self._profiles)

    def _on_profiles_loaded(self, profiles: list[dict], error: str) -> None:
        self._loading = False
        if error:
            if not self._profiles:
                cached = load_gpm_profiles_cache(self.application.settings)
                if cached:
                    self._render_profiles(cached)
                    self.status.setText(
                        f"Không tải được danh sách profile: {error}\n"
                        f"Đang hiển thị danh sách gần nhất ({len(cached)} profile).")
                    return
            self.status.setText(
                f"Không tải được danh sách profile: {error}"
                + (f"\nĐang giữ danh sách gần nhất ({len(self._profiles)} profile)."
                   if self._profiles else ""))
            return
        self._render_profiles(profiles)
        self.status.setText(
            f"{len(profiles)} profile." if profiles
            else "GPM Login chưa có profile nào.")
