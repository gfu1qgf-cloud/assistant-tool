"""RPG-inspired Loadout / Equipment Board for batch_text_video.

Pure visual & shortcut projection over the existing ``owner.state`` and
``owner.layer_panel``: no new storage schema, zero migration, 100% live sync
with the full studio workspace.
"""
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .layers import IMAGE_SUFFIXES
from .engine import AUDIO_SUFFIXES, VIDEO_SUFFIXES


ACCESSORY_KINDS = ("image", "text", "watermark", "audio_visualizer", "node_effect")
KIND_BADGE = {
    "image": ("🖼", "视觉饰品"),
    "text": ("🔤", "文本饰品"),
    "watermark": ("🏷", "四角水印"),
    "audio_visualizer": ("📊", "音频可视化"),
    "node_effect": ("⚡", "节点效果"),
}
SOURCE_LABELS = {
    "file": "固定",
    "sequence": "序列轮换",
    "pool": "池轮换",
    "custom": "固定文案",
    "task": "按任务",
}
MIN_ACCESSORY_SLOTS = 6

LOADOUT_QSS = """
QFrame#loadoutBoard {
    background: #0F172A;
    border: 1px solid #2A3F5F;
    border-radius: 12px;
}
QLabel#loadoutHeader {
    color: #E2F1FF;
    font-size: 13px;
    font-weight: 700;
    background: transparent;
}
QLabel#loadoutSub {
    color: #8BA3C0;
    font-size: 11px;
    background: transparent;
}
QLabel#loadoutSection {
    color: #9DD9F3;
    font-size: 11px;
    font-weight: 700;
    background: transparent;
}
QFrame#slotCard {
    background: #162238;
    border: 1.5px solid #324A6D;
    border-radius: 10px;
}
QFrame#slotCard[state="equipped"] {
    background: #182842;
    border: 1.5px solid #4E86B5;
}
QFrame#slotCard[accent="sky"][state="equipped"] {
    border-color: #38BDF8;
}
QFrame#slotCard[accent="amber"][state="equipped"] {
    border-color: #F59E0B;
}
QFrame#slotCard[accent="emerald"][state="equipped"] {
    border-color: #34D399;
}
QFrame#slotCard[accent="violet"][state="equipped"] {
    border-color: #A78BFA;
}
QFrame#slotCard[accent="cyan"][state="equipped"] {
    border-color: #69F7D7;
}
QFrame#slotCard[state="disabled"] {
    background: #131B2C;
    border: 1.5px solid #334155;
}
QFrame#slotCard[state="empty"] {
    background: #111A2C;
    border: 1.5px dashed #364F72;
}
QFrame#slotCard[dragOver="true"] {
    background: #1D3554;
    border: 2px solid #69F7D7;
}
QLabel#slotKind {
    color: #8BA3C0;
    font-size: 11px;
    font-weight: 600;
    background: transparent;
}
QLabel#slotTitle {
    color: #F0F9FF;
    font-size: 13px;
    font-weight: 700;
    background: transparent;
}
QLabel#slotTitle[muted="true"] {
    color: #64748B;
}
QLabel#slotBadge {
    color: #B6E7FF;
    background: #0D192B;
    border: 1px solid #314B6E;
    border-radius: 5px;
    padding: 2px 6px;
    font-size: 11px;
}
QPushButton#enchantChip {
    background: #1B2D48;
    color: #FDE68A;
    border: 1px solid #D97706;
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 11px;
    font-weight: 600;
}
QPushButton#enchantChip:hover {
    background: #274063;
    border-color: #FBBF24;
    color: #FEF3C7;
}
QPushButton#enchantChip[enchantState="idle"] {
    background: #121C2E;
    color: #7C93B0;
    border: 1px dashed #3B5274;
}
QPushButton#enchantChip[enchantState="idle"]:hover {
    color: #CBD5E1;
    border-color: #69F7D7;
}
QPushButton#slotMiniBtn {
    background: transparent;
    color: #94A3B8;
    border: none;
    border-radius: 4px;
    padding: 1px 4px;
    font-size: 11px;
}
QPushButton#slotMiniBtn:hover {
    background: #263B59;
    color: #FFFFFF;
}
QPushButton#slotMiniBtn[danger="true"]:hover {
    background: #583644;
    color: #FFD1D3;
}
QLabel#runeTeaser {
    color: #64748B;
    background: #111A2C;
    border: 1px dashed #2B3E5A;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 11px;
}
"""


