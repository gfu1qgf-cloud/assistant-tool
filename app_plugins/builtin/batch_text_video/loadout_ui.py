"""True RPG-style Hero Loadout / Equipment Screen for batch_text_video.

Visual layout:
  - Center: Glowing 9:16 Video Core ("英雄立绘") with live equipped preview/aura
  - Left/Right wings: 4 core equipment sockets (背景, 文案, 人声+字幕附魔宝石, 音乐)
    connected to the central core via glowing energy conduits
  - Top crown: Reserved Rune socket (🔮 符文)
  - Bottom belt: Square RPG accessory sockets with real thumbnails & rarity glow

Pure visual & shortcut projection over ``owner.state`` and ``owner.layer_panel``:
zero storage schema changes, 100% seamless live sync with ``工坊精调``.
"""
import json
import math
from pathlib import Path
import uuid

from qt_compat import QtCore, QtGui, QtWidgets
from .layers import IMAGE_SUFFIXES, normalize_layers
from .engine import AUDIO_SUFFIXES, VIDEO_SUFFIXES
from .inventory_ui import InventoryBagWidget, RPG_EQUIP_MIME, list_inventory_pools
from .loadout_tooltip import HoverCardController, build_accessory_card, build_core_slot_card
from .custom_pools import accepted_suffixes, create_pool, get_pool
from .custom_pool_ui import NewPoolDialog
from . import thumbnails


ACCESSORY_KINDS = ("image", "text", "watermark", "audio_visualizer", "node_effect")
KIND_BADGE = {
    "image": ("视觉饰品", "#38BDF8"),
    "text": ("文本饰品", "#FBBF24"),
    "watermark": ("四角水印", "#A78BFA"),
    "audio_visualizer": ("音频波形", "#34D399"),
    "node_effect": ("节点效果", "#FB7185"),
}
SOURCE_SHORT = {
    "file": "固",
    "sequence": "序",
    "pool": "池",
    "custom": "固",
    "task": "任",
}
MIN_ACCESSORY_SLOTS = 6

RARITY_COLORS = {
    "sky": (QtGui.QColor("#38BDF8"), QtGui.QColor("#0C4A6E")),
    "amber": (QtGui.QColor("#F59E0B"), QtGui.QColor("#78350F")),
    "emerald": (QtGui.QColor("#34D399"), QtGui.QColor("#064E3B")),
    "violet": (QtGui.QColor("#A78BFA"), QtGui.QColor("#3B0764")),
    "cyan": (QtGui.QColor("#69F7D7"), QtGui.QColor("#115E59")),
    "rose": (QtGui.QColor("#FB7185"), QtGui.QColor("#881337")),
    "gold": (QtGui.QColor("#FBBF24"), QtGui.QColor("#713F12")),
}


def accessory_layers(layers):
    """Return non-core overlay layers displayed in the accessory slots."""
    return [layer for layer in (layers or ()) if isinstance(layer, dict) and layer.get("kind") in ACCESSORY_KINDS]


def caption_layers(layers):
    """Return dynamic caption layers attached to the voice slot enchantment."""
    return [layer for layer in (layers or ()) if isinstance(layer, dict) and layer.get("kind") == "caption"]


def _first_image_thumbnail(paths):
    fallback = ""
    for p in paths or ():
        path = Path(str(p))
        if not path.is_file():
            continue
        suf = path.suffix.casefold()
        if suf in IMAGE_SUFFIXES:
            return str(path)
        if not fallback and suf in (VIDEO_SUFFIXES | {".gif"}):
            fallback = str(path)
    return fallback


def summarize_loadout(state, layers=None):
    """Pure read-only snapshot of all RPG equipment slots from existing state."""
    settings = state.get("settings") or {}
    all_layers = layers if layers is not None else settings.get("layers", [])
    bg_pool_id = str(settings.get("background_pool_id") or "")
    bg_list = state.get("backgrounds", [])
    bg_count = len(bg_list)
    bg_thumb = _first_image_thumbnail(bg_list)
    if bg_pool_id == "none":
        bg_state, bg_title, bg_badge = "disabled", "无底图", "OFF"
    elif bg_pool_id == "builtin:background":
        bg_state = "equipped" if bg_count else "empty"
        bg_title = f"背景池 · {bg_count} 项" if bg_count else "背景槽"
        bg_badge = f"池×{bg_count}" if bg_count else ""
    elif bg_pool_id:
        pool = next((p for p in state.get("resource_pools", []) if p.get("id") == bg_pool_id), None)
        count = len(pool.get("items", [])) if pool else 0
        bg_state = "equipped" if count else "empty"
        bg_title = f"{pool.get('name', '自定义池')} · {count} 项" if pool else "自定义池"
        bg_badge = f"池×{count}" if count else ""
        if pool:
            bg_thumb = _first_image_thumbnail([it.get("path", "") for it in pool.get("items", [])])
    else:
        bg_state = "equipped" if bg_count else "empty"
        bg_title = f"按任务背景 · {bg_count} 项" if bg_count else "背景槽"
        bg_badge = f"×{bg_count}" if bg_count else ""

    copy_count = len(state.get("copy_pool", []))
    copy_state = "equipped" if copy_count else "empty"
    copy_title = f"文案池 · {copy_count} 条" if copy_count else "文案槽"
    copy_badge = f"×{copy_count}" if copy_count else ""

    use_voice = bool(settings.get("use_voice"))
    voice_mode = str(settings.get("voice_pool_mode") or "task")
    voice_state = "equipped" if use_voice else "disabled"
    voice_title = ("人声池轮换" if voice_mode == "pool" else "按任务人声") if use_voice else "人声已关"
    voice_badge = "池" if (use_voice and voice_mode == "pool") else ("任务" if use_voice else "OFF")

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
        music_state, music_title, music_badge = "disabled", "音乐已关", "OFF"
    elif music_pool_id:
        shared = next((p for p in state.get("shared_music_pools", []) if p.get("id") == music_pool_id), None)
        sc = len(shared.get("items", [])) if shared else 0
        music_state = "equipped" if sc else "empty"
        music_title = f"{shared.get('name', '共享音乐')} · {sc} 首" if shared else "共享音乐"
        music_badge = f"共×{sc}" if sc else ""
    else:
        music_state = "equipped" if music_count else "empty"
        music_title = f"音乐池 · {music_count} 首" if music_count else "音乐槽"
        music_badge = f"×{music_count}" if music_count else ""

    return {
        "background": {"state": bg_state, "title": bg_title, "badge": bg_badge, "thumb": bg_thumb},
        "copy": {"state": copy_state, "title": copy_title, "badge": copy_badge},
        "voice": {
            "state": voice_state, "title": voice_title, "badge": voice_badge,
            "enchant_state": enchant_state, "enchant_text": enchant_text,
        },
        "music": {"state": music_state, "title": music_title, "badge": music_badge},
        "accessories": accessory_layers(all_layers),
    }


