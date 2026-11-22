"""Typography presets are editable property patches, never renderer modes."""
from qt_compat import QtCore, QtGui, QtWidgets


def style(font, color, outline, *, weight=400, italic=False, width=4, spacing=0,
          fill_end=None, edge_end=None, shadow=None, plate=None):
    return dict(font=font, font_weight=weight, italic=italic, underline=False, strikeout=False,
                letter_spacing=spacing, color=color, color_mode='fixed',
                color_gradient='vertical' if fill_end else 'none', color_gradient_end=fill_end or color,
                outline_position='outside', outline_width=width, outline_color=outline,
                outline_gradient='horizontal' if edge_end else 'none', outline_gradient_end=edge_end or outline,
                outline_opacity=100, outline_blur=0, outline_auto_contrast=False,
                shadow_enabled=shadow is not None, shadow_color=shadow or outline,
                shadow_opacity=72, shadow_x=1, shadow_y=5, shadow_blur=5,
                background_enabled=plate is not None, background_color=plate or '#202530',
                background_mode='text', background_opacity=88, background_radius=8, padding=7)


PRESETS = (
    ('蓝紫霓虹手写', style('Playball', '#fffbd6', '#1254ca', width=9, spacing=.5,
                         fill_end='#ffd9e5', edge_end='#9818ba', shadow='#35125b')),
    ('教堂金铭', style('Cinzel', '#fff4c4', '#593328', weight=700, width=5, spacing=2.5,
                     fill_end='#dba34d', shadow='#301a32')),
    ('蜜桃复古招牌', style('Lobster', '#fff0cb', '#a92d54', width=7,
                         fill_end='#ffd5a2', shadow='#681632')),
    # Teal, indigo and coral/deep purple reference https://m1.material.io/style/color.html.
    ('翡翠书卷', style('Cinzel', '#e0f2f1', '#004d40', weight=600, width=4, spacing=1,
                     fill_end='#b2dfdb', shadow='#183a31')),
    ('午夜电影', style('Poppins', '#e8eaf6', '#1a237e', weight=800, width=4, spacing=2,
                     fill_end='#c5cae9', shadow='#192448')),
    ('珊瑚海报', style('Poppins', '#ffccbc', '#880e4f', weight=900, width=7, spacing=.3,
                     edge_end='#4527a0', shadow='#46213f')),
    ('冰蓝闪光', style('Playball', '#f8ffff', '#075585', width=7, spacing=.5,
                     fill_end='#c1f4ff', edge_end='#383494', shadow='#153254')),
    ('奶油杂志', style('Open Sans', '#ffedcf', '#542743', weight=700, italic=True, width=2,
                     spacing=.5, plate='#50253d')),
)


def preset_patch(layer, index):
    patch = dict(PRESETS[index][1])
    if layer.get('color_rules'):
        # Freeze the preset's own sample colours; keep unrelated random rules.
        patch['color_rules'] = {key: rule for key, rule in layer['color_rules'].items()
                                if key not in patch}
    return patch


class FontPresetDialog(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('高级字体预设')
        self.resize(630, 320)
        self.selected = None
        root = QtWidgets.QVBoxLayout(self)
        content = QtWidgets.QHBoxLayout()
        root.addLayout(content, 1)
        self.styles = QtWidgets.QListWidget()
        self.styles.setMinimumWidth(150)
        self.styles.setMaximumWidth(185)
        for name, values in PRESETS:
            item = QtWidgets.QListWidgetItem(name)
            item.setToolTip(values['font'])
            self.styles.addItem(item)
        content.addWidget(self.styles)
        right = QtWidgets.QVBoxLayout()
        content.addLayout(right, 1)
        self.sample = QtWidgets.QLineEdit('Dios guía mi vida · Život')
        self.sample.setMaxLength(120)
        self.sample.setAccessibleName('预览文字')
        self.sample.setPlaceholderText('输入预览文字')
        right.addWidget(self.sample)
        self.preview = QtWidgets.QLabel()
        self.preview.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(350, 170)
        self.preview.setStyleSheet('background: #303841; border-radius: 6px; color: #f0f3f7;')
        right.addWidget(self.preview, 1)
        self.details = QtWidgets.QLabel()
        right.addWidget(self.details)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText('套用')
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText('取消')
        root.addWidget(buttons)
        buttons.accepted.connect(self.accept_selection)
        buttons.rejected.connect(self.reject)
        self.styles.itemDoubleClicked.connect(lambda _: self.accept_selection())
        self.styles.currentRowChanged.connect(self.refresh)
        self.sample.textChanged.connect(self.refresh)
        self.styles.setCurrentRow(0)

    def accept_selection(self):
        self.selected = self.styles.currentRow()
        if self.selected >= 0:
            self.accept()

    def refresh(self, *_):
        index = self.styles.currentRow()
        if index < 0:
            return
        from .components import new_text_component
        from .layers import normalize_layers
        from .layout import TextDoesNotFit
        from .text_components import render_text_box
        props = PRESETS[index][1]
        sample = self.sample.text().strip() or self.sample.placeholderText()
        candidate = dict(new_text_component(), text=sample, width=96, height=94,
                         font_min=22, font_max=112, **props)
        try:
            image, _ = render_text_box(normalize_layers([candidate])[0], 390, 176)
        except TextDoesNotFit:
            self.preview.setText('预览文字过长')
        else:
            self.preview.setPixmap(QtGui.QPixmap.fromImage(image))
        self.details.setText(f"{props['font']} · {props['color']} / {props['outline_color']}")
