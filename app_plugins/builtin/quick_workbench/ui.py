"""A single translucent surface for an uninterrupted drag-and-drop gesture."""
import math
from pathlib import Path
import time

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from .clipboard import clip_mime
from .clipboard_panel import ClipboardPanel, clip_caption, panel_placement
from .orbit import PADDING, connector, layout_orbit
from .satellite_ui import (DISCHARGE_DURATION, EVICT_DURATION, SPAWN_DURATION, SatellitePreview,
                           overflow_slot, paint_ball_absorption, paint_connections, paint_discharge,
                           paint_evicted_satellite, paint_ports, paint_satellite, rounded_route,
                           satellite_layout)
from .task_progress import TaskIndicator, task_indicator


_COPY = QtCore.Qt.DropAction.CopyAction
_STATUS = "__status__"
_UNAVAILABLE = "__unavailable__"
_GLOW_RADIUS = 7  # Reuse the pixels that already belong to the ball.


class WorkbenchWindow(QtWidgets.QWidget):
    def __init__(self, plugin):
        flags = (QtCore.Qt.WindowType.Tool | QtCore.Qt.WindowType.FramelessWindowHint
                 | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        super().__init__(None, flags)
        self.plugin = plugin
        self.setWindowTitle("快捷工作台")
        self.setAccessibleName("快捷工作台 · 拖拽操作")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        self.anchor = None
        self.diameter = plugin.settings["ball_size"]
        self._next_diameter = None
        self.orbit = None
        self._incoming_files = ()
        self.files = ()
        self.visible_actions = ()
        self.active_action = None
        self.hover_choice = None
        self._shortcut = None
        self.paths = []
        self.busy = self.dragging = False
        self.message = ""
        self._brief = ""
        self._press = None
        self._moved = False
        self.satellites = {}
        self._satellite_routes = {}
        self._satellite_paths = {}
        self._satellite_idle_path = QtGui.QPainterPath()
        self._satellite_slots = {}
        self._known_satellite_keys = set()
        self._known_satellite_items = {}
        self._satellites_initialized = False
        self._effects_enabled = bool(plugin.settings.get("satellite_effects", True))
        self._effects_speed = max(0.25, min(2.0, float(plugin.settings.get("satellite_effects_speed", 1.0))))
        self._satellite_spawns = {}
        self._satellite_evictions = {}
        self._satellite_discharges = []
        self._clip_hover = self._clip_press = self._clip_flash = None
        self._clip_preview = None
        self._dashboard = None
        self._dashboard_open = False
        self._dashboard_rect = QtCore.QRect()
        self._dashboard_bridge = QtCore.QRectF()
        self._overflow = 0
        self._background = getattr(getattr(plugin, "context", None), "background_tasks", None)
        self._task_progress = TaskIndicator()
        self._progress_phase = 0
        self._progress_refresh = QtCore.QTimer(self)
        self._progress_refresh.setSingleShot(True)
        self._progress_refresh.setInterval(85)
        self._progress_refresh.timeout.connect(self._refresh_task_progress)
        self._progress_motion = QtCore.QTimer(self)
        self._progress_motion.setInterval(50)
        self._progress_motion.timeout.connect(self._advance_progress_arc)
        self._dashboard_show = QtCore.QTimer(self)
        self._dashboard_show.setInterval(220)
        self._dashboard_show.setSingleShot(True)
        self._dashboard_show.timeout.connect(self._open_dashboard)
        self._dashboard_close = QtCore.QTimer(self)
        self._dashboard_close.setInterval(300)
        self._dashboard_close.setSingleShot(True)
        self._dashboard_close.timeout.connect(self._close_dashboard_if_outside)
        self._clip_timer = QtCore.QTimer(self)
        self._clip_timer.setInterval(210)
        self._clip_timer.setSingleShot(True)
        self._clip_timer.timeout.connect(self._show_clip_preview)
        self._flash_timer = QtCore.QTimer(self)
        self._flash_timer.setInterval(240)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._end_clip_flash)
        self._leave_timer = QtCore.QTimer(self)
        self._leave_timer.setSingleShot(True)
        self._leave_timer.setInterval(145)
        self._leave_timer.timeout.connect(self._end_drag)
        self._status_timer = QtCore.QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.setInterval(3200)
        self._status_timer.timeout.connect(self._dismiss_status)
        self._gesture_candidates = []
        self._gesture_hover = None
        self._gesture_timer = QtCore.QTimer(self)
        self._gesture_timer.setSingleShot(True)
        self._gesture_timer.setInterval(7000)
        self._gesture_timer.timeout.connect(self.dismiss_gesture_candidates)
        self._motion = self._animation(170)
        self._cut = self._animation(650)
        self._locate_pulse = self._animation(1100)
        self._locate_pulse.setEasingCurve(QtCore.QEasingCurve.Type.Linear)
        self._hud_phase = 0.0
        self._hud_timer = QtCore.QTimer(self)
        self._hud_timer.setInterval(55)
        self._hud_timer.timeout.connect(self._advance_hud_phase)
        self._spawn_timer = QtCore.QTimer(self)
        self._spawn_timer.setInterval(16)
        self._spawn_timer.timeout.connect(self._advance_satellite_spawns)
        self._axis = "horizontal"
        self._host_state = "connected"
        self._host_detail = ""
        self.setToolTip(self._default_tooltip())

    def _animation(self, duration):
        animation = QtCore.QVariantAnimation(self)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setDuration(duration)
        animation.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        animation.valueChanged.connect(lambda _: self.update())
        return animation

    def _screen(self, point=None):
        at = point if point is not None else self.anchor
        return (QtGui.QGuiApplication.screenAt(at) if at is not None else None) or QtGui.QGuiApplication.primaryScreen()

    def _place(self, point, screen_point=None):
        area = self._screen(screen_point if screen_point is not None else point).availableGeometry()
        offset = (self.diameter + 1) // 2 + PADDING
        self.anchor = QtCore.QPoint(max(area.left() + offset, min(point.x(), area.right() - offset)),
                                    max(area.top() + offset, min(point.y(), area.bottom() - offset)))
        self._relayout()

    def show_ball(self, *, locate=False):
        # A locate pressed during a drag must not move a live drop target.
        if not (locate and (self._incoming_files or self.dragging or self._press is not None or self._clip_press is not None)):
            anchor_screen = QtGui.QGuiApplication.screenAt(self.anchor) if self.anchor is not None else None
            screen = self._screen(QtGui.QCursor.pos()) if locate else anchor_screen or self._screen()
            if anchor_screen != screen:
                self._hide_dashboard(relayout=False)
                self._clear_clip_hover()
                self.anchor = screen.availableGeometry().bottomRight() - QtCore.QPoint(self.diameter // 2 + 17, 132)
            if self.anchor is None:
                return
            self._place(self.anchor, screen.availableGeometry().center())
        self.show()
        self.raise_()
        if locate:
            self._locate_pulse.stop()
            self._locate_pulse.start()

    def show_gesture_candidates(self, candidates):
        """Expand the floating ball's native orbital action chips for close text-gesture matches."""
        if not candidates:
            self.dismiss_gesture_candidates()
            return
        self._hide_dashboard(relayout=False)
        self._clear_clip_hover()
        self._brief = ""
        self._status_timer.stop()
        self._gesture_hover = None
        self._gesture_candidates = [
            (f"_gc_{idx}", str(label), cb)
            for idx, (label, cb) in enumerate(candidates)
        ] + [("_gc_cancel", "取消", None)]
        if not self.isVisible():
            self.show_ball()
        self._relayout()
        self.raise_()
        if self.plugin.settings.get("animate", True):
            self._motion.stop()
            self._motion.start()
        self._gesture_timer.start()

    def dismiss_gesture_candidates(self):
        self._gesture_timer.stop()
        if not self._gesture_candidates:
            return
        self._gesture_candidates = []
        self._gesture_hover = None
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        self._relayout()

    def _relayout(self):
        if self.anchor is None:
            return
        if self.dragging:
            specs = [(key, self.plugin.operations[key].choices) for key in self.visible_actions]
            if not specs:
                specs = [(_UNAVAILABLE, ())]
        elif self._gesture_candidates:
            specs = [(key, ()) for key, _label, _cb in self._gesture_candidates]
        else:
            specs = [(_STATUS, ())] if self._brief and not self._dashboard_open else []
        # Allocate both levels once at drag-enter; only the paint changes as
        # the pointer navigates. The ball itself never moves or loses its HWND.
        self.orbit = layout_orbit(self.anchor, self._screen().availableGeometry(), specs, self.diameter)
        area = self._screen().availableGeometry()
        prev_satellites = dict(self.satellites)
        prev_routes = dict(self._satellite_routes)
        prev_paths = dict(self._satellite_paths)
        prev_items = dict(self._known_satellite_items)
        self.satellites = {}
        self._satellite_routes = {}
        self._overflow = 0
        satellites_visible = (not self.dragging and not self._gesture_candidates
                              and not self._brief and not self._dashboard_open)
        items = ()
        if satellites_visible:
            items = sorted(self.plugin.clipboard_items(), key=lambda item: not item.locked)
            self.satellites, self._satellite_routes, self._satellite_slots = satellite_layout(
                self.anchor, area, self.diameter, items, self._satellite_slots)
            self._overflow = len(items) - len(self.satellites)
        self._satellite_paths = {key: rounded_route(route) for key, route in self._satellite_routes.items()}
        if satellites_visible:
            self._sync_satellite_spawns(items, area, prev_satellites, prev_routes, prev_paths, prev_items)
        self._satellite_idle_path = QtGui.QPainterPath()
        for path in self._satellite_paths.values():
            self._satellite_idle_path.addPath(path)
        bounds = self.orbit.bounds
        pad = 22 if self._effects_enabled else 6
        for rect in self.satellites.values():
            bounds = bounds.united(rect.adjusted(-pad, -pad, pad, pad).toAlignedRect())
        for ev in self._satellite_evictions.values():
            bounds = bounds.united(ev["rect"].adjusted(-24, -24, 24, 24).toAlignedRect())
            t_rect = ev.get("target_rect")
            if t_rect is not None:
                bounds = bounds.united(t_rect.adjusted(-28, -28, 28, 28).toAlignedRect())
            t_route = ev.get("target_route")
            if t_route is not None:
                t_trace = QtGui.QPolygonF(t_route.points).boundingRect().adjusted(-8, -8, 8, 8)
                bounds = bounds.united(t_trace.toAlignedRect())
        for route in self._satellite_routes.values():
            trace = QtGui.QPolygonF(route.points).boundingRect().adjusted(-8, -8, 8, 8)
            bounds = bounds.united(trace.toAlignedRect())
        if self._dashboard_open and not self.dragging and not self._gesture_candidates:
            self._dashboard_rect, self._dashboard_bridge = panel_placement(
                self.orbit.ball, area, len(self._dashboard_items()), self._task_progress.active)
            bounds = bounds.united(self._dashboard_rect).united(self._dashboard_bridge.toAlignedRect())
        self.setGeometry(bounds)
        if self._dashboard_open and not self.dragging and not self._gesture_candidates:
            self._dashboard.setGeometry(self._dashboard_rect.translated(-self.pos()))
            self._dashboard.show()
        self.update()

    def set_satellite_effects(self, enabled):
        self._effects_enabled = bool(enabled)
        if not self._effects_enabled:
            self._satellite_spawns.clear()
            self._satellite_evictions.clear()
            self._satellite_discharges.clear()
            self._spawn_timer.stop()
        self.update()

    def set_satellite_effects_speed(self, speed):
        try:
            val = float(speed)
        except (TypeError, ValueError):
            val = 1.0
        self._effects_speed = max(0.25, min(2.0, val))
        self.update()

    def _toggle_satellite_effects(self, checked):
        enabled = bool(checked)
        self.set_satellite_effects(enabled)
        setter = getattr(self.plugin, "set_satellite_effects", None)
        if callable(setter):
            setter(enabled)

    def _pick_satellite_effects_speed(self, speed):
        self.set_satellite_effects_speed(speed)
        setter = getattr(self.plugin, "set_satellite_effects_speed", None)
        if callable(setter):
            setter(speed)

    def _sync_satellite_spawns(self, items, area, prev_satellites, prev_routes, prev_paths, prev_items):
        now = time.monotonic()
        current_keys = list(self.satellites.keys())
        current_set = set(current_keys)
        item_meta = {it.key: (it.kind, it.locked) for it in items}

        # Trigger overflow-slot (#11) slide + dissolve VFX for displaced satellites
        if self._effects_enabled and self._satellites_initialized:
            evict_idx = 0
            for old_key, old_rect in prev_satellites.items():
                if old_key not in current_set:
                    kind, locked = prev_items.get(old_key, ("text", False))
                    occupied = any(r.intersects(old_rect.adjusted(-4, -4, 4, 4)) for r in self.satellites.values())
                    if occupied and self.anchor is not None:
                        target_rect, target_route = overflow_slot(self.anchor, area, self.diameter, self.satellites, evict_idx)
                        target_path = rounded_route(target_route)
                        evict_idx += 1
                    else:
                        target_rect = old_rect
                        target_route = prev_routes.get(old_key)
                        target_path = prev_paths.get(old_key)
                    self._satellite_evictions[old_key] = {
                        "key": old_key,
                        "rect": old_rect,
                        "target_rect": target_rect,
                        "route": prev_routes.get(old_key),
                        "target_route": target_route,
                        "path": prev_paths.get(old_key),
                        "target_path": target_path,
                        "kind": kind,
                        "locked": locked,
                        "start": now,
                    }
        for key in current_set:
            self._satellite_evictions.pop(key, None)

        # Remove departed satellites so if recreated later they animate again
        self._known_satellite_keys.intersection_update(current_set)
        for stale in list(self._satellite_spawns):
            if stale not in current_set:
                self._satellite_spawns.pop(stale, None)
        new_keys = [k for k in current_keys if k not in self._known_satellite_keys]
        if new_keys:
            if self._effects_enabled:
                base_stagger = 0.055 if not self._satellites_initialized else 0.04
                stagger = min(0.16, base_stagger / self._effects_speed)
                for idx, key in enumerate(new_keys):
                    self._satellite_spawns[key] = now + idx * stagger
            for key in new_keys:
                self._known_satellite_keys.add(key)
        self._known_satellite_items = {k: item_meta.get(k, ("text", False)) for k in current_set}
        self._satellites_initialized = True
        if self._effects_enabled and (self._satellite_spawns or self._satellite_evictions or self._satellite_discharges):
            if not self._spawn_timer.isActive():
                self._spawn_timer.start()

    def _active_spawn_progress(self):
        if not self._effects_enabled or not self._satellite_spawns:
            return {}
        now = time.monotonic()
        dur = SPAWN_DURATION / self._effects_speed
        progress = {}
        for key, start in list(self._satellite_spawns.items()):
            p = (now - start) / dur
            if p >= 1.0:
                self._satellite_spawns.pop(key, None)
            else:
                progress[key] = p
        return progress

    def _active_evictions(self):
        if not self._effects_enabled or not self._satellite_evictions:
            return []
        now = time.monotonic()
        dur = EVICT_DURATION / self._effects_speed
        active = []
        for key, ev in list(self._satellite_evictions.items()):
            p = (now - ev["start"]) / dur
            if p >= 1.0:
                self._satellite_evictions.pop(key, None)
            else:
                active.append((ev, p))
        return active

    def _active_discharges(self):
        if not self._effects_enabled or not self._satellite_discharges:
            return []
        now = time.monotonic()
        dur = DISCHARGE_DURATION / self._effects_speed
        kept = []
        active = []
        for d in self._satellite_discharges:
            p = (now - d["start"]) / dur
            if p < 1.0:
                kept.append(d)
                active.append((d, p))
        self._satellite_discharges = kept
        return active

    def _advance_satellite_spawns(self):
        spawns = self._active_spawn_progress()
        evicts = self._active_evictions()
        discharges = self._active_discharges()
        if not spawns and not evicts and not discharges:
            self._spawn_timer.stop()
        self.update()

    def refresh_satellites(self):
        if not self.dragging:
            self._clear_clip_hover()
            if self._dashboard_open:
                self._dashboard.rebuild(self._dashboard_items())
            self._relayout()

    def _dashboard_items(self):
        return tuple(item for item in self.plugin.clipboard_items() if item.locked)

    def _on_main_ball(self, point):
        return self._within_ball(point)

    def _within_ball(self, point, margin=0):
        if self.orbit is None:
            return False
        delta = QtCore.QPointF(point) - self.orbit.ball.center()
        return delta.x()**2 + delta.y()**2 <= (self.diameter / 2 + margin)**2

    def _dashboard_contains(self, point):
        return self._on_main_ball(point) or self._dashboard_rect.contains(point) or self._dashboard_bridge.contains(QtCore.QPointF(point))

    def _dashboard_move(self, point):
        if self.dragging or self._incoming_files or self._gesture_candidates:
            return
        if self._dashboard_open:
            if self._dashboard_contains(point):
                self._dashboard_close.stop()
            elif not self._dashboard_close.isActive():
                self._dashboard_close.start()
        elif self._on_main_ball(point):
            if not self._dashboard_show.isActive():
                self._dashboard_show.start()
        else:
            self._dashboard_show.stop()

    def _open_dashboard(self):
        if not self.isVisible() or self.dragging or self._incoming_files or self._gesture_candidates or self._press or self._clip_press or self._dashboard_open:
            return
        self._clear_clip_hover()
        QtWidgets.QToolTip.hideText()
        if self._dashboard is None:
            self._dashboard = ClipboardPanel(self)
            self._dashboard.installEventFilter(self)
        self._dashboard.rebuild(self._dashboard_items())
        self._dashboard.set_task_indicator(self._task_progress)
        self._dashboard_open = True
        self._relayout()

    def _hide_dashboard(self, *, relayout=True):
        self._dashboard_show.stop()
        self._dashboard_close.stop()
        if self._dashboard_open:
            self._dashboard_open = False
            self._dashboard.hide()
            if relayout:
                self._relayout()

    def _close_dashboard_if_outside(self):
        if self._dashboard_open and not self._incoming_files and not self._dashboard_contains(QtGui.QCursor.pos()):
            self._hide_dashboard()

    def eventFilter(self, watched, event):
        if watched is self._dashboard:
            if event.type() == QtCore.QEvent.Type.Enter:
                self._dashboard_close.stop()
            elif event.type() == QtCore.QEvent.Type.Leave and self._dashboard_open and not self._incoming_files:
                self._dashboard_close.start()
        return super().eventFilter(watched, event)

    def _clip_at(self, point):
        for key, rect in self.satellites.items():
            delta = point - rect.center()
            if delta.x()**2 + delta.y()**2 <= (rect.width() / 2)**2:
                return key
        return None

    def _clear_clip_hover(self):
        if self._clip_hover is not None:
            self._clip_hover = None
            self.update()
        self._clip_timer.stop()
        if self._clip_preview is not None:
            self._clip_preview.hide()

    def _show_clip_preview(self):
        rect = self.satellites.get(self._clip_hover)
        if not self.isVisible() or rect is None:
            return
        item = next((clip for clip in self.plugin.clipboard_items() if clip.key == self._clip_hover), None)
        if item is not None:
            if self._clip_preview is None:
                self._clip_preview = SatellitePreview(self)
            QtWidgets.QToolTip.hideText()
            self._clip_preview.open_for(item, rect, self._screen(rect.center().toPoint()).availableGeometry())

    def _end_clip_flash(self):
        self._clip_flash = None
        self.update()

    def _copy_clip(self, key):
        if self.plugin.clipboard_action("copy", key):
            self._clip_flash = key
            self._flash_timer.start()
            if self._effects_enabled and key in self._satellite_paths:
                kind, _locked = self._known_satellite_items.get(key, ("text", False))
                self._satellite_discharges.append({
                    "key": key,
                    "path": self._satellite_paths[key],
                    "route": self._satellite_routes.get(key),
                    "rect": self.satellites.get(key),
                    "kind": kind,
                    "start": time.monotonic(),
                })
                if not self._spawn_timer.isActive():
                    self._spawn_timer.start()
            self.update()

    def _drag_clip(self, key):
        item = next((clip for clip in self.plugin.clipboard_items() if clip.key == key), None)
        rect = self.satellites.get(key)
        mime = clip_mime(item) if item is not None else None
        if mime is None or rect is None:
            return
        self._clear_clip_hover()
        local = rect.translated(-self.x(), -self.y()).adjusted(-4, -4, 4, 4).toAlignedRect()
        icon = self.grab(local)
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime)
        if not icon.isNull():
            drag.setPixmap(icon)
            drag.setHotSpot(QtCore.QPoint(local.width() // 2, local.height() // 2))
        # Standard copy drag: the source app must not delete/move a real file.
        try:
            drag.exec(_COPY, _COPY)
        finally:
            if not is_qobject_deleted(drag):
                drag.deleteLater()

    def _animate_menu(self):
        self._motion.stop()
        self._motion.start()

    def _start_drag(self, files, actions, shortcut=None):
        self._clear_clip_hover()
        self._hide_dashboard(relayout=False)
        self._leave_timer.stop()
        self.dragging = True
        self.files = files
        self._shortcut = shortcut
        self.active_action = shortcut[0] if shortcut else None
        self.hover_choice = None
        self.visible_actions = actions
        self._relayout()
        self._animate_menu()

    def _end_drag(self):
        self._incoming_files = ()
        self._leave_timer.stop()
        if self.dragging:
            self.dragging = False
            self.files = self.visible_actions = ()
            self.active_action = self.hover_choice = None
            self._shortcut = None
            if self._next_diameter is not None:
                self.set_ball_size(self._next_diameter)
            else:
                self._relayout()
        elif self._dashboard_open:
            self._dashboard_close.start()

    def set_ball_size(self, size):
        if self.dragging:
            self._next_diameter = size
            return
        self._next_diameter = None
        self.diameter = size
        if self.anchor is not None:
            self._place(self.anchor)

    @staticmethod
    def _local_files(event):
        items = []
        mime = event.mimeData()
        if mime.hasUrls():
            for url in mime.urls():
                if url.isLocalFile() and url.toLocalFile():
                    items.append(url.toLocalFile())
                elif url.scheme().lower() in ("http", "https"):
                    items.append(url.toString())
        return tuple(dict.fromkeys(items))

    def _global(self, event):
        return QtCore.QPointF(self.pos()) + event.position()

    def _action_keys(self):
        return (self._shortcut[0],) if self._shortcut else self.orbit.actions

    def _choice_indexes(self, key):
        count = len(self.orbit.choices[key])
        return (self._shortcut[1],) if count and self._shortcut else range(count)

    def _track(self, point):
        previous = self.active_action, self.hover_choice, self._shortcut
        self.hover_choice = None
        if self._on_main_ball(point):
            self.active_action = None
            self._shortcut = None   # Stay in the full menu for the rest of this drag.
        else:
            for key in self._action_keys():
                if self.orbit.actions[key].contains(point):
                    self.active_action = key
                    break
            if self.active_action is not None:
                for index in self._choice_indexes(self.active_action):
                    if self.orbit.choices[self.active_action][index].contains(point):
                        self.hover_choice = index
                        break
        if previous[0] != self.active_action or previous[2] != self._shortcut:
            self._animate_menu()
        elif previous[1] != self.hover_choice:
            self.update()

    def _track_file_drag(self, event, point):
        if not self._incoming_files or not event.possibleActions() & _COPY:
            event.ignore()
            return
        self._leave_timer.stop()
        if not self.dragging and self._within_ball(point, _GLOW_RADIUS):
            files = self._incoming_files
            actions = tuple(key for key, operation in self.plugin.operations.items()
                            if not self.busy and operation.matches_files(files))
            on_ball = self._on_main_ball(point)
            shortcut = self.plugin.preferred_route(files, actions) if actions and not on_ball else None
            if shortcut or on_ball or self.orbit.ball.adjusted(-4, -4, 4, 4).contains(point):
                self._start_drag(files, actions, shortcut)
        if self.dragging:
            self._track(point)
        # Accept tracking on the whole native window. Rejecting its initial
        # enter (e.g. over the glow, a satellite or panel) prevents later moves
        # over the ball from reaching us. This does not accept a file drop.
        event.setDropAction(_COPY)
        event.accept()

    def dragEnterEvent(self, event):
        point = self._global(event)  # Local coordinates belong to the geometry before any collapse.
        files = self._local_files(event)
        if not files or not event.possibleActions() & _COPY:
            self._end_drag()
            event.ignore()
            return
        if self.dragging and self.files != files:
            self._end_drag()
        self.dismiss_gesture_candidates()
        self._incoming_files = files
        self._dashboard_show.stop()
        self._dashboard_close.stop()
        self._clear_clip_hover()
        QtWidgets.QToolTip.hideText()
        self._track_file_drag(event, point)

    def dragMoveEvent(self, event):
        self._track_file_drag(event, self._global(event))

    def dragLeaveEvent(self, event):
        self._incoming_files = ()
        # Windows can deliver a leave/re-enter during the one initial native
        # resize. Grace keeps that handoff and quick diagonal moves continuous.
        if self.dragging:
            self._leave_timer.start()
        elif self._dashboard_open:
            self._dashboard_close.start()
        event.accept()

    def dropEvent(self, event):
        if (not self.dragging or not event.possibleActions() & _COPY
                or self._incoming_files != self.files or self._local_files(event) != self.files):
            self._end_drag()
            event.ignore()
            return
        self._track(self._global(event))
        key, choice, files = self.active_action, self.hover_choice, self.files
        selected = self.plugin.operations.get(key)
        direct = selected and not selected.choices and self.orbit.actions[key].contains(self._global(event))
        self._end_drag()
        if selected and (choice is not None or direct) and self._run(key, files, choice or 0):
            event.setDropAction(_COPY)
            event.accept()
        else:
            event.ignore()

    def _default_tooltip(self):
        if self._host_state == "unresponsive":
            return "主程序无响应（可能已卡死）。点击或右键悬浮球可强制重启主程序。"
        if self._host_state == "offline":
            return "主程序已离线。临时功能仍可用，双击主球可打开银河收藏夹，右键可重启主程序。"
        return "双击主球展开银河收藏夹；悬停查看剪贴板；拖入文件或网址可收藏或处理。"

    def set_host_state(self, state, detail=""):
        state = state if state in ("connected", "offline", "unresponsive") else "offline"
        changed = (state != self._host_state or detail != self._host_detail)
        self._host_state = state
        self._host_detail = detail
        if not self._brief:
            self.setToolTip(self._default_tooltip())
        if changed:
            self._update_ball_progress()

    def _run(self, key, files, choice):
        if not self.plugin.start_operation(key, files, choice):
            return False
        operation = self.plugin.operations[key]
        if operation.animate_cut and self.plugin.settings.get("animate", True):
            self._axis = operation.choices[choice][1]["axis"]
            self._cut.stop()
            self._cut.start()
        return True

    def _dismiss_status(self):
        self._brief = ""
        self.setToolTip(self._default_tooltip())
        if not self.dragging:
            self._relayout()

    def set_busy(self, busy):
        self.busy = busy
        self.update()

    def set_status(self, message, *, brief=None):
        self._clear_clip_hover()
        self.message = message
        self._brief = brief or message
        self.setToolTip(message)
        self._status_timer.start()
        if not self.dragging:
            self._relayout()

    def show_result(self, result):
        self.paths = result["paths"]
        failures = result["failures"]
        if failures:
            brief = "部分未完成" if self.paths else "未完成"
            if not self.paths and all("没检测到人脸" in failure for failure in failures):
                brief = "未检测到人脸"
        else:
            brief = result.get("brief") or ("切割完成" if result.get("completed") else "处理完成")
        self.set_status(result["summary"] + ("\n" + "\n".join(failures[:3]) if failures else ""), brief=brief)

    def _schedule_progress_refresh(self, _task_id):
        if not self._progress_refresh.isActive():
            self._progress_refresh.start()

    def set_task_indicator(self, current):
        previous = self._task_progress
        self._task_progress = current
        if current.spinning:
            if not self._progress_motion.isActive():
                self._progress_phase = 0
                self._progress_motion.start()
        else:
            self._progress_motion.stop()
        if current != previous:
            if self._dashboard_open:
                self._dashboard.set_task_indicator(current)
                if current.active != previous.active:
                    self._relayout()
            self._update_ball_progress()

    def _refresh_task_progress(self):
        if self._background is None:
            return
        self.set_task_indicator(task_indicator(self._background.active_progress()))

    def _update_ball_progress(self):
        if self.orbit is not None:
            rect = self.orbit.ball.adjusted(-10, -10, 10, 10).translated(-self.x(), -self.y())
            self.update(rect.toAlignedRect())

    def _advance_progress_arc(self):
        self._progress_phase = (self._progress_phase + 15) % 360
        self._update_ball_progress()

    def _advance_hud_phase(self):
        active = self.dragging or self._clip_hover is not None or self._dashboard_open or self._task_progress.running
        # Keep phase monotonic so layers with different angular speeds never snap or flash on wrap.
        self._hud_phase += 0.022 if active else 0.0055
        if self.dragging or self._clip_hover is not None or self._dashboard_open:
            self.update()
        else:
            self._update_ball_progress()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._hud_timer.isActive():
            self._hud_timer.start()
        if self._background is not None:
            self._background.changed.connect(self._schedule_progress_refresh)
            self._refresh_task_progress()

    def hideEvent(self, event):
        if self._background is not None:
            self._background.changed.disconnect(self._schedule_progress_refresh)
        self._hud_timer.stop()
        self._spawn_timer.stop()
        self._progress_refresh.stop()
        self._progress_motion.stop()
        self._locate_pulse.stop()
        self._clip_press = None
        self._hide_dashboard(relayout=False)
        self._clear_clip_hover()
        self.dismiss_gesture_candidates()
        self._end_drag()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.plugin.set_visible(False)
        event.ignore()

    def _gesture_candidate_at(self, point):
        if not self._gesture_candidates or self.orbit is None:
            return None
        for key, _label, _cb in self._gesture_candidates:
            rect = self.orbit.actions.get(key)
            if rect is not None and rect.adjusted(-4, -4, 4, 4).contains(point):
                return key
        return None

    def mousePressEvent(self, event):
        if self._gesture_candidates:
            if event.button() == QtCore.Qt.MouseButton.LeftButton:
                hit = self._gesture_candidate_at(QtCore.QPointF(event.globalPosition()))
                if hit is not None:
                    cb = next((c for k, _lbl, c in self._gesture_candidates if k == hit), None)
                    self.dismiss_gesture_candidates()
                    if callable(cb):
                        cb()
                    event.accept()
                    return
                if self.orbit and self.orbit.ball.contains(self._global(event)):
                    self.dismiss_gesture_candidates()
                    event.accept()
                    return
            elif event.button() == QtCore.Qt.MouseButton.RightButton:
                self.dismiss_gesture_candidates()
                event.accept()
                return
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            clip = self._clip_at(QtCore.QPointF(event.globalPosition()))
            if clip:
                self._clip_press = (clip, event.globalPosition().toPoint())
                event.accept()
                return
        if self.orbit and self.orbit.ball.contains(self._global(event)) and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._clear_clip_hover()
            self._hide_dashboard()
            self._press = event.globalPosition().toPoint(), QtCore.QPoint(self.anchor)
            self._moved = False
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._gesture_candidates:
            hit = self._gesture_candidate_at(QtCore.QPointF(event.globalPosition()))
            if hit != self._gesture_hover:
                self._gesture_hover = hit
                self.setCursor(
                    QtCore.Qt.CursorShape.PointingHandCursor
                    if hit is not None
                    else QtCore.Qt.CursorShape.OpenHandCursor
                )
                self.update()
            if hit is not None:
                self._gesture_timer.start()
            event.accept()
            return
        if self._clip_press and event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            key, origin = self._clip_press
            if (event.globalPosition().toPoint() - origin).manhattanLength() >= QtWidgets.QApplication.startDragDistance():
                self._clip_press = None
                self._drag_clip(key)
            event.accept()
            return
        if self._press and event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            origin, anchor = self._press
            here = event.globalPosition().toPoint()
            diff = here - origin
            if self._moved or diff.manhattanLength() >= QtWidgets.QApplication.startDragDistance():
                self._moved = True
                self._place(anchor + diff, here)
            event.accept()
            return
        key = self._clip_at(QtCore.QPointF(event.globalPosition()))
        self._dashboard_move(event.globalPosition().toPoint())
        if key != self._clip_hover:
            self._clear_clip_hover()
            self._clip_hover = key
            if key is not None:
                self._clip_timer.start()
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._clip_press is not None and event.button() == QtCore.Qt.MouseButton.LeftButton:
            (key, _origin), self._clip_press = self._clip_press, None
            if key == self._clip_at(QtCore.QPointF(event.globalPosition())):
                self._copy_clip(key)
            event.accept()
            return
        if self._press and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._press = None
            if self._moved:
                self.plugin.remember_anchor(self.anchor)
            elif self._host_state != "connected":
                self._ball_menu().exec(event.globalPosition().toPoint())
            else:
                self.set_status("双击主球打开银河收藏夹；拖入文件可快捷处理或收藏。", brief="双击开银河")
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if (event.button() == QtCore.Qt.MouseButton.LeftButton
                and self.orbit and self.orbit.ball.contains(self._global(event))):
            self._press = None
            self._moved = False
            self._brief = ""
            self._status_timer.stop()
            self._clear_clip_hover()
            self._hide_dashboard(relayout=False)
            toggle = getattr(self.plugin, "toggle_galaxy_overlay", None)
            if callable(toggle):
                toggle(self.anchor)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        self._clear_clip_hover()
        self._dashboard_show.stop()
        if self._dashboard_open and not self._incoming_files:
            self._dashboard_close.start()
        super().leaveEvent(event)

    def event(self, event):
        if event.type() == QtCore.QEvent.Type.ToolTip and hasattr(self, "satellites"):
            if self._incoming_files or self._dashboard_open or self._clip_at(QtCore.QPointF(event.globalPos())):
                return True
        return super().event(event)

    def _clip_menu(self, item, menu=None):
        if menu is None:
            menu = QtWidgets.QMenu(self)
        key = item.key
        can_write = getattr(self.plugin, "can_write_config", lambda: True)()
        menu.addAction("放入剪贴板", lambda: self._copy_clip(key))
        if item.kind == "text":
            menu.addAction("生成二维码", lambda: self.plugin.show_qr_popover(item.value, self.satellites.get(key)))
        lock_label = "解锁" if item.locked else "锁定"
        if not can_write:
            lock_label += "（需主程序在线）"
        menu.addAction(lock_label, lambda: self.plugin.clipboard_action("lock", key)).setEnabled(can_write)
        menu.addAction("删除（请先解锁）" if item.locked else "删除",
                       lambda: self.plugin.clipboard_action("delete", key)).setEnabled(not item.locked)
        return menu

    def _add_clip_overflow(self, menu):
        items = [clip for clip in self.plugin.clipboard_items()
                 if not clip.locked and clip.key not in self._satellite_slots]
        if items:
            overflow = menu.addMenu(f"未显示的小球（{len(items)}）")
            for item in items:
                kind, caption = clip_caption(item)
                label = caption[:22] + ("…" if len(caption) > 22 else "")
                self._clip_menu(item, overflow.addMenu(f"{kind} · {label.replace('&', '&&')}"))

    def contextMenuEvent(self, event):
        key = self._clip_at(QtCore.QPointF(event.globalPos()))
        self._clear_clip_hover()
        self._dashboard_show.stop()
        item = next((clip for clip in self.plugin.clipboard_items() if clip.key == key), None)
        if item is not None:
            self._clip_menu(item).exec(event.globalPos())
            return
        self._ball_menu().exec(event.globalPos())

    def _ball_menu(self):
        menu = QtWidgets.QMenu(self)
        is_companion = getattr(self.plugin, "is_companion", False)
        can_write = getattr(self.plugin, "can_write_config", lambda: True)()
        if is_companion:
            if self._host_state == "connected":
                status_text = "● 主程序已连接"
                primary_text = "唤起主程序"
            elif self._host_state == "unresponsive":
                status_text = "⚠ 主程序无响应（可能已卡死）"
                primary_text = "强制重启主程序（卡死救场）"
            else:
                status_text = "⚠ 主程序已离线"
                primary_text = "启动主程序"
            header = menu.addAction(status_text)
            header.setEnabled(False)
            menu.addAction(primary_text, self.plugin.raise_or_launch_main)
            if self._host_state == "connected":
                menu.addAction("重启主程序（温和重启）", self.plugin.graceful_restart_main)
            menu.addAction("重启全部（主程序 + 悬浮球）", self.plugin.restart_all)
            if self._host_state != "unresponsive" and (self._host_state == "connected" or getattr(self.plugin, "host_pid", None)):
                menu.addAction("强制重启主程序（卡死救场）", self.plugin.force_restart_main)
            gestures_state = getattr(self.plugin, "gestures_menu_state", None)
            if callable(gestures_state):
                enabled, paused = gestures_state()
                if enabled:
                    label = "▶ 恢复全局鼠标手势" if paused else "⏸ 暂停全局鼠标手势"
                    menu.addAction(label, self.plugin.toggle_gestures_paused)
                else:
                    disabled_act = menu.addAction("鼠标手势已关闭（可在设置中开启）")
                    disabled_act.setEnabled(False)
            menu.addSeparator()
        if hasattr(self.plugin, "toggle_galaxy_overlay"):
            menu.addAction("✦ 银河收藏夹（双击主球）", lambda: self.plugin.toggle_galaxy_overlay(self.anchor))
            menu.addSeparator()
        browse_label = "选择文件…" if can_write else "选择文件…（需主程序在线）"
        menu.addAction(browse_label, self._browse).setEnabled(not self.busy and can_write)
        if self.paths:
            menu.addAction("打开上次成品目录", self._open_output)
        menu.addSeparator()
        qr_label = "二维码生成面板" if can_write else "二维码生成面板（需主程序在线）"
        menu.addAction(qr_label, self.plugin.open_qr_panel).setEnabled(can_write)
        menu.addAction("剪贴板文字转二维码", self.plugin.show_clipboard_qr)
        menu.addAction("临时 TOTP 验证码", lambda: self.plugin.show_totp_popover(auto_paste=True))
        menu.addAction("生成 UUID 并复制", self.plugin.copy_uuid)
        menu.addSeparator()
        self._add_clip_overflow(menu)
        if any(not clip.locked for clip in self.plugin.clipboard_items()):
            menu.addAction("清空未锁定的剪贴板小球", lambda: self.plugin.clipboard_action("clear"))
        vfx_action = menu.addAction("悬浮球特效")
        vfx_action.setCheckable(True)
        vfx_action.setChecked(self._effects_enabled)
        vfx_action.toggled.connect(self._toggle_satellite_effects)
        speed_menu = menu.addMenu(f"特效速度（{self._effects_speed:g}x）")
        speed_menu.setEnabled(self._effects_enabled)
        for label, spd in (("0.25x 极慢欣赏", 0.25), ("0.5x 慢动作", 0.5), ("1.0x 标准", 1.0), ("1.5x 偏快", 1.5), ("2.0x 极速", 2.0)):
            act = speed_menu.addAction(label, lambda _checked=False, s=spd: self._pick_satellite_effects_speed(s))
            act.setCheckable(True)
            act.setChecked(abs(self._effects_speed - spd) < 0.03)
        menu.addAction("隐藏悬浮球", lambda: self.plugin.set_visible(False))
        if is_companion:
            menu.addSeparator()
            menu.addAction("仅退出悬浮球", self.plugin.quit_companion_only)
            menu.addAction("完全退出（主程序 + 悬浮球）", self.plugin.quit_all)
        return menu

    def _browse(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, "选择要处理的文件")
        if not paths:
            return
        menu = QtWidgets.QMenu(self)
        for key, operation in self.plugin.operations.items():
            if not operation.matches_files(paths):
                continue
            if operation.choices:
                submenu = menu.addMenu(operation.title)
                for index, (label, _choices) in enumerate(operation.choices):
                    submenu.addAction(label, lambda _checked=False, key=key, index=index: self._run(key, paths, index))
            else:
                menu.addAction(operation.title, lambda _checked=False, key=key: self._run(key, paths, 0))
        if menu.isEmpty():
            self.set_status("这些文件暂时没有可用功能。", brief="暂无可用功能")
        else:
            menu.exec(self.anchor)

    def _open_output(self):
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(Path(self.paths[0]).parent)))

    @staticmethod
    def _ink(painter, color, width=1.0):
        painter.setPen(QtGui.QPen(QtGui.QColor(color), width, QtCore.Qt.PenStyle.SolidLine,
                                  QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin))

    def _rail(self, painter, parent, child, active):
        path = connector(parent, child, self.orbit.direction)
        painter.save()
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        # Near-invisible stroke preserves the continuous native drop hit surface.
        self._ink(painter, "#050B2135", 22)
        painter.drawPath(path)
        if active:
            for color, width in (("#3238BDF8", 7.0), ("#C85CF2DE", 2.3), ("#F5ECFFFF", 1.0)):
                self._ink(painter, color, width)
                painter.drawPath(path)
            if path.length() > 10:
                t = (self._hud_phase * 1.35) % 1.0
                head = path.pointAtPercent(t)
                flare = QtGui.QRadialGradient(head, 6.8)
                flare.setColorAt(0.0, QtGui.QColor("#FFFFFFFF"))
                flare.setColorAt(0.45, QtGui.QColor("#CC69F7D7"))
                flare.setColorAt(1.0, QtGui.QColor("#0038BDF8"))
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(flare)
                painter.drawEllipse(head, 6.8, 6.8)
                painter.setBrush(QtGui.QColor("#FFFFFF"))
                painter.drawEllipse(head, 1.7, 1.7)
        else:
            for color, width in (("#1E38BDF8", 3.8), ("#886EB4D6", 1.3)):
                self._ink(painter, color, width)
                painter.drawPath(path)
        # Glowing terminal energy socket rings at both ends
        for pct in (0.0, 1.0):
            pt = path.pointAtPercent(pct)
            if active:
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(QtGui.QColor("#5569F7D7"))
                painter.drawEllipse(pt, 4.2, 4.2)
            painter.setBrush(QtGui.QColor("#081527"))
            self._ink(painter, "#B4FFF5" if active else "#7A74C4E2", 1.2 if active else 0.95)
            painter.drawEllipse(pt, 2.2 if active else 1.7, 2.2 if active else 1.7)
        painter.restore()

    def _chip(self, painter, rect, text, icon="", *, active=False, muted=False, danger=False):
        center = rect.center()
        radius = rect.height() / 2
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        if danger:
            painter.setBrush(QtGui.QColor("#52FB7185" if active else "#26FB7185"))
        else:
            painter.setBrush(QtGui.QColor("#4452F0E2" if active else "#1E38BDF8"))
        painter.drawRoundedRect(rect.adjusted(-3, -3, 3, 3), radius + 3, radius + 3)
        fill = QtGui.QLinearGradient(rect.topLeft(), rect.bottomLeft())
        if danger:
            fill.setColorAt(0, QtGui.QColor("#472330" if active else "#321D28"))
            fill.setColorAt(1, QtGui.QColor("#2B131B" if active else "#1C1219"))
            border = "#FB7185" if active else "#9E5363"
        else:
            fill.setColorAt(0, QtGui.QColor("#25445B" if active else "#1A3049"))
            fill.setColorAt(1, QtGui.QColor("#0C3232" if active else "#0D182A"))
            border = "#72FFE6" if active else "#557F9A"
        painter.setBrush(fill)
        self._ink(painter, border, 1.35 if active else 1.15)
        painter.drawRoundedRect(rect, radius, radius)
        # Subtle holographic glass rim highlight
        sheen_color = "#55FFE4E6" if danger else ("#70C8FFF5" if active else "#3094E2FF")
        self._ink(painter, sheen_color, 0.9)
        painter.drawLine(QtCore.QPointF(rect.left() + radius, rect.top() + 1.2),
                         QtCore.QPointF(rect.right() - radius, rect.top() + 1.2))
        gutter = 10
        if icon and rect.width() > 72:
            point = QtCore.QPointF(rect.left() + 18, center.y())
            icon_color = ("#FDA4AF" if active else "#FB7185") if danger else ("#7CF3DF" if not muted else "#8CA4B9")
            self._ink(painter, icon_color, 1.35)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            if icon == "star":
                star_pts = []
                for k in range(10):
                    ang = -math.pi * 0.5 + k * math.pi / 5.0
                    rad = 6.8 if k % 2 == 0 else 3.0
                    star_pts.append(QtCore.QPointF(point.x() + math.cos(ang) * rad, point.y() + math.sin(ang) * rad))
                painter.setBrush(QtGui.QColor("#FCD34D" if active else "#60F59E0B"))
                self._ink(painter, "#FEF08A" if active else "#F59E0B", 1.2)
                painter.drawPolygon(QtGui.QPolygonF(star_pts))
            elif icon == "dedupe":
                back = QtCore.QRectF(point.x() - 6.2, point.y() - 5.8, 8.2, 8.8)
                front = QtCore.QRectF(point.x() - 2.0, point.y() - 2.8, 8.2, 8.8)
                painter.drawRoundedRect(back, 1.8, 1.8)
                painter.setBrush(QtGui.QColor("#2B131B" if active else "#1C1219"))
                painter.drawRoundedRect(front, 1.8, 1.8)
                painter.drawLine(QtCore.QPointF(front.left() + 2.0, front.center().y()),
                                 QtCore.QPointF(front.right() - 2.0, front.center().y()))
            else:
                mini = QtCore.QRectF(point.x() - 7, point.y() - 6, 14, 12)
                painter.drawRoundedRect(mini, 2, 2)
                if icon == "horizontal":
                    painter.drawLine(QtCore.QPointF(point.x(), mini.top() - 2), QtCore.QPointF(point.x(), mini.bottom() + 2))
                elif icon == "vertical":
                    painter.drawLine(QtCore.QPointF(mini.left() - 2, point.y()), QtCore.QPointF(mini.right() + 2, point.y()))
                elif icon == "face":
                    for dx in (-2.5, 2.5):
                        painter.drawPoint(point + QtCore.QPointF(dx, -1.5))
                    painter.drawArc(mini.adjusted(4, 1, -4, -2), 205 * 16, 130 * 16)
                else:
                    painter.drawLine(QtCore.QPointF(mini.left() + 2, mini.bottom() - 2),
                                      QtCore.QPointF(point.x(), mini.top() + 3))
                    painter.drawLine(QtCore.QPointF(point.x(), mini.top() + 3),
                                      QtCore.QPointF(mini.right() - 2, mini.bottom() - 2))
            gutter = 32
        font = painter.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", font.family()])
        font.setPixelSize(14)
        font.setBold(active)
        painter.setFont(font)
        self._ink(painter, "#ADC2D5" if muted else ("#FFE4E6" if danger else "#EBF8FF"))
        target = rect.adjusted(gutter, 0, -8, 0)
        label = painter.fontMetrics().elidedText(text, QtCore.Qt.TextElideMode.ElideRight, max(0, round(target.width())))
        painter.drawText(target, QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, label)

    def _ball(self, painter, rect):
        center = rect.center()
        r = rect.width() / 2.0
        alert = self._host_state != "connected"
        pulse = 0.5 + 0.5 * math.sin(self._hud_phase * math.tau * (2.2 if alert else 1.4))

        # 1. Breathing volumetric sci-fi aura
        aura_r = r + _GLOW_RADIUS
        aura = QtGui.QRadialGradient(center, aura_r)
        if alert:
            aura.setColorAt(0.60, QtGui.QColor(239, 68, 68, int(52 + 34 * pulse)))
            aura.setColorAt(0.84, QtGui.QColor(251, 113, 133, int(24 + 16 * pulse)))
            aura.setColorAt(1.0, QtGui.QColor(239, 68, 68, 0))
        else:
            aura.setColorAt(0.62, QtGui.QColor(77, 242, 216, int((58 if self.dragging else 34) + 18 * pulse)))
            aura.setColorAt(0.84, QtGui.QColor(56, 189, 248, int((28 if self.dragging else 16) + 10 * pulse)))
            aura.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(aura)
        painter.drawEllipse(center, aura_r, aura_r)

        # 2. Outer HUD micro radar tick ring (24 ticks around the rim)
        painter.save()
        tick_in = r + 1.4
        for i in range(24):
            major = (i % 6 == 0)
            angle = math.radians(i * 15.0 + self._hud_phase * 24.0)
            ca, sa = math.cos(angle), math.sin(angle)
            tick_out = r + (4.2 if major else 2.8)
            if alert:
                tick_color = "#CCF87171" if major else "#66EF4444"
            else:
                tick_color = "#A869F7D7" if (major or self.dragging) else "#4A67C6E8"
            self._ink(painter, tick_color, 1.15 if major else 0.75)
            painter.drawLine(QtCore.QPointF(center.x() + ca * tick_in, center.y() + sa * tick_in),
                             QtCore.QPointF(center.x() + ca * tick_out, center.y() + sa * tick_out))
        painter.restore()

        # 3. Obsidian-navy holographic glass dome
        gradient = QtGui.QRadialGradient(QtCore.QPointF(center.x() - r * 0.28, center.y() - r * 0.34), r * 1.55)
        if alert:
            gradient.setColorAt(0.0, QtGui.QColor("#4C1D2A"))
            gradient.setColorAt(0.55, QtGui.QColor("#1F0D18"))
            gradient.setColorAt(1.0, QtGui.QColor("#0B060E"))
            rim_color = "#FB7185"
        else:
            gradient.setColorAt(0.0, QtGui.QColor("#2A6D80" if self.dragging else "#254866"))
            gradient.setColorAt(0.55, QtGui.QColor("#0E2239"))
            gradient.setColorAt(1.0, QtGui.QColor("#050C1B"))
            rim_color = "#78FFE8" if self.dragging else "#5CAAB2"
        painter.setBrush(gradient)
        self._ink(painter, rim_color, 1.65 if alert else 1.6)
        painter.drawEllipse(rect)

        # 4. Faint inner hexagonal wireframe + upper specular glass crescent
        painter.save()
        clip = QtGui.QPainterPath()
        clip.addEllipse(rect.adjusted(1.5, 1.5, -1.5, -1.5))
        painter.setClipPath(clip)
        hex_r = r * 0.64
        hex_pts = [QtCore.QPointF(center.x() + hex_r * math.cos(math.radians(a + self._hud_phase * 18.0)),
                                  center.y() + hex_r * math.sin(math.radians(a + self._hud_phase * 18.0)))
                   for a in range(0, 360, 60)]
        hex_pts.append(hex_pts[0])
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        self._ink(painter, "#30FB7185" if alert else "#2469F7D7", 0.85)
        painter.drawPolyline(QtGui.QPolygonF(hex_pts))
        sheen_rect = QtCore.QRectF(rect.left() + r * 0.24, rect.top() + r * 0.10, r * 1.52, r * 0.72)
        sheen = QtGui.QLinearGradient(sheen_rect.topLeft(), sheen_rect.bottomLeft())
        sheen.setColorAt(0.0, QtGui.QColor("#38FFE4E6" if alert else "#40D8FFF9"))
        sheen.setColorAt(1.0, QtGui.QColor("#00FFE4E6" if alert else "#00D8FFF9"))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(sheen)
        painter.drawEllipse(sheen_rect)
        painter.restore()

        # 5. Dual counter-rotating Arc-Reactor orbital energy arcs
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        outer_ring = rect.adjusted(3.6, 3.6, -3.6, -3.6)
        inner_ring = rect.adjusted(6.8, 6.8, -6.8, -6.8)
        rot_cw = (self._hud_phase * 360.0) % 360.0
        rot_ccw = (-self._hud_phase * 480.0) % 360.0
        self._ink(painter, "#E0F87171" if alert else "#D653F5D7", 1.55)
        painter.drawArc(outer_ring, round((18.0 - rot_cw) * 16.0), 98 * 16)
        painter.drawArc(outer_ring, round((198.0 - rot_cw) * 16.0), 62 * 16)
        self._ink(painter, "#CCFB923C" if alert else "#CE8796FF", 1.2)
        painter.drawArc(inner_ring, round((210.0 - rot_ccw) * 16.0), 84 * 16)
        painter.drawArc(inner_ring, round((42.0 - rot_ccw) * 16.0), 42 * 16)
        # Micro orbital energy node riding the outer orbital arc
        node_rad = math.radians(-(18.0 - rot_cw))
        node_pt = QtCore.QPointF(center.x() + (r - 3.6) * math.cos(node_rad),
                                 center.y() + (r - 3.6) * math.sin(node_rad))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#FFFFE4E6" if alert else "#E8FFFFFF"))
        painter.drawEllipse(node_pt, 1.55, 1.55)

        # 6. Center holographic core icon
        painter.save()
        painter.translate(center)
        scale = min(1.65, rect.width() / 57)
        painter.scale(scale, scale)
        if self._cut.state() == QtCore.QAbstractAnimation.State.Running:
            self._saw(painter, QtCore.QPointF(), float(self._cut.currentValue() or 0))
            painter.restore()
            return
        if alert:
            core_glow = QtGui.QRadialGradient(QtCore.QPointF(0, 0), 15.0)
            core_glow.setColorAt(0.0, QtGui.QColor(239, 68, 68, int(130 + 55 * pulse)))
            core_glow.setColorAt(1.0, QtGui.QColor(239, 68, 68, 0))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(core_glow)
            painter.drawEllipse(QtCore.QPointF(0, 0), 15.0, 15.0)
            # Crisp luminous red exclamation mark (!)
            stem = QtGui.QPainterPath()
            stem.moveTo(-2.4, -11.5)
            stem.lineTo(2.4, -11.5)
            stem.lineTo(1.5, 3.2)
            stem.lineTo(-1.5, 3.2)
            stem.closeSubpath()
            painter.setBrush(QtGui.QColor("#FF3B5C"))
            self._ink(painter, "#FFE4E6", 1.1)
            painter.drawPath(stem)
            painter.drawEllipse(QtCore.QPointF(0, 9.2), 2.5, 2.5)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#FFF1F2"))
            painter.drawEllipse(QtCore.QPointF(0, 9.2), 1.0, 1.0)
            painter.restore()
            return
        core_glow = QtGui.QRadialGradient(QtCore.QPointF(0, 0), 13.5)
        core_glow.setColorAt(0.0, QtGui.QColor("#5869F7D7"))
        core_glow.setColorAt(1.0, QtGui.QColor("#0069F7D7"))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(core_glow)
        painter.drawEllipse(QtCore.QPointF(0, 0), 13.5, 13.5)
        self._ink(painter, "#EBFFF9", 1.8)
        x = y = 0
        points = [QtCore.QPointF(x + dx, y + dy) for dx, dy in ((-11, 0), (0, -8), (11, 0), (0, 8), (-11, 0))]
        painter.drawPolyline(QtGui.QPolygonF(points))
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x - 9, y + 6), QtCore.QPointF(x, y + 12), QtCore.QPointF(x + 9, y + 6)]))
        painter.setBrush(QtGui.QColor("#8CFFF0"))
        painter.drawEllipse(QtCore.QPointF(x, y - 1), 2.3, 2.3)
        painter.restore()

    def _draw_task_progress(self, painter, rect):
        progress = self._task_progress
        if not progress.active:
            return
        painter.save()
        ring = rect.adjusted(-3, -3, 3, 3)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        self._ink(painter, "#526ECFEF", 2)
        painter.drawEllipse(ring)
        if progress.running:
            self._ink(painter, "#9DFBFF", 2.5)
            if progress.spinning:
                painter.drawArc(ring, (90 - self._progress_phase) * 16, -70 * 16)
            elif progress.percent:
                painter.drawArc(ring, 90 * 16, -round(360 * 16 * progress.percent / 100))
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(max(10, min(15, round(rect.width() / 6))))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = max(20, metrics.horizontalAdvance(progress.badge) + 8)
        height = metrics.height() + 1
        tag = QtCore.QRectF(rect.center().x() - width / 2, rect.bottom() - height + 2, width, height)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#ED0C2335"))
        painter.drawRoundedRect(tag, 5, 5)
        self._ink(painter, "#D7FCFF")
        painter.drawText(tag, QtCore.Qt.AlignmentFlag.AlignCenter, progress.badge)
        painter.restore()

    def _draw_locate_pulse(self, painter, rect):
        if self._locate_pulse.state() != QtCore.QAbstractAnimation.State.Running:
            return
        phase = float(self._locate_pulse.currentValue() or 0)
        fade = 1 - (phase * 2 % 1)
        radius = 3 + (1 - fade) * 5
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        color = QtGui.QColor("#ABF7FF")
        color.setAlphaF(0.88 * fade)
        self._ink(painter, color, 2.2)
        painter.drawEllipse(rect.adjusted(-radius, -radius, radius, radius))

    def _saw(self, painter, center, phase):
        painter.save()
        painter.translate(center)
        if self._axis == "vertical":
            painter.rotate(90)
        shift = max(0.0, (phase - .70) / .30) * 3.5
        self._ink(painter, "#A7FFF0", 1)
        painter.setBrush(QtGui.QColor("#438E85"))
        for side in (-1, 1):
            painter.drawRoundedRect(QtCore.QRectF((-10 if side < 0 else 0) + side * shift, -9, 10, 18), 2, 2)
        if phase < .95:
            y = -11 + min(1.0, phase / .82) * 22
            polygon = []
            for index in range(22):
                angle = index * math.tau / 22 + phase * math.tau * 2
                r = 5.7 if index % 2 else 7.4
                polygon.append(QtCore.QPointF(math.cos(angle) * r, y + math.sin(angle) * r))
            painter.setBrush(QtGui.QColor("#E6F0FF"))
            self._ink(painter, "#466682")
            painter.drawPolygon(QtGui.QPolygonF(polygon))
            painter.drawEllipse(QtCore.QPointF(0, y), 1.5, 1.5)
        painter.restore()

    def paintEvent(self, _event):
        if self.orbit is None:
            return
        painter = QtGui.QPainter(self)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), QtCore.Qt.GlobalColor.transparent)
        painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.translate(-self.x(), -self.y())
        orbit = self.orbit
        fade = float(self._motion.currentValue() or 0) if self._motion.state() == QtCore.QAbstractAnimation.State.Running else 1.0
        if self.dragging:
            keys = self._action_keys()
            if self.active_action is not None:
                rect = orbit.actions[self.active_action]
                for i in self._choice_indexes(self.active_action):
                    self._rail(painter, rect, orbit.choices[self.active_action][i], True)
            for key in keys:
                rect = orbit.actions[key]
                self._rail(painter, orbit.ball, rect, key == self.active_action)
            for key in keys:
                rect = orbit.actions[key]
                if key == _UNAVAILABLE:
                    self._chip(painter, rect, "处理中，请稍候" if self.busy else "此格式暂无操作", muted=True)
                else:
                    operation = self.plugin.operations[key]
                    self._chip(painter, rect, operation.title, operation.glyph,
                               active=key == self.active_action, danger=operation.glyph == "dedupe")
            if self.active_action is not None:
                painter.setOpacity(0.56 + 0.44 * fade)
                operation = self.plugin.operations[self.active_action]
                for i in self._choice_indexes(self.active_action):
                    label, values = operation.choices[i]
                    child = orbit.choices[self.active_action][i]
                    if operation.animate_cut and child.width() < 105:
                        label = "左右" if values.get("axis") == "horizontal" else "上下"
                    elif self._shortcut and child.width() >= 105:
                        label = f"常用 · {label}"
                    self._chip(painter, child, label, values.get("axis", ""), active=i == self.hover_choice)
                painter.setOpacity(1)
        elif self._gesture_candidates:
            painter.setOpacity(0.56 + 0.44 * fade)
            for key, _label, _cb in self._gesture_candidates:
                rect = orbit.actions.get(key)
                if rect is not None:
                    self._rail(painter, orbit.ball, rect, key == self._gesture_hover)
            for key, label, _cb in self._gesture_candidates:
                rect = orbit.actions.get(key)
                if rect is not None:
                    self._chip(
                        painter,
                        rect,
                        label,
                        active=(key == self._gesture_hover),
                        muted=(key == "_gc_cancel"),
                    )
            painter.setOpacity(1)
        elif self._dashboard_open:
            br = self._dashboard_bridge
            cy = float(self.anchor.y())
            # Subtle hit bridge keeps mouse transition to clipboard panel smooth
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#121B4163"))
            painter.drawRoundedRect(br, 5, 5)
            # Dual-rail magnetic data bus + central neon fiber core
            for dy, color, width in ((-3.0, "#5538BDF8", 1.0), (3.0, "#5538BDF8", 1.0),
                                     (0.0, "#3638BDF8", 5.5), (0.0, "#CC69F7D7", 1.6)):
                self._ink(painter, color, width)
                painter.drawLine(QtCore.QLineF(br.left(), cy + dy, br.right(), cy + dy))
            if br.width() > 6:
                t = (self._hud_phase * 1.4) % 1.0
                px = br.left() + br.width() * t
                pulse_pt = QtCore.QPointF(px, cy)
                flare = QtGui.QRadialGradient(pulse_pt, 5.5)
                flare.setColorAt(0.0, QtGui.QColor("#FFFFFFFF"))
                flare.setColorAt(0.5, QtGui.QColor("#BB69F7D7"))
                flare.setColorAt(1.0, QtGui.QColor("#0038BDF8"))
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(flare)
                painter.drawEllipse(pulse_pt, 5.5, 5.5)
        elif _STATUS in orbit.actions:
            self._rail(painter, orbit.ball, orbit.actions[_STATUS], True)
            self._chip(painter, orbit.actions[_STATUS], self._brief, muted=True)
        spawn_map = self._active_spawn_progress()
        evictions = self._active_evictions()
        discharges = self._active_discharges()
        if self.satellites:
            items = self.plugin.clipboard_items()
            paint_connections(painter, self._satellite_idle_path, self._satellite_paths.get(self._clip_hover),
                              routes=self._satellite_routes, hot_key=self._clip_hover, phase=self._hud_phase,
                              paths=self._satellite_paths, spawn_progress=spawn_map)
            for d, dp in discharges:
                paint_discharge(painter, d, dp)
            for item in items:
                rect = self.satellites.get(item.key)
                if rect is not None:
                    paint_satellite(painter, item, rect, item.key == self._clip_hover,
                                    item.key == self._clip_flash, phase=self._hud_phase,
                                    spawn_progress=spawn_map.get(item.key))
        for ev, ep in evictions:
            paint_evicted_satellite(painter, ev, ep)
        self._ball(painter, orbit.ball)
        if discharges:
            paint_ball_absorption(painter, orbit.ball, discharges)
        self._draw_locate_pulse(painter, orbit.ball)
        self._draw_task_progress(painter, orbit.ball)
        if self._overflow:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#D916293F"))
            tag_y = orbit.ball.top() - 2 if self._task_progress.active else orbit.ball.bottom() - 12
            tag = QtCore.QRectF(self.anchor.x() + 6, tag_y, 27, 15)
            painter.drawRoundedRect(tag, 6, 6)
            self._ink(painter, "#B4D9F2")
            font = painter.font()
            font.setPixelSize(10)
            painter.setFont(font)
            painter.drawText(tag, QtCore.Qt.AlignmentFlag.AlignCenter, f"+{self._overflow}")
        if self._satellite_routes:
            paint_ports(painter, self._satellite_routes, self._clip_hover,
                        phase=self._hud_phase, spawn_progress=spawn_map)
        painter.end()
