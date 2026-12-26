"""Fullscreen translucent Galaxy Favorites overlay with 3 concentric orbits and 2 drifting shortcut galaxies."""
import math
import random
import time

from qt_compat import QtCore, QtGui, QtWidgets
from .galaxy_favorites import (
    ORBIT_COUNT,
    ORBIT_SPECS,
    default_target_name,
    get_running_app_ids,
    get_running_exe_names,
    get_target_icon_pixmap,
    is_target_running,
    launch_detached_ex,
    open_target_location,
    scan_chrome_profiles,
    scan_desktop_shortcuts,
    scan_taskbar_shortcuts,
    target_key,
)


_ORB_RADIUS = 24.0
_DRIFT_ORB_RADIUS = 19.0
_CORE_RADIUS = 38.0
_CAPTURE_BURST_SEC = 0.72
_OPEN_DURATION_SEC = 0.36
_CLOSE_DURATION_SEC = 0.24


def _ease_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


class GalaxyOverlay(QtWidgets.QWidget):
    """Translucent fullscreen galaxy workspace anchored to the floating ball."""

    closed = QtCore.Signal()

    def __init__(self, plugin, parent=None):
        flags = (
            QtCore.Qt.WindowType.Tool
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(parent, flags)
        self.plugin = plugin
        self.setWindowTitle("快捷工作台 · 银河收藏夹")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)

        self._backdrop_cache = None
        self._backdrop_size = QtCore.QSize()
        self._origin_local = QtCore.QPointF(0.0, 0.0)
        self._center = QtCore.QPointF(0.0, 0.0)
        self._orbit_radii = [130.0, 215.0, 300.0]
        self._left_panel = QtCore.QRectF()
        self._right_panel = QtCore.QRectF()
        self._chrome_panel = QtCore.QRectF()
        self._close_btn = QtCore.QRectF()
        self._refresh_btn = QtCore.QRectF()

        self._desktop_items = []
        self._taskbar_items = []
        self._chrome_items = []
        self._left_scroll = 0.0
        self._right_scroll = 0.0
        self._chrome_scroll = 0.0
        self._left_max_scroll = 0.0
        self._right_max_scroll = 0.0
        self._chrome_max_scroll = 0.0
        self._running_exes = frozenset()
        self._running_app_ids = frozenset()

        # Computed hit geometry (refreshed on layout/paint)
        self._fav_nodes = []     # list of dict(item, pos, rect, orbit_idx, slot_idx, running)
        self._slot_map = {}      # (orbit_idx, slot_idx) -> fav_node
        self._drift_nodes = []   # list of dict(item, pos, rect, panel, running, captured)

        # Interaction state
        self._hover_kind = None      # "fav" | "drift" | "core" | "close" | "refresh" | None
        self._hover_data = None
        self._press_pos = None
        self._press_kind = None
        self._press_data = None
        self._dragging = False
        self._drag_kind = None       # "drift" | "fav" | "external"
        self._drag_data = None
        self._drag_cursor = QtCore.QPointF()
        self._drag_target_orbit = None  # 0 | 1 | 2 | "remove" | None
        self._drag_target_slot = None   # (orbit_idx, slot_idx) | "remove" | None
        self._toast_text = ""
        self._toast_until = 0.0

        # Animation & VFX state
        self._anim_mode = "idle"     # "opening" | "open" | "closing" | "idle"
        self._anim_start = 0.0
        self._opened_at = 0.0
        self._open_progress = 0.0
        self._phase = 0.0
        self._capture_bursts = []    # list of dict(pos, color, glow, start)

        self._tick_timer = QtCore.QTimer(self)
        self._tick_timer.setInterval(16)
        self._tick_timer.timeout.connect(self._on_tick)

        self._proc_timer = QtCore.QTimer(self)
        self._proc_timer.setInterval(1500)
        self._proc_timer.timeout.connect(self._refresh_running_processes)

        # Compact live search box inside the Chrome 分身 panel
        self._chrome_filter = ""
        self._chrome_search = QtWidgets.QLineEdit(self)
        self._chrome_search.setPlaceholderText("搜索 Chrome 分身…")
        self._chrome_search.setClearButtonEnabled(True)
        self._chrome_search.setStyleSheet(
            "QLineEdit {"
            "  background: rgba(8, 18, 36, 195);"
            "  color: #FEF3C7;"
            "  border: 1px solid rgba(245, 158, 11, 115);"
            "  border-radius: 8px;"
            "  padding: 2px 8px;"
            "  font-family: 'Microsoft YaHei UI', 'Microsoft YaHei';"
            "  font-size: 11px;"
            "}"
            "QLineEdit:focus {"
            "  border: 1px solid rgba(251, 191, 36, 220);"
            "}"
        )
        self._chrome_search.textChanged.connect(self._on_chrome_filter_changed)
        self._chrome_search.hide()

    def _on_chrome_filter_changed(self, text):
        self._chrome_filter = str(text or "").strip().casefold()
        self._chrome_scroll = 0.0
        self._rebuild_nodes()
        self.update()

    def _filtered_chrome_items(self):
        if not self._chrome_filter:
            return self._chrome_items
        q = self._chrome_filter
        return [
            it for it in self._chrome_items
            if q in (it.name or "").casefold() or q in (it.args or "").casefold()
        ]

    # ---- Lifecycle & Settings ----

    def _effects_enabled(self):
        return bool(self.plugin.settings.get("satellite_effects", True))

    def _effects_speed(self):
        try:
            return max(0.25, min(2.0, float(self.plugin.settings.get("satellite_effects_speed", 1.0))))
        except (TypeError, ValueError):
            return 1.0

    def open_from_anchor(self, anchor_global):
        """Open the fullscreen galaxy overlay expanding from the floating ball's anchor."""
        screen = (
            QtGui.QGuiApplication.screenAt(anchor_global)
            if anchor_global is not None
            else None
        ) or QtGui.QGuiApplication.primaryScreen()
        geo = screen.geometry() if screen else QtCore.QRect(0, 0, 1920, 1080)
        self.setGeometry(geo)
        if anchor_global is not None:
            self._origin_local = QtCore.QPointF(anchor_global.x() - geo.x(), anchor_global.y() - geo.y())
        else:
            self._origin_local = QtCore.QPointF(geo.width() * 0.5, geo.height() * 0.5)

        self._chrome_search.clear()
        self._chrome_filter = ""
        self._compute_layout()
        self._ensure_backdrop()
        self._refresh_drifting_galaxies()
        self._refresh_running_processes()
        self._rebuild_nodes()

        self._hover_kind = None
        self._hover_data = None
        self._press_pos = None
        self._press_kind = None
        self._press_data = None
        self._dragging = False
        self._drag_kind = None
        self._drag_data = None
        self._set_drag_target(None)
        self._capture_bursts.clear()
        self._toast_text = ""
        self._toast_until = 0.0

        now = time.monotonic()
        self._opened_at = now
        if self._effects_enabled():
            self._anim_mode = "opening"
            self._anim_start = now
            self._open_progress = 0.0
        else:
            self._anim_mode = "open"
            self._open_progress = 1.0

        self._chrome_search.show()
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        if not self._tick_timer.isActive():
            self._tick_timer.start()
        if not self._proc_timer.isActive():
            self._proc_timer.start()
        self.update()

    def close_galaxy(self):
        """Smoothly collapse the galaxy back into the floating ball."""
        if not self.isVisible() or self._anim_mode == "closing":
            return
        self._chrome_search.hide()
        self._dragging = False
        self._drag_kind = None
        self._drag_data = None
        self._set_drag_target(None)
        if self._effects_enabled():
            self._anim_mode = "closing"
            self._anim_start = time.monotonic()
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        else:
            self._finish_close()

    def _finish_close(self):
        self._anim_mode = "idle"
        self._open_progress = 0.0
        self._tick_timer.stop()
        self._proc_timer.stop()
        self._chrome_search.hide()
        self.hide()
        self.closed.emit()

    def refresh_favorites(self):
        """Called when the favorites store changes (locally or via IPC)."""
        if self.isVisible():
            self._rebuild_nodes()
            self.update()

    def show_toast(self, text, duration=2.2):
        self._toast_text = str(text or "")
        self._toast_until = time.monotonic() + duration
        self.update()

    def _refresh_drifting_galaxies(self):
        self._desktop_items = scan_desktop_shortcuts(limit=120)
        self._taskbar_items = scan_taskbar_shortcuts(limit=120)
        self._chrome_items = scan_chrome_profiles(limit=None)
        self._left_scroll = 0.0
        self._right_scroll = 0.0
        self._chrome_scroll = 0.0

    def _refresh_running_processes(self):
        self._running_exes = get_running_exe_names()
        self._running_app_ids = get_running_app_ids()
        if self.isVisible():
            self._rebuild_nodes()
            self.update()

    # ---- Layout & Cached Backdrop ----

    def _compute_layout(self):
        w = float(self.width())
        h = float(self.height())
        margin_x = max(22.0, w * 0.022)
        margin_top = max(68.0, h * 0.085)
        margin_bottom = max(72.0, h * 0.095)
        panel_w = max(206.0, min(268.0, w * 0.165))
        panel_h = max(260.0, h - margin_top - margin_bottom)

        self._left_panel = QtCore.QRectF(margin_x, margin_top, panel_w, panel_h)
        right_x = w - margin_x - panel_w
        split_gap = 14.0
        taskbar_h = max(140.0, (panel_h - split_gap) * 0.44)
        chrome_h = max(160.0, panel_h - split_gap - taskbar_h)
        self._right_panel = QtCore.QRectF(right_x, margin_top, panel_w, taskbar_h)
        self._chrome_panel = QtCore.QRectF(right_x, margin_top + taskbar_h + split_gap, panel_w, chrome_h)
        self._chrome_search.setGeometry(
            int(self._chrome_panel.left() + 12),
            int(self._chrome_panel.top() + 56),
            int(max(80.0, self._chrome_panel.width() - 24)),
            24,
        )
        self._center = QtCore.QPointF(w * 0.5, h * 0.5)

        avail_w = max(360.0, (self._right_panel.left() - self._left_panel.right()) - 52.0)
        avail_h = max(360.0, h - margin_top - margin_bottom - 20.0)
        max_r = min(avail_w * 0.48, avail_h * 0.48)
        self._orbit_radii = [
            max(92.0, max_r * 0.41),
            max(162.0, max_r * 0.70),
            max(232.0, max_r * 0.99),
        ]
        self._close_btn = QtCore.QRectF(w - margin_x - 86.0, 20.0, 86.0, 32.0)
        self._refresh_btn = QtCore.QRectF(self._close_btn.left() - 96.0, 20.0, 86.0, 32.0)

    def _ensure_backdrop(self):
        size = self.size()
        if self._backdrop_cache is not None and self._backdrop_size == size:
            return
        if size.width() <= 0 or size.height() <= 0:
            return
        pm = QtGui.QPixmap(size)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = float(size.width()), float(size.height())
        cx, cy = w * 0.5, h * 0.5
        diag = math.hypot(w, h) * 0.55

        # Translucent deep-space veil (desktop stays softly visible underneath)
        veil = QtGui.QRadialGradient(QtCore.QPointF(cx, cy), diag)
        veil.setColorAt(0.0, QtGui.QColor(6, 13, 30, 218))
        veil.setColorAt(0.52, QtGui.QColor(8, 17, 36, 198))
        veil.setColorAt(1.0, QtGui.QColor(5, 10, 24, 174))
        p.fillRect(self.rect(), veil)

        # Diagonal Milky Way nebula dust clouds
        nebula_clouds = (
            (cx - w * 0.16, cy - h * 0.14, diag * 0.42, QtGui.QColor(56, 189, 248, 30)),
            (cx + w * 0.17, cy + h * 0.12, diag * 0.44, QtGui.QColor(139, 92, 246, 30)),
            (cx + w * 0.04, cy - h * 0.22, diag * 0.34, QtGui.QColor(105, 247, 215, 20)),
            (cx - w * 0.10, cy + h * 0.24, diag * 0.36, QtGui.QColor(245, 158, 11, 18)),
        )
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        for nx, ny, nr, col in nebula_clouds:
            grad = QtGui.QRadialGradient(QtCore.QPointF(nx, ny), nr)
            grad.setColorAt(0.0, col)
            grad.setColorAt(0.55, QtGui.QColor(col.red(), col.green(), col.blue(), col.alpha() // 3))
            grad.setColorAt(1.0, QtGui.QColor(col.red(), col.green(), col.blue(), 0))
            p.setBrush(grad)
            p.drawEllipse(QtCore.QPointF(nx, ny), nr, nr)

        # Crisp deterministic background starfield
        rng = random.Random(20261226)
        star_colors = (
            QtGui.QColor(224, 242, 254),
            QtGui.QColor(186, 230, 253),
            QtGui.QColor(221, 214, 254),
            QtGui.QColor(254, 243, 199),
            QtGui.QColor(255, 255, 255),
        )
        for _ in range(160):
            sx = rng.uniform(12.0, w - 12.0)
            sy = rng.uniform(12.0, h - 12.0)
            sr = rng.uniform(0.6, 1.85)
            col = QtGui.QColor(rng.choice(star_colors))
            col.setAlpha(rng.randint(55, 210))
            p.setBrush(col)
            p.drawEllipse(QtCore.QPointF(sx, sy), sr, sr)
            if sr > 1.55:
                halo = QtGui.QColor(col)
                halo.setAlpha(45)
                p.setBrush(halo)
                p.drawEllipse(QtCore.QPointF(sx, sy), sr * 2.6, sr * 2.6)

        p.end()
        self._backdrop_cache = pm
        self._backdrop_size = QtCore.QSize(size)

    def _current_core_center(self):
        t = _ease_out_cubic(self._open_progress)
        return QtCore.QPointF(
            self._origin_local.x() + (self._center.x() - self._origin_local.x()) * t,
            self._origin_local.y() + (self._center.y() - self._origin_local.y()) * t,
        )

    def _slot_pos(self, orbit_idx, slot_idx):
        """Return (QPointF, angle_rad) for a fixed clock-like slot on the given orbit."""
        cap = max(1, int(ORBIT_SPECS[orbit_idx]["capacity"]))
        angle = -math.pi * 0.5 + (math.tau * (slot_idx % cap) / cap)
        radius = self._orbit_radii[orbit_idx]
        px = self._center.x() + math.cos(angle) * radius
        py = self._center.y() + math.sin(angle) * radius
        return QtCore.QPointF(px, py), angle

    def _set_drag_target(self, target):
        self._drag_target_slot = target
        if isinstance(target, tuple):
            self._drag_target_orbit = target[0]
        else:
            self._drag_target_orbit = target

    def _rebuild_nodes(self):
        store = self.plugin.favorites_store()
        fav_nodes = []
        slot_map = {}
        for orbit_idx in range(ORBIT_COUNT):
            cap = int(ORBIT_SPECS[orbit_idx]["capacity"])
            items = store.items_in_orbit(orbit_idx)
            for item in items:
                slot_idx = item.slot if isinstance(item.slot, int) and 0 <= item.slot < cap else 0
                pos, angle = self._slot_pos(orbit_idx, slot_idx)
                rect = QtCore.QRectF(pos.x() - _ORB_RADIUS - 6, pos.y() - _ORB_RADIUS - 6,
                                     (_ORB_RADIUS + 6) * 2, (_ORB_RADIUS + 6) * 2 + 18)
                node = {
                    "item": item,
                    "pos": pos,
                    "rect": rect,
                    "orbit_idx": orbit_idx,
                    "slot_idx": slot_idx,
                    "angle": angle,
                    "running": is_target_running(
                        item.target, self._running_exes, item.exec_name,
                        app_id=item.app_id, running_app_ids=self._running_app_ids,
                    ),
                }
                fav_nodes.append(node)
                slot_map[(orbit_idx, slot_idx)] = node
        self._fav_nodes = fav_nodes
        self._slot_map = slot_map

        # Drifting galaxy nodes (2-column scrollable grid inside left & right panels)
        drift_nodes = []
        for panel_name, panel_rect, items, scroll_attr, max_attr in (
            ("desktop", self._left_panel, self._desktop_items, "_left_scroll", "_left_max_scroll"),
            ("taskbar", self._right_panel, self._taskbar_items, "_right_scroll", "_right_max_scroll"),
            ("chrome", self._chrome_panel, self._filtered_chrome_items(), "_chrome_scroll", "_chrome_max_scroll"),
        ):
            header_h = 86.0 if panel_name == "chrome" else 54.0
            content = panel_rect.adjusted(10.0, header_h, -10.0, -12.0)
            cols = 2
            cell_w = content.width() / cols
            cell_h = 74.0
            rows = max(1, (len(items) + cols - 1) // cols)
            total_h = rows * cell_h
            max_scroll = max(0.0, total_h - content.height())
            setattr(self, max_attr, max_scroll)
            scroll = max(0.0, min(max_scroll, getattr(self, scroll_attr)))
            setattr(self, scroll_attr, scroll)
            for idx, item in enumerate(items):
                r = idx // cols
                c = idx % cols
                cx = content.left() + cell_w * (c + 0.5)
                cy = content.top() + r * cell_h + 28.0 - scroll
                rect = QtCore.QRectF(content.left() + c * cell_w + 4.0,
                                     content.top() + r * cell_h + 2.0 - scroll,
                                     cell_w - 8.0, cell_h - 4.0)
                drift_nodes.append({
                    "item": item,
                    "pos": QtCore.QPointF(cx, cy),
                    "rect": rect,
                    "panel": panel_name,
                    "content_clip": content,
                    "running": is_target_running(
                        item.target, self._running_exes, item.exec_name,
                        app_id=item.app_id, running_app_ids=self._running_app_ids,
                    ),
                    "captured": store.has_target(item.target, item.args),
                })
        self._drift_nodes = drift_nodes

    # ---- Tick & Animation ----

    def _on_tick(self):
        now = time.monotonic()
        speed = self._effects_speed()
        self._phase += 0.018 * speed
        if self._anim_mode == "opening":
            dur = _OPEN_DURATION_SEC / speed
            self._open_progress = min(1.0, (now - self._anim_start) / max(0.05, dur))
            if self._open_progress >= 1.0:
                self._anim_mode = "open"
        elif self._anim_mode == "closing":
            dur = _CLOSE_DURATION_SEC / speed
            self._open_progress = max(0.0, 1.0 - (now - self._anim_start) / max(0.05, dur))
            if self._open_progress <= 0.0:
                self._finish_close()
                return
        # Prune finished capture bursts
        burst_dur = _CAPTURE_BURST_SEC / speed
        if self._capture_bursts:
            self._capture_bursts = [b for b in self._capture_bursts if (now - b["start"]) < burst_dur]
        self.update()

    # ---- Hit Testing ----

    def _hit_test(self, pt):
        prog = _ease_out_cubic(self._open_progress)
        if prog <= 0.001 or self._anim_mode == "closing":
            return None, None
        if self._close_btn.contains(pt):
            return "close", None
        if self._refresh_btn.contains(pt):
            return "refresh", None
        # Check the side panels first: they are painted in front of the orbits.
        slide = (1.0 - prog) * 70.0
        for panel, rect, offset in (
            ("desktop", self._left_panel, -slide),
            ("taskbar", self._right_panel, slide),
            ("chrome", self._chrome_panel, slide),
        ):
            panel_pt = pt - QtCore.QPointF(offset, 0.0)
            if rect.contains(panel_pt):
                for node in self._drift_nodes:
                    if (node["panel"] == panel and node["content_clip"].contains(panel_pt)
                            and node["rect"].contains(panel_pt)):
                        return "drift", node
                return None, None
        core = self._current_core_center()
        if math.hypot(pt.x() - core.x(), pt.y() - core.y()) <= _CORE_RADIUS + 6:
            return "core", None
        orbit_pt = self._center + (pt - core) / (0.20 + 0.80 * prog)
        circles, labels = [], []
        for node in self._fav_nodes:
            delta = orbit_pt - node["pos"]
            distance = math.hypot(delta.x(), delta.y())
            if distance <= _ORB_RADIUS + 8:
                circles.append((distance, node))
            elif node["rect"].contains(orbit_pt):
                labels.append((distance, node))
        if circles or labels:
            return "fav", min(circles or labels, key=lambda hit: hit[0])[1]
        return None, None

    @staticmethod
    def _node_key(kind, node):
        if node is None:
            return None
        item = node["item"]
        if kind == "fav":
            return item.id
        return node["panel"], target_key(item.target, item.args)

    def _slot_for_point(self, pt, *, allow_remove=False, prefer_empty=False, exclude_item_id=None):
        """Return (orbit_idx, slot_idx) for the nearest fixed slot, 'remove', or None."""
        if self._left_panel.contains(pt) or self._right_panel.contains(pt) or self._chrome_panel.contains(pt):
            return "remove" if allow_remove else None
        dist = math.hypot(pt.x() - self._center.x(), pt.y() - self._center.y())
        outer_limit = self._orbit_radii[-1] + 58.0
        if dist > outer_limit:
            return "remove" if allow_remove else None

        # Find nearest slot across all 3 orbits (weighted cleanly by Euclidean distance to slot center)
        best_slot = None
        best_dist = float("inf")
        best_empty_slot = None
        best_empty_dist = float("inf")

        for orbit_idx in range(ORBIT_COUNT):
            cap = int(ORBIT_SPECS[orbit_idx]["capacity"])
            for slot_idx in range(cap):
                spos, _ = self._slot_pos(orbit_idx, slot_idx)
                d = math.hypot(pt.x() - spos.x(), pt.y() - spos.y())
                if d < best_dist:
                    best_dist = d
                    best_slot = (orbit_idx, slot_idx)
                if prefer_empty:
                    occ = self._slot_map.get((orbit_idx, slot_idx))
                    is_free = (occ is None) or (exclude_item_id and occ["item"].id == exclude_item_id)
                    if is_free and d < best_empty_dist:
                        best_empty_dist = d
                        best_empty_slot = (orbit_idx, slot_idx)

        if prefer_empty:
            return best_empty_slot
        return best_slot

    def _orbit_for_point(self, pt, *, allow_remove=False):
        res = self._slot_for_point(pt, allow_remove=allow_remove, prefer_empty=False)
        return res[0] if isinstance(res, tuple) else res

    def _spawn_capture_burst(self, pos, orbit_idx):
        if not self._effects_enabled():
            return
        spec = ORBIT_SPECS[max(0, min(ORBIT_COUNT - 1, orbit_idx))]
        self._capture_bursts.append({
            "pos": QtCore.QPointF(pos),
            "color": spec["color"],
            "glow": spec["glow"],
            "start": time.monotonic(),
        })

    # ---- Mouse, Wheel, Keyboard & External Drop Events ----

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key.Key_Escape:
            if self._chrome_filter:
                self._chrome_search.clear()
                self.setFocus()
            else:
                self.close_galaxy()
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        pt = event.position()
        delta = -event.angleDelta().y() * 0.65
        if self._left_panel.contains(pt) and self._left_max_scroll > 0:
            self._left_scroll = max(0.0, min(self._left_max_scroll, self._left_scroll + delta))
            self._rebuild_nodes()
            self.update()
            event.accept()
            return
        if self._right_panel.contains(pt) and self._right_max_scroll > 0:
            self._right_scroll = max(0.0, min(self._right_max_scroll, self._right_scroll + delta))
            self._rebuild_nodes()
            self.update()
            event.accept()
            return
        if self._chrome_panel.contains(pt) and self._chrome_max_scroll > 0:
            self._chrome_scroll = max(0.0, min(self._chrome_max_scroll, self._chrome_scroll + delta))
            self._rebuild_nodes()
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            kind, _ = self._hit_test(event.position())
            if kind == "core":
                self.close_galaxy()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event):
        pt = event.position()
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            kind, data = self._hit_test(pt)
            self._press_pos = pt
            self._press_kind = kind
            self._press_data = data
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pt = event.position()
        if self._press_pos is not None and event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            if self._press_kind in ("drift", "fav"):
                if not self._dragging and math.hypot(pt.x() - self._press_pos.x(), pt.y() - self._press_pos.y()) >= 8.0:
                    self._dragging = True
                    self._drag_kind = self._press_kind
                    self._drag_data = self._press_data
                    self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
                if self._dragging:
                    self._drag_cursor = pt
                    is_fav = (self._drag_kind == "fav")
                    self._set_drag_target(self._slot_for_point(
                        pt,
                        allow_remove=is_fav,
                        prefer_empty=(not is_fav),
                    ))
                    self.update()
                    event.accept()
                    return
        kind, data = self._hit_test(pt)
        if kind != self._hover_kind or data is not self._hover_data:
            self._hover_kind = kind
            self._hover_data = data
            self.setCursor(
                QtCore.Qt.CursorShape.PointingHandCursor
                if kind is not None
                else QtCore.Qt.CursorShape.ArrowCursor
            )
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        pt = event.position()
        was_dragging = self._dragging
        drag_kind = self._drag_kind
        drag_data = self._drag_data
        target_slot = self._drag_target_slot
        press_kind = self._press_kind
        press_data = self._press_data
        had_press = self._press_pos is not None

        self._press_pos = None
        self._press_kind = None
        self._press_data = None
        self._dragging = False
        self._drag_kind = None
        self._drag_data = None
        self._set_drag_target(None)
        self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)

        if not had_press or self._anim_mode == "closing":
            event.accept()
            return

        if was_dragging and drag_data is not None:
            if drag_kind == "drift" and isinstance(target_slot, tuple):
                orbit_idx, slot_idx = target_slot
                item = drag_data["item"]
                ok = self.plugin.favorite_action(
                    "add", target=item.target, orbit=orbit_idx, slot=slot_idx, name=item.name,
                    args=item.args, icon_path=item.icon_path, app_id=item.app_id,
                )
                self._rebuild_nodes()
                tk = target_key(item.target, item.args)
                new_node = next(
                    (n for n in self._fav_nodes if target_key(n["item"].target, n["item"].args) == tk),
                    None,
                )
                if ok and new_node is not None:
                    self._spawn_capture_burst(new_node["pos"], new_node["orbit_idx"])
                    self.show_toast(
                        f"✦ 已放入「{item.name}」到 {ORBIT_SPECS[new_node['orbit_idx']]['short']} #{new_node['slot_idx'] + 1}"
                    )
                elif not ok:
                    self.show_toast("轨道槽位已满，请先移出其他星体")
            elif drag_kind == "fav":
                item = drag_data["item"]
                if isinstance(target_slot, tuple):
                    orbit_idx, slot_idx = target_slot
                    if orbit_idx != item.orbit or slot_idx != item.slot:
                        occupant_node = self._slot_map.get((orbit_idx, slot_idx))
                        occupant_name = occupant_node["item"].name if occupant_node is not None else ""
                        if self.plugin.favorite_action("move", item_id=item.id, orbit=orbit_idx, slot=slot_idx):
                            self._rebuild_nodes()
                            new_node = next((n for n in self._fav_nodes if n["item"].id == item.id), None)
                            burst_pos = new_node["pos"] if new_node is not None else pt
                            self._spawn_capture_burst(burst_pos, orbit_idx)
                            if occupant_name and occupant_node["item"].id != item.id:
                                self.show_toast(f"✦ 已将「{item.name}」与「{occupant_name}」互换位置")
                            else:
                                self.show_toast(f"✦ 已将「{item.name}」移至 {ORBIT_SPECS[orbit_idx]['short']} #{slot_idx + 1}")
                elif target_slot == "remove":
                    self.plugin.favorite_action("remove", item_id=item.id)
                    self._rebuild_nodes()
                    self.show_toast(f"已将「{item.name}」移出银河收藏")
            self.update()
            event.accept()
            return

        # Click handling
        hit_kind, hit_data = self._hit_test(pt)
        keep_open = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
        if hit_kind == "close" and press_kind == "close":
            self.close_galaxy()
        elif hit_kind == "refresh" and press_kind == "refresh":
            self._refresh_drifting_galaxies()
            self._refresh_running_processes()
            self.show_toast("已刷新桌面星云、任务栏星云与运行状态")
        elif (hit_kind == press_kind and hit_kind in ("fav", "drift") and hit_data is not None
              and self._node_key(hit_kind, hit_data) == self._node_key(press_kind, press_data)):
            self._launch_item(hit_data["item"], keep_open=keep_open)
        elif hit_kind is None and press_kind is None:
            if not self._left_panel.contains(pt) and not self._right_panel.contains(pt) and not self._chrome_panel.contains(pt):
                self.close_galaxy()
        event.accept()

    def contextMenuEvent(self, event):
        pt = QtCore.QPointF(event.pos())
        kind, data = self._hit_test(pt)
        menu = QtWidgets.QMenu(self)
        if kind == "fav" and data is not None:
            item = data["item"]
            menu.addAction(f"启动 / 打开「{item.name}」", lambda: self._launch_item(item))
            move_menu = menu.addMenu("移动到轨道")
            for spec in ORBIT_SPECS:
                idx = spec["index"]
                act = move_menu.addAction(spec["title"], lambda _c=False, i=idx, iid=item.id: self._move_fav(iid, i))
                act.setCheckable(True)
                act.setChecked(item.orbit == idx)
            menu.addAction("重命名…", lambda: self._rename_fav(item))
            if item.kind != "url":
                menu.addAction("打开所在文件夹", lambda: open_target_location(item.target))
            menu.addSeparator()
            menu.addAction("移出银河收藏", lambda: self._remove_fav(item))
            menu.exec(event.globalPos())
            return
        if kind == "drift" and data is not None:
            item = data["item"]
            menu.addAction(f"启动 / 打开「{item.name}」", lambda: self._launch_item(item))
            cap_menu = menu.addMenu("捕获到银河轨道")
            for spec in ORBIT_SPECS:
                idx = spec["index"]
                cap_menu.addAction(
                    spec["title"],
                    lambda _c=False, i=idx, it=item: self._capture_drift_to_orbit(it, i),
                )
            if item.kind != "url":
                menu.addAction("打开所在文件夹", lambda: open_target_location(item.target))
            menu.exec(event.globalPos())
            return
        menu.addAction("刷新桌面与任务栏星云", lambda: (self._refresh_drifting_galaxies(), self._refresh_running_processes()))
        menu.addAction("收起银河收藏夹", self.close_galaxy)
        menu.exec(event.globalPos())

    def _launch_item(self, item, *, keep_open=False):
        ok, error = launch_detached_ex(item.target, item.args)
        if not ok:
            self.show_toast(f"无法打开「{item.name}」：{error or '请检查目标是否可用'}", duration=6.0)
            return
        if keep_open:
            self.show_toast(f"已启动「{item.name}」")
            QtCore.QTimer.singleShot(800, self, self._refresh_running_processes)
        else:
            # Release the always-on-top overlay after the OS accepts the launch.
            self._finish_close()

    def _move_fav(self, item_id, orbit_idx):
        self.plugin.favorite_action("move", item_id=item_id, orbit=orbit_idx)
        self._rebuild_nodes()
        node = next((n for n in self._fav_nodes if n["item"].id == item_id), None)
        if node is not None:
            self._spawn_capture_burst(node["pos"], orbit_idx)
        self.update()

    def _rename_fav(self, item):
        new_name, ok = QtWidgets.QInputDialog.getText(
            self, "重命名收藏星体", "请输入新的显示名称：", text=item.name
        )
        if ok and new_name.strip():
            self.plugin.favorite_action("rename", item_id=item.id, name=new_name.strip())
            self._rebuild_nodes()
            self.update()

    def _remove_fav(self, item):
        self.plugin.favorite_action("remove", item_id=item.id)
        self._rebuild_nodes()
        self.show_toast(f"已将「{item.name}」移出银河收藏")
        self.update()

    def _capture_drift_to_orbit(self, item, orbit_idx):
        self.plugin.favorite_action(
            "add", target=item.target, orbit=orbit_idx, name=item.name,
            args=item.args, icon_path=item.icon_path, app_id=item.app_id,
        )
        self._rebuild_nodes()
        tk = target_key(item.target, item.args)
        node = next((n for n in self._fav_nodes if target_key(n["item"].target, n["item"].args) == tk), None)
        if node is not None:
            self._spawn_capture_burst(node["pos"], orbit_idx)
        self.show_toast(f"✦ 已捕获「{item.name}」到 {ORBIT_SPECS[orbit_idx]['short']}")
        self.update()

    # ---- External Drag-and-Drop directly onto the open Galaxy ----

    @staticmethod
    def _extract_drop_targets(mime):
        targets = []
        if mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile():
                    p = url.toLocalFile()
                    if p:
                        targets.append(p)
                elif url.scheme().lower() in ("http", "https"):
                    targets.append(url.toString())
        elif mime.hasText():
            text = mime.text().strip()
            if text.lower().startswith(("http://", "https://")):
                targets.append(text)
        return list(dict.fromkeys(targets))

    def dragEnterEvent(self, event):
        targets = self._extract_drop_targets(event.mimeData())
        if not targets:
            event.ignore()
            return
        self._dragging = True
        self._drag_kind = "external"
        self._drag_data = {"targets": targets}
        self._drag_cursor = event.position()
        self._set_drag_target(self._slot_for_point(event.position(), allow_remove=False, prefer_empty=True))
        event.acceptProposedAction()
        self.update()

    def dragMoveEvent(self, event):
        if self._drag_kind == "external":
            self._drag_cursor = event.position()
            self._set_drag_target(self._slot_for_point(event.position(), allow_remove=False, prefer_empty=True))
            event.acceptProposedAction()
            self.update()

    def dragLeaveEvent(self, event):
        if self._drag_kind == "external":
            self._dragging = False
            self._drag_kind = None
            self._drag_data = None
            self._set_drag_target(None)
            self.update()
        event.accept()

    def dropEvent(self, event):
        targets = self._extract_drop_targets(event.mimeData())
        target_slot = self._slot_for_point(event.position(), allow_remove=False, prefer_empty=True)
        self._dragging = False
        self._drag_kind = None
        self._drag_data = None
        self._set_drag_target(None)
        if targets and isinstance(target_slot, tuple):
            orbit_idx, slot_idx = target_slot
            for idx_t, t in enumerate(targets):
                self.plugin.favorite_action("add", target=t, orbit=orbit_idx, slot=(slot_idx if idx_t == 0 else None))
            self._rebuild_nodes()
            spos, _ = self._slot_pos(orbit_idx, slot_idx)
            self._spawn_capture_burst(spos, orbit_idx)
            label = default_target_name(targets[0]) if len(targets) == 1 else f"{len(targets)} 项"
            self.show_toast(f"✦ 已收藏「{label}」到 {ORBIT_SPECS[orbit_idx]['short']} #{slot_idx + 1}")
            event.acceptProposedAction()
        else:
            event.ignore()
        self.update()

    # ---- Painting ----

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

        prog = _ease_out_cubic(self._open_progress)
        if prog <= 0.001:
            p.end()
            return

        # 1. Cached translucent cosmic nebula backdrop
        if self._backdrop_cache is not None:
            p.save()
            p.setOpacity(prog)
            p.drawPixmap(0, 0, self._backdrop_cache)
            p.restore()

        # 2. Concentric orbits & favorite planets (scaled smoothly from core center)
        core_center = self._current_core_center()
        orbit_scale = 0.20 + 0.80 * prog
        p.save()
        p.setOpacity(prog)
        p.translate(core_center)
        p.scale(orbit_scale, orbit_scale)
        p.translate(-self._center)
        self._paint_orbits(p)
        self._paint_favorite_nodes(p)
        self._paint_capture_bursts(p)
        p.restore()

        # 3. Central holographic core star
        self._paint_core(p, core_center, prog)

        # 4. Left & Right Drifting Galaxy side panels (glide in from edges)
        slide_offset = (1.0 - prog) * 70.0
        p.save()
        p.setOpacity(prog)
        p.save()
        p.translate(-slide_offset, 0.0)
        self._paint_drifting_panel(p, "desktop", self._left_panel, "桌面星云", "桌面快捷方式", self._left_scroll, self._left_max_scroll)
        p.restore()
        p.save()
        p.translate(slide_offset, 0.0)
        self._paint_drifting_panel(p, "taskbar", self._right_panel, "任务栏星云", "仅任务栏已固定", self._right_scroll, self._right_max_scroll)
        self._paint_drifting_panel(p, "chrome", self._chrome_panel, "Chrome 分身", "按名称排序", self._chrome_scroll, self._chrome_max_scroll)
        p.restore()

        # 5. Top bar & Bottom HUD bar
        self._paint_top_bar(p)
        self._paint_bottom_hud(p)

        # 6. Active drag comet ghost
        if self._dragging and self._drag_data is not None:
            self._paint_drag_ghost(p)
        p.end()

    def _paint_orbits(self, p):
        pulse = 0.5 + 0.5 * math.sin(self._phase * 2.2)
        for idx, spec in enumerate(ORBIT_SPECS):
            r = self._orbit_radii[idx]
            col = QtGui.QColor(spec["color"])
            glow = QtGui.QColor(spec["glow"])
            is_drop_target = (self._dragging and self._drag_target_orbit == idx)

            # Outer soft orbital glow
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            aura_col = QtGui.QColor(glow if is_drop_target else col)
            aura_col.setAlpha(int((92 + 48 * pulse) if is_drop_target else 26))
            p.setPen(QtGui.QPen(aura_col, 10.0 if is_drop_target else 5.0))
            p.drawEllipse(self._center, r, r)

            # Main crisp orbit line
            line_col = QtGui.QColor(glow if is_drop_target else col)
            line_col.setAlpha(235 if is_drop_target else 115)
            pen = QtGui.QPen(line_col, 2.2 if is_drop_target else 1.25)
            if not is_drop_target:
                pen.setStyle(QtCore.Qt.PenStyle.DashLine)
                pen.setDashPattern([6, 5])
                pen.setDashOffset(self._phase * (18.0 if idx % 2 == 0 else -14.0))
            p.setPen(pen)
            p.drawEllipse(self._center, r, r)

            # Fixed slot sockets along the orbit (visible subtle anchors; lock-on glow while dragging)
            cap = int(spec["capacity"])
            for slot_idx in range(cap):
                spos, _ = self._slot_pos(idx, slot_idx)
                occ = self._slot_map.get((idx, slot_idx))
                is_target_slot = (self._dragging and self._drag_target_slot == (idx, slot_idx))
                if is_target_slot:
                    is_swap = (
                        self._drag_kind == "fav"
                        and occ is not None
                        and self._drag_data is not None
                        and occ["item"].id != self._drag_data["item"].id
                    )
                    ring_r = _ORB_RADIUS + 5.5 + 1.8 * pulse
                    aura_r = ring_r + 12.0
                    aura = QtGui.QRadialGradient(spos, aura_r)
                    hi_col = QtGui.QColor("#FCD34D" if is_swap else spec["glow"])
                    hi_col.setAlpha(int(120 + 45 * pulse))
                    aura.setColorAt(0.0, hi_col)
                    aura.setColorAt(1.0, QtGui.QColor(hi_col.red(), hi_col.green(), hi_col.blue(), 0))
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(aura)
                    p.drawEllipse(spos, aura_r, aura_r)

                    p.setBrush(QtGui.QColor(hi_col.red(), hi_col.green(), hi_col.blue(), 38))
                    ring_pen = QtGui.QPen(QtGui.QColor("#FDE68A" if is_swap else "#FFFFFF"), 2.2)
                    p.setPen(ring_pen)
                    p.drawEllipse(spos, ring_r, ring_r)
                elif occ is None:
                    # Subtle empty socket anchor so fixed positions stay memorable
                    sock_r = 12.5 if self._dragging else 9.5
                    sock_col = QtGui.QColor(glow if self._dragging else col)
                    sock_col.setAlpha(115 if self._dragging else 52)
                    sock_pen = QtGui.QPen(sock_col, 1.15 if self._dragging else 0.95)
                    sock_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
                    sock_pen.setDashPattern([3, 3])
                    p.setPen(sock_pen)
                    p.setBrush(QtGui.QColor(10, 22, 42, 95 if self._dragging else 55))
                    p.drawEllipse(spos, sock_r, sock_r)
                    dot_col = QtGui.QColor(glow if self._dragging else col)
                    dot_col.setAlpha(155 if self._dragging else 80)
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(dot_col)
                    p.drawEllipse(spos, 2.0, 2.0)

            # Orbit label pill: show briefly on open (~2.5s then fade out over 0.6s), or while actively dragging onto this orbit
            elapsed = max(0.0, time.monotonic() - self._opened_at)
            if is_drop_target:
                pill_alpha = 1.0
            elif elapsed <= 2.5:
                pill_alpha = 1.0
            elif elapsed < 3.1 and self._effects_enabled():
                pill_alpha = max(0.0, 1.0 - (elapsed - 2.5) / 0.6)
            else:
                pill_alpha = 0.0

            if pill_alpha > 0.01:
                label_angle = -math.pi * 0.26 - idx * 0.08
                lx = self._center.x() + math.cos(label_angle) * r
                ly = self._center.y() + math.sin(label_angle) * r
                font = p.font()
                font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
                font.setPixelSize(11)
                font.setBold(is_drop_target)
                p.setFont(font)
                if is_drop_target and isinstance(self._drag_target_slot, tuple):
                    t_slot = self._drag_target_slot[1]
                    t_occ = self._slot_map.get(self._drag_target_slot)
                    is_swap = (
                        self._drag_kind == "fav"
                        and t_occ is not None
                        and self._drag_data is not None
                        and t_occ["item"].id != self._drag_data["item"].id
                    )
                    text = f"松手互换 → {spec['short']} #{t_slot + 1}" if is_swap else f"松手放入 → {spec['short']} #{t_slot + 1}"
                else:
                    text = spec["title"]
                fm = p.fontMetrics()
                tw = fm.horizontalAdvance(text) + 16
                pill = QtCore.QRectF(lx - tw * 0.5, ly - 10.0, tw, 20.0)
                p.save()
                p.setOpacity(p.opacity() * pill_alpha)
                p.setPen(QtGui.QPen(QtGui.QColor(glow if is_drop_target else col), 1.0))
                p.setBrush(QtGui.QColor(10, 22, 42, 225 if is_drop_target else 185))
                p.drawRoundedRect(pill, 10.0, 10.0)
                p.setPen(QtGui.QColor("#FFFFFF" if is_drop_target else spec["glow"]))
                p.drawText(pill, QtCore.Qt.AlignmentFlag.AlignCenter, text)
                p.restore()

    def _paint_favorite_nodes(self, p):
        pulse = 0.5 + 0.5 * math.sin(self._phase * 3.0)
        font = p.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setPixelSize(11)
        p.setFont(font)
        fm = p.fontMetrics()

        for node in self._fav_nodes:
            item = node["item"]
            pos = node["pos"]
            spec = ORBIT_SPECS[node["orbit_idx"]]
            hovered = (self._hover_kind == "fav" and self._hover_data is node)
            is_being_dragged = (self._dragging and self._drag_kind == "fav" and self._drag_data is node)
            running = node["running"]
            r = _ORB_RADIUS + (3.2 if hovered else 0.0)
            if is_being_dragged:
                p.save()
                p.setOpacity(0.32)

            # Running program LIT-UP energy aura
            if running:
                aura_r = r + 15.0 + 3.0 * pulse
                aura = QtGui.QRadialGradient(pos, aura_r)
                aura.setColorAt(0.0, QtGui.QColor(52, 211, 153, int(115 + 40 * pulse)))
                aura.setColorAt(0.55, QtGui.QColor(105, 247, 215, int(65 + 25 * pulse)))
                aura.setColorAt(1.0, QtGui.QColor(52, 211, 153, 0))
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(aura)
                p.drawEllipse(pos, aura_r, aura_r)

                # Rotating luminous active arc
                p.save()
                p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                arc_rect = QtCore.QRectF(pos.x() - r - 4.5, pos.y() - r - 4.5, (r + 4.5) * 2, (r + 4.5) * 2)
                p.setPen(QtGui.QPen(QtGui.QColor("#69F7D7"), 2.1, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
                start_deg = int((self._phase * 110.0) % 360)
                p.drawArc(arc_rect, start_deg * 16, 115 * 16)
                p.drawArc(arc_rect, ((start_deg + 180) % 360) * 16, 85 * 16)
                p.restore()
            elif hovered:
                aura_r = r + 12.0
                c = QtGui.QColor(spec["glow"])
                aura = QtGui.QRadialGradient(pos, aura_r)
                aura.setColorAt(0.0, QtGui.QColor(c.red(), c.green(), c.blue(), 95))
                aura.setColorAt(1.0, QtGui.QColor(c.red(), c.green(), c.blue(), 0))
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(aura)
                p.drawEllipse(pos, aura_r, aura_r)

            # Planet sphere body
            grad = QtGui.QRadialGradient(QtCore.QPointF(pos.x() - r * 0.25, pos.y() - r * 0.3), r * 1.45)
            if running:
                grad.setColorAt(0.0, QtGui.QColor("#1A4D45"))
                grad.setColorAt(0.65, QtGui.QColor("#0E2A33"))
                grad.setColorAt(1.0, QtGui.QColor("#071522"))
                rim = "#69F7D7"
            else:
                grad.setColorAt(0.0, QtGui.QColor("#243E60" if hovered else "#182C48"))
                grad.setColorAt(0.65, QtGui.QColor("#0F1D35"))
                grad.setColorAt(1.0, QtGui.QColor("#081020"))
                rim = spec["glow"] if hovered else spec["color"]
            p.setBrush(grad)
            p.setPen(QtGui.QPen(QtGui.QColor(rim), 2.0 if (hovered or running) else 1.35))
            p.drawEllipse(pos, r, r)

            # Native Windows icon centered in orb
            icon_size = 26 if hovered else 24
            pm = get_target_icon_pixmap(item.target, item.kind, icon_size, icon_path=item.icon_path)
            if pm is not None and not pm.isNull():
                p.drawPixmap(int(pos.x() - icon_size * 0.5), int(pos.y() - icon_size * 0.5), icon_size, icon_size, pm)

            # Running beacon dot on upper-right rim
            if running:
                bx = pos.x() + r * 0.72
                by = pos.y() - r * 0.72
                p.setPen(QtGui.QPen(QtGui.QColor("#081524"), 1.5))
                p.setBrush(QtGui.QColor("#34D399"))
                p.drawEllipse(QtCore.QPointF(bx, by), 4.6, 4.6)

            # Crisp label pill below orb
            label = fm.elidedText(item.name, QtCore.Qt.TextElideMode.ElideRight, 94)
            lw = fm.horizontalAdvance(label) + 10
            lrect = QtCore.QRectF(pos.x() - lw * 0.5, pos.y() + r + 4.0, lw, 17.0)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(6, 14, 28, 200))
            p.drawRoundedRect(lrect, 6.0, 6.0)
            p.setPen(QtGui.QColor("#A7F3D0" if running else ("#FFFFFF" if hovered else "#D6ECFF")))
            p.drawText(lrect, QtCore.Qt.AlignmentFlag.AlignCenter, label)
            if is_being_dragged:
                p.restore()

    def _paint_capture_bursts(self, p):
        if not self._capture_bursts:
            return
        now = time.monotonic()
        dur = _CAPTURE_BURST_SEC / self._effects_speed()
        for burst in self._capture_bursts:
            t = max(0.0, min(1.0, (now - burst["start"]) / max(0.05, dur)))
            inv = 1.0 - t
            pos = burst["pos"]
            glow = QtGui.QColor(burst["glow"])
            col = QtGui.QColor(burst["color"])

            # Expanding Syndra-style arcane shockwave ring
            ring_r = _ORB_RADIUS + 46.0 * _ease_out_cubic(t)
            ring_col = QtGui.QColor(glow)
            ring_col.setAlphaF(0.85 * inv)
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            p.setPen(QtGui.QPen(ring_col, 3.0 * inv + 0.6))
            p.drawEllipse(pos, ring_r, ring_r)

            # 6 spiraling coalescence particles
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            for k in range(6):
                ang = k * (math.tau / 6.0) + t * 2.8
                dist = (1.0 - _ease_out_cubic(t)) * 34.0 + _ORB_RADIUS * 0.4
                sx = pos.x() + math.cos(ang) * dist
                sy = pos.y() + math.sin(ang) * dist
                sc = QtGui.QColor(col if k % 2 else glow)
                sc.setAlphaF(0.9 * inv)
                p.setBrush(sc)
                p.drawEllipse(QtCore.QPointF(sx, sy), 3.6 * inv + 1.0, 3.6 * inv + 1.0)

    def _paint_core(self, p, center, prog):
        hovered = (self._hover_kind == "core")
        pulse = 0.5 + 0.5 * math.sin(self._phase * 2.4)
        r = _CORE_RADIUS * (0.85 + 0.15 * prog) + (2.5 if hovered else 0.0)

        # Core volumetric nebula glow
        aura_r = r + 26.0 + 4.0 * pulse
        aura = QtGui.QRadialGradient(center, aura_r)
        aura.setColorAt(0.0, QtGui.QColor(105, 247, 215, int(110 + 30 * pulse)))
        aura.setColorAt(0.45, QtGui.QColor(56, 189, 248, 55))
        aura.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(aura)
        p.drawEllipse(center, aura_r, aura_r)

        # Obsidian-cyan holographic dome
        grad = QtGui.QRadialGradient(QtCore.QPointF(center.x() - r * 0.26, center.y() - r * 0.30), r * 1.5)
        grad.setColorAt(0.0, QtGui.QColor("#245274"))
        grad.setColorAt(0.55, QtGui.QColor("#10243E"))
        grad.setColorAt(1.0, QtGui.QColor("#071122"))
        p.setBrush(grad)
        p.setPen(QtGui.QPen(QtGui.QColor("#7CFFF0" if hovered else "#5CE8D8"), 2.0))
        p.drawEllipse(center, r, r)

        # Rotating inner HUD arc
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        arc_rect = QtCore.QRectF(center.x() - r + 5, center.y() - r + 5, (r - 5) * 2, (r - 5) * 2)
        p.setPen(QtGui.QPen(QtGui.QColor("#9069F7D7"), 1.4))
        deg = int((self._phase * 70.0) % 360)
        p.drawArc(arc_rect, deg * 16, 100 * 16)
        p.drawArc(arc_rect, ((deg + 180) % 360) * 16, 90 * 16)

        # Diamond emblem matching main ball
        p.save()
        p.translate(center)
        p.setPen(QtGui.QPen(QtGui.QColor("#EBFFF9"), 1.9, QtCore.Qt.PenStyle.SolidLine,
                            QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin))
        pts = [QtCore.QPointF(dx, dy) for dx, dy in ((-12, 0), (0, -8.5), (12, 0), (0, 8.5), (-12, 0))]
        p.drawPolyline(QtGui.QPolygonF(pts))
        p.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-9.5, 6.5), QtCore.QPointF(0, 12.5), QtCore.QPointF(9.5, 6.5)]))
        p.setBrush(QtGui.QColor("#8CFFF0"))
        p.drawEllipse(QtCore.QPointF(0, -1), 2.4, 2.4)
        p.restore()

    def _paint_drifting_panel(self, p, panel_key, rect, title, subtitle, scroll, max_scroll):
        is_remove_zone = (self._dragging and self._drag_kind == "fav" and self._drag_target_orbit == "remove")
        # Glassmorphic dark cosmic card
        bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QtGui.QColor(14, 26, 52, 188))
        bg.setColorAt(1.0, QtGui.QColor(7, 14, 30, 178))
        p.setBrush(bg)
        default_border = "#4A38BDF8" if panel_key == "desktop" else ("#5AF59E0B" if panel_key == "chrome" else "#4AA78BFA")
        border = "#FB7185" if is_remove_zone else default_border
        p.setPen(QtGui.QPen(QtGui.QColor(border), 1.35))
        p.drawRoundedRect(rect, 16.0, 16.0)

        # Header
        nodes = [n for n in self._drift_nodes if n["panel"] == panel_key]
        font = p.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setPixelSize(14)
        font.setBold(True)
        p.setFont(font)
        title_color = "#E0F2FE" if panel_key == "desktop" else ("#FEF3C7" if panel_key == "chrome" else "#EDE9FE")
        p.setPen(QtGui.QColor(title_color))
        p.drawText(QtCore.QRectF(rect.left() + 14, rect.top() + 10, rect.width() - 28, 22),
                   QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                   f"✦ {title} ({len(nodes)})")

        font.setPixelSize(11)
        font.setBold(False)
        p.setFont(font)
        p.setPen(QtGui.QColor("#8FB4D4"))
        p.drawText(QtCore.QRectF(rect.left() + 14, rect.top() + 31, rect.width() - 28, 18),
                   QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                   f"{subtitle} · 拖入轨道捕获")

        # Divider
        p.setPen(QtGui.QPen(QtGui.QColor(148, 197, 255, 42), 1.0))
        p.drawLine(QtCore.QPointF(rect.left() + 12, rect.top() + 52),
                   QtCore.QPointF(rect.right() - 12, rect.top() + 52))

        # Clipped star-node grid
        clip_top = 86.0 if panel_key == "chrome" else 54.0
        clip_rect = rect.adjusted(8.0, clip_top, -8.0, -10.0)
        p.save()
        p.setClipRect(clip_rect)
        if not nodes:
            p.setPen(QtGui.QColor("#7899B8"))
            empty_msg = "未找到匹配分身" if (panel_key == "chrome" and self._chrome_filter) else "暂未发现快捷方式"
            p.drawText(clip_rect, QtCore.Qt.AlignmentFlag.AlignCenter, empty_msg)
        else:
            pulse = 0.5 + 0.5 * math.sin(self._phase * 3.0)
            fm = p.fontMetrics()
            for node in nodes:
                nrect = node["rect"]
                if nrect.bottom() < clip_rect.top() - 10 or nrect.top() > clip_rect.bottom() + 10:
                    continue
                item = node["item"]
                pos = node["pos"]
                hovered = (self._hover_kind == "drift" and self._hover_data is node)
                running = node["running"]
                captured = node["captured"]

                if hovered:
                    p.setPen(QtGui.QPen(QtGui.QColor("#5569F7D7"), 1.0))
                    p.setBrush(QtGui.QColor(56, 189, 248, 36))
                    p.drawRoundedRect(nrect, 10.0, 10.0)

                # Running program lit-up halo on drifting star
                if running:
                    aura = QtGui.QRadialGradient(pos, _DRIFT_ORB_RADIUS + 10.0)
                    aura.setColorAt(0.0, QtGui.QColor(52, 211, 153, int(110 + 35 * pulse)))
                    aura.setColorAt(1.0, QtGui.QColor(52, 211, 153, 0))
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(aura)
                    p.drawEllipse(pos, _DRIFT_ORB_RADIUS + 10.0, _DRIFT_ORB_RADIUS + 10.0)

                p.setBrush(QtGui.QColor("#143B3A" if running else ("#1C3454" if hovered else "#0E1C34")))
                rim = "#69F7D7" if running else ("#7DD3FC" if hovered else "#3A5A80")
                p.setPen(QtGui.QPen(QtGui.QColor(rim), 1.6 if (running or hovered) else 1.1))
                p.drawEllipse(pos, _DRIFT_ORB_RADIUS, _DRIFT_ORB_RADIUS)

                pm = get_target_icon_pixmap(item.target, item.kind, 22, icon_path=item.icon_path)
                if pm is not None and not pm.isNull():
                    p.drawPixmap(int(pos.x() - 11), int(pos.y() - 11), 22, 22, pm)

                if running:
                    p.setPen(QtGui.QPen(QtGui.QColor("#081524"), 1.2))
                    p.setBrush(QtGui.QColor("#34D399"))
                    p.drawEllipse(QtCore.QPointF(pos.x() + 13.5, pos.y() - 13.5), 3.8, 3.8)
                if captured:
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor("#FBBF24"))
                    p.drawEllipse(QtCore.QPointF(pos.x() - 13.5, pos.y() - 13.5), 3.3, 3.3)

                label = fm.elidedText(item.name, QtCore.Qt.TextElideMode.ElideRight, int(nrect.width() - 6))
                p.setPen(QtGui.QColor("#A7F3D0" if running else "#D6EAFF"))
                p.drawText(
                    QtCore.QRectF(nrect.left() + 3, pos.y() + _DRIFT_ORB_RADIUS + 2, nrect.width() - 6, 18),
                    QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
                    label,
                )
        p.restore()

        # Subtle scrollbar indicator if scrollable
        if max_scroll > 0:
            ratio = clip_rect.height() / (clip_rect.height() + max_scroll)
            bar_h = max(28.0, clip_rect.height() * ratio)
            bar_y = clip_rect.top() + (clip_rect.height() - bar_h) * (scroll / max_scroll)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(148, 210, 255, 95))
            p.drawRoundedRect(QtCore.QRectF(rect.right() - 6.0, bar_y, 3.2, bar_h), 1.6, 1.6)

    def _paint_top_bar(self, p):
        w = float(self.width())
        font = p.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setPixelSize(16)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QtGui.QColor("#E6F7FF"))
        p.drawText(QtCore.QRectF(24.0, 16.0, 260.0, 36.0),
                   QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                   "✦ 银河收藏夹")

        font.setPixelSize(12)
        font.setBold(False)
        p.setFont(font)
        p.setPen(QtGui.QColor("#90B6D8"))
        p.drawText(QtCore.QRectF(180.0, 18.0, w - 410.0, 34.0),
                   QtCore.Qt.AlignmentFlag.AlignCenter,
                   "拖拽到任意固定槽位摆放 · 拖到已有星体上可互换位置 · 绿光代表运行中 · ESC 收起")

        for rect, text, hovered in (
            (self._refresh_btn, "↻ 刷新", self._hover_kind == "refresh"),
            (self._close_btn, "✕ 收起", self._hover_kind == "close"),
        ):
            p.setBrush(QtGui.QColor("#244462" if hovered else "#12233E"))
            p.setPen(QtGui.QPen(QtGui.QColor("#69F7D7" if hovered else "#4478A2"), 1.2))
            p.drawRoundedRect(rect, 16.0, 16.0)
            p.setPen(QtGui.QColor("#FFFFFF" if hovered else "#CFE8FF"))
            p.drawText(rect, QtCore.Qt.AlignmentFlag.AlignCenter, text)

    def _paint_bottom_hud(self, p):
        w = float(self.width())
        h = float(self.height())
        now = time.monotonic()
        msg = ""
        running_badge = False
        if self._toast_text and now < self._toast_until:
            msg = self._toast_text
        elif self._dragging and self._drag_kind == "fav" and self._drag_target_slot == "remove":
            msg = "松手将此星体移出银河收藏（原文件与快捷方式不受影响）"
        elif self._dragging and isinstance(self._drag_target_slot, tuple):
            t_orbit, t_slot = self._drag_target_slot
            spec = ORBIT_SPECS[t_orbit]
            t_occ = self._slot_map.get(self._drag_target_slot)
            if (
                self._drag_kind == "fav"
                and t_occ is not None
                and self._drag_data is not None
                and t_occ["item"].id != self._drag_data["item"].id
            ):
                msg = f"松手与「{t_occ['item'].name}」（{spec['short']} #{t_slot + 1}）互换位置"
            else:
                msg = f"松手放入「{spec['title']}」固定槽位 #{t_slot + 1}"
        elif self._hover_kind in ("fav", "drift") and self._hover_data is not None:
            item = self._hover_data["item"]
            running_badge = bool(self._hover_data.get("running"))
            prefix = "● 运行中  |  " if running_badge else ""
            slot_hint = (
                f"[{ORBIT_SPECS[self._hover_data['orbit_idx']]['short']} #{self._hover_data['slot_idx'] + 1}]  "
                if self._hover_kind == "fav"
                else ""
            )
            msg = f"{prefix}{slot_hint}{item.name}  —  {item.target}"
        elif self._hover_kind == "core":
            msg = "双击核心球或按 ESC 收起银河收藏夹（退出悬浮球不会关闭已启动的软件）"
        else:
            total_fav = len(self._fav_nodes)
            running_count = sum(1 for n in self._fav_nodes if n["running"])
            msg = f"固定槽位已占 {total_fav}/36 · {running_count} 个程序正在运行（拖星体可调位置或互换，Shift+点击不收起）"

        font = p.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setPixelSize(12)
        font.setBold(False)
        p.setFont(font)
        fm = p.fontMetrics()
        max_w = min(w - 96.0, 760.0)
        elided = fm.elidedText(msg, QtCore.Qt.TextElideMode.ElideMiddle, int(max_w - 32))
        pill_w = min(max_w, max(240.0, fm.horizontalAdvance(elided) + 34.0))
        pill = QtCore.QRectF((w - pill_w) * 0.5, h - 50.0, pill_w, 32.0)
        p.setBrush(QtGui.QColor(9, 19, 38, 215))
        p.setPen(QtGui.QPen(QtGui.QColor("#34D399" if running_badge else "#45749E"), 1.2))
        p.drawRoundedRect(pill, 16.0, 16.0)
        p.setPen(QtGui.QColor("#A7F3D0" if running_badge else "#D8EEFF"))
        p.drawText(pill, QtCore.Qt.AlignmentFlag.AlignCenter, elided)

    def _paint_drag_ghost(self, p):
        pt = self._drag_cursor
        if isinstance(self._drag_target_orbit, int):
            spec = ORBIT_SPECS[self._drag_target_orbit]
            col = QtGui.QColor(spec["glow"])
        elif self._drag_target_orbit == "remove":
            col = QtGui.QColor("#FB7185")
        else:
            col = QtGui.QColor("#7DD3FC")

        # Glowing comet halo under cursor
        halo = QtGui.QRadialGradient(pt, 32.0)
        halo.setColorAt(0.0, QtGui.QColor(col.red(), col.green(), col.blue(), 140))
        halo.setColorAt(1.0, QtGui.QColor(col.red(), col.green(), col.blue(), 0))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(pt, 32.0, 32.0)

        p.setBrush(QtGui.QColor("#112642"))
        p.setPen(QtGui.QPen(col, 2.0))
        p.drawEllipse(pt, 20.0, 20.0)
        if self._drag_kind in ("drift", "fav") and self._drag_data is not None:
            item = self._drag_data["item"]
            pm = get_target_icon_pixmap(item.target, item.kind, 22, icon_path=item.icon_path)
            if pm is not None and not pm.isNull():
                p.drawPixmap(int(pt.x() - 11), int(pt.y() - 11), 22, 22, pm)