def _bevel_path(rect, cut=8):
    """Octagonal RPG-socket beveled rectangle path."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    c = min(cut, w / 4, h / 4)
    p = QtGui.QPainterPath()
    p.moveTo(x + c, y)
    p.lineTo(x + w - c, y)
    p.lineTo(x + w, y + c)
    p.lineTo(x + w, y + h - c)
    p.lineTo(x + w - c, y + h)
    p.lineTo(x + c, y + h)
    p.lineTo(x, y + h - c)
    p.lineTo(x, y + c)
    p.closeSubpath()
    return p


def _draw_slot_glyph(painter, kind, rect, color, muted=False):
    """Crisp custom vector RPG item artwork inside each equipment socket."""
    painter.save()
    c = QtGui.QColor(color)
    if muted:
        c.setAlpha(95)
    pen = QtGui.QPen(c, 2.0, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    fill = QtGui.QColor(c)
    fill.setAlpha(45 if not muted else 16)
    painter.setBrush(fill)

    cx, cy = rect.center().x(), rect.center().y()
    s = min(rect.width(), rect.height()) * 0.34

    if kind == "background":
        frame = QtCore.QRectF(cx - s * 1.15, cy - s * 0.85, s * 2.3, s * 1.7)
        painter.drawRoundedRect(frame, 3, 3)
        # Mountain silhouette + sun
        poly = QtGui.QPolygonF([
            QtCore.QPointF(frame.left() + 3, frame.bottom() - 3),
            QtCore.QPointF(cx - s * 0.35, cy - s * 0.1),
            QtCore.QPointF(cx + s * 0.1, cy + s * 0.32),
            QtCore.QPointF(cx + s * 0.55, cy - s * 0.25),
            QtCore.QPointF(frame.right() - 3, frame.bottom() - 3),
        ])
        painter.drawPolyline(poly)
        painter.setBrush(c)
        painter.drawEllipse(QtCore.QPointF(cx - s * 0.58, cy - s * 0.42), s * 0.18, s * 0.18)

    elif kind == "copy":
        # Golden RPG scroll
        body = QtCore.QRectF(cx - s * 0.8, cy - s * 0.95, s * 1.6, s * 1.9)
        painter.drawRoundedRect(body, 4, 4)
        painter.drawLine(QtCore.QPointF(cx - s * 0.45, cy - s * 0.4), QtCore.QPointF(cx + s * 0.45, cy - s * 0.4))
        painter.drawLine(QtCore.QPointF(cx - s * 0.45, cy), QtCore.QPointF(cx + s * 0.45, cy))
        painter.drawLine(QtCore.QPointF(cx - s * 0.45, cy + s * 0.4), QtCore.QPointF(cx + s * 0.15, cy + s * 0.4))

    elif kind == "voice":
        # Emerald studio mic + sound arcs
        mic = QtCore.QRectF(cx - s * 0.36, cy - s * 0.92, s * 0.72, s * 1.1)
        painter.drawRoundedRect(mic, s * 0.34, s * 0.34)
        arc_rect = QtCore.QRectF(cx - s * 0.68, cy - s * 0.55, s * 1.36, s * 1.1)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawArc(arc_rect, 200 * 16, 140 * 16)
        painter.drawLine(QtCore.QPointF(cx, cy + s * 0.55), QtCore.QPointF(cx, cy + s * 0.95))
        painter.drawLine(QtCore.QPointF(cx - s * 0.42, cy + s * 0.95), QtCore.QPointF(cx + s * 0.42, cy + s * 0.95))

    elif kind == "music":
        # Arcane musical note / vinyl wave
        painter.setBrush(c)
        painter.drawEllipse(QtCore.QPointF(cx - s * 0.42, cy + s * 0.58), s * 0.28, s * 0.22)
        painter.drawEllipse(QtCore.QPointF(cx + s * 0.45, cy + s * 0.38), s * 0.28, s * 0.22)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawLine(QtCore.QPointF(cx - s * 0.16, cy + s * 0.52), QtCore.QPointF(cx - s * 0.16, cy - s * 0.65))
        painter.drawLine(QtCore.QPointF(cx + s * 0.71, cy + s * 0.32), QtCore.QPointF(cx + s * 0.71, cy - s * 0.82))
        painter.drawLine(QtCore.QPointF(cx - s * 0.16, cy - s * 0.65), QtCore.QPointF(cx + s * 0.71, cy - s * 0.82))

    elif kind == "rune":
        # Diamond arcane rune crystal
        poly = QtGui.QPolygonF([
            QtCore.QPointF(cx, cy - s * 0.95),
            QtCore.QPointF(cx + s * 0.72, cy),
            QtCore.QPointF(cx, cy + s * 0.95),
            QtCore.QPointF(cx - s * 0.72, cy),
        ])
        painter.drawPolygon(poly)
        painter.drawLine(QtCore.QPointF(cx, cy - s * 0.45), QtCore.QPointF(cx, cy + s * 0.45))

    elif kind == "watermark":
        # 4-corner seal badge
        r = s * 0.85
        for dx in (-1, 1):
            for dy in (-1, 1):
                painter.drawLine(QtCore.QPointF(cx + dx * r, cy + dy * r), QtCore.QPointF(cx + dx * r * 0.45, cy + dy * r))
                painter.drawLine(QtCore.QPointF(cx + dx * r, cy + dy * r), QtCore.QPointF(cx + dx * r, cy + dy * r * 0.45))
        painter.drawEllipse(QtCore.QPointF(cx, cy), s * 0.25, s * 0.25)

    elif kind == "text":
        # Rune tablet "T"
        painter.drawLine(QtCore.QPointF(cx - s * 0.7, cy - s * 0.65), QtCore.QPointF(cx + s * 0.7, cy - s * 0.65))
        painter.drawLine(QtCore.QPointF(cx, cy - s * 0.65), QtCore.QPointF(cx, cy + s * 0.78))
        painter.drawLine(QtCore.QPointF(cx - s * 0.3, cy + s * 0.78), QtCore.QPointF(cx + s * 0.3, cy + s * 0.78))

    elif kind == "audio_visualizer":
        # Glowing EQ spectrum bars
        heights = (0.45, 0.95, 0.65, 0.85, 0.4)
        for i, h in enumerate(heights):
            bx = cx + (i - 2) * s * 0.42
            painter.drawLine(QtCore.QPointF(bx, cy + s * 0.65), QtCore.QPointF(bx, cy + s * 0.65 - s * 1.45 * h))

    elif kind == "node_effect":
        # Lightning / node bolt
        bolt = QtGui.QPolygonF([
            QtCore.QPointF(cx + s * 0.15, cy - s * 0.9),
            QtCore.QPointF(cx - s * 0.45, cy + s * 0.05),
            QtCore.QPointF(cx + s * 0.05, cy + s * 0.05),
            QtCore.QPointF(cx - s * 0.15, cy + s * 0.9),
            QtCore.QPointF(cx + s * 0.48, cy - s * 0.1),
            QtCore.QPointF(cx - s * 0.02, cy - s * 0.1),
        ])
        painter.drawPolygon(bolt)

    elif kind == "empty":
        # Subtle recessed plus socket
        painter.drawLine(QtCore.QPointF(cx - s * 0.45, cy), QtCore.QPointF(cx + s * 0.45, cy))
        painter.drawLine(QtCore.QPointF(cx, cy - s * 0.45), QtCore.QPointF(cx, cy + s * 0.45))

    else:
        # Generic image/visual gem frame
        frame = QtCore.QRectF(cx - s * 0.88, cy - s * 0.88, s * 1.76, s * 1.76)
        painter.drawRoundedRect(frame, 4, 4)
        painter.drawEllipse(QtCore.QPointF(cx, cy), s * 0.36, s * 0.36)

    painter.restore()


class RpgSocketWidget(QtWidgets.QWidget):
    """Square beveled RPG inventory socket with rarity glow, real thumbnail,
    stack badge, hover animation, optional corner enchantment gem, and D&D."""

    clicked = QtCore.pyqtSignal()
    rightClicked = QtCore.pyqtSignal()
    filesDropped = QtCore.pyqtSignal(list)
    equipDropped = QtCore.pyqtSignal(dict)
    enchantClicked = QtCore.pyqtSignal()
    toggleClicked = QtCore.pyqtSignal()
    removeClicked = QtCore.pyqtSignal()
    hoverEntered = QtCore.pyqtSignal(object, dict)
    hoverLeft = QtCore.pyqtSignal(object)

    def __init__(self, glyph_kind, caption, *, accent="sky", size=68, has_enchant=False, has_mini_controls=False, parent=None):
        super().__init__(parent)
        self.glyph_kind = glyph_kind
        self.caption = caption
        self.accent = accent
        self.socket_size = size
        self.has_enchant = has_enchant
        self.has_mini_controls = has_mini_controls
        self.state = "empty"
        self.badge = ""
        self.enchant_state = "idle"
        self._thumb_path = ""
        self._pixmap = None
        self._thumb_payload = None
        self._thumb_owner = f"rpg_sock_{uuid.uuid4().hex[:8]}"
        self._hover_card_data = None
        self._hovered = False
        self._drag_over = False
        self._enchant_rect = QtCore.QRectF()
        self._toggle_rect = QtCore.QRectF()
        self._remove_rect = QtCore.QRectF()
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(size + 18, size + 24)
        try:
            thumbnails.service().changed.connect(self._on_thumb_ready)
        except Exception:
            pass

    def _on_thumb_ready(self, payload):
        if not self._thumb_payload or tuple(payload) != tuple(self._thumb_payload):
            return
        icon = thumbnails.service().icon(payload)
        if not icon.isNull():
            pm = icon.pixmap(128, 128)
            if not pm.isNull():
                self._pixmap = pm
                self.update()

    def set_data(self, *, state, caption=None, badge="", thumb_path="", enchant_state="idle", tooltip="", glyph_kind=None, hover_card=None):
        self.state = state
        if caption is not None:
            self.caption = caption
        if glyph_kind is not None:
            self.glyph_kind = glyph_kind
        self.badge = badge or ""
        self.enchant_state = enchant_state
        self._hover_card_data = hover_card if isinstance(hover_card, dict) else None
        if thumb_path != self._thumb_path:
            self._thumb_path = thumb_path or ""
            self._pixmap = None
            self._thumb_payload = None
            if self._thumb_path and Path(self._thumb_path).is_file():
                if Path(self._thumb_path).suffix.casefold() in IMAGE_SUFFIXES:
                    pm = QtGui.QPixmap(self._thumb_path)
                    if not pm.isNull():
                        self._pixmap = pm
                if self._pixmap is None:
                    payload = thumbnails.descriptor(self._thumb_path)
                    if payload:
                        self._thumb_payload = payload
                        try:
                            svc = thumbnails.service()
                            icon = svc.icon(payload)
                            if not icon.isNull():
                                pm = icon.pixmap(128, 128)
                                if not pm.isNull():
                                    self._pixmap = pm
                            else:
                                svc.want(self._thumb_owner, [payload])
                        except Exception:
                            pass
        if self._hover_card_data is not None:
            self.setToolTip("")
        elif tooltip:
            self.setToolTip(tooltip)
        self.update()

    def socket_rect(self):
        x = (self.width() - self.socket_size) / 2
        return QtCore.QRectF(x, 4, self.socket_size, self.socket_size)

    def socket_center_in_parent(self):
        c = self.socket_rect().center().toPoint()
        return self.mapToParent(c)

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

        rect = self.socket_rect()
        bright, deep = RARITY_COLORS.get(self.accent, RARITY_COLORS["sky"])
        equipped = self.state == "equipped"
        disabled = self.state == "disabled"
        empty = self.state == "empty"

        # 1. Outer ambient aura when equipped or hovered/dragged
        if self._drag_over or (equipped and self._hovered):
            glow = QtGui.QRadialGradient(rect.center(), rect.width() * 0.72)
            gc = QtGui.QColor("#69F7D7" if self._drag_over else bright)
            gc.setAlpha(95 if self._drag_over else 68)
            glow.setColorAt(0.0, gc)
            glow.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(rect.adjusted(-8, -8, 8, 8))

        # 2. Socket plate background (octagonal beveled RPG frame)
        path = _bevel_path(rect, cut=9)
        if equipped:
            bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
            bg.setColorAt(0.0, deep)
            bg.setColorAt(1.0, QtGui.QColor("#0B1324"))
            p.fillPath(path, bg)
        elif disabled:
            bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
            bg.setColorAt(0.0, QtGui.QColor("#271B0D"))
            bg.setColorAt(1.0, QtGui.QColor("#111726"))
            p.fillPath(path, bg)
        else:
            p.fillPath(path, QtGui.QColor("#09101E"))

        # 3. Inner item art: real thumbnail OR custom vector RPG glyph
        inner = rect.adjusted(4, 4, -4, -4)
        p.save()
        p.setClipPath(_bevel_path(inner, cut=6))
        if self._pixmap is not None and not empty:
            scaled = self._pixmap.scaled(
                int(inner.width()), int(inner.height()),
                QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            sx = (scaled.width() - inner.width()) / 2
            sy = (scaled.height() - inner.height()) / 2
            if disabled:
                p.setOpacity(0.74)
            p.drawPixmap(inner, scaled, QtCore.QRectF(sx, sy, inner.width(), inner.height()))
            p.setOpacity(1.0)
        else:
            if equipped or disabled:
                ig = QtGui.QRadialGradient(inner.center(), inner.width() * 0.55)
                ic = QtGui.QColor(bright if equipped else "#F59E0B")
                ic.setAlpha(60 if equipped else 36)
                ig.setColorAt(0.0, ic)
                ig.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
                p.fillRect(inner, ig)
            icon_color = bright if equipped else (QtGui.QColor("#F59E0B") if disabled else QtGui.QColor("#3B5274"))
            _draw_slot_glyph(p, "empty" if empty and self.glyph_kind == "empty" else self.glyph_kind, inner, icon_color, muted=empty)

        # Disabled amber caution stripes: unmistakable 'equipped but paused/sealed' visual
        if disabled:
            p.fillRect(inner, QtGui.QColor(245, 158, 11, 24))
            hatch = QtGui.QPen(QtGui.QColor(245, 158, 11, 82), 2.2)
            p.setPen(hatch)
            for offset in range(-int(inner.height()), int(inner.width()), 11):
                p.drawLine(
                    QtCore.QPointF(inner.left() + offset, inner.top()),
                    QtCore.QPointF(inner.left() + offset + inner.height(), inner.bottom()),
                )
        p.restore()

        # 4. Outer metallic beveled border
        if self._drag_over:
            border_pen = QtGui.QPen(QtGui.QColor("#69F7D7"), 2.4)
        elif equipped:
            border_pen = QtGui.QPen(bright.lighter(115) if self._hovered else bright, 2.0)
        elif disabled:
            border_pen = QtGui.QPen(QtGui.QColor("#FBBF24" if self._hovered else "#F59E0B"), 2.0, QtCore.Qt.PenStyle.DashLine)
        else:
            border_pen = QtGui.QPen(QtGui.QColor("#69F7D7" if self._hovered else "#2E4363"), 1.4, QtCore.Qt.PenStyle.DashLine)
        p.setPen(border_pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        # 5. Top-left status marker: active rarity dot OR amber paused seal pill
        if equipped:
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(bright)
            p.drawEllipse(QtCore.QPointF(rect.left() + 9, rect.top() + 9), 3.2, 3.2)
        elif disabled:
            pf = p.font()
            pf.setPointSize(6)
            pf.setBold(True)
            p.setFont(pf)
            pill = QtCore.QRectF(rect.left() + 2, rect.top() + 2, 32, 13)
            p.setPen(QtGui.QPen(QtGui.QColor("#F59E0B"), 0.9))
            p.setBrush(QtGui.QColor(28, 20, 10, 238))
            p.drawRoundedRect(pill, 4, 4)
            p.setPen(QtGui.QColor("#FDE68A"))
            p.drawText(pill, QtCore.Qt.AlignmentFlag.AlignCenter, "⏸停用")

        # 6. Bottom-right stack/mode badge pill (classic RPG item count badge)
        if self.badge:
            font = p.font()
            font.setPointSize(7)
            font.setBold(True)
            p.setFont(font)
            fm = QtGui.QFontMetrics(font)
            tw = fm.horizontalAdvance(self.badge) + 8
            th = fm.height() + 2
            bx = rect.right() - tw - 3 if not self.has_enchant else rect.left() + 3
            by = rect.bottom() - th - 3
            badge_rect = QtCore.QRectF(bx, by, tw, th)
            p.setPen(QtGui.QPen(QtGui.QColor("#D97706" if disabled else bright), 0.9))
            p.setBrush(QtGui.QColor(24, 17, 9, 230) if disabled else QtGui.QColor(9, 15, 28, 225))
            p.drawRoundedRect(badge_rect, 4, 4)
            p.setPen(QtGui.QColor("#FDE68A" if disabled else "#F8FAFC"))
            p.drawText(badge_rect, QtCore.Qt.AlignmentFlag.AlignCenter, self.badge)

        # 7. Embedded Diamond Subtitle Enchantment Gem (bottom-right of Voice slot!)
        if self.has_enchant:
            gx, gy, gr = rect.right() - 2, rect.bottom() - 2, 11
            self._enchant_rect = QtCore.QRectF(gx - gr, gy - gr, gr * 2, gr * 2)
            diamond = QtGui.QPolygonF([
                QtCore.QPointF(gx, gy - gr),
                QtCore.QPointF(gx + gr, gy),
                QtCore.QPointF(gx, gy + gr),
                QtCore.QPointF(gx - gr, gy),
            ])
            active_ench = self.enchant_state == "active"
            if active_ench:
                eg = QtGui.QRadialGradient(QtCore.QPointF(gx, gy), gr * 1.3)
                eg.setColorAt(0.0, QtGui.QColor("#FEF08A"))
                eg.setColorAt(0.55, QtGui.QColor("#F59E0B"))
                eg.setColorAt(1.0, QtGui.QColor("#92400E"))
                p.setBrush(eg)
                p.setPen(QtGui.QPen(QtGui.QColor("#FEF9C3"), 1.4))
            else:
                p.setBrush(QtGui.QColor("#111B2E"))
                p.setPen(QtGui.QPen(QtGui.QColor("#64748B"), 1.2, QtCore.Qt.PenStyle.DashLine))
            p.drawPolygon(diamond)
            f = p.font()
            f.setPointSize(8)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QtGui.QColor("#1E1B4B" if active_ench else "#94A3B8"))
            p.drawText(self._enchant_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "字")

        # 8. Hover mini controls on equipped/disabled accessories (top-right toggle & unequip ×)
        self._toggle_rect = QtCore.QRectF()
        self._remove_rect = QtCore.QRectF()
        if self.has_mini_controls and not empty and self._hovered:
            r_rect = QtCore.QRectF(rect.right() - 16, rect.top() + 2, 14, 14)
            t_rect = QtCore.QRectF(rect.right() - 32, rect.top() + 2, 14, 14)
            self._remove_rect = r_rect
            self._toggle_rect = t_rect
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(15, 23, 42, 225))
            p.drawEllipse(t_rect)
            p.setBrush(QtGui.QColor(136, 19, 55, 230))
            p.drawEllipse(r_rect)
            mf = p.font()
            mf.setPointSize(7)
            mf.setBold(True)
            p.setFont(mf)
            p.setPen(QtGui.QColor("#E2E8F0"))
            p.drawText(t_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "●" if equipped else "○")
            p.setPen(QtGui.QColor("#FFE4E6"))
            p.drawText(r_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "×")

        # 9. Crisp compact label beneath socket
        lbl_rect = QtCore.QRectF(0, rect.bottom() + 2, self.width(), 17)
        lf = p.font()
        lf.setPointSize(8)
        lf.setBold(equipped or disabled)
        lf.setStrikeOut(disabled)
        p.setFont(lf)
        p.setPen(QtGui.QColor("#E2F1FF" if equipped else ("#FCD34D" if disabled else "#7C93B0")))
        short = self.caption if len(self.caption) <= 7 else self.caption[:6] + "…"
        p.drawText(lbl_rect, QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop, short)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        if self._hover_card_data is not None:
            self.hoverEntered.emit(self, self._hover_card_data)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        self.hoverLeft.emit(self)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self.hoverLeft.emit(self)
        pos = event.position() if hasattr(event, "position") else QtCore.QPointF(event.pos())
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            if self.has_enchant and self._enchant_rect.contains(pos):
                self.enchantClicked.emit()
                event.accept()
                return
            if self.has_mini_controls and self._remove_rect.contains(pos):
                self.removeClicked.emit()
                event.accept()
                return
            if self.has_mini_controls and self._toggle_rect.contains(pos):
                self.toggleClicked.emit()
                event.accept()
                return
            self.clicked.emit()
            event.accept()
            return
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            self.rightClicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def dragEnterEvent(self, event):
        self.hoverLeft.emit(self)
        md = event.mimeData()
        if md.hasFormat(RPG_EQUIP_MIME) or md.hasUrls():
            self._drag_over = True
            self.update()
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._drag_over = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._drag_over = False
        self.update()
        md = event.mimeData()
        if md.hasFormat(RPG_EQUIP_MIME):
            try:
                raw = bytes(md.data(RPG_EQUIP_MIME)).decode("utf-8")
                payload = json.loads(raw)
            except Exception:
                return
            if isinstance(payload, dict):
                self.equipDropped.emit(payload)
                event.acceptProposedAction()
            return
        paths = [url.toLocalFile() for url in md.urls() if url.isLocalFile()]
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()


class HeroCoreStage(QtWidgets.QWidget):
    """Central 9:16 RPG 'Hero Portrait' representing the assembled video build."""

    clicked = QtCore.pyqtSignal()
    rightClicked = QtCore.pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(112, 168)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self._profile_name = "默认套装"
        self._thumb_path = ""
        self._pixmap = None
        self._thumb_payload = None
        self._thumb_owner = f"rpg_hero_{uuid.uuid4().hex[:8]}"
        self._power_count = 0
        self._has_caption = False
        self._has_music = False
        self._has_voice = False
        self._acc_count = 0
        self._playback_state = "idle"  # 'idle' | 'preparing' | 'playing'
        self._hovered = False
        self.setMouseTracking(True)
        self.setToolTip("点击直接播放／暂停右侧实时预览 · 右键可快速预览或进入「工坊精调」")
        try:
            thumbnails.service().changed.connect(self._on_thumb_ready)
        except Exception:
            pass

    def set_playback_state(self, state):
        state = state if state in ("idle", "preparing", "playing") else "idle"
        if state != self._playback_state:
            self._playback_state = state
            self.update()

    def _on_thumb_ready(self, payload):
        if not self._thumb_payload or tuple(payload) != tuple(self._thumb_payload):
            return
        icon = thumbnails.service().icon(payload)
        if not icon.isNull():
            pm = icon.pixmap(128, 128)
            if not pm.isNull():
                self._pixmap = pm
                self.update()

    def set_hero_state(self, *, profile_name, thumb_path, power_count, has_voice, has_caption, has_music, acc_count):
        self._profile_name = profile_name or "默认套装"
        self._power_count = power_count
        self._has_voice = has_voice
        self._has_caption = has_caption
        self._has_music = has_music
        self._acc_count = acc_count
        if thumb_path != self._thumb_path:
            self._thumb_path = thumb_path or ""
            self._pixmap = None
            self._thumb_payload = None
            if self._thumb_path and Path(self._thumb_path).is_file():
                if Path(self._thumb_path).suffix.casefold() in IMAGE_SUFFIXES:
                    pm = QtGui.QPixmap(self._thumb_path)
                    if not pm.isNull():
                        self._pixmap = pm
                if self._pixmap is None:
                    payload = thumbnails.descriptor(self._thumb_path)
                    if payload:
                        self._thumb_payload = payload
                        try:
                            svc = thumbnails.service()
                            icon = svc.icon(payload)
                            if not icon.isNull():
                                pm = icon.pixmap(128, 128)
                                if not pm.isNull():
                                    self._pixmap = pm
                            else:
                                svc.want(self._thumb_owner, [payload])
                        except Exception:
                            pass
        self.update()

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

        rect = QtCore.QRectF(8, 6, self.width() - 16, self.height() - 12)
        # Central arcane halo behind the 9:16 video frame
        halo = QtGui.QRadialGradient(rect.center(), rect.height() * 0.58)
        halo.setColorAt(0.0, QtGui.QColor(56, 189, 248, 70 if self._power_count else 22))
        halo.setColorAt(0.65, QtGui.QColor(105, 247, 215, 24 if self._power_count else 8))
        halo.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(rect.adjusted(-10, -6, 10, 6))

        # 9:16 beveled screen core
        path = _bevel_path(rect, cut=12)
        bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
        bg.setColorAt(0.0, QtGui.QColor("#162946"))
        bg.setColorAt(1.0, QtGui.QColor("#091120"))
        p.fillPath(path, bg)

        inner = rect.adjusted(4, 4, -4, -4)
        p.save()
        p.setClipPath(_bevel_path(inner, cut=9))
        if self._pixmap is not None:
            scaled = self._pixmap.scaled(
                int(inner.width()), int(inner.height()),
                QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            sx = (scaled.width() - inner.width()) / 2
            sy = (scaled.height() - inner.height()) / 2
            p.setOpacity(0.55)
            p.drawPixmap(inner, scaled, QtCore.QRectF(sx, sy, inner.width(), inner.height()))
            p.setOpacity(1.0)
        # Subtle HUD grid & play emblem inside the video hero silhouette
        p.setPen(QtGui.QPen(QtGui.QColor(148, 163, 184, 38), 1))
        p.drawLine(QtCore.QPointF(inner.left(), inner.center().y()), QtCore.QPointF(inner.right(), inner.center().y()))
        p.drawLine(QtCore.QPointF(inner.center().x(), inner.top()), QtCore.QPointF(inner.center().x(), inner.bottom()))

        # Center interactive Play / Pause / Preparing HUD button
        cx, cy = inner.center().x(), inner.center().y() - 8
        playing = self._playback_state == "playing"
        preparing = self._playback_state == "preparing"
        btn_r = 20.0 if self._hovered else 18.0
        btn_ring = QtGui.QColor("#F59E0B" if preparing else ("#34D399" if playing else "#69F7D7"))
        btn_fill = QtGui.QColor(245, 158, 11, 65 if self._hovered else 42) if preparing else (
            QtGui.QColor(16, 185, 129, 85 if self._hovered else 55) if playing else
            QtGui.QColor(14, 42, 72, 185 if self._hovered else 145)
        )
        p.setBrush(btn_fill)
        p.setPen(QtGui.QPen(btn_ring, 1.8 if self._hovered else 1.4,
                            QtCore.Qt.PenStyle.DashLine if preparing else QtCore.Qt.PenStyle.SolidLine))
        p.drawEllipse(QtCore.QPointF(cx, cy), btn_r, btn_r)

        if playing:
            # Crisp twin Pause bars (⏸)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor("#ECFDF5"))
            p.drawRoundedRect(QtCore.QRectF(cx - 6.5, cy - 8.5, 4.4, 17.0), 1.6, 1.6)
            p.drawRoundedRect(QtCore.QRectF(cx + 2.1, cy - 8.5, 4.4, 17.0), 1.6, 1.6)
        elif preparing:
            # Amber Cancel/Stop square (■)
            p.setPen(QtGui.QPen(QtGui.QColor("#FEF3C7"), 1.2))
            p.setBrush(QtGui.QColor("#F59E0B"))
            p.drawRoundedRect(QtCore.QRectF(cx - 6.5, cy - 6.5, 13.0, 13.0), 2.2, 2.2)
        else:
            # Glowing Play triangle (▶)
            tri = QtGui.QPolygonF([
                QtCore.QPointF(cx - 5.5, cy - 9.0),
                QtCore.QPointF(cx + 9.5, cy),
                QtCore.QPointF(cx - 5.5, cy + 9.0),
            ])
            p.setPen(QtGui.QPen(QtGui.QColor("#69F7D7"), 1.4))
            p.setBrush(QtGui.QColor(56, 189, 248, 170 if self._hovered else 115))
            p.drawPolygon(tri)

        # Mini subtitle bar preview if caption enchantment is active!
        if self._has_caption:
            sub_rect = QtCore.QRectF(inner.left() + 12, inner.bottom() - 40, inner.width() - 24, 9)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor("#FBBF24"))
            p.drawRoundedRect(sub_rect, 3, 3)

        # Bottom dark plate showing live playback state or build power
        plate = QtCore.QRectF(inner.left(), inner.bottom() - 24, inner.width(), 24)
        p.fillRect(plate, QtGui.QColor(7, 12, 22, 215))
        f = p.font()
        f.setPointSize(7)
        f.setBold(True)
        p.setFont(f)
        if playing:
            p.setPen(QtGui.QColor("#34D399"))
            plate_text = "⏸ 点击暂停" if self._hovered else "● 播放中"
        elif preparing:
            p.setPen(QtGui.QColor("#FBBF24"))
            plate_text = "✕ 取消准备" if self._hovered else "⏳ 准备中…"
        else:
            p.setPen(QtGui.QColor("#69F7D7"))
            plate_text = "▶ 播放预览" if self._hovered else f"已装 {self._power_count} 件"
        p.drawText(plate, QtCore.Qt.AlignmentFlag.AlignCenter, plate_text)
        p.restore()

        # Metallic outer hero border reflecting live playback state
        outer_color = "#F59E0B" if preparing else ("#34D399" if playing else ("#38BDF8" if self._power_count else "#334155"))
        p.setPen(QtGui.QPen(QtGui.QColor(outer_color), 2.2 if (playing or self._hovered) else 2.0))
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPath(path)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            self.rightClicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class LoadoutArena(QtWidgets.QWidget):
    """Canvas holding the symmetric Hero Core + flanking slots with painted energy conduits."""

    def __init__(self, board):
        super().__init__(board)
        self.board = board
        self.setMinimumHeight(188)

        grid = QtWidgets.QGridLayout(self)
        grid.setContentsMargins(16, 4, 16, 4)
        grid.setHorizontalSpacing(26)
        grid.setVerticalSpacing(6)

        self.bg_slot = RpgSocketWidget("background", "背景槽", accent="sky", size=66, parent=self)
        self.copy_slot = RpgSocketWidget("copy", "文案槽", accent="amber", size=66, parent=self)
        self.hero = HeroCoreStage(self)
        self.music_slot = RpgSocketWidget("music", "音乐槽", accent="violet", size=66, parent=self)
        self.voice_slot = RpgSocketWidget("voice", "人声槽", accent="emerald", size=66, has_enchant=True, parent=self)
        self.rune_slot = RpgSocketWidget("rune", "符文(预留)", accent="gold", size=50, parent=self)
        self.rune_slot.set_data(state="empty", caption="符文(预留)", tooltip="🔮 符文槽（预留）：后续可用于装载全局特效/滤镜符文。")

        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(4, 1)
        grid.addWidget(self.bg_slot, 0, 1, QtCore.Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.copy_slot, 1, 1, QtCore.Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.hero, 0, 2, 2, 1, QtCore.Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.music_slot, 0, 3, QtCore.Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.voice_slot, 1, 3, QtCore.Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.rune_slot, 0, 4, 2, 1, QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignTop)

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        # Subtle hexagonal magic circle behind the central Video Hero
        hc = self.hero.geometry().center()
        hex_r = 78
        poly = QtGui.QPolygonF([
            QtCore.QPointF(hc.x() + hex_r * math.cos(math.radians(60 * i - 30)),
                           hc.y() + hex_r * math.sin(math.radians(60 * i - 30)))
            for i in range(6)
        ])
        p.setPen(QtGui.QPen(QtGui.QColor(56, 189, 248, 38), 1.2, QtCore.Qt.PenStyle.DashLine))
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPolygon(poly)

        # Glowing energy conduit lines from each core slot to the Hero Core!
        for slot in (self.bg_slot, self.copy_slot, self.music_slot, self.voice_slot):
            start = slot.socket_center_in_parent()
            bright, _ = RARITY_COLORS.get(slot.accent, RARITY_COLORS["sky"])
            equipped = slot.state == "equipped"
            disabled = slot.state == "disabled"
            mid_x = (start.x() + hc.x()) / 2
            path = QtGui.QPainterPath()
            path.moveTo(start)
            path.lineTo(mid_x, start.y())
            path.lineTo(hc.x(), hc.y())
            if equipped:
                glow = QtGui.QPen(QtGui.QColor(bright.red(), bright.green(), bright.blue(), 75), 5.0)
                p.setPen(glow)
                p.drawPath(path)
                core_pen = QtGui.QPen(bright, 1.8)
            elif disabled:
                core_pen = QtGui.QPen(QtGui.QColor("#D97706"), 1.6, QtCore.Qt.PenStyle.DashLine)
            else:
                core_pen = QtGui.QPen(QtGui.QColor(51, 65, 85, 130), 1.2, QtCore.Qt.PenStyle.DashLine)
            p.setPen(core_pen)
            p.drawPath(path)


class LoadoutBoard(QtWidgets.QFrame):
    """RPG-style equipment & accessory board bound directly to ``owner.state``."""

    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner
        self._busy = False
        self.setObjectName("loadoutBoard")
        self.setStyleSheet(
            "QFrame#loadoutBoard { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #0B1221, stop:1 #111C31);"
            " border: 1.5px solid #2A4060; border-radius: 12px; }"
            "QLabel#loadoutHeader { color: #E2F1FF; font-size: 13px; font-weight: 700; background: transparent; }"
            "QLabel#loadoutSub { color: #7C93B0; font-size: 11px; background: transparent; }"
            "QLabel#beltLabel { color: #9DD9F3; font-size: 11px; font-weight: 700; background: transparent; }"
        )

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(4)

        self._hover_ctrl = HoverCardController(self)

        header = QtWidgets.QHBoxLayout()
        self.header_title = QtWidgets.QLabel("⚔️ 视频角色配装", self)
        self.header_title.setObjectName("loadoutHeader")
        header_sub = QtWidgets.QLabel("亮实边=生效中 · 琥珀虚边+⏸=临时停用 · 暗格=空槽 · 悬停看效果预览", self)
        header_sub.setObjectName("loadoutSub")
        header.addWidget(self.header_title)
        header.addStretch()
        header.addWidget(header_sub)
        root.addLayout(header)

        # Central RPG Hero Equipment Arena
        self.arena = LoadoutArena(self)
        self.bg_slot = self.arena.bg_slot
        self.copy_slot = self.arena.copy_slot
        self.voice_slot = self.arena.voice_slot
        self.music_slot = self.arena.music_slot
        self.rune_slot = self.arena.rune_slot
        self.hero = self.arena.hero

        for core_slot in (self.bg_slot, self.copy_slot, self.voice_slot, self.music_slot, self.rune_slot):
            core_slot.hoverEntered.connect(self._on_slot_hover_enter)
            core_slot.hoverLeft.connect(self._on_slot_hover_leave)

        self.bg_slot.clicked.connect(self._open_bg_menu)
        self.bg_slot.rightClicked.connect(self._open_bg_menu)
        self.bg_slot.filesDropped.connect(self._drop_background)
        self.bg_slot.equipDropped.connect(lambda p: self.equip_payload(p, "background"))
        self.copy_slot.clicked.connect(self._open_copy_menu)
        self.copy_slot.rightClicked.connect(self._open_copy_menu)
        self.copy_slot.filesDropped.connect(self._drop_copy)
        self.copy_slot.equipDropped.connect(lambda p: self.equip_payload(p, "copy"))
        self.voice_slot.clicked.connect(self._open_voice_menu)
        self.voice_slot.rightClicked.connect(self._open_voice_menu)
        self.voice_slot.enchantClicked.connect(self._open_caption_enchant_menu)
        self.voice_slot.filesDropped.connect(self._drop_voice)
        self.voice_slot.equipDropped.connect(lambda p: self.equip_payload(p, "voice"))
        self.music_slot.clicked.connect(self._open_music_menu)
        self.music_slot.rightClicked.connect(self._open_music_menu)
        self.music_slot.filesDropped.connect(self._drop_music)
        self.music_slot.equipDropped.connect(lambda p: self.equip_payload(p, "music"))
        self.hero.clicked.connect(self._trigger_hero_preview)
        self.hero.rightClicked.connect(self._open_hero_menu)
        root.addWidget(self.arena)

        # Bottom Accessory Belt (square icon sockets with real thumbnails)
        belt_row = QtWidgets.QHBoxLayout()
        belt_row.setSpacing(6)
        belt_title = QtWidgets.QLabel("饰品栏", self)
        belt_title.setObjectName("beltLabel")
        belt_row.addWidget(belt_title)
        self.acc_container = QtWidgets.QWidget(self)
        self.acc_layout = QtWidgets.QHBoxLayout(self.acc_container)
        self.acc_layout.setContentsMargins(0, 0, 0, 0)
        self.acc_layout.setSpacing(4)
        belt_row.addWidget(self.acc_container, 1)
        root.addLayout(belt_row)

        # RPG Inventory Bag (pools as openable chests, inner items as draggable gear)
        self.inventory_bag = InventoryBagWidget(self)
        self.inventory_bag.equipRequested.connect(self.equip_payload)
        self.inventory_bag.managePoolRequested.connect(self._jump_pool_in_studio)
        self.inventory_bag.createPoolRequested.connect(self._create_new_pool)
        self.inventory_bag.addAssetsToPoolRequested.connect(self._add_assets_to_pool)
        self.inventory_bag.filesDroppedToPool.connect(self._drop_files_to_pool)
        self.inventory_bag.renamePoolRequested.connect(self._rename_custom_pool)
        self.inventory_bag.deletePoolRequested.connect(self._delete_custom_pool)
        root.addWidget(self.inventory_bag, 1)

    def _on_slot_hover_enter(self, widget, data):
        self._hover_ctrl.schedule_show(widget, data)
        if hasattr(self.owner, "preview") and hasattr(self.owner.preview, "set_hover_highlight"):
            hl = data.get("preview_highlight") if isinstance(data, dict) else None
            self.owner.preview.set_hover_highlight(hl)

    def _on_slot_hover_leave(self, widget=None):
        self._hover_ctrl.hide(widget)
        if hasattr(self.owner, "preview") and hasattr(self.owner.preview, "set_hover_highlight"):
            self.owner.preview.set_hover_highlight(None)

    def set_playback_state(self, state):
        if hasattr(self, "hero") and hasattr(self.hero, "set_playback_state"):
            self.hero.set_playback_state(state)

    def _sync_hero_playback_state(self):
        worker = getattr(self.owner, "playback_worker", None)
        surface = getattr(self.owner, "playback_surface", None)
        playing = bool(surface and hasattr(surface, "is_playing") and surface.is_playing())
        self.set_playback_state("preparing" if worker else ("playing" if playing else "idle"))

    def _trigger_hero_preview(self):
        if hasattr(self.owner, "play_preview"):
            self.owner.play_preview()
            self._sync_hero_playback_state()
        elif hasattr(self.owner, "update_preview"):
            self.owner.update_preview()

    def _open_hero_menu(self):
        menu = QtWidgets.QMenu(self)
        menu.addAction("▶ 播放／暂停实时预览", self._trigger_hero_preview)
        if hasattr(self.owner, "quick_preview"):
            menu.addAction("⚡ 快速预览", self.owner.quick_preview)
        menu.addSeparator()
        menu.addAction("🔧 去「工坊精调」细调图层与参数 →", lambda: self.owner.set_workspace_mode("studio"))
        menu.exec(QtGui.QCursor.pos())

    def hideEvent(self, event):
        self._on_slot_hover_leave()
        super().hideEvent(event)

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
        self.header_title.setText(f"⚔️ 视频角色配装 · 套装「{profile_name}」")

        layers = self._layers()
        snap = summarize_loadout(state, layers)
        bg = snap["background"]
        self.bg_slot.set_data(
            state=bg["state"], caption=bg["title"], badge=bg["badge"], thumb_path=bg.get("thumb", ""),
            hover_card=build_core_slot_card("background", bg, state, layers),
        )
        cp = snap["copy"]
        self.copy_slot.set_data(
            state=cp["state"], caption=cp["title"], badge=cp["badge"],
            hover_card=build_core_slot_card("copy", cp, state, layers),
        )
        vc = snap["voice"]
        self.voice_slot.set_data(
            state=vc["state"], caption=vc["title"], badge=vc["badge"], enchant_state=vc["enchant_state"],
            hover_card=build_core_slot_card("voice", vc, state, layers),
        )
        ms = snap["music"]
        self.music_slot.set_data(
            state=ms["state"], caption=ms["title"], badge=ms["badge"],
            hover_card=build_core_slot_card("music", ms, state, layers),
        )
        self.rune_slot.set_data(
            state="empty", caption="符文(预留)",
            hover_card=build_core_slot_card("rune", {"state": "empty", "title": "符文槽（预留）"}, state, layers),
        )
        acc = snap["accessories"]
        active_acc = sum(1 for a in acc if a.get("enabled", True))
        power = sum(1 for s in (bg, cp, vc, ms) if s["state"] == "equipped") + active_acc + (1 if vc["enchant_state"] == "active" else 0)
        self.hero.set_hero_state(
            profile_name=profile_name,
            thumb_path=bg.get("thumb", ""),
            power_count=power,
            has_voice=vc["state"] == "equipped",
            has_caption=vc["enchant_state"] == "active",
            has_music=ms["state"] == "equipped",
            acc_count=active_acc,
        )
        self._sync_hero_playback_state()
        self._rebuild_accessories(acc)
        if hasattr(self, "inventory_bag"):
            self.inventory_bag.set_pools(list_inventory_pools(state, layers))
        self.arena.update()

    def _rebuild_accessories(self, accessories):
        self._on_slot_hover_leave()
        while self.acc_layout.count():
            item = self.acc_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        total_slots = max(MIN_ACCESSORY_SLOTS, len(accessories) + 1)
        for index in range(total_slots):
            if index < len(accessories):
                layer = accessories[index]
                kind = layer.get("kind", "image")
                kind_name, _ = KIND_BADGE.get(kind, ("饰品", "#69F7D7"))
                accent = {"image": "cyan", "text": "amber", "watermark": "violet",
                          "audio_visualizer": "emerald", "node_effect": "rose"}.get(kind, "cyan")
                enabled = bool(layer.get("enabled", True))
                card_data = build_accessory_card(layer, self.owner.state)
                thumb = str(card_data.get("thumb") or card_data.get("media_source") or "") if kind == "image" else ""
                badge = SOURCE_SHORT.get(layer.get("source", "file"), "固")
                sock = RpgSocketWidget(kind, str(layer.get("name") or kind_name), accent=accent, size=56,
                                       has_mini_controls=True, parent=self.acc_container)
                sock.set_data(
                    state="equipped" if enabled else "disabled",
                    caption=str(layer.get("name") or kind_name),
                    badge=badge,
                    thumb_path=thumb,
                    hover_card=card_data,
                )
                lid = layer["id"]
                sock.clicked.connect(lambda l=lid: self._open_accessory_menu(l))
                sock.rightClicked.connect(lambda l=lid: self._open_accessory_menu(l))
                sock.toggleClicked.connect(lambda l=lid: self._toggle_layer(l))
                sock.removeClicked.connect(lambda l=lid: self._remove_layer(l))
                sock.filesDropped.connect(self._drop_accessory)
                sock.equipDropped.connect(lambda p, l=lid: self.equip_payload(p, "accessory", replace_layer_id=l))
            else:
                sock = RpgSocketWidget("empty", f"空槽#{index + 1}", accent="cyan", size=56, parent=self.acc_container)
                sock.set_data(
                    state="empty", caption=f"空槽#{index + 1}",
                    hover_card={
                        "title": f"空饰品槽 #{index + 1}",
                        "kind": "empty",
                        "kind_label": "空饰品槽",
                        "state": "empty",
                        "accent": "cyan",
                        "thumb": "",
                        "preview_text": "",
                        "stage_box": None,
                        "watermark_corners": None,
                        "effects": [
                            "可装备图片、GIF、贴纸、叠加视频、文本框、滚动文字或四角水印",
                            "支持直接从下方装备背包拖入整池或单个素材",
                            "也支持直接把电脑本地图片／GIF／视频拖进此格子",
                        ],
                        "footer": "左键/右键快速添加饰品 · 拖拽文件直接穿戴",
                    },
                )
                sock.clicked.connect(self._open_empty_accessory_menu)
                sock.rightClicked.connect(self._open_empty_accessory_menu)
                sock.filesDropped.connect(self._drop_accessory)
                sock.equipDropped.connect(lambda p: self.equip_payload(p, "accessory"))
            sock.hoverEntered.connect(self._on_slot_hover_enter)
            sock.hoverLeft.connect(self._on_slot_hover_leave)
            self.acc_layout.addWidget(sock)
        self.acc_layout.addStretch()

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
        self.owner.add_files(audio or paths)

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
        menu.addAction("✨ 字幕附魔设置…", self._open_caption_enchant_menu)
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

    # --- Layer Mutation Helpers ---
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

    # --- RPG Inventory Bag Equip Controller (Pools & Single Assets) ---
    def _active_job(self):
        jobs = self.owner.state.get("jobs", [])
        if not jobs:
            return None
        if hasattr(self.owner, "jobs"):
            row = self.owner.jobs.currentRow()
            if 0 <= row < len(jobs):
                return jobs[row]
        return jobs[0]

    def _equip_visual_pool_accessory(self, pool_id, pool_name, replace_layer_id=None):
        if not hasattr(self.owner, "layer_panel"):
            return
        lp = self.owner.layer_panel
        if replace_layer_id:
            target = next((l for l in lp._layers if l.get("id") == replace_layer_id and l.get("kind") == "image"), None)
            if target is not None:
                target.update(source="pool", pool_id=pool_id, name=pool_name, enabled=True, sequence_items=[], sequence_cursor=0)
                lp.rebuild(replace_layer_id)
                lp.changed.emit()
                self.refresh()
                self.owner.status.setText(f"已将饰品槽替换为【{pool_name}】（池轮换）。")
                return
        new_id = f"img_{uuid.uuid4().hex[:10]}"
        first_text = next((i for i, l in enumerate(lp._layers) if l.get("kind") != "image"), len(lp._layers))
        raw = {
            "id": new_id, "kind": "image", "name": pool_name or "图片池饰品",
            "enabled": True, "opacity": 100, "source": "pool", "pool_id": pool_id,
            "x": 50, "y": 50, "width": 30, "height": 30, "path": "",
        }
        candidate = list(lp._layers)
        candidate.insert(first_text, raw)
        lp._layers = normalize_layers(candidate)
        lp.rebuild(new_id)
        lp.changed.emit()
        self.refresh()
        self.owner.status.setText(f"已装备【{pool_name}】到饰品栏（池轮换）。")

    def equip_payload(self, payload, target_slot="auto", replace_layer_id=None):
        if self._busy or not isinstance(payload, dict):
            return
        entry_type = payload.get("entry_type", "pool")
        kind = str(payload.get("kind") or "")
        name = str(payload.get("name") or "素材")
        pool_id = str(payload.get("pool_id") or "")
        path = str(payload.get("path") or "")

        if entry_type == "pool":
            if target_slot == "auto":
                if kind == "background":
                    target_slot = "background"
                elif kind in {"image", "video", "visual"}:
                    target_slot = "accessory"
                elif kind == "music":
                    target_slot = "music"
                elif kind == "voice":
                    target_slot = "voice"
                elif kind == "subtitle":
                    target_slot = "voice"
                else:
                    target_slot = "copy"

            if target_slot == "background" and kind in {"background", "image", "video", "visual"}:
                self._set_combo_control("background_pool_id", pool_id or "builtin:background")
                self.owner.status.setText(f"已将【{name}】整池装备到背景槽（自动轮换）。")
                return
            if target_slot == "accessory" and kind in {"background", "image", "video", "visual"}:
                if kind == "background":
                    self._set_combo_control("background_pool_id", "builtin:background")
                    self.owner.status.setText(f"已将【{name}】装备到背景槽。")
                else:
                    self._equip_visual_pool_accessory(pool_id, name, replace_layer_id=replace_layer_id)
                return
            if target_slot == "music" and kind == "music":
                self._set_check_control("music_enabled", True)
                self._set_combo_control("music_pool_id", pool_id)
                self.owner.status.setText(f"已将【{name}】整池装备到音乐槽。")
                return
            if target_slot == "voice" and kind == "voice":
                self._set_check_control("use_voice", True)
                self._set_combo_control("voice_pool_mode", "pool")
                self._set_combo_control("voice_pool_id", pool_id)
                self.owner.status.setText(f"已将【{name}】整池装备到人声槽（池轮换）。")
                return
            if target_slot == "voice" and kind == "subtitle":
                self._add_caption_enchant()
                self.owner.status.setText(f"已开启字幕附魔，可在工坊绑定字幕池「{name}」。")
                return
            self.owner.status.setText(f"【{name}】与目标槽位类型不匹配，请拖到对应槽位或双击打开池内素材。")
            return

        # --- Single Asset from an opened Pool ---
        if target_slot == "auto":
            if kind in {"visual", "image", "video", "background"}:
                target_slot = "background" if payload.get("pool_key") == "builtin:background" else "accessory"
            elif kind == "music":
                target_slot = "music"
            elif kind == "voice":
                target_slot = "voice"
            elif kind == "copy":
                target_slot = "copy"

        if target_slot == "accessory" and kind in {"visual", "image", "video", "background"}:
            if not path or not Path(path).is_file():
                self.owner.status.setText(f"素材文件不存在：{name}")
                return
            if replace_layer_id and hasattr(self.owner, "layer_panel"):
                lp = self.owner.layer_panel
                target = next((l for l in lp._layers if l.get("id") == replace_layer_id and l.get("kind") == "image"), None)
                if target is not None:
                    target.update(source="file", path=path, name=Path(path).stem, enabled=True, pool_id="", sequence_items=[])
                    if Path(path).suffix.casefold() in IMAGE_SUFFIXES:
                        target["thumbnail"] = path
                    lp.rebuild(replace_layer_id)
                    lp.changed.emit()
                    self.refresh()
                    self.owner.status.setText(f"已将饰品槽替换为固定素材【{name}】。")
                    return
            if hasattr(self.owner, "layer_panel"):
                self.owner.layer_panel.add_images([path])
                self.owner.status.setText(f"已将【{name}】装备为固定视觉饰品。")
            return

        if target_slot == "background" and kind in {"visual", "image", "video", "background"}:
            if not path or not Path(path).is_file():
                self.owner.status.setText(f"背景文件不存在：{name}")
                return
            self._set_combo_control("background_pool_id", "")
            job = self._active_job()
            if job is not None:
                job["path"] = path
                self.owner.persist_editor(stage_queue=True, capture=False)
                self.owner.refresh_queue_tables()
                if hasattr(self.owner, "update_preview"):
                    self.owner.update_preview()
                self.owner.status.setText(f"已将【{name}】装备为当前任务背景，右侧已同步预览。")
            else:
                self.owner.add_files([path], background=True)
                self.owner.status.setText(f"已将【{name}】加入背景池（队列暂无任务，搭配入队即可预览）。")
            return

        if target_slot == "music" and kind == "music":
            self._set_check_control("music_enabled", True)
            self._set_combo_control("music_pool_id", pool_id)
            item_id = str(payload.get("id") or "")
            if item_id:
                if not pool_id:
                    self.owner.state["next_music_id"] = item_id
                else:
                    for p in self.owner.state.get("shared_music_pools", []) + self.owner.state.get("resource_pools", []):
                        if p.get("id") == pool_id:
                            p["next_id"] = item_id
                            break
                self.owner.persist_editor(stage_queue=True, capture=False)
            self.owner.status.setText(f"已装备背景音乐【{name}】并定位为当前起始曲目。")
            return

        if target_slot == "voice" and kind == "voice":
            if not path or not Path(path).is_file():
                self.owner.status.setText(f"人声文件不存在：{name}")
                return
            self._set_check_control("use_voice", True)
            self._set_combo_control("voice_pool_mode", "task")
            job = self._active_job()
            if job is not None:
                job["voice_path"] = path
                self.owner.persist_editor(stage_queue=True, capture=False)
                self.owner.refresh_queue_tables()
                if hasattr(self.owner, "update_preview"):
                    self.owner.update_preview()
                self.owner.status.setText(f"已将【{name}】装备为当前任务人声。")
            else:
                self.owner.status.setText("人声轨道已开启（请先搭配生成队列任务再绑定单条人声）。")
            return

        if target_slot == "copy" and kind == "copy":
            job = self._active_job()
            if job is not None:
                job["title"] = str(payload.get("copy_title") or "")
                job["body"] = str(payload.get("copy_body") or "")
                if path and Path(path).is_file():
                    job["voice_path"] = path
                self.owner.persist_editor(stage_queue=True, capture=False)
                self.owner.refresh_queue_tables()
                if hasattr(self.owner, "update_preview"):
                    self.owner.update_preview()
                self.owner.status.setText(f"已将文案【{name}】载入当前任务并刷新预览。")
            else:
                self.owner.status.setText("请先点「一键自动搭配入队」生成任务后再预览单条文案。")
            return

        self.owner.status.setText(f"【{name}】无法装备到该槽位，请拖到对应类型的槽位。")

    def _jump_pool_in_studio(self, pool):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "tabs") and hasattr(self.owner, "resources"):
            self.owner.tabs.setCurrentWidget(self.owner.resources)
            key_map = {
                "builtin:background": "backgrounds",
                "builtin:copy": "copy_pool",
                "builtin:image": "image_pool",
                "builtin:music": "music",
            }
            target_key = key_map.get(pool.get("pool_key"), pool.get("pool_id"))
            if target_key and hasattr(self.owner, "pool_key_at"):
                for idx in range(self.owner.resources.count()):
                    if self.owner.pool_key_at(idx) == target_key:
                        self.owner.resources.setCurrentIndex(idx)
                        break

    def _jump_studio_tab(self, right_index):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "right_tabs"):
            self.owner.right_tabs.setCurrentIndex(right_index)

    def _jump_copy_pool(self):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "resources") and hasattr(self.owner, "copy_pool"):
            self.owner.tabs.setCurrentWidget(self.owner.resources)
            self.owner.resources.setCurrentWidget(self.owner.copy_pool)

    # --- RPG Inventory Bag Pool Creation & Asset Management ---
    def _create_new_pool(self):
        if self._busy:
            return
        dialog = NewPoolDialog(self)
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted or not self.owner.persist():
                return
            pool = create_pool(self.owner.state, dialog.name.text(), dialog.kind.currentData())
            if self.owner.persist():
                self.owner.refresh_tables()
                self.refresh()
                pool_key = f"custom:{pool['id']}"
                self.inventory_bag.open_pool_by_key(pool_key)
                self.owner.status.setText(f"已新建装备池「{pool['name']}」；点击「＋ 添加素材」或直接把文件拖进背包即可入池。")
        except Exception as error:
            self.owner.status.setText("新建装备池失败：" + str(error))
        finally:
            dialog.deleteLater()

    def _add_assets_to_pool(self, pool):
        if self._busy or not isinstance(pool, dict):
            return
        pool_key = str(pool.get("pool_key") or "")
        pool_id = str(pool.get("pool_id") or "")
        if pool_key == "builtin:background":
            self.owner.add_videos()
            self.refresh()
            return
        if pool_key == "builtin:copy":
            self.owner.import_sheet_text()
            self.refresh()
            return
        if pool_key == "builtin:music":
            self.owner.add_music()
            self.refresh()
            return
        if pool_key == "builtin:image":
            pattern = " ".join("*" + s for s in sorted(IMAGE_SUFFIXES))
            paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
                self, "向默认图片池添加图片", "", f"图片文件 ({pattern})"
            )
            if paths and hasattr(self.owner, "import_pool_images"):
                self.owner.import_pool_images(paths)
                self.refresh()
            return
        if pool_key.startswith("shared_music:"):
            from .shared_music_ui import open_manager
            open_manager(self.owner)
            self.refresh()
            return
        if pool_key.startswith("custom:") and pool_id:
            try:
                raw_pool = get_pool(self.owner.state, pool_id)
            except Exception:
                self.owner.status.setText("未找到该自定义装备池。")
                return
            suffixes = sorted(accepted_suffixes(raw_pool["kind"]))
            pattern = " ".join("*" + s for s in suffixes)
            paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
                self, f"向「{raw_pool['name']}」添加素材", "", f"支持的文件 ({pattern})"
            )
            if paths:
                self.owner.add_to_custom_pool(pool_id, paths)
                self.refresh()

    def _drop_files_to_pool(self, pool, paths):
        if self._busy or not isinstance(pool, dict) or not paths:
            return
        pool_key = str(pool.get("pool_key") or "")
        pool_id = str(pool.get("pool_id") or "")
        if pool_key == "builtin:background":
            self.owner.add_files(paths, background=True)
            self.refresh()
            return
        if pool_key == "builtin:image":
            imgs = [p for p in paths if Path(p).is_file() and Path(p).suffix.casefold() in IMAGE_SUFFIXES]
            if imgs and hasattr(self.owner, "import_pool_images"):
                self.owner.import_pool_images(imgs)
                self.refresh()
            else:
                self.owner.status.setText("默认图片池仅支持拖入图片文件。")
            return
        if pool_key == "builtin:music":
            audio = [p for p in paths if Path(p).is_file() and Path(p).suffix.casefold() in AUDIO_SUFFIXES]
            if audio:
                self.owner.add_files(audio)
                self.refresh()
            else:
                self.owner.status.setText("默认音乐池仅支持拖入音频文件。")
            return
        if pool_key == "builtin:copy":
            self.owner.add_files(paths)
            self.refresh()
            return
        if pool_key.startswith("custom:") and pool_id:
            self.owner.add_to_custom_pool(pool_id, paths)
            self.refresh()
            return
        self.owner.status.setText("此装备池不支持直接拖入文件，请点击「＋ 添加素材」或到共享池管理。")

    def _rename_custom_pool(self, pool):
        if self._busy or not isinstance(pool, dict):
            return
        pool_id = str(pool.get("pool_id") or "")
        if not pool_id:
            return
        try:
            raw_pool = get_pool(self.owner.state, pool_id)
        except Exception:
            return
        name, ok = QtWidgets.QInputDialog.getText(self, "重命名装备池", "新名称", text=raw_pool["name"])
        if not ok:
            return
        name = name.strip()
        if not name or len(name) > 80 or any(p["name"] == name and p["id"] != pool_id for p in self.owner.state.get("resource_pools", [])):
            self.owner.status.setText("名称不能为空、重复或超过 80 字。")
            return
        raw_pool["name"] = name
        if self.owner.persist():
            self.owner.refresh_tables()
            self.refresh()
            self.owner.status.setText(f"装备池已重命名为「{name}」。")

    def _delete_custom_pool(self, pool):
        if self._busy or not isinstance(pool, dict):
            return
        pool_id = str(pool.get("pool_id") or "")
        if not pool_id:
            return
        if hasattr(self.owner, "delete_resource_pool"):
            self.owner.delete_resource_pool(key=f"pool:{pool_id}")
            self.refresh()
