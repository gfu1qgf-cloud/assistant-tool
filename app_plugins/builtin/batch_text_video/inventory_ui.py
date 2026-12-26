"""RPG Inventory Bag ("装备背包") for batch_text_video Loadout Board.

Projects all built-in pools (背景池、默认图片池、文案池、默认音乐池), shared music
pools, and custom resource pools as draggable / right-clickable RPG inventory items.
Double-clicking (or right-click -> 打开) opens any pool in-place so every individual
asset inside can be dragged or right-clicked onto equipment sockets.

Pure UI projection over ``owner.state`` — zero storage schema changes.
"""
import json
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .layers import IMAGE_SUFFIXES
from .engine import AUDIO_SUFFIXES, VIDEO_SUFFIXES

RPG_EQUIP_MIME = "application/x-btv-rpg-equip"

ACCENT_HEX = {
    "sky": "#38BDF8",
    "amber": "#F59E0B",
    "emerald": "#34D399",
    "violet": "#A78BFA",
    "cyan": "#69F7D7",
    "rose": "#FB7185",
    "gold": "#FBBF24",
}

_THUMB_CACHE = {}


def _cached_pixmap(path):
    if not path:
        return None
    cached = _THUMB_CACHE.get(path)
    if cached is not None:
        return cached
    p = Path(path)
    if not p.is_file() or p.suffix.casefold() not in IMAGE_SUFFIXES:
        return None
    pm = QtGui.QPixmap(str(p))
    if pm.isNull():
        return None
    scaled = pm.scaled(96, 96, QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                       QtCore.Qt.TransformationMode.SmoothTransformation)
    if len(_THUMB_CACHE) > 256:
        _THUMB_CACHE.clear()
    _THUMB_CACHE[path] = scaled
    return scaled


def _item_path(entry):
    if isinstance(entry, dict):
        return str(entry.get("path") or "")
    return str(entry or "")


def _first_thumb(items):
    for entry in items or ():
        path = _item_path(entry)
        if path and Path(path).suffix.casefold() in IMAGE_SUFFIXES and Path(path).is_file():
            return path
    return ""


def _normalize_media_items(entries, *, pool_key, pool_id, item_kind, accent):
    result = []
    for idx, entry in enumerate(entries or ()):
        if isinstance(entry, dict):
            path = str(entry.get("path") or "")
            item_id = str(entry.get("id") or f"{pool_key}:{idx}")
            name = str(entry.get("name") or (Path(path).name if path else f"素材#{idx + 1}"))
        else:
            path = str(entry or "")
            item_id = f"{pool_key}:{idx}"
            name = Path(path).name if path else f"素材#{idx + 1}"
        suffix = Path(path).suffix.casefold() if path else ""
        ext = suffix.lstrip(".").upper()[:4]
        thumb = path if suffix in IMAGE_SUFFIXES and Path(path).is_file() else ""
        result.append({
            "entry_type": "asset",
            "id": item_id,
            "name": name,
            "path": path,
            "kind": item_kind,
            "accent": accent,
            "badge": ext or item_kind[:2].upper(),
            "thumb": thumb,
            "pool_key": pool_key,
            "pool_id": pool_id,
        })
    return result


def _normalize_copy_items(entries):
    result = []
    for idx, entry in enumerate(entries or ()):
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        body = str(entry.get("body") or "").strip()
        label = title or (body[:14] if body else f"文案#{idx + 1}")
        has_voice = bool(str(entry.get("voice_path") or "").strip())
        result.append({
            "entry_type": "asset",
            "id": str(entry.get("id") or f"copy:{idx}"),
            "name": label,
            "path": str(entry.get("voice_path") or ""),
            "kind": "copy",
            "accent": "amber",
            "badge": "含音" if has_voice else "文案",
            "thumb": "",
            "pool_key": "builtin:copy",
            "pool_id": "builtin:copy",
            "copy_title": title,
            "copy_body": body,
        })
    return result


