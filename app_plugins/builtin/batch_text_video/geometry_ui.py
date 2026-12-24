"""Shared, ID-bound position editor; geometry remains in normalized percentages."""
import copy
from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .geometry_anchors import anchor, center, distance, distance_range
from .layers import MAX_VISUAL_SIZE_PERCENT, normalize_layers
from .property_pairs import FieldPair

GEOMETRY_KEYS = ('x', 'y', 'width', 'height')


class UnitCombo(QtWidgets.QComboBox):
    def wheelEvent(self, event): event.ignore()


class GeometryEditor(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal(object)
    unitChanged = QtCore.pyqtSignal(str)
    message = QtCore.pyqtSignal(str)

    def __init__(self, unit='percent', parent=None):
        super().__init__(parent)
        self.layer, self.loading = None, False
        self.canvas_size = QtCore.QSize(1080, 1920)
        form = QtWidgets.QFormLayout(self)
        form.setContentsMargins(3, 3, 3, 3)
        form.setFieldGrowthPolicy(form.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(form.RowWrapPolicy.WrapLongRows)
        self.units = UnitCombo()
        self.units.addItem('百分比 %', 'percent'); self.units.addItem('像素 px', 'pixels')
        self.units.setCurrentIndex(max(0, self.units.findData(unit)))
        self.units.currentIndexChanged.connect(self._unit_changed)
        self.canvas_label = WrappedHint()
        self.canvas_label.setWordWrap(True)
        self.canvas_label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        unit_row = QtWidgets.QWidget(); unit_layout = QtWidgets.QHBoxLayout(unit_row)
        unit_layout.setContentsMargins(0,0,0,0)
        unit_layout.addWidget(self.units); unit_layout.addWidget(self.canvas_label,1)
        form.addRow('单位', unit_row)
        self.face_status = WrappedHint(); self.face_status.setWordWrap(True)
        self.face_status.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.face_status.hide(); form.addRow(self.face_status)
        self.units.setToolTip('人脸定位：首帧人脸中心作为位置基准；X/Y是相对画布中心的偏移，0居中，宽高仍为百分比。')
        self.anchor_controls, self.properties, self.geometry_labels = {}, {}, {}
        for axis, label, choices in (
                ('x', 'X', (('中心', 'center'), ('左边', 'left'), ('右边', 'right'))),
                ('y', 'Y', (('中心', 'center'), ('上边', 'top'), ('下边', 'bottom')))):
            combo = QtWidgets.QComboBox()
            combo.setSizeAdjustPolicy(combo.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(3)
            for text, value in choices: combo.addItem(text, value)
            combo.currentIndexChanged.connect(self._anchor_changed)
            combo.setToolTip('切换基准不移动控件；边距0即贴边，负数表示部分超出画面。')
            self.anchor_controls[axis] = combo
        self.anchor_pair = FieldPair([(axis, axis.upper(), control) for axis,control in self.anchor_controls.items()])
        form.addRow('基准', self.anchor_pair)
        for key, title in (('x', '横向中心'), ('y', '纵向中心'), ('width', '框宽度'), ('height', '框高度')):
            spin = QtWidgets.QDoubleSpinBox()
            spin.setKeyboardTracking(False)
            spin.setMinimumWidth(0)
            spin.valueChanged.connect(lambda _value, key=key: self._geometry_changed(key))
            self.properties[key] = spin
        self.position_pair = FieldPair([(key,key.upper(),self.properties[key]) for key in ('x','y')])
        self.position_label = QtWidgets.QLabel('中心'); form.addRow(self.position_label,self.position_pair)
        from .size_modes import MODES
        self.size_mode=UnitCombo()
        for label,value in MODES:self.size_mode.addItem(label,value)
        self.size_mode.setToolTip('铺满按整个视频画布适配；文字仅扩展文字框，保持正常排版和换行。切回固定比例恢复原宽高与位置。')
        self.size_mode.currentIndexChanged.connect(self._size_mode_changed)
        form.addRow('尺寸方式',self.size_mode)
        self.size_pair = FieldPair([('width','宽',self.properties['width']),('height','高',self.properties['height'])])
        form.addRow('尺寸', self.size_pair)
        self.rotation = QtWidgets.QDoubleSpinBox()
        self.rotation.setRange(-180, 180)
        self.rotation.setDecimals(2)
        self.rotation.setSuffix(' °')
        self.rotation.setKeyboardTracking(False)
        self.rotation.setToolTip('正值顺时针旋转整个控件。')
        self.rotation.valueChanged.connect(self._rotation_changed)
        form.addRow('旋转角度', self.rotation)
        self.geometry_labels.update(self.position_pair.labels); self.geometry_labels.update(self.size_pair.labels)
        self.snap_button = QtWidgets.QToolButton()
        self.snap_button.setText('一键贴边／居中')
        self.snap_button.setPopupMode(self.snap_button.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(self.snap_button)
        for text, horizontal, vertical in (('贴左边', 'left', None), ('贴右边', 'right', None),
                ('贴上边', None, 'top'), ('贴下边', None, 'bottom'), ('贴左上角', 'left', 'top'),
                ('贴右上角', 'right', 'top'), ('贴左下角', 'left', 'bottom'), ('贴右下角', 'right', 'bottom'),
                ('水平居中', 'center', None), ('垂直居中', None, 'center'), ('画布居中', 'center', 'center')):
            menu.addAction(text, lambda _checked=False, h=horizontal, v=vertical: self.snap_to_edges(h, v))
        self.snap_button.setMenu(menu); form.addRow(self.snap_button)

    def bind(self, layer, canvas_size=None, unit=None):
        self.layer = copy.deepcopy(layer) if layer else None
        if canvas_size is not None: self.canvas_size = QtCore.QSize(canvas_size)
        self.loading = True
        from .size_modes import effective,is_full
        full=is_full(layer or {})
        self.size_mode.setCurrentIndex(max(0,self.size_mode.findData((layer or {}).get('size_mode','fixed'))))
        self.rotation.setValue((layer or {}).get('layer_rotation', 0))
        if layer:layer=effective(layer)
        face = bool(layer and layer.get('kind') == 'image' and layer.get('position_reference') == 'face')
        face_index = self.units.findData('face')
        if layer and layer.get('kind') == 'image':
            if face_index < 0: self.units.addItem('人脸定位', 'face')
        elif face_index >= 0: self.units.removeItem(face_index)
        requested = 'face' if face else (unit if unit is not None else self.units.currentData())
        if full and requested=='face':requested='percent'
        self.units.setCurrentIndex(max(0, self.units.findData(requested)))
        if self.units.findData('face')>=0:self.units.model().item(self.units.findData('face')).setEnabled(not full)
        self.anchor_pair.setEnabled(not face and not full)
        self.position_pair.setEnabled(not full);self.size_pair.setEnabled(not full);self.snap_button.setEnabled(not full)
        self.anchor_pair.setVisible(not face)
        anchor_label = self.layout().labelForField(self.anchor_pair)
        if anchor_label: anchor_label.setVisible(not face)
        self.face_status.setVisible(face)
        if face:
            from .face_anchor import cached, status
            self.face_status.setText(status(cached(layer)))
        self.setEnabled(bool(layer))
        self.canvas_label.setText(f'画布 {self.canvas_size.width()} × {self.canvas_size.height()} px')
        if layer:
            pixels = self.units.currentData() == 'pixels'
            for axis, combo in self.anchor_controls.items():
                combo.setCurrentIndex(combo.findData(anchor(layer, axis)))
                name={'left':'距左边', 'right':'距右边', 'top':'距上边',
                    'bottom':'距下边', 'center':'横向中心' if axis == 'x' else '纵向中心'}[anchor(layer, axis)]
                self.geometry_labels[axis].setToolTip(name)
                short={'left':'距左', 'right':'距右', 'top':'距上',
                    'bottom':'距下', 'center':'中心'}[anchor(layer, axis)]
                self.geometry_labels[axis].setText(axis.upper() if face else f'{axis.upper()}（{short}）')
            centers=sum(anchor(layer,axis)=='center' for axis in ('x','y'))
            self.position_label.setText('偏移' if face else '中心' if centers==2 else '边距' if centers==0 else '位置')
            self.snap_button.setText('人脸贴边／居中' if face else '一键贴边／居中')
            for key, spin in self.properties.items():
                extent = self.canvas_size.width() if key in {'x','width'} else self.canvas_size.height()
                factor = extent / 100 if pixels else 1
                maximum = MAX_VISUAL_SIZE_PERCENT if layer['kind'] == 'image' else 100
                low, high = ((-50,50) if face else distance_range(layer,key)) if key in {'x','y'} else (1, maximum)
                spin.setDecimals(2 if pixels else 3)
                spin.setRange(low * factor, high * factor)
                spin.setSuffix(' px' if pixels else ' %')
                spin.setSingleStep(1 if pixels else .1)
                value = (layer[key]-50 if face else distance(layer,key)) if key in {'x','y'} else layer[key]
                spin.setValue(value * factor)
                spin.setToolTip(f'实际值：{value*extent/100:.2f} px；{value:.3f}%' +
                    ('；允许超出画面，超出部分裁切。' if maximum > 100 else ''))
        self.loading = False

    def _unit_changed(self):
        if not self.loading:
            unit = self.units.currentData()
            if not self.layer: return
            from .size_modes import is_full
            if is_full(self.layer):
                self.bind(self.layer)
                if unit!='face':self.unitChanged.emit(unit)
                return
            face = self.layer.get('position_reference') == 'face'
            if unit == 'face':
                candidate = dict(self.layer, position_reference='face', x=50., y=50.,
                                 position_anchor_x='center', position_anchor_y='center')
                self._emit(candidate)
                return  # Face mode belongs to this layer, not the global unit.
            if face: self._emit(dict(self.layer, position_reference='canvas'))
            else: self.bind(self.layer)
            self.unitChanged.emit(unit)

    def _emit(self, candidate):
        try:
            normalized = normalize_layers([candidate])[0]
        except ValueError as error:
            self.bind(self.layer)
            self.message.emit('位置调整未应用：'+str(error))
            return
        values = {key: normalized[key] for key in (*GEOMETRY_KEYS, 'position_anchor_x', 'position_anchor_y','size_mode','layer_rotation') if key in normalized}
        if normalized.get('position_reference','canvas') != self.layer.get('position_reference','canvas'):
            values['position_reference'] = normalized.get('position_reference','canvas')
        self.layer.update(values)
        self.bind(self.layer)
        self.changed.emit(values)

    def _rotation_changed(self, value):
        if not self.loading and self.layer:
            self._emit(dict(self.layer, layer_rotation=value))

    def _geometry_changed(self, key):
        if self.loading or not self.layer: return
        from .size_modes import is_full
        if is_full(self.layer):return
        candidate = copy.deepcopy(self.layer)
        extent = self.canvas_size.width() if key in {'x','width'} else self.canvas_size.height()
        value = self.properties[key].value()
        if self.units.currentData() == 'pixels': value = value * 100 / extent
        if key in {'x','y'}:
            candidate[key] = value+50 if candidate.get('position_reference') == 'face' else center(candidate, key, value)
        else:
            axis = 'x' if key == 'width' else 'y'
            candidate[key] = value
            if anchor(candidate, axis) != 'center': candidate[axis] = center(candidate, axis, distance(self.layer, axis))
        self._emit(candidate)

    def _anchor_changed(self, *_):
        if not self.loading and self.layer and self.layer.get('position_reference') != 'face':
            candidate = copy.deepcopy(self.layer)
            candidate.update({f'position_anchor_{axis}': combo.currentData() for axis, combo in self.anchor_controls.items()})
            self._emit(candidate)

    def snap_to_edges(self, horizontal=None, vertical=None):
        if not self.layer: return
        from .size_modes import is_full
        if is_full(self.layer):return
        candidate = copy.deepcopy(self.layer)
        for axis, side in (('x', horizontal), ('y', vertical)):
            if side is not None:
                if candidate.get('position_reference') == 'face':
                    candidate[axis] = 50 if side == 'center' else 0 if side in {'left','top'} else 100
                else:
                    candidate['position_anchor_' + axis] = side
                    candidate[axis] = 50 if side == 'center' else center(candidate, axis, 0)
        self._emit(candidate)

    def _size_mode_changed(self,*_):
        if not self.loading and self.layer:
            self._emit(dict(self.layer,size_mode=self.size_mode.currentData()))
