"""Editable local sheet for LEX trials. No formulas are executed here."""
import csv
import io

from qt_compat import QtCore, QtGui, QtWidgets
from model.GoogleSheetsHelper import column_to_letter
from model.TableRuleSamples import (clipboard_html, positions, prefer_clipboard_values,
                                    read_clipboard_table, shift_merges, validate_merges)
from model.TableRuleTrial import MAX_COLUMNS, MAX_ROWS, validate_grid


def pack_tsv(rows):
    output = io.StringIO(newline="")
    csv.writer(output, delimiter="\t", lineterminator="\r\n").writerows(rows)
    return output.getvalue().removesuffix("\r\n")


class RuleGrid(QtWidgets.QTableWidget):
    edited = QtCore.Signal()
    pasted = QtCore.Signal(str)

    def __init__(self, values, parse, parent=None, *, merges=(), locked=False):
        super().__init__(parent)
        self.parse = parse
        self.locked = locked
        if locked:
            self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectItems)
        self.verticalHeader().setDefaultSectionSize(25)
        self.horizontalHeader().setDefaultSectionSize(126)
        self.setWordWrap(False)
        self.set_values(values, merges=merges)
        self.itemChanged.connect(self.clear_preview_and_notify)

    def set_values(self, values, marked=(), *, merges=()):
        validate_grid(values)
        validate_merges(merges)
        blocker = QtCore.QSignalBlocker(self)
        self.clearSpans()
        self.clearContents()
        self.resize_grid(min(MAX_ROWS, max(12, len(values) + 2, *(i + h for i, _, h, _ in merges))),
                         min(MAX_COLUMNS, max(8, max(map(len, values), default=0) + 1,
                                              *(j + w for _, j, _, w in merges))))
        self.marked = set(map(tuple, marked))
        for i, row in enumerate(values):
            for j, value in enumerate(row):
                if value != "" or (i, j) in self.marked:
                    cell = QtWidgets.QTableWidgetItem(str(value))
                    if (i, j) in self.marked:
                        cell.setBackground(QtGui.QColor("#dbf3d8"))
                        cell.setForeground(QtGui.QColor("#183918"))
                    self.setItem(i, j, cell)
        self.set_merges(merges)
        del blocker

    def set_merges(self, merges):
        self.clearSpans()
        self.merges = list(map(tuple, merges))
        for row, column, height, width in self.merges:
            self.setSpan(row, column, height, width)

    def resize_grid(self, rows, cols):
        self.setRowCount(rows)
        self.setColumnCount(cols)
        self.setHorizontalHeaderLabels([column_to_letter(i + 1) for i in range(cols)])

    def values(self):
        rows = []
        for i in range(self.rowCount()):
            row = [self.cell(i, j) for j in range(self.columnCount())]
            while row and not row[-1]:
                row.pop()
            rows.append(row)
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def setPlainText(self, text):
        self.set_values(self.parse(text))
        self.edited.emit()

    def toPlainText(self):
        return pack_tsv(self.values())

    def cell(self, row, col):
        item = self.item(row, col)
        return item.text() if item is not None else ""

    def clear_preview_and_notify(self, *_):
        with QtCore.QSignalBlocker(self):
            for row, column in self.marked:
                item = self.item(row, column)
                if item is not None:
                    item.setData(QtCore.Qt.ItemDataRole.BackgroundRole, None)
                    item.setData(QtCore.Qt.ItemDataRole.ForegroundRole, None)
            self.marked.clear()
        self.edited.emit()

    def copy_cells(self):
        spans = self.selectedRanges()
        if spans:
            span = spans[0]
            rows = [[self.cell(i, j) for j in range(span.leftColumn(), span.rightColumn() + 1)]
                    for i in range(span.topRow(), span.bottomRow() + 1)]
            merges = [(i - span.topRow(), j - span.leftColumn(), height, width)
                      for i, j, height, width in self.merges
                      if span.topRow() <= i and i + height - 1 <= span.bottomRow()
                      and span.leftColumn() <= j and j + width - 1 <= span.rightColumn()]
            data = QtCore.QMimeData()
            data.setText(pack_tsv(rows))
            if merges:
                data.setHtml(clipboard_html(rows, merges))
            QtWidgets.QApplication.clipboard().setMimeData(data)

    def paste_cells(self):
        if self.locked:
            return
        data = QtWidgets.QApplication.clipboard().mimeData()
        if data is None or not (data.hasHtml() or data.hasText()):
            return
        plain, parsed_html, note = None, None, ""
        try:
            if data.hasHtml():
                try:
                    parsed_html = read_clipboard_table(data.html())
                except ValueError as error:
                    note = str(error)
            if data.hasText() and data.text():
                try:
                    plain = self.parse(data.text())
                except (ValueError, csv.Error):
                    if not parsed_html:
                        raise
            if parsed_html:
                values, merges = prefer_clipboard_values(parsed_html, plain)
                self.paste_data(values, merges)
                self.pasted.emit(f"已粘贴，保留 {len(merges)} 个合并区域。" if merges else "已粘贴 HTML 表格。")
            elif plain:
                self.paste_data(plain)
                self.pasted.emit((note + " " if note else "") +
                                 "已按纯文本粘贴；剪贴板未提供可用的合并信息。")
            elif note:
                raise ValueError(note)
        except (ValueError, csv.Error) as error:
            QtWidgets.QMessageBox.warning(self, "无法粘贴", str(error))

    def paste_data(self, values, merges=()):
        validate_grid(values)
        validate_merges(merges)
        row, col = max(0, self.currentRow()), max(0, self.currentColumn())
        end_row, end_col = row + len(values), col + max(map(len, values), default=0)
        if end_row > MAX_ROWS or end_col > MAX_COLUMNS:
            raise ValueError("粘贴区域超出测试表的行列限制。")
        retained = []
        for i, j, height, width in self.merges:
            if i >= end_row or i + height <= row or j >= end_col or j + width <= col:
                retained.append((i, j, height, width))
            elif row > i or col > j or end_row < i + height or end_col < j + width:
                raise ValueError("粘贴区域与现有合并单元格部分重叠。请先取消合并，或选择完整区域。")
        combined = retained + [(row+i, col+j, height, width) for i, j, height, width in merges]
        validate_merges(combined)
        with QtCore.QSignalBlocker(self):
            self.resize_grid(max(end_row, self.rowCount()), max(end_col, self.columnCount()))
            for i, cells in enumerate(values, row):
                for j, value in enumerate(cells, col):
                    self.setItem(i, j, QtWidgets.QTableWidgetItem(str(value)))
            covered = validate_merges(combined)
            for (i, j), anchor in covered.items():
                if (i, j) != anchor and row <= i < end_row and col <= j < end_col:
                    self.takeItem(i, j)
            self.set_merges(combined)
        self.clear_preview_and_notify()

    def clear_cells(self):
        with QtCore.QSignalBlocker(self):
            for index in self.selectedIndexes():
                if self.item(index.row(), index.column()) is not None:
                    self.takeItem(index.row(), index.column())
        self.clear_preview_and_notify()

    def structure(self, kind, direction):
        row, col = max(0, self.currentRow()), max(0, self.currentColumn())
        axis, offset = (0, row) if kind == "row" else (1, col)
        size, maximum = (self.rowCount(), MAX_ROWS) if axis == 0 else (self.columnCount(), MAX_COLUMNS)
        if (direction > 0 and size >= maximum) or (direction < 0 and size <= 1):
            return
        merges = shift_merges(self.merges, axis, offset, direction)
        self.clearSpans()
        if kind == "row":
            if direction > 0 and self.rowCount() < MAX_ROWS:
                self.insertRow(row)
            elif direction < 0 and self.rowCount() > 1:
                self.removeRow(row)
        else:
            if direction > 0 and self.columnCount() < MAX_COLUMNS:
                self.insertColumn(col)
            elif direction < 0 and self.columnCount() > 1:
                self.removeColumn(col)
            self.setHorizontalHeaderLabels([column_to_letter(i + 1) for i in range(self.columnCount())])
        self.set_merges(merges)
        self.clear_preview_and_notify()
        self.setCurrentCell(min(row, self.rowCount() - 1), min(col, self.columnCount() - 1))

    def merge_selection(self):
        selected = self.selectedRanges()
        if len(selected) != 1:
            return
        selection = selected[0]
        area = (selection.topRow(), selection.leftColumn(), selection.rowCount(), selection.columnCount())
        if area[2] * area[3] < 2:
            return
        try:
            merges = self.merges + [area]
            validate_merges(merges)
            if any((i, j) != area[:2] and self.cell(i, j) for i, j in positions(area)):
                raise ValueError("其他单元格还有内容。请先清理，避免合并时丢失。")
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "无法合并单元格", str(error))
            return
        self.set_merges(merges)
        self.clear_preview_and_notify()

    def unmerge_current(self):
        row, col = self.currentRow(), self.currentColumn()
        remaining = [(i, j, h, w) for i, j, h, w in self.merges if not (i <= row < i+h and j <= col < j+w)]
        if len(remaining) != len(self.merges):
            self.set_merges(remaining)
            self.clear_preview_and_notify()

    def keyPressEvent(self, event):
        if not self.locked and event.matches(QtGui.QKeySequence.StandardKey.Paste):
            self.paste_cells()
        elif event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copy_cells()
        elif not self.locked and event.key() in (QtCore.Qt.Key.Key_Delete, QtCore.Qt.Key.Key_Backspace):
            self.clear_cells()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def contextMenuEvent(self, event):
        target = self.indexAt(event.pos())
        if target.isValid() and not self.selectionModel().isSelected(target):
            self.setCurrentCell(target.row(), target.column())
        menu = QtWidgets.QMenu(self)
        menu.addAction("复制所选", self.copy_cells)
        if self.locked:
            menu.exec(event.globalPos())
            return
        menu.addAction("粘贴到当前格", self.paste_cells)
        menu.addAction("清空所选内容", self.clear_cells)
        menu.addAction("合并所选单元格", self.merge_selection)
        menu.addAction("取消当前合并", self.unmerge_current)
        menu.addSeparator()
        for title, kind, direction in (("在当前行上方插行", "row", 1), ("删除当前行", "row", -1),
                                       ("在当前列左侧插列", "col", 1), ("删除当前列", "col", -1)):
            menu.addAction(title, lambda k=kind, d=direction: self.structure(k, d))
        menu.exec(event.globalPos())
