from __future__ import annotations

import shiboken6
from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QSettings,
    Qt,
)
from PySide6.QtGui import QAction, QBrush, QKeySequence, QMouseEvent, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QMenu,
    QStyledItemDelegate,
    QTableWidget,
    QTextEdit,
    QToolTip,
)

from ..theme import TOKENS, ThemeMode
from .row_hover import install_row_hover


class _ReadOnlyTextDelegate(QStyledItemDelegate):
    """Read-only cells; hover shows the full value of a clipped cell."""

    def helpEvent(self, event, view, option, index):  # type: ignore[override]
        """Only show the tooltip when the cell cannot show all its text.

        Showing it for every cell makes a large tooltip flash over the table
        while the user clicks from cell to cell.
        """
        text = str(index.data(Qt.DisplayRole) or "")
        if text:
            needed = self.sizeHint(option, index)
            if (needed.height() > option.rect.height() + 2
                    or needed.width() > option.rect.width() + 2):
                QToolTip.showText(event.globalPos(), text, view)
                return True
        return super().helpEvent(event, view, option, index)

    @staticmethod
    def _theme_tokens() -> dict[str, str]:
        mode = QSettings("MMOApp", "MMOApp").value("ui/theme", ThemeMode.LIGHT.value)
        try:
            return TOKENS[ThemeMode(mode)]
        except ValueError:
            return TOKENS[ThemeMode.LIGHT]


class _CellTextEditor(QTextEdit):
    """Read-only overlay used to select text inside one cell."""

    def __init__(self, parent, on_close):
        super().__init__(parent)
        self._on_close = on_close

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self._on_close()
            return
        if (event.matches(QKeySequence.Copy)
                and not self.textCursor().hasSelection()):
            QApplication.clipboard().setText(self.toPlainText())
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        # Scrolling ends text selection and scrolls the table instead.
        self._on_close()
        event.ignore()