def _repolish(widget):
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def accessory_layers(layers):
    """Return non-core overlay layers displayed in the accessory slots."""
    return [layer for layer in (layers or ()) if isinstance(layer, dict) and layer.get("kind") in ACCESSORY_KINDS]


def caption_layers(layers):
    """Return dynamic caption layers attached to the voice slot enchantment."""
    return [layer for layer in (layers or ()) if isinstance(layer, dict) and layer.get("kind") == "caption"]


def summarize_loadout(state, layers=None):
    """Pure read-only snapshot of all RPG equipment slots from existing state."""
    settings = state.get("settings") or {}
    all_layers = layers if layers is not None else settings.get("layers", [])
    bg_pool_id = str(settings.get("background_pool_id") or "")
    bg_count = len(state.get("backgrounds", []))
    if bg_pool_id == "none":
        bg_state, bg_title, bg_badge = "disabled", "无底层背景", "仅控件合成"
    elif bg_pool_id == "builtin:background":
        bg_state = "equipped" if bg_count else "empty"
        bg_title = f"背景池 · {bg_count} 项" if bg_count else "空背景槽"
        bg_badge = "默认池轮换" if bg_count else "拖入视频/图片"
    elif bg_pool_id:
        pool = next((p for p in state.get("resource_pools", []) if p.get("id") == bg_pool_id), None)
        count = len(pool.get("items", [])) if pool else 0
        bg_state = "equipped" if count else "empty"
        bg_title = f"{pool.get('name', '自定义池')} · {count} 项" if pool else "自定义背景池"
        bg_badge = "自定义池轮换"
    else:
        bg_state = "equipped" if bg_count else "empty"
        bg_title = f"按任务背景 · {bg_count} 项" if bg_count else "按任务背景"
        bg_badge = "任务搭配" if bg_count else "拖入视频/图片"

    copy_count = len(state.get("copy_pool", []))
    copy_state = "equipped" if copy_count else "empty"
    copy_title = f"文案池 · {copy_count} 条" if copy_count else "空文案槽"
    copy_badge = "批量基准" if copy_count else "拖入目录/文案"

    use_voice = bool(settings.get("use_voice"))
    voice_mode = str(settings.get("voice_pool_mode") or "task")
    voice_state = "equipped" if use_voice else "disabled"
    voice_title = ("人声池轮换" if voice_mode == "pool" else "按任务配人声") if use_voice else "未装备人声"
    voice_badge = "已开启" if use_voice else "已关闭"

    caps = caption_layers(all_layers)
    active_caps = [c for c in caps if c.get("enabled", True)]
    if active_caps:
        enchant_state = "active"
        enchant_text = f"✨ 字幕附魔 ({len(active_caps)})" if len(active_caps) > 1 else f"✨ {active_caps[0].get('name', '动态字幕')[:8]}"
    elif caps:
        enchant_state = "idle"
        enchant_text = "✨ 字幕（已停用）"
    else:
        enchant_state = "idle"
        enchant_text = "✨ + 附魔字幕"

    music_enabled = bool(settings.get("music_enabled", True))
    music_count = len(state.get("music", []))
    music_pool_id = str(settings.get("music_pool_id") or "")
    if not music_enabled:
        music_state, music_title, music_badge = "disabled", "背景音乐已卸下", "静音"
    elif music_pool_id:
        shared = next((p for p in state.get("shared_music_pools", []) if p.get("id") == music_pool_id), None)
        sc = len(shared.get("items", [])) if shared else 0
        music_state = "equipped" if sc else "empty"
        music_title = f"{shared.get('name', '共享音乐池')} · {sc} 首" if shared else "共享音乐池"
        music_badge = "共享池续播"
    else:
        music_state = "equipped" if music_count else "empty"
        music_title = f"音乐池 · {music_count} 首" if music_count else "空音乐槽"
        music_badge = "顺序续播" if music_count else "拖入音频"

    return {
        "background": {"state": bg_state, "title": bg_title, "badge": bg_badge},
        "copy": {"state": copy_state, "title": copy_title, "badge": copy_badge},
        "voice": {
            "state": voice_state, "title": voice_title, "badge": voice_badge,
            "enchant_state": enchant_state, "enchant_text": enchant_text,
        },
        "music": {"state": music_state, "title": music_title, "badge": music_badge},
        "accessories": accessory_layers(all_layers),
    }


