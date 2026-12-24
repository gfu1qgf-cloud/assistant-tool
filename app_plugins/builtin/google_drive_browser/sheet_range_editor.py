"""Edit A1 addresses as bounded column/row pairs, retaining the graph contract."""
import re

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .google_node_ops import _column, _letters, sheet_cells, sheet_range


class ColumnSpinBox(QtWidgets.QSpinBox):
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setRange(1,_column('ZZZ'))
        self.setKeyboardTracking(False)

    def textFromValue(self,value):
        return _letters(value)

    def valueFromText(self,text):
        return _column(text.strip().upper())

    def validate(self,text,position):
        value = text.strip()
        state = (QtGui.QValidator.State.Intermediate if not value else
                 QtGui.QValidator.State.Acceptable if re.fullmatch(r'[A-Za-z]{1,3}',value) else
                 QtGui.QValidator.State.Invalid)
        return state,text,position


class SheetRangeEditor(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal(str)

    def __init__(self,value,parent=None):
        super().__init__(parent)
        self.raw = value
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0,0,0,0)
        self.fixed = QtWidgets.QCheckBox('设置固定区域',self)
        self.fixed.setChecked(bool(value))
        outer.addWidget(self.fixed)
        self.cells = QtWidgets.QWidget(self)
        grid = QtWidgets.QGridLayout(self.cells)
        grid.setContentsMargins(0,0,0,0)
        grid.setHorizontalSpacing(4)
        grid.setColumnStretch(0,1)
        grid.setColumnStretch(1,2)
        self.start_col,self.end_col = ColumnSpinBox(self.cells),ColumnSpinBox(self.cells)
        self.start_row,self.end_row = QtWidgets.QSpinBox(self.cells),QtWidgets.QSpinBox(self.cells)
        for spin in (self.start_row,self.end_row):
            spin.setRange(1,9_999_999)
            spin.setKeyboardTracking(False)
        for i,(label,col,row) in enumerate((('起始',self.start_col,self.start_row),
                                          ('结束',self.end_col,self.end_row))):
            # Qt reserves room for grouped numeric text even for the letter box.
            # Size both controls for what they actually display in the inspector.
            for spin,sample in ((col,'ZZZ'),(row,'9999999')):
                policy = spin.sizePolicy()
                policy.setHorizontalPolicy(QtWidgets.QSizePolicy.Policy.Ignored)
                spin.setSizePolicy(policy)
                spin.setMinimumWidth(spin.fontMetrics().horizontalAdvance(sample)+26)
            grid.addWidget(QtWidgets.QLabel(label+'列'),i*2,0)
            grid.addWidget(QtWidgets.QLabel(label+'行'),i*2,1)
            grid.addWidget(col,i*2+1,0)
            grid.addWidget(row,i*2+1,1)
            col.setAccessibleName(label+'列')
            row.setAccessibleName(label+'行')
        try:
            _,start_col,start_row,end_col,end_row = sheet_cells(value)
        except ValueError:
            start_col,start_row,end_col,end_row = 1,1,1,1
        outer.addWidget(self.cells)
        self.hint = WrappedHint(self)
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        outer.addWidget(self.hint)
        for spin, number in zip((self.start_col,self.start_row,self.end_col,self.end_row),
                               (start_col,start_row,end_col,end_row)):
            spin.setValue(number)
            spin.valueChanged.connect(self.apply)
        self.fixed.toggled.connect(self.apply)
        self.update_hint()

    def apply(self,*_args):
        area = ''
        if self.fixed.isChecked():
            first = self.start_col.textFromValue(self.start_col.value()) + str(self.start_row.value())
            last = self.end_col.textFromValue(self.end_col.value()) + str(self.end_row.value())
            area = first if first==last else f'{first}:{last}'
        if area != self.raw:
            # Commit invalid combinations too, so a formal run cannot silently
            # use a previous valid region while the inspector shows a new one.
            self.raw = area
            self.changed.emit(area)
        self.update_hint()

    def update_hint(self):
        fixed = self.fixed.isChecked()
        self.cells.setEnabled(fixed)
        error = False
        if not fixed:
            message = '未设置固定区域；请勾选后选择，或从区域端口接入。'
        else:
            try:
                _,_first,width,height = sheet_range('范围预览',self.raw)
                area,*_ = sheet_cells(self.raw)
                message = f'当前区域：{area} · {width} 列 × {height} 行'
            except ValueError as problem:
                message = '固定区域无效：'+str(problem)
                error = True
        self.hint.setStyleSheet('color:#c33442;' if error else '')
        self.hint.setText(message)