class CellTextSelection(QObject):
    """Drag inside a cell to select its text like on a web page.

    A plain click still selects the cell; a plain drag selects the text of the
    cell under the cursor. The text lives in a read-only editor styled exactly
    like the cell (no blue box), so the cell itself never changes state.
    """

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.editor = None
        self._press_index = QPersistentModelIndex()
        self._press_pos = QPoint()
        self._dragging = False
        viewport = view.viewport()
        viewport.installEventFilter(self)
        model = view.model()
        model.rowsRemoved.connect(self.close)
        model.rowsInserted.connect(self.close)
        model.modelReset.connect(self.close)
        model.layoutChanged.connect(self.close)
        view.verticalScrollBar().valueChanged.connect(self.close)
        view.horizontalScrollBar().valueChanged.connect(self.close)
        view.horizontalHeader().sectionResized.connect(self.close)

    def close(self, *args) -> None:
        editor, self.editor = self.editor, None
        # The C++ editor can already be gone when its parent is torn down.
        if editor is not None and shiboken6.isValid(editor):
            had_focus = editor.hasFocus()
            editor.deleteLater()
            if had_focus and shiboken6.isValid(self.view):
                self.view.setFocus(Qt.OtherFocusReason)
        self._press_index = QPersistentModelIndex()
        self._dragging = False

    def open_for(self, index) -> None:
        """Context menu path: open the selecting overlay for one whole cell."""
        self._open(QModelIndex(index), select_all=True)

    def eventFilter(self, obj, event) -> bool:
        # Events can still arrive while the app tears the table down.
        if not shiboken6.isValid(obj) or not shiboken6.isValid(self.view):
            return False
        if obj is not self.view.viewport():
            return False
        etype = event.type()
        if etype == QEvent.MouseButtonPress:
            self.close()
            if event.button() != Qt.LeftButton or event.modifiers():
                return False
            pos = event.position().toPoint()
            index = self.view.indexAt(pos)
            if not index.isValid() or not str(index.data(Qt.DisplayRole) or ""):
                return False
            # Let Qt keep its own click handling (selection on press); only a
            # drag past the threshold turns into text selection.
            self._press_index = QPersistentModelIndex(index)
            self._press_pos = pos
            return False
        if etype == QEvent.MouseMove:
            pos = event.position().toPoint()
            if self._dragging:
                self._send_mouse(QEvent.MouseMove, pos)
                return True
            if (self._press_index.isValid()
                    and event.buttons() & Qt.LeftButton
                    and (pos - self._press_pos).manhattanLength()
                    >= QApplication.startDragDistance()):
                index = QModelIndex(self._press_index)
                self._press_index = QPersistentModelIndex()
                self._open(index, select_all=False)
                self._dragging = True
                self._send_mouse(QEvent.MouseButtonPress, self._press_pos)
                self._send_mouse(QEvent.MouseMove, pos)
                return True
            return False
        if etype == QEvent.MouseButtonRelease:
            if self._dragging:
                self._send_mouse(QEvent.MouseButtonRelease, event.position().toPoint())
                self._dragging = False
                return True
            self._press_index = QPersistentModelIndex()
            return False
        if etype == QEvent.Wheel:
            self.close()
        return False

    def _open(self, index: QModelIndex, select_all: bool) -> None:
        if not index.isValid():
            return
        view = self.view
        self.close()
        view.selectionModel().clearSelection()
        rect = view.visualRect(index)
        text = str(index.data(Qt.DisplayRole) or "")
        tokens = _ReadOnlyTextDelegate._theme_tokens()
        brush = index.data(Qt.ForegroundRole)
        color = brush.color().name() if isinstance(brush, QBrush) else tokens["text"]
        brush = index.data(Qt.BackgroundRole)
        if isinstance(brush, QBrush) and brush.style() != Qt.NoBrush:
            background = brush.color().name()
        else:
            # logsTable uses its own zebra colour in the theme stylesheet.
            alt = (tokens["table_alt"] if view.objectName() == "logsTable"
                   else tokens["surface_alt"])
            background = alt if index.row() % 2 else tokens["surface"]
        highlight = view.palette().highlight().color().name()
        highlighted = view.palette().highlightedText().color().name()
        wrap = view.wordWrap() or "\n" in text
        editor = _CellTextEditor(view.viewport(), self.close)
        editor.setReadOnly(True)
        editor.setFrameShape(QFrame.NoFrame)
        editor.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        editor.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        editor.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        # A blinking caret would look like an edit box; selection is the state.
        editor.setCursorWidth(0)
        editor.document().setDocumentMargin(0)
        editor.setWordWrapMode(
            QTextOption.WrapAtWordBoundaryOrAnywhere if wrap else QTextOption.NoWrap)
        editor.setFont(index.data(Qt.FontRole) or view.font())
        editor.setGeometry(rect)
        editor.setPlainText(text)
        top = 0 if wrap else max(
            0, (rect.height() - editor.document().size().height()) // 2)
        editor.setStyleSheet(
            f"QTextEdit {{ background: {background}; border: none;"
            f" padding: {int(top)}px 8px 0 8px; color: {color};"
            f" selection-background-color: {highlight}; selection-color: {highlighted}; }}")
        editor.destroyed.connect(self._forget_editor)
        editor.show()
        editor.setFocus(Qt.MouseFocusReason)
        if select_all:
            editor.selectAll()
        self.editor = editor

    def _forget_editor(self, obj=None, *_args) -> None:
        # Only clear our reference; a replaced editor may be destroyed later.
        if obj is self.editor:
            self.editor = None

    def _send_mouse(self, etype, pos: QPoint) -> None:
        editor = self.editor
        if editor is None:
            return
        local = QPointF(editor.viewport().mapFrom(self.view.viewport(), pos))
        global_pos = QPointF(self.view.viewport().mapToGlobal(pos))
        if etype == QEvent.MouseButtonPress:
            forwarded = QMouseEvent(
                etype, local, global_pos, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        elif etype == QEvent.MouseButtonRelease:
            forwarded = QMouseEvent(
                etype, local, global_pos, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        else:
            forwarded = QMouseEvent(
                etype, local, global_pos, Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(editor.viewport(), forwarded)


def install_text_selection(view) -> CellTextSelection:
    """Enable drag-to-select text inside cells for a table view."""
    return CellTextSelection(view)


class CopyableTable(QTableWidget):
    """TableWidget with cell/row selection and Ctrl+C copy support."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # Dragging inside a text cell selects its text (see CellTextSelection);
        # dragging an empty cell keeps the usual cell-range selection.
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setItemDelegate(_ReadOnlyTextDelegate(self))
        self.setShowGrid(True)
        self.setAlternatingRowColors(True)
        self.setWordWrap(True)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_copy_menu)
        install_row_hover(self)
        self.text_selection = install_text_selection(self)

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.Copy):
            self.copy_selection()
            event.accept()
            return
        super().keyPressEvent(event)

    def _show_copy_menu(self, position) -> None:
        index = self.indexAt(position)
        if index.isValid() and not self.selectionModel().isSelected(index):
            self.setCurrentCell(
                index.row(), index.column(), QItemSelectionModel.ClearAndSelect)
        menu = QMenu(self)
        copy_action = QAction("Sao chép", menu)
        copy_action.setShortcut(QKeySequence.Copy)
        copy_action.triggered.connect(self.copy_selection)
        copy_action.setEnabled(bool(self.selectedRanges()))
        menu.addAction(copy_action)
        select_action = QAction("Bôi đen chữ trong ô", menu)
        select_action.setEnabled(index.isValid())
        select_action.triggered.connect(
            lambda: self.text_selection.open_for(index))
        menu.addAction(select_action)
        menu.exec(self.viewport().mapToGlobal(position))

    def selected_text(self) -> str:
        ranges = self.selectedRanges()
        if not ranges:
            item = self.currentItem()
            return item.text() if item else ""
        blocks = []
        for cell_range in sorted(
                ranges, key=lambda item: (item.topRow(), item.leftColumn())):
            lines = []
            for row in range(cell_range.topRow(), cell_range.bottomRow() + 1):
                values = []
                for column in range(cell_range.leftColumn(), cell_range.rightColumn() + 1):
                    item = self.item(row, column)
                    values.append(item.text() if item else "")
                lines.append("\t".join(values))
            blocks.append("\n".join(lines))
        return "\n".join(blocks)

    def copy_selection(self) -> None:
        text = self.selected_text()
        if text:
            QApplication.clipboard().setText(text)