class EquipmentSlotCard(QtWidgets.QFrame):
    """Interactive RPG slot card supporting click menus and file drag-and-drop."""

    clicked = QtCore.pyqtSignal()
    filesDropped = QtCore.pyqtSignal(list)

    def __init__(self, kind_label, *, accent="sky", parent=None):
        super().__init__(parent)
        self.setObjectName("slotCard")
        self.setProperty("accent", accent)
        self.setProperty("state", "empty")
        self.setProperty("dragOver", False)
        self.setAcceptDrops(True)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)

        self.root = QtWidgets.QVBoxLayout(self)
        self.root.setContentsMargins(10, 8, 10, 8)
        self.root.setSpacing(4)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(4)
        self.kind_label = QtWidgets.QLabel(kind_label, self)
        self.kind_label.setObjectName("slotKind")
        top.addWidget(self.kind_label)
        top.addStretch()
        self.top_actions = top
        self.root.addLayout(top)

        self.title_label = QtWidgets.QLabel("", self)
        self.title_label.setObjectName("slotTitle")
        self.root.addWidget(self.title_label)

        bottom = QtWidgets.QHBoxLayout()
        bottom.setSpacing(6)
        self.badge_label = QtWidgets.QLabel("", self)
        self.badge_label.setObjectName("slotBadge")
        bottom.addWidget(self.badge_label)
        bottom.addStretch()
        self.bottom_row = bottom
        self.root.addLayout(bottom)

    def set_slot_display(self, *, state, title, badge, tooltip=""):
        self.setProperty("state", state)
        self.title_label.setText(title)
        self.title_label.setProperty("muted", state in ("empty", "disabled"))
        self.badge_label.setText(badge)
        if tooltip:
            self.setToolTip(tooltip)
        _repolish(self)
        _repolish(self.title_label)

    def mousePressEvent(self, event):
        if event.button() in (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.RightButton):
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            self.setProperty("dragOver", True)
            _repolish(self)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.setProperty("dragOver", False)
        _repolish(self)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.setProperty("dragOver", False)
        _repolish(self)
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()


