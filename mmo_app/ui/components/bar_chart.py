from __future__ import annotations

import math

from PySide6.QtCore import QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from ..theme.tokens import TOKENS, ThemeMode


def _theme_tokens() -> dict[str, str]:
    mode = QSettings("MMOApp", "MMOApp").value("ui/theme", ThemeMode.LIGHT.value)
    try:
        return TOKENS[ThemeMode(mode)]
    except ValueError:
        return TOKENS[ThemeMode.LIGHT]


class BarChart(QWidget):
    """Daily posting counts with a themed axis and grid."""

    def __init__(self):
        super().__init__()
        self._labels: list[str] = []
        self._values: list[int] = []
        self.setMinimumHeight(180)

    def set_data(self, labels: list[str], values: list[int]) -> None:
        self._labels = labels
        self._values = values
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        tokens = _theme_tokens()
        muted = QColor(tokens["muted"])
        grid = QColor(tokens["border"])
        primary = QColor(tokens["primary"])
        text = QColor(tokens["text"])
        font = painter.font()
        small = QFont(font)
        small.setPointSizeF(max(6.0, font.pointSizeF() - 1.5))
        painter.setFont(small)

        if not self._labels:
            painter.setPen(muted)
            painter.drawText(self.rect(), Qt.AlignCenter, "Chưa có dữ liệu đăng bài")
            return

        margin_left, margin_right = 38, 14
        margin_top, margin_bottom = 22, 28
        plot_width = max(1, self.width() - margin_left - margin_right)
        plot_height = max(1, self.height() - margin_top - margin_bottom)
        left = margin_left
        right = margin_left + plot_width
        bottom = margin_top + plot_height

        values = self._values
        top = 2
        while top < (max(values) if values else 0):
            top *= 2
        for tick in (0, top // 2, top):
            y = bottom - plot_height * tick / top
            painter.setPen(QPen(grid, 1))
            painter.drawLine(left, int(y), right, int(y))
            painter.setPen(muted)
            painter.drawText(
                0, int(y) - 8, margin_left - 8, 16,
                Qt.AlignRight | Qt.AlignVCenter, str(tick))

        slot = plot_width / max(1, len(self._labels))
        bar_width = int(min(46.0, max(10.0, slot * 0.5)))
        label_step = max(1, math.ceil(46.0 / slot))
        for index, (label, value) in enumerate(zip(self._labels, values)):
            center_x = left + slot * (index + 0.5)
            if value:
                height = plot_height * min(value / top, 1.0)
                y = bottom - height
                radius = min(6.0, height)
                painter.setPen(Qt.NoPen)
                painter.setBrush(primary)
                painter.drawRoundedRect(
                    QRectF(center_x - bar_width / 2, y, bar_width, height), radius, radius)
                painter.drawRect(QRectF(
                    center_x - bar_width / 2, bottom - radius, bar_width, radius))
                painter.setPen(text)
                painter.drawText(
                    QRectF(center_x - slot / 2, max(0.0, y - 18), slot, 16),
                    Qt.AlignHCenter | Qt.AlignBottom, str(value))
            painter.setPen(primary if index == len(self._labels) - 1 else muted)
            if (len(self._labels) - 1 - index) % label_step == 0:
                painter.drawText(
                    QRectF(left + slot * index, bottom + 6, slot, 18),
                    Qt.AlignHCenter | Qt.AlignTop, label)

        if not any(values):
            painter.setFont(font)
            painter.setPen(muted)
            painter.drawText(
                QRectF(left, margin_top, plot_width, plot_height),
                Qt.AlignCenter, "Chưa có video đăng trong khoảng này")
        painter.end()
