"""Original-look thumbnails rendered from the exact same RGB functions as LUTs."""
from functools import lru_cache
import struct

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .node_input_bindings import lock_wired_parameter
from model.node_workflow.visual_nodes import LOOKS, look_rgb


@lru_cache(maxsize=32)
def _preview_pixels(style, width, height):
    # Each of the three original color ramps repeats a single scanline.
    # Cache immutable RGB32 bytes only, not Qt GUI resources.
    gradients = ((1, .73, .56), (.5, .75, 1), (1, 1, 1))
    rows = []
    for factors in gradients:
        row = []
        for x in range(width):
            value = x / max(1, width - 1)
            color = look_rgb(style, *(value * factor for factor in factors))
            row.append(QtGui.QColor.fromRgbF(*color).rgb())
        rows.append(struct.pack(f'={width}I', *row))
    return b''.join(rows[0 if y < height/3 else 1 if y < height*2/3 else 2] for y in range(height))


def thumbnail(style, width=160, height=90):
    pixels = _preview_pixels(style, width, height)
    image = QtGui.QImage(pixels, width, height, width * 4, QtGui.QImage.Format.Format_RGB32)
    return QtGui.QPixmap.fromImage(image.copy())


class LookPicker(QtWidgets.QComboBox):
    def __init__(self, style, parent):
        super().__init__(parent)
        self.setIconSize(QtCore.QSize(160, 90))
        for key, title, description in LOOKS:
            self.addItem(title, key)
            self.setItemData(self.count() - 1, description, QtCore.Qt.ItemDataRole.ToolTipRole)
        self.addItem('自选.cube', 'file')
        self.setCurrentIndex(max(0, self.findData(style)))
        self.load_icon(self.currentIndex())
        self.currentIndexChanged.connect(self.load_icon)

    def load_icon(self, index):
        key = self.itemData(index)
        if key and key != 'file' and self.itemIcon(index).isNull():
            self.setItemIcon(index, QtGui.QIcon(thumbnail(key)))

    def showPopup(self):
        # Choices remain selectable without computing all previews when the
        # user only changes strength or opens a custom .cube file.
        for index in range(self.count()):
            self.load_icon(index)
        super().showPopup()


class LutEditor(QtWidgets.QWidget):
    def __init__(self, params, changed, parent=None):
        super().__init__(parent)
        self.changed, self.params = changed, dict(params)
        root = QtWidgets.QFormLayout(self)
        self.style = LookPicker(params['style'], self)
        root.addRow('预设预览', self.style)
        row = QtWidgets.QHBoxLayout(); self.path = QtWidgets.QLineEdit(params.get('file', '')); row.addWidget(self.path)
        choose = QtWidgets.QToolButton(); choose.setText('…'); row.addWidget(choose); root.addRow('.cube文件', row)
        self.strength = QtWidgets.QDoubleSpinBox(); self.strength.setRange(0, 1); self.strength.setDecimals(3); self.strength.setSingleStep(.05); self.strength.setValue(params['strength'])
        root.addRow('强度 · 0为原画面', self.strength)
        sources = getattr(parent, 'workflow_parameter_sources', {})
        for locked in (lock_wired_parameter(sources, 'file', self.path, choose),
                       lock_wired_parameter(sources, 'strength', self.strength)):
            if locked is not None:
                root.addRow(locked)
        self.space = QtWidgets.QComboBox(); self.space.addItem('必须有SDR元数据', 'strict'); self.space.addItem('我确认源为SDR/Rec.709', 'assume_sdr')
        self.space.setCurrentIndex(max(0, self.space.findData(params['input_space']))); root.addRow('色彩空间', self.space)
        self.interpolation = QtWidgets.QComboBox()
        for key, title in (('nearest', '最近邻'), ('trilinear', '三线性'), ('tetrahedral', '四面体')): self.interpolation.addItem(title, key)
        self.interpolation.setCurrentIndex(max(0, self.interpolation.findData(params['interpolation']))); root.addRow('插值', self.interpolation)
        note = WrappedHint('上方为相同RGB规则生成的预设缩略图，不代表当前视频。\n完整原图／效果比较：将原视频与套用LUT的解算器分别接预览。仅支持SDR；不自动转换未知Log/HDR。')
        note.setWordWrap(True); root.addRow(note)
        for control in (self.style, self.space, self.interpolation): control.currentIndexChanged.connect(self.apply)
        self.strength.valueChanged.connect(self.apply); self.path.textEdited.connect(self.apply); choose.clicked.connect(self.choose)

    def apply(self, *_):
        self.changed(dict(style=self.style.currentData(), file=self.path.text(), strength=self.strength.value(),
                          input_space=self.space.currentData(), interpolation=self.interpolation.currentData()))

    def choose(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '选择SDR LUT', self.path.text(), '3D LUT (*.cube)')
        if path:
            self.path.setText(path); self.style.setCurrentIndex(self.style.findData('file')); self.apply()
