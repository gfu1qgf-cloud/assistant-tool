"""Property pages for the audio visualizer component."""
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from .audio_visualizer import LIGHT_STYLES, STYLES, SHAPED_SPECTRUM
from . import audio_visualizer_atmosphere as atmosphere
from . import audio_visualizer_particles as particles
from . import audio_visualizer_perspective as perspective
from . import audio_visualizer_spectrum as spectrum
from .audio_visualizer_soft_bars import CONTROLS as BAR_CONTROLS, FIELDS as BAR_FIELDS, STYLE as BAR_STYLE
from .color_field import ColorField
from .component_ui import Combo, Spin
from .palette_rules import set_rule
from .palette_ui import attach_button

FIELDS = {'source', 'pool_id', 'sequence_items', 'sequence_cursor', 'path', 'name', 'opacity',
          'visualizer_style', 'visualizer_color', 'visualizer_gain', 'color_rules',
          'x', 'y', 'width', 'height'} | BAR_FIELDS | atmosphere.FIELDS | spectrum.FIELDS | particles.FIELDS | perspective.FIELDS
STYLE_COLORS = {BAR_STYLE: '#ffffff', perspective.STYLE: perspective.COLOR,
                **spectrum.COLORS, **atmosphere.COLORS, **particles.COLORS}
BAR_BOX = {'x': 50., 'y': 83., 'width': 76., 'height': 14.}
ATMOSPHERE_BOX = {'x': 50., 'y': 50., 'width': 100., 'height': 100.}
RING_BOX = {'x': 50., 'y': 63., 'width': 76., 'height': 46.}
STYLE_BOXES = {**dict.fromkeys(LIGHT_STYLES, ATMOSPHERE_BOX), spectrum.RINGS: RING_BOX,
               perspective.STYLE: {'x': 50., 'y': 79., 'width': 88., 'height': 32.}}
FIELD_STYLES = {'visualizer_spectrum_line': {spectrum.RIBBON},
                'visualizer_spectrum_rows': {spectrum.GRID},
                'visualizer_bar_gap': {BAR_STYLE, spectrum.GRID, spectrum.RINGS, perspective.STYLE},
                'visualizer_bar_radius': {BAR_STYLE}}