def list_inventory_pools(state, layers=None):
    """Pure read-only projection of all project pools as RPG Inventory packs."""
    settings = state.get("settings") or {}
    all_layers = layers if layers is not None else settings.get("layers", [])
    bg_pool_id = str(settings.get("background_pool_id") or "")
    music_pool_id = str(settings.get("music_pool_id") or "")
    music_enabled = bool(settings.get("music_enabled", True))
    voice_pool_id = str(settings.get("voice_pool_id") or "")
    use_voice = bool(settings.get("use_voice"))
    voice_mode = str(settings.get("voice_pool_mode") or "task")

    bound_image_pools = {
        str(l.get("pool_id") or "")
        for l in (all_layers or ())
        if isinstance(l, dict) and l.get("kind") == "image" and l.get("source") == "pool" and l.get("enabled", True)
    }

    pools = []

    # 1. Built-in Background Pool
    bg_entries = state.get("backgrounds", [])
    pools.append({
        "entry_type": "pool",
        "pool_key": "builtin:background",
        "pool_id": "builtin:background",
        "name": "背景池",
        "kind": "background",
        "category": "visual",
        "accent": "sky",
        "count": len(bg_entries),
        "badge": f"×{len(bg_entries)}",
        "equipped": bg_pool_id in ("", "builtin:background") and len(bg_entries) > 0,
        "thumb": _first_thumb(bg_entries),
        "items": _normalize_media_items(bg_entries, pool_key="builtin:background", pool_id="builtin:background",
                                        item_kind="visual", accent="sky"),
    })

    # 2. Built-in Image Pool
    img_entries = state.get("image_pool", [])
    pools.append({
        "entry_type": "pool",
        "pool_key": "builtin:image",
        "pool_id": "",
        "name": "默认图片池",
        "kind": "image",
        "category": "visual",
        "accent": "cyan",
        "count": len(img_entries),
        "badge": f"×{len(img_entries)}",
        "equipped": "" in bound_image_pools,
        "thumb": _first_thumb(img_entries),
        "items": _normalize_media_items(img_entries, pool_key="builtin:image", pool_id="",
                                        item_kind="visual", accent="cyan"),
    })

    # 3. Built-in Copy Pool
    copy_entries = state.get("copy_pool", [])
    pools.append({
        "entry_type": "pool",
        "pool_key": "builtin:copy",
        "pool_id": "builtin:copy",
        "name": "文案池",
        "kind": "copy",
        "category": "copy",
        "accent": "amber",
        "count": len(copy_entries),
        "badge": f"×{len(copy_entries)}",
        "equipped": len(copy_entries) > 0,
        "thumb": "",
        "items": _normalize_copy_items(copy_entries),
    })

    # 4. Built-in Music Pool
    music_entries = state.get("music", [])
    pools.append({
        "entry_type": "pool",
        "pool_key": "builtin:music",
        "pool_id": "",
        "name": "默认音乐池",
        "kind": "music",
        "category": "audio",
        "accent": "violet",
        "count": len(music_entries),
        "badge": f"×{len(music_entries)}",
        "equipped": music_enabled and music_pool_id == "" and len(music_entries) > 0,
        "thumb": "",
        "items": _normalize_media_items(music_entries, pool_key="builtin:music", pool_id="",
                                        item_kind="music", accent="violet"),
    })

    # 5. Shared Music Pools
    for sp in state.get("shared_music_pools", []):
        if not isinstance(sp, dict):
            continue
        sp_id = str(sp.get("id") or "")
        sp_items = sp.get("items", [])
        pools.append({
            "entry_type": "pool",
            "pool_key": f"shared_music:{sp_id}",
            "pool_id": sp_id,
            "name": str(sp.get("name") or "共享音乐池"),
            "kind": "music",
            "category": "audio",
            "accent": "violet",
            "count": len(sp_items),
            "badge": f"共×{len(sp_items)}",
            "equipped": music_enabled and music_pool_id == sp_id,
            "thumb": "",
            "items": _normalize_media_items(sp_items, pool_key=f"shared_music:{sp_id}", pool_id=sp_id,
                                            item_kind="music", accent="violet"),
        })

    # 6. Custom Resource Pools
    kind_meta = {
        "image": ("visual", "cyan", "visual"),
        "video": ("visual", "sky", "visual"),
        "visual": ("visual", "cyan", "visual"),
        "music": ("audio", "violet", "music"),
        "voice": ("audio", "emerald", "voice"),
        "text": ("copy", "amber", "text"),
        "subtitle": ("copy", "gold", "subtitle"),
    }
    for rp in state.get("resource_pools", []):
        if not isinstance(rp, dict):
            continue
        rp_id = str(rp.get("id") or "")
        rp_kind = str(rp.get("kind") or "image")
        cat, accent, item_kind = kind_meta.get(rp_kind, ("visual", "cyan", "visual"))
        rp_items = rp.get("items", [])
        is_eq = (
            (rp_kind in {"image", "video", "visual"} and (bg_pool_id == rp_id or rp_id in bound_image_pools))
            or (rp_kind == "music" and music_enabled and music_pool_id == rp_id)
            or (rp_kind == "voice" and use_voice and voice_mode == "pool" and voice_pool_id == rp_id)
        )
        pools.append({
            "entry_type": "pool",
            "pool_key": f"custom:{rp_id}",
            "pool_id": rp_id,
            "name": str(rp.get("name") or "自定义池"),
            "kind": rp_kind,
            "category": cat,
            "accent": accent,
            "count": len(rp_items),
            "badge": f"×{len(rp_items)}",
            "equipped": is_eq,
            "thumb": _first_thumb(rp_items) if cat == "visual" else "",
            "items": _normalize_media_items(rp_items, pool_key=f"custom:{rp_id}", pool_id=rp_id,
                                            item_kind=item_kind, accent=accent),
        })

    return pools