class LoadoutBoard(QtWidgets.QFrame):
    """RPG-style equipment & accessory board bound directly to ``owner.state``."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self._busy = False
        self.setObjectName("loadoutBoard")
        self.setStyleSheet(LOADOUT_QSS)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Header
        header = QtWidgets.QHBoxLayout()
        self.header_title = QtWidgets.QLabel("⚔️ 角色配装", self)
        self.header_title.setObjectName("loadoutHeader")
        header_sub = QtWidgets.QLabel("拖入素材即装备 · 点击槽位切词条/卸下 · 与「工坊精调」实时双向同步", self)
        header_sub.setObjectName("loadoutSub")
        header.addWidget(self.header_title)
        header.addStretch()
        header.addWidget(header_sub)
        root.addLayout(header)

        # Core 4 main equipment slots
        core_row = QtWidgets.QHBoxLayout()
        core_row.setSpacing(8)
        self.bg_slot = EquipmentSlotCard("🖼 背景槽", accent="sky", parent=self)
        self.copy_slot = EquipmentSlotCard("📜 文案槽", accent="amber", parent=self)
        self.voice_slot = EquipmentSlotCard("🎙 人声槽", accent="emerald", parent=self)
        self.music_slot = EquipmentSlotCard("🎵 音乐槽", accent="violet", parent=self)

        # Subtitle enchantment chip embedded right inside the Voice slot!
        self.enchant_btn = QtWidgets.QPushButton("✨ 字幕附魔", self.voice_slot)
        self.enchant_btn.setObjectName("enchantChip")
        self.enchant_btn.setAutoDefault(False)
        self.enchant_btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.enchant_btn.setToolTip("字幕附魔槽：依附于人声时间轴，点击可开关、添加或去工坊精调字幕样式。")
        self.enchant_btn.clicked.connect(self._open_caption_enchant_menu)
        self.voice_slot.bottom_row.addWidget(self.enchant_btn)

        self.bg_slot.clicked.connect(self._open_bg_menu)
        self.bg_slot.filesDropped.connect(self._drop_background)
        self.copy_slot.clicked.connect(self._open_copy_menu)
        self.copy_slot.filesDropped.connect(self._drop_copy)
        self.voice_slot.clicked.connect(self._open_voice_menu)
        self.voice_slot.filesDropped.connect(self._drop_voice)
        self.music_slot.clicked.connect(self._open_music_menu)
        self.music_slot.filesDropped.connect(self._drop_music)

        for slot in (self.bg_slot, self.copy_slot, self.voice_slot, self.music_slot):
            slot.setMinimumHeight(86)
            core_row.addWidget(slot, 1)
        root.addLayout(core_row)

        # Accessory header + future rune teaser
        acc_head = QtWidgets.QHBoxLayout()
        acc_label = QtWidgets.QLabel("✨ 饰品槽（图片 / GIF / 视频叠层 / 水印 / 文本框 / 音频可视化）", self)
        acc_label.setObjectName("loadoutSection")
        acc_head.addWidget(acc_label)
        acc_head.addStretch()
        rune_teaser = QtWidgets.QLabel("🔮 符文槽 · 敬请期待", self)
        rune_teaser.setObjectName("runeTeaser")
        rune_teaser.setToolTip("预留的特效符文插槽（后续可扩展特效/滤镜预设）。")
        acc_head.addWidget(rune_teaser)
        root.addLayout(acc_head)

        # Accessory slots strip
        self.acc_container = QtWidgets.QWidget(self)
        self.acc_layout = QtWidgets.QHBoxLayout(self.acc_container)
        self.acc_layout.setContentsMargins(0, 0, 0, 0)
        self.acc_layout.setSpacing(6)
        root.addWidget(self.acc_container)

    def set_busy(self, busy):
        self._busy = bool(busy)
        self.setEnabled(not self._busy)

    def _layers(self):
        if hasattr(self.owner, "layer_panel") and self.owner.layer_panel is not None:
            return self.owner.layer_panel._layers
        return self.owner.state.get("settings", {}).get("layers", [])

    def refresh(self):
        state = self.owner.state
        profile = next((p for p in state.get("profiles", []) if p.get("id") == state.get("active_profile")), None)
        profile_name = profile.get("name", "默认配置") if profile else "默认配置"
        self.header_title.setText(f"⚔️ 角色配装 · 套装「{profile_name}」")

        snap = summarize_loadout(state, self._layers())
        self.bg_slot.set_slot_display(
            **snap["background"],
            tooltip="背景槽：拖入视频/图片自动入背景池，点击切换轮换模式或清空。",
        )
        self.copy_slot.set_slot_display(
            **snap["copy"],
            tooltip="文案槽：拖入任务目录或点击导入表格文案，决定本批生成的视频条数。",
        )
        v = snap["voice"]
        self.voice_slot.set_slot_display(
            state=v["state"], title=v["title"], badge=v["badge"],
            tooltip="人声槽：拖入人声文件或点击切换按任务/人声池；右下角可附魔动态字幕。",
        )
        self.enchant_btn.setText(v["enchant_text"])
        self.enchant_btn.setProperty("enchantState", v["enchant_state"])
        _repolish(self.enchant_btn)
        self.music_slot.set_slot_display(
            **snap["music"],
            tooltip="背景音乐槽：拖入音频直接加入音乐池，点击可静音卸下或切换共享音乐池。",
        )
        self._rebuild_accessories(snap["accessories"])

    def _rebuild_accessories(self, accessories):
        while self.acc_layout.count():
            item = self.acc_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        total_slots = max(MIN_ACCESSORY_SLOTS, len(accessories) + 1)
        for index in range(total_slots):
            if index < len(accessories):
                layer = accessories[index]
                card = self._build_equipped_accessory(layer)
            else:
                card = self._build_empty_accessory(index + 1)
            card.setMinimumHeight(74)
            self.acc_layout.addWidget(card, 1)

    def _build_equipped_accessory(self, layer):
        kind = layer.get("kind", "image")
        icon, kind_name = KIND_BADGE.get(kind, ("✨", "饰品"))
        enabled = bool(layer.get("enabled", True))
        src = SOURCE_LABELS.get(layer.get("source", "file"), "固定")
        card = EquipmentSlotCard(f"{icon} {kind_name}", accent="cyan", parent=self.acc_container)
        name = str(layer.get("name") or kind_name)
        if len(name) > 12:
            name = name[:11] + "…"
        card.set_slot_display(
            state="equipped" if enabled else "disabled",
            title=name,
            badge=src if enabled else "已停用",
            tooltip=f"{layer.get('name', kind_name)}（{kind_name} · {src}）\n点击调词条或去工坊精调；点右上角可停用或卸下。",
        )
        toggle_btn = QtWidgets.QPushButton("👁" if enabled else "◌", card)
        toggle_btn.setObjectName("slotMiniBtn")
        toggle_btn.setToolTip("临时停用（保留位置与参数）" if enabled else "重新启用此饰品")
        toggle_btn.clicked.connect(lambda _=False, lid=layer["id"]: self._toggle_layer(lid))
        remove_btn = QtWidgets.QPushButton("×", card)
        remove_btn.setObjectName("slotMiniBtn")
        remove_btn.setProperty("danger", True)
        remove_btn.setToolTip("彻底卸下（移除该饰品图层）")
        remove_btn.clicked.connect(lambda _=False, lid=layer["id"]: self._remove_layer(lid))
        card.top_actions.addWidget(toggle_btn)
        card.top_actions.addWidget(remove_btn)
        card.clicked.connect(lambda lid=layer["id"]: self._open_accessory_menu(lid))
        card.filesDropped.connect(self._drop_accessory)
        return card

    def _build_empty_accessory(self, slot_num):
        card = EquipmentSlotCard(f"饰品槽 #{slot_num}", accent="cyan", parent=self.acc_container)
        card.set_slot_display(
            state="empty",
            title="+ 装备饰品",
            badge="拖入图/视频",
            tooltip="拖入图片、GIF 或视频直接装备为叠加饰品；点击也可添加文本框或水印。",
        )
        card.clicked.connect(self._open_empty_accessory_menu)
        card.filesDropped.connect(self._drop_accessory)
        return card

    # --- Drag & Drop Handlers ---
    def _drop_background(self, paths):
        if not self._busy:
            self.owner.add_files(paths, background=True)

    def _drop_copy(self, paths):
        if not self._busy:
            self.owner.add_files(paths)

    def _drop_voice(self, paths):
        if self._busy:
            return
        audio = [p for p in paths if Path(p).is_file() and Path(p).suffix.casefold() in AUDIO_SUFFIXES]
        if audio:
            self.owner.add_files(audio)
        else:
            self.owner.add_files(paths)

    def _drop_music(self, paths):
        if self._busy:
            return
        audio = [p for p in paths if Path(p).is_file() and Path(p).suffix.casefold() in AUDIO_SUFFIXES]
        if audio:
            self.owner.add_files(audio)
        else:
            self.owner.status.setText("请拖入音频文件到背景音乐槽。")

    def _drop_accessory(self, paths):
        if self._busy:
            return
        visuals = [
            p for p in paths
            if Path(p).is_file() and Path(p).suffix.casefold() in (IMAGE_SUFFIXES | VIDEO_SUFFIXES | {".gif"})
        ]
        if visuals and hasattr(self.owner, "layer_panel"):
            self.owner.layer_panel.add_images(visuals)
            self.owner.status.setText(f"已向饰品槽装备 {len(visuals)} 个视觉饰品。")
        else:
            self.owner.status.setText("饰品槽支持拖入图片、GIF 或视频文件。")

    # --- Slot Popover Menus ---
    def _set_combo_control(self, key, value):
        ctrl = self.owner.controls.get(key)
        if ctrl is None:
            return
        idx = ctrl.findData(value)
        if idx >= 0:
            ctrl.setCurrentIndex(idx)
            self.owner.schedule_edit()
            self.refresh()

    def _set_check_control(self, key, checked):
        ctrl = self.owner.controls.get(key)
        if ctrl is None:
            return
        ctrl.setChecked(bool(checked))
        self.owner.schedule_edit()
        self.refresh()

    def _open_bg_menu(self):
        if self._busy:
            return
        menu = QtWidgets.QMenu(self)
        bg_ctrl = self.owner.controls.get("background_pool_id")
        if bg_ctrl is not None:
            mode_menu = menu.addMenu("切换背景来源模式")
            current = bg_ctrl.currentData()
            for i in range(bg_ctrl.count()):
                data = bg_ctrl.itemData(i)
                act = mode_menu.addAction(bg_ctrl.itemText(i), lambda d=data: self._set_combo_control("background_pool_id", d))
                act.setCheckable(True)
                act.setChecked(data == current)
        menu.addAction("添加背景视频／图片…", self.owner.add_videos)
        menu.addSeparator()
        menu.addAction("卸下底层背景（改为仅控件合成）", lambda: self._set_combo_control("background_pool_id", "none"))
        menu.addAction("去工坊精调画布与压暗 →", lambda: self._jump_studio_tab(1))
        menu.exec(QtGui.QCursor.pos())

    def _open_copy_menu(self):
        if self._busy:
            return
        menu = QtWidgets.QMenu(self)
        menu.addAction("从当前任务导入文案（含人声/字幕）…", self.owner.import_sheet_text)
        menu.addAction("导入任务目录…", self.owner.add_task_folder)
        menu.addAction("新增手动文案", self.owner.add_manual_copy)
        menu.addSeparator()
        menu.addAction("去工坊查看文案池 →", self._jump_copy_pool)
        menu.exec(QtGui.QCursor.pos())

    def _open_voice_menu(self):
        if self._busy:
            return
        menu = QtWidgets.QMenu(self)
        use_voice = bool(self.owner.state.get("settings", {}).get("use_voice"))
        menu.addAction("卸下人声（关闭人声轨道）" if use_voice else "装备人声（开启人声轨道）",
                       lambda: self._set_check_control("use_voice", not use_voice))
        menu.addSeparator()
        menu.addAction("模式：按任务自动匹配人声", lambda: (self._set_check_control("use_voice", True), self._set_combo_control("voice_pool_mode", "task")))
        menu.addAction("模式：从人声池轮换", lambda: (self._set_check_control("use_voice", True), self._set_combo_control("voice_pool_mode", "pool")))
        menu.addAction("导入任务人声…", self.owner.add_voices)
        menu.addSeparator()
        menu.addAction("去工坊精调人声与闪避 →", lambda: self._jump_studio_tab(1))
        menu.exec(QtGui.QCursor.pos())

    def _open_caption_enchant_menu(self):
        if self._busy:
            return
        menu = QtWidgets.QMenu(self)
        caps = caption_layers(self._layers())
        if caps:
            all_on = all(c.get("enabled", True) for c in caps)
            menu.addAction("停用全部动态字幕" if all_on else "启用全部动态字幕",
                           lambda: self._set_captions_enabled(not all_on))
            for cap in caps:
                menu.addAction(f"去工坊精调「{cap.get('name', '动态字幕')}」→",
                               lambda lid=cap["id"]: self._jump_studio_layer(lid))
            menu.addSeparator()
        menu.addAction("✨ 附魔：新增动态字幕", self._add_caption_enchant)
        menu.addAction("✨ 附魔：新增朗读跟随字幕", self._add_follow_caption_enchant)
        menu.exec(QtGui.QCursor.pos())

    def _open_music_menu(self):
        if self._busy:
            return
        menu = QtWidgets.QMenu(self)
        enabled = bool(self.owner.state.get("settings", {}).get("music_enabled", True))
        menu.addAction("卸下背景音乐（静音）" if enabled else "装备背景音乐（启用）",
                       lambda: self._set_check_control("music_enabled", not enabled))
        menu.addSeparator()
        menu.addAction("添加音乐文件…", self.owner.add_music)
        from .shared_music_ui import open_manager
        menu.addAction("打开共享背景音乐池…", lambda: open_manager(self.owner))
        menu.addAction("重置音乐轮换进度…", self.owner.reset_music)
        menu.addSeparator()
        menu.addAction("去工坊调音量与淡入淡出 →", lambda: self._jump_studio_tab(1))
        menu.exec(QtGui.QCursor.pos())

    def _open_accessory_menu(self, layer_id):
        if self._busy:
            return
        layer = next((l for l in self._layers() if l.get("id") == layer_id), None)
        if layer is None:
            return
        menu = QtWidgets.QMenu(self)
        enabled = bool(layer.get("enabled", True))
        menu.addAction("临时停用（保留位置与参数）" if enabled else "重新启用此饰品",
                       lambda: self._toggle_layer(layer_id))
        if layer.get("kind") == "image":
            mode_menu = menu.addMenu("素材轮换方式")
            cur = layer.get("source", "file")
            for key, label in (("file", "固定此素材"), ("pool", "图片池轮换"), ("sequence", "序列轮换")):
                act = mode_menu.addAction(label, lambda k=key: self._set_layer_source(layer_id, k))
                act.setCheckable(True)
                act.setChecked(cur == key)
        menu.addAction("去工坊精调位置、大小与特效 →", lambda: self._jump_studio_layer(layer_id))
        menu.addSeparator()
        menu.addAction("彻底卸下此饰品", lambda: self._remove_layer(layer_id))
        menu.exec(QtGui.QCursor.pos())

    def _open_empty_accessory_menu(self):
        if self._busy or not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        menu = QtWidgets.QMenu(self)
        menu.addAction("🖼 装备图片 / GIF / 视频…", lp.choose_images)
        menu.addAction("🔤 装备文本框", lp.add_text)
        menu.addAction("📜 装备滚动文字框", lp.add_scrolling_text)
        menu.addAction("🏷 装备四角水印…", lp.edit_corner_watermarks)
        menu.exec(QtGui.QCursor.pos())

    # --- Layer Mutation Helpers (reuse official LayerPanel API) ---
    def _toggle_layer(self, layer_id):
        if not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        for layer in lp._layers:
            if layer.get("id") == layer_id:
                layer["enabled"] = not bool(layer.get("enabled", True))
                lp.rebuild(layer_id)
                lp.changed.emit()
                self.refresh()
                break

    def _set_layer_source(self, layer_id, source):
        if not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        for layer in lp._layers:
            if layer.get("id") == layer_id:
                layer["source"] = source
                lp.rebuild(layer_id)
                lp.changed.emit()
                self.refresh()
                break

    def _remove_layer(self, layer_id):
        if not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        before = len(lp._layers)
        lp._layers = [l for l in lp._layers if l.get("id") != layer_id]
        if len(lp._layers) != before:
            lp.rebuild()
            lp.changed.emit()
            self.refresh()

    def _set_captions_enabled(self, enabled):
        if not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        changed = False
        for layer in lp._layers:
            if layer.get("kind") == "caption":
                layer["enabled"] = bool(enabled)
                changed = True
        if changed:
            lp.rebuild()
            lp.changed.emit()
            self.refresh()

    def _add_caption_enchant(self):
        if hasattr(self.owner, "layer_panel"):
            self._set_check_control("use_voice", True)
            self.owner.layer_panel.add_caption()
            self.refresh()

    def _add_follow_caption_enchant(self):
        if hasattr(self.owner, "layer_panel"):
            self._set_check_control("use_voice", True)
            self.owner.layer_panel.add_follow_caption()
            self.refresh()

    # --- Seamless Studio Jumps ---
    def _jump_studio_layer(self, layer_id):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "layer_panel"):
            self.owner.show_design()
            self.owner.layer_panel.select_layer_id(layer_id)

    def _jump_studio_tab(self, right_index):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "right_tabs"):
            self.owner.right_tabs.setCurrentIndex(right_index)

    def _jump_copy_pool(self):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "resources") and hasattr(self.owner, "copy_pool"):
            self.owner.tabs.setCurrentWidget(self.owner.resources)
            self.owner.resources.setCurrentWidget(self.owner.copy_pool)
