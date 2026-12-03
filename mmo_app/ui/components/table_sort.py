from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QCollator, Qt


def sort_rows(rows: list[dict], column: int, descending: bool,
              text_for: Callable[[dict, int], Any]) -> list[dict]:
    """Sort the full row list by a column's displayed text, not just one page."""
    collator = QCollator()
    collator.setNumericMode(True)
    return sorted(
        rows,
        key=lambda row: collator.sortKey(str(text_for(row, column) or "")),
        reverse=descending,
    )


class TableSorter:
    """Click a header to sort the whole list before pagination.

    Starts without an indicator so each page keeps its current SQL order
    until the user clicks a column.
    """

    def __init__(self, table, text_for: Callable[[dict, int], Any],
                 on_sorted: Callable[[], None] | None = None):
        self.table = table
        self.text_for = text_for
        self.on_sorted = on_sorted or (lambda: None)
        self.column = -1
        self.order = Qt.AscendingOrder
        header = table.horizontalHeader()
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self.sort_by)

    def sort_by(self, column: int) -> None:
        if column == self.column:
            self.order = (
                Qt.DescendingOrder if self.order == Qt.AscendingOrder
                else Qt.AscendingOrder)
        else:
            self.column = column
            self.order = Qt.AscendingOrder
        header = self.table.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.setSortIndicator(self.column, self.order)
        self.on_sorted()

    def apply(self, rows: list[dict]) -> list[dict]:
        if self.column < 0:
            return rows
        return sort_rows(
            rows, self.column, self.order == Qt.DescendingOrder, self.text_for)
