"""Local style thumbnails from the existing subtitle renderer; no model/network."""
from qt_compat import QtCore, QtGui, QtWidgets
from .caption_heygen_presets import CATEGORY as HEYGEN_CATEGORY, PRESETS as HEYGEN_PRESETS
from .caption_modern_presets import PRESETS as MODERN_PRESETS
from .caption_styles import preset_choices, apply_style

GALLERY_PRESETS = {**MODERN_PRESETS, **HEYGEN_PRESETS}

def sample(preset, width=440, height=248):
    from .captions import new_caption
    from .layers import normalize_layers
    layer = apply_style(new_caption(), preset, reset_layout=True)
    text, time = GALLERY_PRESETS.get(preset, {}).get('sample', ('Božia láska dáva nádej', None))
    layer.update(text=text, x=50, y=50, width=94, height=90)
    layer = normalize_layers([layer])[0]
    from .caption_style_render import render_design
    image, _ = render_design(layer, width, height, time=time)
    canvas = QtGui.QImage(width, height, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(QtGui.QColor("#263748"))
    painter = QtGui.QPainter(canvas)
    painter.drawImage(0, 0, image)
    painter.end()
    return canvas

class CaptionGallery(QtWidgets.QDialog):
    def __init__(self, selected="pop", parent=None, *, cloud_style=None):
        super().__init__(parent)
        self.setWindowTitle("字幕样式 · 点击预览图选择")
        self.resize(850, 650)
        self.selected = selected
        self.cloud_style = cloud_style
        self.selected_cloud = ''
        layout = QtWidgets.QVBoxLayout(self)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("搜索样式名称")
        self.search.textChanged.connect(self.filter)
        filters=QtWidgets.QHBoxLayout();filters.addWidget(self.search,1)
        self.families=QtWidgets.QComboBox()
        families = [
            ('全部样式', 'all'),
            (f'HeyGen 风格 · {len(HEYGEN_PRESETS)}款', HEYGEN_CATEGORY),
            (f'常用字幕 · {len(MODERN_PRESETS)}款', 'new'),
            ('原有样式', 'legacy'),
        ]
        families.extend((name, name) for name in dict.fromkeys(v['category'] for v in MODERN_PRESETS.values()))
        for name, key in families:
            self.families.addItem(name,key)
        self.families.currentIndexChanged.connect(lambda _index:self.filter(self.search.text()))
        filters.addWidget(self.families);layout.addLayout(filters)
        self.list = QtWidgets.QListWidget()
        self.list.setViewMode(self.list.ViewMode.IconMode)
        self.list.setResizeMode(self.list.ResizeMode.Adjust)
        self.list.setMovement(self.list.Movement.Static)
        self.list.setIconSize(QtCore.QSize(220, 124))
        self.list.setGridSize(QtCore.QSize(246, 164))
        self.list.setSpacing(8)
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())
        layout.addWidget(self.list, 1)
        layout.addWidget(QtWidgets.QLabel("本机渲染的样式示意图；真实人声时机及动画请用播放预览核对。"))
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        if cloud_style is not None:
            cloud = buttons.addButton('字幕云样式…', QtWidgets.QDialogButtonBox.ButtonRole.ActionRole)
            cloud.clicked.connect(self.choose_cloud)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.pending = []
        for name, key in [("逐词跃动", "pop"), ("逐词出现", "appear")] + preset_choices():
            item = QtWidgets.QListWidgetItem(name)
            item.setSizeHint(QtCore.QSize(246, 164))
            item.setData(QtCore.Qt.ItemDataRole.UserRole, key)
            item.setData(int(QtCore.Qt.ItemDataRole.UserRole)+1,GALLERY_PRESETS.get(key,{}).get('category','legacy'))
            item.setToolTip(name)
            self.list.addItem(item)
            self.pending.append((item, key))
            if key == selected: self.list.setCurrentItem(item)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.load_next)
        self.list.verticalScrollBar().valueChanged.connect(self.schedule)
        self.timer.start(0)

    def choose_cloud(self):
        from .cloud_subtitles import load_client
        from .cloud_subtitle_gallery import CloudSubtitleGallery
        try:
            client = load_client()
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, '字幕云样式', str(error))
            return
        window = CloudSubtitleGallery(client, self.cloud_style, self)
        try:
            if window.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                self.selected_cloud = window.selected
                super().accept()
        finally:
            window.deleteLater()
    def schedule(self,*_args):
        if hasattr(self,'timer') and self.pending:self.timer.start(0)
    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.schedule()
    def showEvent(self,event):
        super().showEvent(event)
        self.schedule()
    def load_next(self):
        if not self.pending or not self.isVisible():
            self.timer.stop(); return
        viewport=self.list.viewport().rect()
        index=next((i for i,(item,_key) in enumerate(self.pending)
                    if not item.isHidden() and self.list.visualItemRect(item).intersects(viewport)),None)
        if index is None:
            self.timer.stop();return
        item, key = self.pending.pop(index)
        try:
            image = sample(key)
            item.setIcon(QtGui.QIcon(QtGui.QPixmap.fromImage(image)))
        except Exception as error:
            item.setToolTip(item.text() + "\n样式示意无法生成：" + str(error))
            item.setText(item.text() + "（需调整）")
    def filter(self, text):
        family = self.families.currentData()
        query = text.casefold()
        first = None
        for index in range(self.list.count()):
            item = self.list.item(index)
            group = item.data(int(QtCore.Qt.ItemDataRole.UserRole)+1)
            key = item.data(QtCore.Qt.ItemDataRole.UserRole)
            allowed = family == 'all' or family == group or (family == 'new' and key in MODERN_PRESETS)
            visible = allowed and query in item.text().casefold()
            item.setHidden(not visible)
            if visible and first is None:
                first = item
        current = self.list.currentItem()
        if current is None or current.isHidden():
            self.list.setCurrentItem(first)
        self.schedule()
    def accept(self):
        item = self.list.currentItem()
        if not item or item.isHidden(): return
        self.selected = item.data(QtCore.Qt.ItemDataRole.UserRole)
        super().accept()
