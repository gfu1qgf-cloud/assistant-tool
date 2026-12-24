"""Visual, alpha-aware color/list editor using the existing caption color schema."""
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .caption_styles import colors


class EffectColorEditor(QtWidgets.QWidget):
    def __init__(self, value, parent=None, *, single=False):
        super().__init__(parent)
        self.single = single
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.swatches = QtWidgets.QVBoxLayout()
        root.addLayout(self.swatches)
        tools = QtWidgets.QHBoxLayout()
        # The toolbar layout is not attached yet when visibility is first set.
        self.add_button = QtWidgets.QPushButton('＋添加颜色', self)
        self.add_button.setAutoDefault(False)
        self.add_button.setToolTip('添加渐变色或多层描边色；最多8种，顺序与画面效果一致。')
        self.add_button.clicked.connect(self.add_color)
        tools.addWidget(self.add_button)
        self.add_button.setVisible(not single)
        self.choice_rule=None;self._setting=False
        self.advanced = QtWidgets.QToolButton()
        self.advanced.setText('色值（可选）')
        self.advanced.setCheckable(True)
        tools.addWidget(self.advanced)
        tools.addStretch()
        root.addLayout(tools)
        self.field = QtWidgets.QLineEdit(','.join(map(str, value)) if isinstance(value, list) else str(value))
        self.field.setPlaceholderText('#RRGGBB；多个颜色用逗号分隔')
        root.addWidget(self.field)
        self.field.hide()
        self.advanced.toggled.connect(self.field.setVisible)
        self.error = WrappedHint()
        self.error.setWordWrap(True)
        self.error.setStyleSheet('color:#c33442;')
        root.addWidget(self.error)
        self.buttons = []
        self.field.textChanged.connect(self.refresh)
        self.refresh()

    def text(self):
        return self.field.text()

    def setText(self, value):
        self._setting=True
        try:self.field.setText(value)
        finally:self._setting=False

    def bind_choice(self,layer,path):
        import copy
        self.choice_rule=copy.deepcopy(layer.get('color_rules',{}).get(path))
        self.refresh_choice()

    def refresh_choice(self):
        for button in getattr(self,'buttons',[]):button.update()

    def choose_palette(self,mode=None):
        from .palette_ui import PaletteChoice
        try:
            dialog=PaletteChoice(self.text(),self.choice_rule,self,alpha=True)
            if mode:dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
            if dialog.exec()==QtWidgets.QDialog.DialogCode.Accepted:
                self.choice_rule=dialog.rule;self._setting=True
                try:self.field.textChanged.emit(self.field.text())
                finally:self._setting=False
            dialog.deleteLater();self.refresh_choice()
        except (ValueError,OSError) as error:self.error.setText(str(error));self.error.show()

    def refresh(self):
        if not self._setting:self.choice_rule=None
        self.refresh_choice()
        while self.swatches.count():
            widget = self.swatches.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self.buttons = []
        try:
            values = colors(self.text())
            if self.single and len(values) != 1:
                raise ValueError('请选择一个颜色。')
        except ValueError:
            self.advanced.setChecked(True)
            self.error.setText('颜色无效，请在上方色值框修正，或取消本次修改。')
            self.error.show()
            self.add_button.setEnabled(False)
            return
        self.error.hide()
        self.add_button.setEnabled(len(values) < 8)
        for index, value in enumerate(values):
            row = QtWidgets.QWidget(self)
            layout = QtWidgets.QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            from .color_field import ColorField
            from .palette_ui import edit_library
            button = ColorField(value)
            button.setAutoDefault(False)
            button.setToolTip('点击打开取色器；当前颜色：' + value)
            pixmap = QtGui.QPixmap(36, 20)
            pixmap.fill(QtGui.QColor(value))
            button.setIcon(QtGui.QIcon(pixmap))
            button.setIconSize(QtCore.QSize(36, 20))
            button.clicked.connect(lambda _checked=False, index=index: self.choose_color(index))
            button.rule_source=lambda:self.choice_rule
            button.set_color_menu(button.click,lambda:self.choose_palette('family'),lambda:self.choose_palette('palette'),lambda:edit_library(self))
            layout.addWidget(button, 1)
            if not self.single:
                remove = QtWidgets.QToolButton()
                remove.setText('×')
                remove.setToolTip(f'移除第 {index + 1} 个颜色')
                remove.setEnabled(len(values) > 1)
                remove.clicked.connect(lambda _checked=False, index=index: self.remove_color(index))
                layout.addWidget(remove)
            self.swatches.addWidget(row)
            self.buttons.append(button)

    def pick(self, initial):
        color = QtWidgets.QColorDialog.getColor(QtGui.QColor(initial), self, '选择字幕效果颜色',
            QtWidgets.QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if not color.isValid():
            return None
        return color.name(QtGui.QColor.NameFormat.HexArgb if color.alpha() != 255 else QtGui.QColor.NameFormat.HexRgb)

    def choose_color(self, index):
        values = colors(self.text())
        value = self.pick(values[index])
        if value is not None:
            self.choice_rule=None
            values[index] = value
            self.setText(','.join(values))

    def add_color(self):
        values = colors(self.text())
        if self.single or len(values) >= 8:
            return
        value = self.pick(values[-1])
        if value is not None:
            self.choice_rule=None
            self.setText(','.join([*values, value]))

    def remove_color(self, index):
        values = colors(self.text())
        if len(values) > 1:
            self.choice_rule=None
            del values[index]
            self.setText(','.join(values))
