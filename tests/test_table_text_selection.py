import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QHelpEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QStyleOptionViewItem,
    QTableWidgetItem,
    QToolTip,
)

from mmo_app.ui.components.copyable_table import CopyableTable


class TableTextSelectionTest(unittest.TestCase):
    """Drag inside a cell selects text; click and double-click do not edit."""

    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.table = CopyableTable(2, 2)
        for row in range(2):
            self.table.setItem(row, 0, QTableWidgetItem("hello world alpha beta"))
            self.table.setItem(row, 1, QTableWidgetItem("second"))
        self.table.resize(500, 200)
        self.table.show()
        self.app.processEvents()

    def tearDown(self):
        self.table.close()
        self.table.deleteLater()
        self.app.processEvents()

    def _cell(self, row, column):
        return self.table.visualRect(self.table.model().index(row, column))

    def _move(self, pos):
        event = QMouseEvent(
            QEvent.MouseMove, QPointF(pos),
            QPointF(self.table.viewport().mapToGlobal(pos)),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(self.table.viewport(), event)

    def _drag(self, rect):
        start = rect.topLeft() + QPoint(10, rect.height() // 2)
        QTest.mousePress(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier, start)
        self._move(start + QPoint(40, 0))
        self._move(start + QPoint(90, 0))
        QTest.mouseRelease(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier,
            start + QPoint(90, 0))
        self.app.processEvents()

    def test_drag_selects_text_without_cell_state(self):
        self._drag(self._cell(0, 0))
        editor = self.table.text_selection.editor
        self.assertIsNotNone(editor)
        self.assertTrue(editor.textCursor().hasSelection())
        self.assertEqual(self.table.selectionModel().selectedIndexes(), [])

    def test_click_selects_cell_without_editor(self):
        QTest.mouseClick(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier,
            self._cell(1, 1).center())
        self.app.processEvents()
        self.assertIsNone(self.table.text_selection.editor)
        self.assertTrue(self.table.selectionModel().isSelected(
            self.table.model().index(1, 1)))

    def test_click_keeps_scroll_position(self):
        self.table.setColumnWidth(0, 300)
        self.table.setColumnWidth(1, 300)
        self.table.resize(300, 200)
        self.app.processEvents()
        bar = self.table.horizontalScrollBar()
        bar.setValue(100)
        self.app.processEvents()
        QTest.mouseClick(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier,
            QPoint(self.table.viewport().width() - 3, 60))
        self.app.processEvents()
        self.assertEqual(bar.value(), 100)

    def test_double_click_does_not_open_editor(self):
        QTest.mouseDClick(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier,
            self._cell(0, 0).center())
        self.app.processEvents()
        self.assertIsNone(self.table.text_selection.editor)

    def test_press_selects_cell_immediately(self):
        QTest.mousePress(
            self.table.viewport(), Qt.LeftButton, Qt.NoModifier,
            self._cell(0, 0).center())
        self.app.processEvents()
        self.assertTrue(self.table.selectionModel().isSelected(
            self.table.model().index(0, 0)))

    def _help_event(self, row, column):
        index = self.table.model().index(row, column)
        option = QStyleOptionViewItem()
        self.table.initViewItemOption(option)
        option.rect = self.table.visualRect(index)
        event = QHelpEvent(QEvent.ToolTip, QPoint(0, 0), QPoint(0, 0))
        try:
            return self.table.itemDelegate().helpEvent(
                event, self.table, option, index)
        finally:
            QToolTip.hideText()

    def test_tooltip_only_when_cell_is_clipped(self):
        # Logs-style tables grow rows to fit, so hovering must stay quiet.
        self.table.resizeRowsToContents()
        self.app.processEvents()
        self.assertFalse(self._help_event(0, 0))
        self.table.setRowHeight(0, 12)
        self.app.processEvents()
        self.assertTrue(self._help_event(0, 0))


if __name__ == "__main__":
    unittest.main()