def _bevel_rect(rect, cut=6):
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


def _draw_bag_glyph(painter, kind, rect, color, is_pool=False):
    painter.save()
    c = QtGui.QColor(color)
    pen = QtGui.QPen(c, 1.8, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    fill = QtGui.QColor(c)
    fill.setAlpha(42)
    painter.setBrush(fill)

    cx, cy = rect.center().x(), rect.center().y()
    s = min(rect.width(), rect.height()) * 0.30

    if is_pool:
        # Subtle RPG pouch / chest outline behind the kind glyph
        chest = QtCore.QRectF(cx - s * 1.15, cy - s * 0.78, s * 2.3, s * 1.62)
        painter.drawRoundedRect(chest, 4, 4)
        painter.drawLine(QtCore.QPointF(chest.left(), cy - s * 0.15), QtCore.QPointF(chest.right(), cy - s * 0.15))
        clasp = QtCore.QRectF(cx - s * 0.24, cy - s * 0.36, s * 0.48, s * 0.44)
        painter.setBrush(c)
        painter.drawRoundedRect(clasp, 1.5, 1.5)
    elif kind in {"visual", "image", "video", "background"}:
        frame = QtCore.QRectF(cx - s * 1.05, cy - s * 0.8, s * 2.1, s * 1.6)
        painter.drawRoundedRect(frame, 3, 3)
        tri = QtGui.QPolygonF([
            QtCore.QPointF(cx - s * 0.32, cy - s * 0.36),
            QtCore.QPointF(cx + s * 0.46, cy),
            QtCore.QPointF(cx - s * 0.32, cy + s * 0.36),
        ])
        painter.drawPolygon(tri)
    elif kind == "music":
        painter.setBrush(c)
        painter.drawEllipse(QtCore.QPointF(cx - s * 0.35, cy + s * 0.5), s * 0.25, s * 0.2)
        painter.drawEllipse(QtCore.QPointF(cx + s * 0.42, cy + s * 0.32), s * 0.25, s * 0.2)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawLine(QtCore.QPointF(cx - s * 0.12, cy + s * 0.44), QtCore.QPointF(cx - s * 0.12, cy - s * 0.58))
        painter.drawLine(QtCore.QPointF(cx + s * 0.65, cy + s * 0.26), QtCore.QPointF(cx + s * 0.65, cy - s * 0.72))
        painter.drawLine(QtCore.QPointF(cx - s * 0.12, cy - s * 0.58), QtCore.QPointF(cx + s * 0.65, cy - s * 0.72))
    elif kind == "voice":
        mic = QtCore.QRectF(cx - s * 0.32, cy - s * 0.82, s * 0.64, s * 0.96)
        painter.drawRoundedRect(mic, s * 0.3, s * 0.3)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawLine(QtCore.QPointF(cx, cy + s * 0.42), QtCore.QPointF(cx, cy + s * 0.85))
        painter.drawLine(QtCore.QPointF(cx - s * 0.4, cy + s * 0.85), QtCore.QPointF(cx + s * 0.4, cy + s * 0.85))
    else:
        # Scroll / text / subtitle
        doc = QtCore.QRectF(cx - s * 0.72, cy - s * 0.86, s * 1.44, s * 1.72)
        painter.drawRoundedRect(doc, 3, 3)
        painter.drawLine(QtCore.QPointF(cx - s * 0.4, cy - s * 0.3), QtCore.QPointF(cx + s * 0.4, cy - s * 0.3))
        painter.drawLine(QtCore.QPointF(cx - s * 0.4, cy + s * 0.1), QtCore.QPointF(cx + s * 0.4, cy + s * 0.1))
        painter.drawLine(QtCore.QPointF(cx - s * 0.4, cy + s * 0.48), QtCore.QPointF(cx + s * 0.12, cy + s * 0.48))

    painter.restore()


class BagItemTile(QtWidgets.QWidget):
    """Draggable & right-clickable RPG inventory tile (either a Pool Pack or an individual Asset)."""

    opened = QtCore.pyqtSignal(dict)
    rightClicked = QtCore.pyqtSignal(dict)

    def __init__(self, payload, parent=None):
        super().__init__(parent)
        self.payload = payload
        self._hovered = False
        self._press_pos = None
        self.setFixedSize(64, 72)
        self.setMouseTracking(True)
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)

        is_pool = payload.get("entry_type") == "pool"
        name = payload.get("name", "素材")
        if is_pool:
            self.setToolTip(
                f"【装备池】{name}（{payload.get('count', 0)} 项）\n"
                "· 拖到上方槽位：整池装备\n"
                "· 双击打开：查看并单独装备池内素材\n"
                "· 右键：选择目标槽位装备或打开"
            )
        else:
            self.setToolTip(
                f"【素材】{name}\n"
                "· 拖到上方槽位：直接穿戴此素材\n"
                "· 双击或右键：快捷装备到对应槽位"
            )

    def _tile_rect(self):
        return QtCore.QRectF(6, 3, 52, 52)

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

        rect = self._tile_rect()
        accent_hex = ACCENT_HEX.get(self.payload.get("accent", "cyan"), "#69F7D7")
        bright = QtGui.QColor(accent_hex)
        is_pool = self.payload.get("entry_type") == "pool"
        equipped = bool(self.payload.get("equipped"))
        empty_pool = is_pool and int(self.payload.get("count", 0)) == 0

        if equipped or self._hovered:
            glow = QtGui.QRadialGradient(rect.center(), rect.width() * 0.72)
            glow.setColorAt(0.0, QtGui.QColor(bright.red(), bright.green(), bright.blue(), 110 if self._hovered else 70))
            glow.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(rect.adjusted(-5, -4, 5, 4))

        path = _bevel_rect(rect, cut=7)
        bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
        if empty_pool:
            bg.setColorAt(0.0, QtGui.QColor("#0B111E"))
            bg.setColorAt(1.0, QtGui.QColor("#11192B"))
        else:
            bg.setColorAt(0.0, QtGui.QColor("#152540"))
            bg.setColorAt(1.0, QtGui.QColor("#0B1426"))
        p.fillPath(path, bg)

        inner = rect.adjusted(3, 3, -3, -3)
        pm = _cached_pixmap(self.payload.get("thumb", ""))
        if pm is not None:
            p.save()
            p.setClipPath(_bevel_rect(inner, cut=5))
            sx = max(0, (pm.width() - inner.width()) / 2)
            sy = max(0, (pm.height() - inner.height()) / 2)
            p.drawPixmap(inner, pm, QtCore.QRectF(sx, sy, min(pm.width(), inner.width()), min(pm.height(), inner.height())))
            p.restore()
        else:
            _draw_bag_glyph(p, self.payload.get("kind", "visual"), inner,
                            QtGui.QColor("#475569") if empty_pool else bright, is_pool=is_pool)

        # Border
        if empty_pool:
            pen = QtGui.QPen(QtGui.QColor("#334155"), 1.2, QtCore.Qt.PenStyle.DashLine)
        else:
            pen = QtGui.QPen(bright if (equipped or self._hovered) else QtGui.QColor(bright.red(), bright.green(), bright.blue(), 165),
                             2.0 if (equipped or self._hovered) else 1.3)
        p.setPen(pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        # Top-left "已装" indicator or Pool chest dot
        if equipped:
            tag = QtCore.QRectF(rect.left() + 2, rect.top() + 2, 22, 12)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor("#10B981"))
            p.drawRoundedRect(tag, 3, 3)
            f = p.font()
            f.setPointSize(6)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QtGui.QColor("#062016"))
            p.drawText(tag, QtCore.Qt.AlignmentFlag.AlignCenter, "已装")
        elif is_pool:
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(bright.red(), bright.green(), bright.blue(), 200))
            p.drawEllipse(QtCore.QPointF(rect.left() + 8, rect.top() + 8), 2.8, 2.8)

        # Bottom-right count / extension badge
        badge = str(self.payload.get("badge") or "")
        if badge:
            f = p.font()
            f.setPointSize(6)
            f.setBold(True)
            p.setFont(f)
            fm = QtGui.QFontMetrics(f)
            bw = max(18, fm.horizontalAdvance(badge) + 7)
            brect = QtCore.QRectF(rect.right() - bw - 1, rect.bottom() - 13, bw, 12)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(7, 12, 22, 225))
            p.drawRoundedRect(brect, 3, 3)
            p.setPen(QtGui.QColor("#E2F1FF"))
            p.drawText(brect, QtCore.Qt.AlignmentFlag.AlignCenter, badge)

        # Caption below tile
        cap_rect = QtCore.QRectF(0, rect.bottom() + 2, self.width(), 15)
        f2 = p.font()
        f2.setPointSize(7)
        f2.setBold(equipped)
        p.setFont(f2)
        p.setPen(QtGui.QColor("#E2F1FF") if not empty_pool else QtGui.QColor("#64748B"))
        text = QtGui.QFontMetrics(f2).elidedText(str(self.payload.get("name") or ""), QtCore.Qt.TextElideMode.ElideMiddle, self.width() - 2)
        p.drawText(cap_rect, QtCore.Qt.AlignmentFlag.AlignCenter, text)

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
            self._press_pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            event.accept()
            return
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            self.rightClicked.emit(self.payload)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not (event.buttons() & QtCore.Qt.MouseButton.LeftButton) or self._press_pos is None:
            return
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        if (pos - self._press_pos).manhattanLength() < QtWidgets.QApplication.startDragDistance():
            return
        self._press_pos = None
        drag = QtGui.QDrag(self)
        mime = QtCore.QMimeData()
        # Strip nested items list from drag payload to keep MIME compact
        slim = {k: v for k, v in self.payload.items() if k != "items"}
        mime.setData(RPG_EQUIP_MIME, json.dumps(slim, ensure_ascii=False).encode("utf-8"))
        drag.setMimeData(mime)
        pm = self.grab()
        drag.setPixmap(pm)
        drag.setHotSpot(QtCore.QPoint(pm.width() // 2, pm.height() // 2))
        drag.exec(QtCore.Qt.DropAction.CopyAction)

    def mouseDoubleClickEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.opened.emit(self.payload)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class InventoryBagWidget(QtWidgets.QFrame):
    """RPG Inventory Bag panel showing Pools as openable chests & inner items as gear."""

    equipRequested = QtCore.pyqtSignal(dict, str)
    managePoolRequested = QtCore.pyqtSignal(dict)
    createPoolRequested = QtCore.pyqtSignal()
    addAssetsToPoolRequested = QtCore.pyqtSignal(dict)
    filesDroppedToPool = QtCore.pyqtSignal(dict, list)
    renamePoolRequested = QtCore.pyqtSignal(dict)
    deletePoolRequested = QtCore.pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._category = "all"
        self._open_pool_key = None
        self._pools = []
        self.setAcceptDrops(True)
        self.setObjectName("rpgInventoryBag")
        self.setStyleSheet(
            "QFrame#rpgInventoryBag { background: #09101E; border: 1px solid #223554; border-radius: 9px; }"
            "QLabel#bagTitle { color: #9DD9F3; font-size: 11px; font-weight: 700; background: transparent; }"
            "QLabel#bagHint { color: #64748B; font-size: 10px; background: transparent; }"
            "QPushButton[bagTab='true'] { background: #101B30; color: #94A3B8; border: 1px solid #223554;"
            " border-radius: 5px; padding: 2px 8px; font-size: 11px; }"
            "QPushButton[bagTab='true']:checked { background: #173454; color: #69F7D7; border-color: #38BDF8; font-weight: 700; }"
            "QPushButton#bagBackBtn, QPushButton#bagEquipAllBtn { background: #152642; color: #E2F1FF;"
            " border: 1px solid #38BDF8; border-radius: 5px; padding: 2px 9px; font-size: 11px; font-weight: 600; }"
            "QPushButton#bagNewPoolBtn, QPushButton#bagAddAssetBtn { background: #0F2E2A; color: #69F7D7;"
            " border: 1px solid #34D399; border-radius: 5px; padding: 2px 9px; font-size: 11px; font-weight: 700; }"
            "QPushButton#bagNewPoolBtn:hover, QPushButton#bagAddAssetBtn:hover { background: #14433C; }"
            "QScrollArea#bagScroll { background: transparent; border: none; }"
            "QScrollArea#bagScroll QScrollBar:vertical { background: #09101E; width: 7px; margin: 2px 0; }"
            "QScrollArea#bagScroll QScrollBar::handle:vertical { background: #263B59; border-radius: 3px; min-height: 22px; }"
            "QScrollArea#bagScroll QScrollBar::handle:vertical:hover { background: #38BDF8; }"
            "QScrollArea#bagScroll QScrollBar::add-line:vertical, QScrollArea#bagScroll QScrollBar::sub-line:vertical { height: 0; }"
        )

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(5)

        bar = QtWidgets.QHBoxLayout()
        bar.setSpacing(5)
        self.back_btn = QtWidgets.QPushButton("◀ 返回背包", self)
        self.back_btn.setObjectName("bagBackBtn")
        self.back_btn.setAutoDefault(False)
        self.back_btn.clicked.connect(self._close_pool)
        self.back_btn.hide()
        bar.addWidget(self.back_btn)

        self.title_label = QtWidgets.QLabel("🎒 装备背包", self)
        self.title_label.setObjectName("bagTitle")
        bar.addWidget(self.title_label)

        self.tab_buttons = {}
        self._tab_group = QtWidgets.QButtonGroup(self)
        self._tab_group.setExclusive(True)
        for key, text in (("all", "全部"), ("visual", "视觉"), ("audio", "音频"), ("copy", "文案")):
            btn = QtWidgets.QPushButton(text, self)
            btn.setProperty("bagTab", True)
            btn.setCheckable(True)
            btn.setAutoDefault(False)
            if key == "all":
                btn.setChecked(True)
            btn.clicked.connect(lambda _=False, k=key: self._set_category(k))
            self._tab_group.addButton(btn)
            self.tab_buttons[key] = btn
            bar.addWidget(btn)

        self.new_pool_btn = QtWidgets.QPushButton("＋ 新建装备池", self)
        self.new_pool_btn.setObjectName("bagNewPoolBtn")
        self.new_pool_btn.setAutoDefault(False)
        self.new_pool_btn.setToolTip("新建自定义装备池（图片/视频/GIF、音乐、人声、文案或字幕）")
        self.new_pool_btn.clicked.connect(self.createPoolRequested.emit)
        bar.addWidget(self.new_pool_btn)

        self.add_asset_btn = QtWidgets.QPushButton("＋ 添加素材", self)
        self.add_asset_btn.setObjectName("bagAddAssetBtn")
        self.add_asset_btn.setAutoDefault(False)
        self.add_asset_btn.setToolTip("向当前打开的装备池导入新素材文件")
        self.add_asset_btn.clicked.connect(self._add_assets_to_opened_pool)
        self.add_asset_btn.hide()
        bar.addWidget(self.add_asset_btn)

        self.equip_pool_btn = QtWidgets.QPushButton("⚔️ 整池装备", self)
        self.equip_pool_btn.setObjectName("bagEquipAllBtn")
        self.equip_pool_btn.setAutoDefault(False)
        self.equip_pool_btn.clicked.connect(self._equip_opened_pool)
        self.equip_pool_btn.hide()
        bar.addWidget(self.equip_pool_btn)

        bar.addStretch()
        self.hint_label = QtWidgets.QLabel("拖拽或右键穿戴 · 双击池子打开内部素材", self)
        self.hint_label.setObjectName("bagHint")
        bar.addWidget(self.hint_label)
        root.addLayout(bar)

        self.scroll = QtWidgets.QScrollArea(self)
        self.scroll.setObjectName("bagScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(86)
        self.scroll.setMaximumHeight(168)

        self.grid_host = QtWidgets.QWidget(self.scroll)
        self.grid_host.setStyleSheet("background: transparent;")
        self.grid_layout = QtWidgets.QGridLayout(self.grid_host)
        self.grid_layout.setContentsMargins(2, 2, 2, 2)
        self.grid_layout.setHorizontalSpacing(4)
        self.grid_layout.setVerticalSpacing(4)
        self.scroll.setWidget(self.grid_host)
        root.addWidget(self.scroll)

    def _set_category(self, cat):
        self._category = cat
        self._render_tiles()

    def _close_pool(self):
        self._open_pool_key = None
        self._render_tiles()

    def _open_pool(self, pool_key):
        self._open_pool_key = pool_key
        self._render_tiles()

    def _equip_opened_pool(self):
        pool = self._current_open_pool()
        if pool is not None:
            self.equipRequested.emit(pool, "auto")

    def _add_assets_to_opened_pool(self):
        pool = self._current_open_pool()
        if pool is not None:
            self.addAssetsToPoolRequested.emit(pool)

    def open_pool_by_key(self, pool_key):
        self._open_pool_key = pool_key
        self._render_tiles()

    def _current_open_pool(self):
        if not self._open_pool_key:
            return None
        return next((p for p in self._pools if p["pool_key"] == self._open_pool_key), None)

    def set_pools(self, pools):
        self._pools = list(pools or ())
        if self._open_pool_key and self._current_open_pool() is None:
            self._open_pool_key = None
        self._render_tiles()

    def dragEnterEvent(self, event):
        if self._current_open_pool() is not None and event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        pool = self._current_open_pool()
        if pool is not None and event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                self.filesDroppedToPool.emit(pool, paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._pools:
            self._render_tiles()

    def _columns(self):
        avail = max(240, self.scroll.viewport().width() - 8)
        return max(4, avail // 68)

    def _render_tiles(self):
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        open_pool = self._current_open_pool()
        in_pool = open_pool is not None
        self.back_btn.setVisible(in_pool)
        self.new_pool_btn.setVisible(not in_pool)
        self.add_asset_btn.setVisible(in_pool)
        self.equip_pool_btn.setVisible(in_pool and open_pool.get("kind") != "copy")
        for btn in self.tab_buttons.values():
            btn.setVisible(not in_pool)

        if in_pool:
            self.title_label.setText(f"📂 {open_pool['name']} · {open_pool['count']} 项")
            self.hint_label.setText("拖拽素材到上方槽位装备 · 也可把本地文件直接拖进此池")
            entries = open_pool.get("items", [])
        else:
            self.title_label.setText("🎒 装备背包")
            self.hint_label.setText("拖拽或右键整池穿戴 · 双击池子打开内部素材")
            entries = [p for p in self._pools if self._category == "all" or p.get("category") == self._category]

        if not entries:
            empty = QtWidgets.QLabel("这个池子还是空的：可点击上方「＋ 添加素材」或直接把本地文件拖到这里。", self.grid_host)
            empty.setStyleSheet("color: #64748B; font-size: 11px; padding: 14px;")
            self.grid_layout.addWidget(empty, 0, 0)
            return

        cols = self._columns()
        for idx, entry in enumerate(entries):
            tile = BagItemTile(entry, self.grid_host)
            if in_pool:
                tile.opened.connect(lambda p: self.equipRequested.emit(p, "auto"))
                tile.rightClicked.connect(self._open_asset_menu)
            else:
                tile.opened.connect(lambda p: self._open_pool(p["pool_key"]))
                tile.rightClicked.connect(self._open_pool_menu)
            self.grid_layout.addWidget(tile, idx // cols, idx % cols, QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop)
        self.grid_layout.setColumnStretch(cols, 1)

    def _open_pool_menu(self, pool):
        menu = QtWidgets.QMenu(self)
        menu.addAction(f"📂 打开「{pool['name']}」查看内部素材 ({pool['count']} 项)",
                       lambda: self._open_pool(pool["pool_key"]))
        menu.addAction("➕ 向此池添加素材…", lambda: self.addAssetsToPoolRequested.emit(pool))
        menu.addSeparator()
        kind = pool.get("kind", "")
        if kind in {"background", "image", "video", "visual"}:
            if kind != "image" or pool.get("pool_id"):
                menu.addAction("🎬 整池装备到【背景槽】（轮换）", lambda: self.equipRequested.emit(pool, "background"))
            if kind in {"image", "video", "visual"}:
                menu.addAction("✨ 整池装备到【饰品栏】（池轮换）", lambda: self.equipRequested.emit(pool, "accessory"))
        elif kind == "music":
            menu.addAction("🎵 整池装备到【音乐槽】", lambda: self.equipRequested.emit(pool, "music"))
        elif kind == "voice":
            menu.addAction("🎙 整池装备到【人声槽】（池轮换）", lambda: self.equipRequested.emit(pool, "voice"))
        elif kind == "subtitle":
            menu.addAction("✨ 装备为【字幕附魔】", lambda: self.equipRequested.emit(pool, "voice"))
        if str(pool.get("pool_key") or "").startswith("custom:"):
            menu.addSeparator()
            menu.addAction("✏️ 重命名此装备池…", lambda: self.renamePoolRequested.emit(pool))
            menu.addAction("🗑 删除此自定义装备池…", lambda: self.deletePoolRequested.emit(pool))
        menu.addSeparator()
        menu.addAction("去工坊管理此池 →", lambda: self.managePoolRequested.emit(pool))
        menu.exec(QtGui.QCursor.pos())

    def _open_asset_menu(self, asset):
        menu = QtWidgets.QMenu(self)
        kind = asset.get("kind", "")
        if kind in {"visual", "image", "video", "background"}:
            menu.addAction("🖼 装备为【固定视觉饰品】", lambda: self.equipRequested.emit(asset, "accessory"))
            menu.addAction("🎬 装备为【当前任务背景】", lambda: self.equipRequested.emit(asset, "background"))
        elif kind == "music":
            menu.addAction("🎵 装备为【当前背景音乐】", lambda: self.equipRequested.emit(asset, "music"))
        elif kind == "voice":
            menu.addAction("🎙 装备为【当前任务人声】", lambda: self.equipRequested.emit(asset, "voice"))
        elif kind == "copy":
            menu.addAction("📜 载入预览此条文案", lambda: self.equipRequested.emit(asset, "copy"))
        else:
            menu.addAction("⚔️ 快捷装备", lambda: self.equipRequested.emit(asset, "auto"))
        menu.exec(QtGui.QCursor.pos())
