from __future__ import annotations

import sys
import threading
from pathlib import Path

import shiboken6

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QFrame, QHBoxLayout, QLabel,
    QMainWindow, QMessageBox, QMenu, QPushButton, QSplitter, QStackedWidget,
    QStatusBar, QStyle, QSystemTrayIcon, QTableView, QToolButton, QVBoxLayout,
    QWidget,
)

from ..application import Application
from ..resources import ResourceMonitor
from ..services import NOTIFICATION_BELL
from .components import ActivityPanel, show_toast
from .controllers import RuntimeController
from .i18n import vi
from .pages.accounts_page import AccountsPage
from .pages.channels_page import ChannelsPage
from .pages.dashboard_page import DashboardPage
from .pages.gpm_profiles_page import GpmProfilesPage
from .pages.jobs_page import JobsPage
from .pages.logs_page import LogsPage
from .pages.queue_page import QueuePage
from .pages.settings_page import SettingsPage
from .pages.videos_page import VideosPage
from .theme import DEFAULT_FONT_PT, ThemeMode, stylesheet


def clamp_window_geometry(size: QSize, position: QPoint | None,
                          available: QRect | None) -> tuple[QSize, QPoint | None]:
    """Fit a restored window into the usable part of the screen."""
    if available is not None:
        available = available.adjusted(8, 8, -8, -8)
        size = QSize(
            min(size.width(), available.width()),
            min(size.height(), available.height()))
    if available is not None and isinstance(position, QPoint):
        x = min(max(position.x(), available.left()),
                available.right() - size.width() + 1)
        y = min(max(position.y(), available.top()),
                available.bottom() - size.height() + 1)
        return size, QPoint(x, y)
    if available is not None:
        return size, QPoint(
            available.left() + (available.width() - size.width()) // 2,
            available.top() + (available.height() - size.height()) // 2)
    return size, position


class _PageStack(QStackedWidget):
    """Page stack that only contributes page height to the splitter.

    QStackedLayout reports the widest page minimum, which is far wider than the
    window and stops the activity splitter from moving; pages clip instead.
    """

    def minimumSizeHint(self) -> QSize:  # type: ignore[override]
        page = self.currentWidget()
        height = page.minimumSizeHint().height() if page is not None else 0
        return QSize(0, height)


class MainWindow(QMainWindow):
    """Phase-2 application shell. Business logic remains in Application/services."""

    pipeline_state_changed = Signal(bool)
    binary_update_finished = Signal(str, bool, str)
    resources_sampled = Signal(object)

    def __init__(self, application: Application):
        super().__init__()
        self.application = application
        self.controller = RuntimeController(application)
        self.preferences = QSettings("MMOApp", "MMOApp")
        self._busy_cursor = False
        self._binary_update_busy = False
        self._theme_mode = ThemeMode(self.preferences.value("ui/theme", ThemeMode.LIGHT.value))
        self._font_pt = max(8.0, min(16.0, float(self.preferences.value("ui/font_pt", DEFAULT_FONT_PT))))
        self._nav: list[QToolButton] = []
        self.setWindowTitle("MMO App")
        self.setMinimumSize(QSize(1100, 680))
        self._restore_window_geometry()
        self._build()
        self._apply_theme()
        self._restore_activity_panel()
        for index in range(len(self._nav)):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self)
            shortcut.activated.connect(lambda index=index: self._navigate(index))
        QShortcut(QKeySequence("Ctrl+R"), self).activated.connect(
            self._refresh_current_page)
        self.pipeline_state_changed.connect(self._set_pipeline_state)
        self.controller.state_changed.connect(self.pipeline_state_changed.emit)
        self.controller.operation_failed.connect(self._show_operation_error)
        self.controller.operation_busy.connect(self._set_operation_busy)
        self.binary_update_finished.connect(self._on_binary_update_finished)
        self.resources_sampled.connect(self._on_resources_sampled)

    def _restore_window_geometry(self) -> None:
        """Restore the saved window, clamped to the current screen."""
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        if available:
            title_height = self.style().pixelMetric(
                QStyle.PM_TitleBarHeight, None, self)
            available = available.adjusted(0, 0, 0, -title_height)
        size = self.preferences.value("ui/size", QSize(1360, 820))
        if not isinstance(size, QSize) or not size.isValid():
            size = QSize(1360, 820)
        position = self.preferences.value("ui/position", None)
        if not isinstance(position, QPoint):
            position = None
        size, position = clamp_window_geometry(size, position, available)
        self.resize(size)
        if position is not None:
            self.move(position)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._clamp_window_to_screen()

    def _clamp_window_to_screen(self) -> None:
        """Keep the whole frame, including title bar, inside the screen."""
        if self.isMaximized() or self.isFullScreen():
            return
        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            return
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        width = min(frame.width(), available.width())
        height = min(frame.height(), available.height())
        if (width, height) != (frame.width(), frame.height()):
            self.resize(
                self.width() - (frame.width() - width),
                self.height() - (frame.height() - height))
            frame = self.frameGeometry()
        x = min(max(frame.left(), available.left()),
                available.right() - width + 1)
        y = min(max(frame.top(), available.top()),
                available.bottom() - height + 1)
        if (x, y) != (frame.left(), frame.top()):
            self.move(x, y)

    def _build(self) -> None:
        root = QWidget()
        root.setObjectName("centralRoot")
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_sidebar())

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(self._build_topbar())
        self.stack = _PageStack()
        self.dashboard = DashboardPage(
            self.application, self._start_pipeline, self._pause_pipeline,
            self._kill_running_jobs, self._navigate)
        self.stack.addWidget(self.dashboard)
        self.accounts = AccountsPage(self.application)
        self.stack.addWidget(self.accounts)
        self.gpm_profiles = GpmProfilesPage(self.application)
        self.stack.addWidget(self.gpm_profiles)
        self.videos = VideosPage(self.application)
        self.stack.addWidget(self.videos)
        self.channels = ChannelsPage(self.application)
        self.stack.addWidget(self.channels)
        self.queue = QueuePage(self.application)
        self.stack.addWidget(self.queue)
        self.jobs = JobsPage(self.application)
        self.stack.addWidget(self.jobs)
        self.logs = LogsPage(self.application)
        self.stack.addWidget(self.logs)
        self.settings_page = SettingsPage(self.application)
        self.stack.addWidget(self.settings_page)
        content_layout.addWidget(self.stack, 1)
        self.activity_panel = ActivityPanel(self.application)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)
        self.splitter.addWidget(content)
        self.splitter.addWidget(self.activity_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([1100, 320])
        self.splitter.splitterMoved.connect(self._save_splitter_sizes)
        layout.addWidget(self.splitter, 1)
        for subtitle in self.findChildren(QLabel, "pageSubtitle"):
            subtitle.setWordWrap(True)
        self._build_statusbar()
        self._build_tray()

    def _build_sidebar(self) -> QWidget:
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(238)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 20, 12, 16)
        brand = QLabel("MMO App")
        brand.setObjectName("sidebarBrand")
        sub = QLabel("Video Pipeline")
        sub.setObjectName("sidebarBrandSub")
        layout.addWidget(brand)
        layout.addWidget(sub)
        layout.addSpacing(24)
        navigation = [
            ("⌂", vi.NAV_DASHBOARD), ("◉", vi.NAV_ACCOUNTS), ("◈", vi.NAV_GPM_PROFILES),
            ("▣", vi.NAV_VIDEOS),
            ("◌", vi.NAV_CHANNELS), ("◷", vi.NAV_QUEUE), ("▥", vi.NAV_JOBS),
            ("≡", vi.NAV_LOGS), ("⚙", vi.NAV_SETTINGS),
        ]
        for index, (icon, label) in enumerate(navigation):
            button = QToolButton()
            button.setObjectName("navButton")
            button.setText(f"{icon}   {label}")
            button.setToolButtonStyle(Qt.ToolButtonTextOnly)
            button.setCheckable(True)
            button.setChecked(index == 0)
            button.clicked.connect(lambda checked=False, page=index: self._navigate(page))
            button.setToolTip(f"{label} (Ctrl+{index + 1})")
            layout.addWidget(button)
            self._nav.append(button)
        layout.addStretch()
        version = QLabel("Phiên bản giao diện mới · Giai đoạn 2")
        version.setObjectName("sidebarBrandSub")
        version.setWordWrap(True)
        layout.addWidget(version)
        return sidebar

    def _build_topbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("pageHeader")
        bar.setFixedHeight(64)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(20, 10, 20, 10)
        self.page_name = QLabel(vi.NAV_DASHBOARD)
        self.page_name.setObjectName("topbarTitle")
        layout.addWidget(self.page_name)
        layout.addStretch()
        self.font_small_button = QToolButton()
        self.font_small_button.setObjectName("themeButton")
        self.font_small_button.setText("A−")
        self.font_small_button.setToolTip("Giảm cỡ chữ hiển thị")
        self.font_small_button.clicked.connect(lambda: self._change_font(-1))
        layout.addWidget(self.font_small_button)
        self.font_big_button = QToolButton()
        self.font_big_button.setObjectName("themeButton")
        self.font_big_button.setText("A+")
        self.font_big_button.setToolTip("Tăng cỡ chữ hiển thị")
        self.font_big_button.clicked.connect(lambda: self._change_font(1))
        layout.addWidget(self.font_big_button)
        self.activity_button = QToolButton()
        self.activity_button.setObjectName("themeButton")
        self.activity_button.setText("Hoạt động")
        self.activity_button.setCheckable(True)
        self.activity_button.setToolTip("Ẩn/hiện bảng trạng thái hoạt động")
        self.activity_button.toggled.connect(self._toggle_activity_panel)
        layout.addWidget(self.activity_button)
        self.theme_button = QToolButton()
        self.theme_button.setObjectName("themeButton")
        self.theme_button.setToolTip("Chuyển giao diện sáng/tối")
        self.theme_button.clicked.connect(self._toggle_theme)
        layout.addWidget(self.theme_button)
        return bar

    def _build_statusbar(self) -> None:
        status = QStatusBar()
        self.setStatusBar(status)
        self.tunnel_status = QLabel(vi.TUNNEL_UNKNOWN)
        self.task_status = QLabel(vi.TASKS_IDLE)
        self.disk_status = QLabel("Tool: đang đọc…")
        self.disk_status.setToolTip(
            "CPU/RAM của app và tiến trình con (ffmpeg, yt-dlp, Playwright); "
            "cập nhật mỗi 3 giây")
        self.stop_bell_button = QPushButton("Tắt chuông")
        self.stop_bell_button.setObjectName("primaryButton")
        self.stop_bell_button.setToolTip("Dừng chuông video mới")
        self.stop_bell_button.setVisible(False)
        self.stop_bell_button.clicked.connect(NOTIFICATION_BELL.stop)
        status.addWidget(self.tunnel_status, 1)
        self.update_buttons: dict[str, QPushButton] = {}
        for name in ("yt-dlp", "cloudflared"):
            button = QPushButton("Cập nhật " + name)
            button.setObjectName("primaryButton")
            button.setToolTip(
                f"Tải và cài bản {name} mới. Không tự cài khi bạn chưa bấm.")
            button.setVisible(False)
            button.clicked.connect(
                lambda _=False, n=name: self._install_binary_updates(n))
            status.addPermanentWidget(button)
            self.update_buttons[name] = button
        status.addPermanentWidget(self.stop_bell_button)
        status.addPermanentWidget(self.task_status)
        status.addPermanentWidget(self.disk_status)
        self.bell_timer = QTimer(self)
        self.bell_timer.setInterval(500)
        self.bell_timer.timeout.connect(self._sync_bell_button)
        self.bell_timer.start()
        self.binary_update_timer = QTimer(self)
        self.binary_update_timer.setInterval(2000)
        self.binary_update_timer.timeout.connect(self._sync_binary_update_button)
        self.binary_update_timer.start()
        self.resources = ResourceMonitor()
        self._resources_busy = False
        self.resources_timer = QTimer(self)
        self.resources_timer.setInterval(3000)
        self.resources_timer.timeout.connect(self._sample_resources)
        self.resources_timer.start()
        self._sample_resources()

    def _sample_resources(self) -> None:
        if self._resources_busy:
            return
        self._resources_busy = True
        threading.Thread(
            target=self._sample_resources_worker,
            name="resource-monitor",
            daemon=True,
        ).start()

    def _sample_resources_worker(self) -> None:
        try:
            ram_used, ram_total = self.resources.system_memory()
            data = {
                "tool": self.resources.process_usage(),
                "system": {
                    "cpu": self.resources.system_cpu_percent(),
                    "ram_used": ram_used,
                    "ram_total": ram_total,
                    "gpu": self.resources.gpu(),
                    "disk_free": self.resources.disk_free_gb(
                        self.application.settings.output_dir
                        or self.application.settings.data_dir),
                },
            }
        except Exception:
            data = None
        self.resources_sampled.emit(data)

    def _on_resources_sampled(self, data) -> None:
        self._resources_busy = False
        if not data:
            self.disk_status.setText("Tài nguyên: không đọc được")
            self.dashboard.set_performance(None)
            return
        system = data["system"]
        parts = [
            f"Máy: CPU {system['cpu']:.0f}%",
            f"RAM {system['ram_used']:.1f}/{system['ram_total']:.1f} GB",
        ]
        if system.get("gpu"):
            percent, _vram_used, _vram_total = system["gpu"]
            parts.append(f"GPU {percent:.0f}%")
        if system.get("disk_free", -1) >= 0:
            drive = Path(self.application.settings.output_dir
                         or self.application.settings.data_dir).drive or "?"
            parts.append(f"Ổ {drive} {system['disk_free']:.1f} GB")
        cpu, ram_mb, processes = data["tool"]
        parts.append(f"Tool: CPU {cpu:.0f}% · RAM {ram_mb:.0f} MB · {processes} tiến trình")
        self.disk_status.setText(" | ".join(parts))
        self.dashboard.set_performance(data)

    def _sync_binary_update_button(self) -> None:
        if self._binary_update_busy:
            return
        for name, button in self.update_buttons.items():
            labels = self.application.pending_binary_update_labels([name])
            if not labels:
                button.setVisible(False)
                continue
            visible = button.isVisible()
            button.setText("Cập nhật " + labels[0])
            button.setVisible(True)
            if not visible:
                show_toast(
                    self, "Có bản cập nhật: " + labels[0], "info", 6000)

    def _install_binary_updates(self, name: str) -> None:
        self._binary_update_busy = True
        for button in self.update_buttons.values():
            button.setEnabled(False)
        self.update_buttons[name].setText("Đang cập nhật…")
        threading.Thread(
            target=self._install_binary_updates_worker,
            args=(name,),
            name="binary-update-install",
            daemon=True,
        ).start()

    def _install_binary_updates_worker(self, name: str) -> None:
        try:
            ok, message = self.application.install_pending_binary_updates(
                [name])
        except Exception as exc:
            self.binary_update_finished.emit(name, False, str(exc))
        else:
            self.binary_update_finished.emit(name, ok, message)

    def _on_binary_update_finished(self, name: str, ok: bool,
                                   message: str) -> None:
        self._binary_update_busy = False
        for button in self.update_buttons.values():
            button.setEnabled(True)
        show_toast(
            self, message or "Đã cập nhật binary.",
            "success" if ok else "error", 6000)
        self._sync_binary_update_button()

    def _sync_bell_button(self) -> None:
        self.stop_bell_button.setVisible(NOTIFICATION_BELL.is_playing)
        tunnel_text = self.application.tunnel.status_text()
        if tunnel_text != self.tunnel_status.text():
            self.tunnel_status.setText(tunnel_text)
            self.tunnel_status.setToolTip(tunnel_text)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.style().standardIcon(QStyle.SP_ComputerIcon), self)
        menu = QMenu(self)
        show_action = QAction("Mở MMO App", self)
        show_action.triggered.connect(self._show_window)
        exit_action = QAction("Thoát hoàn toàn", self)
        exit_action.triggered.connect(self._exit_from_tray)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(exit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self._show_window() if reason == QSystemTrayIcon.Trigger else None)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def _navigate(self, index: int) -> None:
        for nav_index, button in enumerate(self._nav):
            button.setChecked(nav_index == index)
        self.stack.setCurrentIndex(index)
        self.page_name.setText(self._nav[index].text().split("   ", 1)[-1])

    def _save_splitter_sizes(self) -> None:
        self.preferences.setValue("ui/activity_sizes", self.splitter.sizes())

    def _restore_activity_panel(self) -> None:
        visible = bool(self.preferences.value("ui/activity_panel", True, type=bool))
        self.activity_button.blockSignals(True)
        self.activity_button.setChecked(visible)
        self.activity_button.blockSignals(False)
        self.activity_panel.setVisible(visible)
        sizes = self.preferences.value("ui/activity_sizes", [])
        if isinstance(sizes, list) and len(sizes) == 2:
            self.splitter.setSizes([int(sizes[0]), int(sizes[1])])

    def _toggle_activity_panel(self, visible: bool) -> None:
        self.activity_panel.setVisible(bool(visible))
        sizes = self.preferences.value("ui/activity_sizes", [])
        if visible and isinstance(sizes, list) and len(sizes) == 2:
            self.splitter.setSizes([int(sizes[0]), int(sizes[1])])
        self.preferences.setValue("ui/activity_panel", bool(visible))

    def _toggle_theme(self) -> None:
        self._theme_mode = ThemeMode.DARK if self._theme_mode == ThemeMode.LIGHT else ThemeMode.LIGHT
        self.preferences.setValue("ui/theme", self._theme_mode.value)
        self._apply_theme()

    def _change_font(self, delta: float) -> None:
        self._font_pt = max(8.0, min(16.0, self._font_pt + delta))
        self.preferences.setValue("ui/font_pt", self._font_pt)
        self._apply_theme()

    def _apply_theme(self) -> None:
        QApplication.instance().setStyleSheet(stylesheet(self._theme_mode, self._font_pt))
        # Table row heights are pixel-based; scale them with the font.
        row_height = int(self._font_pt * 2.6) + 4
        for view in self.findChildren(QTableView):
            view.verticalHeader().setDefaultSectionSize(row_height)
        self.theme_button.setText("☀" if self._theme_mode == ThemeMode.DARK else "◐")
        self.theme_button.setToolTip("Chuyển sang giao diện sáng" if self._theme_mode == ThemeMode.DARK else "Chuyển sang giao diện tối")

    def _start_pipeline(self) -> None:
        self.controller.start_all()

    def _pause_pipeline(self) -> None:
        if QMessageBox.question(self, "Tạm dừng toàn bộ", "Tất cả tác vụ mới sẽ tạm dừng. Bạn có muốn tiếp tục?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.controller.pause_all()

    def _kill_running_jobs(self) -> tuple[int, int]:
        return self.application.kill_running_jobs()

    def _set_pipeline_state(self, running: bool) -> None:
        self.dashboard.set_running(running)
        self.task_status.setText("Hệ thống đang hoạt động" if running else vi.TASKS_IDLE)

    def _set_operation_busy(self, busy: bool) -> None:
        if busy:
            if not self._busy_cursor:
                QApplication.setOverrideCursor(Qt.WaitCursor)
                self._busy_cursor = True
            self.task_status.setText("Đang thực hiện yêu cầu…")
        elif self._busy_cursor:
            QApplication.restoreOverrideCursor()
            self._busy_cursor = False

    def _refresh_current_page(self) -> None:
        refresh = getattr(self.stack.currentWidget(), "refresh", None)
        if callable(refresh):
            refresh()

    def _show_operation_error(self, message: str) -> None:
        QMessageBox.warning(self, "Chưa thể hoàn thành", f"{message}\n\nHãy kiểm tra cấu hình và thử lại.")

    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _exit_from_tray(self) -> None:
        self.tray.hide()
        self.application.shutdown()
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        if self.isMaximized():
            normal = self.normalGeometry()
            saved_size, saved_position = normal.size(), normal.topLeft()
        else:
            saved_size, saved_position = self.size(), self.pos()
        self.preferences.setValue("ui/size", saved_size)
        self.preferences.setValue("ui/position", saved_position)
        answer = QMessageBox.question(
            self, "Thoát MMO App", "Bạn có muốn dừng hoàn toàn ứng dụng?\n\nChọn Không để tiếp tục chạy dưới khay hệ thống.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer == QMessageBox.No:
            if self.tray.isVisible():
                self.hide()
                self.tray.showMessage("MMO App", "Ứng dụng vẫn đang chạy trong khay hệ thống.")
            else:
                QMessageBox.information(self, "Khay hệ thống không khả dụng", "Không thể ẩn ứng dụng vì máy không có khay hệ thống khả dụng.")
            event.ignore()
            return
        self.tray.hide()
        self.application.shutdown()
        event.accept()


class _WheelValueGuard(QObject):
    """Prevent the mouse wheel from changing spin boxes and combo boxes."""

    def eventFilter(self, obj, event) -> bool:
        if event.type() != QEvent.Wheel or not shiboken6.isValid(obj):
            return False
        return isinstance(obj, (QAbstractSpinBox, QComboBox))


def run() -> None:
    qt_app = QApplication(sys.argv)
    qt_app.setApplicationName("MMOApp")
    qt_app.setOrganizationName("MMOApp")
    qt_app._wheel_guard = _WheelValueGuard(qt_app)
    qt_app.installEventFilter(qt_app._wheel_guard)
    window = MainWindow(Application())
    window.show()
    sys.exit(qt_app.exec())