class AudioVisualizerProperties(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.layer, self.state, self.loading = None, {}, False
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.source_widget, self.appearance_widget = QtWidgets.QWidget(), QtWidgets.QWidget()
        sources = QtWidgets.QFormLayout(self.source_widget)
        appearance = QtWidgets.QFormLayout(self.appearance_widget)
        for form in (sources, appearance):
            form.setContentsMargins(0, 0, 0, 0)
            form.setFieldGrowthPolicy(form.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            form.setRowWrapPolicy(form.RowWrapPolicy.WrapLongRows)
        layout.addWidget(self.source_widget)
        layout.addWidget(self.appearance_widget)

        self.name = QtWidgets.QLineEdit()
        self.name.setMaxLength(120)
        self.name.editingFinished.connect(self.edit)
        sources.addRow('控件名称', self.name)
        self.source = Combo()
        for label, value in (('当前人声', 'voice'), ('当前背景音乐', 'music'), ('音频池', 'pool')):
            self.source.addItem(label, value)
        self.source.currentIndexChanged.connect(self.change_source)
        sources.addRow('来源', self.source)

        self.pool = Combo()
        self.pool.currentIndexChanged.connect(self.edit)
        self.pool.setToolTip('每条成片取一项，从开头分析。此来源只驱动画面。')
        sources.addRow('音频池', self.pool)
        self.pool_label = sources.labelForField(self.pool)
        self.track = WrappedHint()
        self.track.setWordWrap(True)
        self.track.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        sources.addRow(self.track)

        self.style = Combo()
        for label, value in STYLES:
            self.style.addItem(label, value)
        self.style.currentIndexChanged.connect(self.change_style)
        appearance.addRow('样式', self.style)
        self.color = ColorField('#52e4ff')
        attach_button(self.color, lambda: self.layer, 'visualizer_color', self.edit)
        self.color.clicked.connect(self.pick_color)
        appearance.addRow('颜色', self.color)
        self.opacity = self.spin(0, 100, appearance, '不透明度')
        self.gain = self.spin(10, 800, appearance, '灵敏度')
        self.gain.setToolTip('提高灵敏度会放大图形响应。')
        self.seam_mode = Combo()
        for label, value in perspective.MODES:
            self.seam_mode.addItem(label, value)
        self.seam_mode.setToolTip('频谱在两种模式下都会沿弧线流动。扫光只增加一圈移动的高光。')
        appearance.addRow('接点动效', self.seam_mode)
        self.seam_mode_label = appearance.labelForField(self.seam_mode)
        self.seam_mode.currentIndexChanged.connect(self.edit)
        self.flow_direction = Combo()
        for label, value in perspective.DIRECTIONS:
            self.flow_direction.addItem(label, value)
        appearance.addRow('流动方向', self.flow_direction)
        self.flow_direction_label = appearance.labelForField(self.flow_direction)
        self.flow_direction.currentIndexChanged.connect(self.edit)
        self.perspective_controls = {}
        for field, title, low, high, _, decimals, suffix, tip in perspective.CONTROLS:
            spin = self.spin(low, high, appearance, title)
            spin.setDecimals(decimals)
            spin.setSuffix(suffix)
            spin.setToolTip(tip)
            self.perspective_controls[field] = (spin, appearance.labelForField(spin))
        self.atmosphere_controls = {}
        for field, title, low, high, _, decimals, suffix, tip in (*particles.CONTROLS, *atmosphere.CONTROLS):
            spin = self.spin(low, high, appearance, title)
            spin.setDecimals(decimals)
            spin.setSuffix(suffix)
            spin.setSingleStep(.1 if decimals else 5)
            spin.setToolTip(tip)
            self.atmosphere_controls[field] = (spin, appearance.labelForField(spin))
        self.bar_controls = {}
        self.spectrum_controls = {}
        for field, title, low, high, _, suffix, tip in spectrum.CONTROLS:
            spin = self.spin(low, high, appearance, title)
            spin.setDecimals(0)
            spin.setSuffix(suffix)
            spin.setToolTip(tip)
            self.spectrum_controls[field] = (spin, appearance.labelForField(spin))
        for field, title, low, high, _, suffix, tip in BAR_CONTROLS:
            spin = self.spin(low, high, appearance, title)
            spin.setDecimals(0)
            spin.setSuffix(suffix)
            spin.setToolTip(tip)
            self.bar_controls[field] = (spin, appearance.labelForField(spin))

    def spin(self, low, high, form, title):
        spin = Spin()
        spin.setRange(low, high)
        spin.setDecimals(1)
        spin.setSuffix(' %')
        spin.setKeyboardTracking(False)
        spin.valueChanged.connect(self.edit)
        form.addRow(title, spin)
        return spin

    def set_state(self, state):
        self.state = state
        if self.layer:
            self.set_layer(self.layer)

    def set_layer(self, layer):
        self.layer = dict(layer) if layer else None
        if not layer:
            return
        self.loading = True
        try:
            self.name.setText(layer['name'])
            source = layer['source']
            added = self.source.findData(source)
            while self.source.count() > 3:
                self.source.removeItem(3)
            if source in {'sequence', 'fixed'}:
                self.source.addItem('控件内音频轮换' if source == 'sequence' else '已分配音频', source)
                added = 3
            self.source.setCurrentIndex(added)
            self.reload_pools(layer.get('pool_id', ''))
            self.update_source()
            self.style.setCurrentIndex(self.style.findData(layer['visualizer_style']))
            self.color.setText(layer['visualizer_color'])
            self.color.update()
            self.opacity.setValue(layer['opacity'])
            self.gain.setValue(layer['visualizer_gain'])
            self.seam_mode.setCurrentIndex(self.seam_mode.findData(layer.get(perspective.MODE, perspective.FIXED)))
            self.flow_direction.setCurrentIndex(self.flow_direction.findData(layer.get(perspective.DIRECTION, perspective.LEFT)))
            for field, _, _, _, default, *_ in perspective.CONTROLS:
                self.perspective_controls[field][0].setValue(layer.get(field, default))
            for field, _, _, _, default, _, _ in BAR_CONTROLS:
                self.bar_controls[field][0].setValue(layer.get(field, default))
            for field, _, _, _, default, _, _ in spectrum.CONTROLS:
                self.spectrum_controls[field][0].setValue(layer.get(field, default))
            for field, _, _, _, default, _, _, _ in (*atmosphere.CONTROLS, *particles.CONTROLS):
                self.atmosphere_controls[field][0].setValue(layer.get(field, default))
            self.update_style()
        finally:
            self.loading = False

    def reload_pools(self, wanted):
        self.pool.clear()
        self.pool.addItem('默认音乐池', '')
        for pool in self.state.get('shared_music_pools', []) + self.state.get('resource_pools', []):
            if pool['kind'] in {'voice', 'music'}:
                self.pool.addItem(pool['name'], pool['id'])
        if self.pool.findData(wanted) < 0:
            self.pool.addItem('原音频池不可用', wanted)
        self.pool.setCurrentIndex(self.pool.findData(wanted))

    def update_source(self):
        source = self.source.currentData()
        show_pool = source == 'pool'
        self.pool.setVisible(show_pool)
        self.pool_label.setVisible(show_pool)
        items = self.layer.get('sequence_items', [])
        if source in {'sequence', 'pool'} and items:
            item = items[self.layer.get('sequence_cursor', 0) % len(items)]
            from pathlib import Path
            self.track.setText('下次使用：' + (item.get('name') or Path(item['path']).name))
        else:
            self.track.setText('音频池暂无素材' if source in {'sequence', 'pool'} else '')
        self.track.setVisible(bool(self.track.text()))

    def change_source(self, *_):
        if not self.loading and self.layer:
            self.update_source()
            self.edit()

    def update_style(self):
        style = self.style.currentData()
        buffer, buffer_label = self.atmosphere_controls[atmosphere.BUFFER]
        particle = style in particles.COLORS
        buffer_label.setText('响应缓冲' if particle else '亮度缓冲')
        buffer.setToolTip('平滑每个频段引发的位移和亮度变化。设为 0 可关闭缓冲。' if particle else
                          '数值越大，亮起和回落越平缓。设为 0 可关闭缓冲。')
        self.bar_controls['visualizer_bar_count'][1].setText('柱条数量' if style == BAR_STYLE else '频带数量')
        self.bar_controls['visualizer_bar_gap'][1].setText('环条间距' if style == spectrum.RINGS else '柱间距')
        is_perspective = style == perspective.STYLE
        self.seam_mode.setVisible(is_perspective)
        self.seam_mode_label.setVisible(is_perspective)
        self.flow_direction.setVisible(is_perspective)
        self.flow_direction_label.setVisible(is_perspective)
        for spin, label in self.perspective_controls.values():
            spin.setVisible(is_perspective)
        for fields, shown in ((self.bar_controls, style in SHAPED_SPECTRUM),
                              (self.spectrum_controls, style in spectrum.COLORS),
                              (self.atmosphere_controls, style in LIGHT_STYLES)):
            for field, (spin, label) in fields.items():
                visible = (shown and (field not in FIELD_STYLES or style in FIELD_STYLES[field])
                           and (field not in particles.FIELDS or particle))
                spin.setVisible(visible)
                label.setVisible(visible)

    def change_style(self, *_):
        if self.loading or not self.layer:
            return
        previous, current = self.layer['visualizer_style'], self.style.currentData()
        fixed_color = not self.layer.get('color_rules', {}).get('visualizer_color')
        if fixed_color and self.color.text() == STYLE_COLORS.get(previous, '#52e4ff'):
            self.color.setText(STYLE_COLORS.get(current, '#52e4ff'))
        old_box, new_box = (STYLE_BOXES.get(style, BAR_BOX) for style in (previous, current))
        if new_box != old_box and self.layer.get('size_mode', 'fixed') == 'fixed':
            if all(self.layer.get(key) == value for key, value in old_box.items()):
                self.layer.update(new_box)
        self.update_style()
        self.edit()

    def pick_color(self):
        if not self.layer:
            return
        color = QtWidgets.QColorDialog.getColor(QtGui.QColor(self.layer['visualizer_color']), self,
            '选择可视化颜色', QtWidgets.QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if color.isValid():
            self.color.setText(color.name(color.NameFormat.HexArgb if color.alpha() != 255 else color.NameFormat.HexRgb))
            set_rule(self.layer, 'visualizer_color', None)
            self.edit()

    def edit(self, *_):
        if self.loading or not self.layer:
            return
        source = self.source.currentData()
        pool = self.pool.currentData() if source == 'pool' else ''
        if (source, pool) != (self.layer['source'], self.layer.get('pool_id', '')):
            self.layer.update(path='', sequence_items=[], sequence_cursor=0)
        self.layer.update(source=source, pool_id=pool, name=self.name.text().strip() or '音频可视化',
            visualizer_style=self.style.currentData(), visualizer_color=self.color.text(),
            visualizer_gain=self.gain.value(), opacity=self.opacity.value())
        if self.layer['visualizer_style'] in SHAPED_SPECTRUM:
            self.layer.update({field: int(spin.value()) for field, (spin, _) in self.bar_controls.items()})
        if self.layer['visualizer_style'] in spectrum.COLORS:
            self.layer.update({field: int(spin.value()) for field, (spin, _) in self.spectrum_controls.items()})
        if self.layer['visualizer_style'] == perspective.STYLE:
            self.layer[perspective.MODE] = self.seam_mode.currentData()
            self.layer[perspective.DIRECTION] = self.flow_direction.currentData()
            self.layer.update({field: spin.value() for field, (spin, _) in self.perspective_controls.items()})
        if self.layer['visualizer_style'] in LIGHT_STYLES:
            fields = (atmosphere.FIELDS | particles.FIELDS if self.layer['visualizer_style'] in particles.COLORS
                      else atmosphere.FIELDS)
            self.layer.update({field: self.atmosphere_controls[field][0].value() for field in fields})
        self.changed.emit(dict(self.layer))


def visualizer_property_panel(services=None, *, mode='batch'):
    from .component_inspector import ComponentPropertyPanel
    panel = ComponentPropertyPanel(mode=mode)
    panel.audio_visualizer_properties = panel.add_bound('visualizer', '', AudioVisualizerProperties(),
        fields=FIELDS, section=False)
    panel.targets['visualizer'] = panel.audio_visualizer_properties.source_widget
    panel.add_geometry()
    return panel
