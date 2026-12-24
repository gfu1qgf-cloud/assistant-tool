"""A single translucent surface for an uninterrupted drag-and-drop gesture."""
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from .clipboard import clip_mime
from .clipboard_panel import ClipboardPanel, clip_caption, panel_placement
from .orbit import PADDING, connector, layout_orbit
from .satellite_ui import SatellitePreview, paint_connections, paint_ports, paint_satellite, rounded_route, satellite_layout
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
        self._motion = self._animation(170)
        self._cut = self._animation(650)
        self._locate_pulse = self._animation(1100)
        self._locate_pulse.setEasingCurve(QtCore.QEasingCurve.Type.Linear)
        self._axis = "horizontal"
        self.setToolTip("悬停查看剪贴板；处理文件时，把文件拖到主球。")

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

    def _relayout(self):
        if self.anchor is None:
            return
        if self.dragging:
            specs = [(key, self.plugin.operations[key].choices) for key in self.visible_actions]
            if not specs:
                specs = [(_UNAVAILABLE, ())]
        else:
            specs = [(_STATUS, ())] if self._brief and not self._dashboard_open else []
        # Allocate both levels once at drag-enter; only the paint changes as
        # the pointer navigates. The ball itself never moves or loses its HWND.
        self.orbit = layout_orbit(self.anchor, self._screen().availableGeometry(), specs, self.diameter)
        area = self._screen().availableGeometry()
        self.satellites = {}
        self._satellite_routes = {}
        self._overflow = 0
        if not self.dragging and not self._brief and not self._dashboard_open:
            items = sorted(self.plugin.clipboard_items(), key=lambda item: not item.locked)
            self.satellites, self._satellite_routes, self._satellite_slots = satellite_layout(
                self.anchor, area, self.diameter, items, self._satellite_slots)
            self._overflow = len(items) - len(self.satellites)
        self._satellite_paths = {key: rounded_route(route) for key, route in self._satellite_routes.items()}
        self._satellite_idle_path = QtGui.QPainterPath()
        for path in self._satellite_paths.values():
            self._satellite_idle_path.addPath(path)
        bounds = self.orbit.bounds
        for rect in self.satellites.values():
            bounds = bounds.united(rect.adjusted(-6, -6, 6, 6).toAlignedRect())
        for route in self._satellite_routes.values():
            trace = QtGui.QPolygonF(route.points).boundingRect().adjusted(-4, -4, 4, 4)
            bounds = bounds.united(trace.toAlignedRect())
        if self._dashboard_open and not self.dragging:
            self._dashboard_rect, self._dashboard_bridge = panel_placement(
                self.orbit.ball, area, len(self._dashboard_items()), self._task_progress.active)
            bounds = bounds.united(self._dashboard_rect).united(self._dashboard_bridge.toAlignedRect())
        self.setGeometry(bounds)
        if self._dashboard_open and not self.dragging:
            self._dashboard.setGeometry(self._dashboard_rect.translated(-self.pos()))
            self._dashboard.show()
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
        if self.dragging or self._incoming_files:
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
        if not self.isVisible() or self.dragging or self._incoming_files or self._press or self._clip_press or self._dashboard_open:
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
        return tuple(dict.fromkeys(url.toLocalFile() for url in event.mimeData().urls()
                                   if url.isLocalFile() and url.toLocalFile()))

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

    def _run(self, key, files, choice):
        if not self.plugin.start_operation(key, files, choice):
            return False
        operation = self.plugin.operations[key]
        if operation.animate_cut and self.plugin.settings["animate"]:
            self._axis = operation.choices[choice][1]["axis"]
            self._cut.stop()
            self._cut.start()
        return True

    def _dismiss_status(self):
        self._brief = ""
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

    def _refresh_task_progress(self):
        current = task_indicator(self._background.active_progress())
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

    def _update_ball_progress(self):
        if self.orbit is not None:
            rect = self.orbit.ball.adjusted(-10, -10, 10, 10).translated(-self.x(), -self.y())
            self.update(rect.toAlignedRect())

    def _advance_progress_arc(self):
        self._progress_phase = (self._progress_phase + 15) % 360
        self._update_ball_progress()

    def showEvent(self, event):
        super().showEvent(event)
        if self._background is not None:
            self._background.changed.connect(self._schedule_progress_refresh)
            self._refresh_task_progress()

    def hideEvent(self, event):
        if self._background is not None:
            self._background.changed.disconnect(self._schedule_progress_refresh)
        self._progress_refresh.stop()
        self._progress_motion.stop()
        self._locate_pulse.stop()
        self._clip_press = None
        self._hide_dashboard(relayout=False)
        self._clear_clip_hover()
        self._end_drag()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.plugin.set_visible(False)
        event.ignore()

    def mousePressEvent(self, event):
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
            else:
                self.set_status("拖住文件，在对应的功能或子选项上松手。", brief="拖入文件")
            event.accept()
        else:
            super().mouseReleaseEvent(event)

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
        menu.addAction("放入剪贴板", lambda: self._copy_clip(key))
        menu.addAction("解锁" if item.locked else "锁定", lambda: self.plugin.clipboard_action("lock", key))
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
        menu.addAction("选择文件…", self._browse).setEnabled(not self.busy)
        if self.paths:
            menu.addAction("打开上次成品目录", self._open_output)
        menu.addAction("生成 UUID 并复制", self.plugin.copy_uuid)
        self._add_clip_overflow(menu)
        if any(not clip.locked for clip in self.plugin.clipboard_items()):
            menu.addAction("清空未锁定的剪贴板小球", lambda: self.plugin.clipboard_action("clear"))
        menu.addAction("隐藏悬浮球", lambda: self.plugin.set_visible(False))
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
        # Keep a continuous native drop hit surface without visible heavy tracks.
        self._ink(painter, QtGui.QColor(0, 0, 0, 2), 23)
        painter.drawPath(path)
        if active:
            self._ink(painter, "#2A38BDF8", 4.2)
            painter.drawPath(path)
            self._ink(painter, "#D67DD3FC", 1.35)
            painter.drawPath(path)
        else:
            self._ink(painter, "#45CBD5E1", 1.15)
            painter.drawPath(path)

    def _draw_chip_icon(self, painter, icon, point, *, active=False, muted=False, danger=False):
        if danger:
            color = "#FDA4AF" if active else "#FB7185"
        elif muted:
            color = "#94A3B8"
        else:
            color = "#7DD3FC" if active else "#CBD5E1"
        self._ink(painter, color, 1.35)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        mini = QtCore.QRectF(point.x() - 6.5, point.y() - 5.5, 13, 11)
        if icon == "horizontal":
            painter.drawRoundedRect(mini, 2.2, 2.2)
            painter.drawLine(QtCore.QPointF(point.x(), mini.top() - 2), QtCore.QPointF(point.x(), mini.bottom() + 2))
        elif icon == "vertical":
            painter.drawRoundedRect(mini, 2.2, 2.2)
            painter.drawLine(QtCore.QPointF(mini.left() - 2, point.y()), QtCore.QPointF(mini.right() + 2, point.y()))
        elif icon == "face":
            painter.drawEllipse(QtCore.QRectF(point.x() - 6, point.y() - 6, 12, 12))
            for dx in (-2.2, 2.2):
                painter.drawPoint(point + QtCore.QPointF(dx, -1.2))
            painter.drawArc(QtCore.QRectF(point.x() - 3.2, point.y() - 1.5, 6.4, 4.8), 205 * 16, 130 * 16)
        elif icon == "frame":
            painter.drawRoundedRect(mini, 2.2, 2.2)
            tri = QtGui.QPolygonF([
                QtCore.QPointF(point.x() - 2, point.y() - 3),
                QtCore.QPointF(point.x() + 3.2, point.y()),
                QtCore.QPointF(point.x() - 2, point.y() + 3),
            ])
            painter.drawPolygon(tri)
        elif icon == "video":
            painter.drawRoundedRect(QtCore.QRectF(point.x() - 6.5, point.y() - 4.5, 9, 9), 2, 2)
            lens = QtGui.QPolygonF([
                QtCore.QPointF(point.x() + 2.8, point.y() - 2),
                QtCore.QPointF(point.x() + 6.5, point.y() - 4),
                QtCore.QPointF(point.x() + 6.5, point.y() + 4),
                QtCore.QPointF(point.x() + 2.8, point.y() + 2),
            ])
            painter.drawPolygon(lens)
        elif icon == "folder":
            folder = QtGui.QPainterPath()
            l, t, r, b = mini.left(), mini.top(), mini.right(), mini.bottom()
            folder.moveTo(l, t + 1.5)
            folder.lineTo(l + 4.5, t + 1.5)
            folder.lineTo(l + 6, t + 3)
            folder.lineTo(r, t + 3)
            folder.lineTo(r, b)
            folder.lineTo(l, b)
            folder.closeSubpath()
            painter.drawPath(folder)
        elif icon == "dedupe":
            back = QtCore.QRectF(point.x() - 6.2, point.y() - 5.8, 8.2, 8.8)
            front = QtCore.QRectF(point.x() - 2.0, point.y() - 2.8, 8.2, 8.8)
            painter.drawRoundedRect(back, 1.8, 1.8)
            painter.setBrush(QtGui.QColor("#26151C" if active else "#171C26"))
            painter.drawRoundedRect(front, 1.8, 1.8)
            painter.drawLine(QtCore.QPointF(front.left() + 2.0, front.center().y()),
                             QtCore.QPointF(front.right() - 2.0, front.center().y()))
        else:
            painter.drawRoundedRect(mini, 2.2, 2.2)
            painter.drawLine(QtCore.QPointF(mini.left() + 2, mini.bottom() - 2),
                              QtCore.QPointF(point.x() - 0.5, mini.top() + 3))
            painter.drawLine(QtCore.QPointF(point.x() - 0.5, mini.top() + 3),
                              QtCore.QPointF(mini.right() - 2, mini.bottom() - 2))

    def _chip(self, painter, rect, text, icon="", *, active=False, muted=False, danger=False):
        center = rect.center()
        radius = min(13.0, rect.height() / 2)
        painter.save()
        # Soft diffused drop shadow.
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(0, 0, 0, 52 if active else 38))
        painter.drawRoundedRect(rect.translated(0, 3).adjusted(-2, -1, 2, 2), radius + 2, radius + 2)
        painter.setBrush(QtGui.QColor(0, 0, 0, 34))
        painter.drawRoundedRect(rect.translated(0, 1).adjusted(-1, 0, 1, 1), radius + 1, radius + 1)

        fill = QtGui.QLinearGradient(rect.topLeft(), rect.bottomLeft())
        if muted:
            fill.setColorAt(0, QtGui.QColor("#E81B202B"))
            fill.setColorAt(1, QtGui.QColor("#E2141821"))
            border_color = "#29FFFFFF"
        elif danger and active:
            fill.setColorAt(0, QtGui.QColor("#F43B1F29"))
            fill.setColorAt(1, QtGui.QColor("#F027151C"))
            border_color = "#D9FB7185"
        elif active:
            fill.setColorAt(0, QtGui.QColor("#F5273449"))
            fill.setColorAt(1, QtGui.QColor("#F01B2436"))
            border_color = "#CC7DD3FC"
        else:
            fill.setColorAt(0, QtGui.QColor("#EC202634"))
            fill.setColorAt(1, QtGui.QColor("#E8151A24"))
            border_color = "#45FB7185" if danger else "#30FFFFFF"
        painter.setBrush(fill)
        self._ink(painter, border_color, 1.15 if active else 1.0)
        painter.drawRoundedRect(rect, radius, radius)

        # Subtle top glass edge highlight.
        self._ink(painter, "#26FFFFFF" if active else "#14FFFFFF", 1.0)
        painter.drawLine(QtCore.QPointF(rect.left() + radius, rect.top() + 1.0),
                         QtCore.QPointF(rect.right() - radius, rect.top() + 1.0))

        gutter = 13
        if icon and rect.width() > 72:
            self._draw_chip_icon(painter, icon, QtCore.QPointF(rect.left() + 19, center.y()),
                                 active=active, muted=muted, danger=danger)
            gutter = 34
        font = painter.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", font.family()])
        font.setPixelSize(13)
        font.setWeight(QtGui.QFont.Weight.DemiBold if active else QtGui.QFont.Weight.Normal)
        painter.setFont(font)
        text_color = "#94A3B8" if muted else ("#FFFFFF" if active else "#E2E8F0")
        self._ink(painter, text_color)
        target = rect.adjusted(gutter, 0, -10, 0)
        label = painter.fontMetrics().elidedText(text, QtCore.Qt.TextElideMode.ElideRight, max(0, round(target.width())))
        painter.drawText(target, QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, label)
        painter.restore()

    def _ball(self, painter, rect):
        center = rect.center()
        radius = rect.width() / 2
        painter.save()
        # Soft radial drop shadow.
        shadow_center = QtCore.QPointF(center.x(), center.y() + 3.0)
        shadow_r = radius + 12.0
        shadow = QtGui.QRadialGradient(shadow_center, shadow_r)
        shadow.setColorAt(0.45, QtGui.QColor(0, 0, 0, 95))
        shadow.setColorAt(0.75, QtGui.QColor(0, 0, 0, 34))
        shadow.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(shadow)
        painter.drawEllipse(shadow_center, shadow_r, shadow_r)

        # Subtle ambient halo during drag or open panel.
        if self.dragging or self._dashboard_open:
            halo_r = radius + _GLOW_RADIUS
            halo = QtGui.QRadialGradient(center, halo_r)
            halo.setColorAt(0.55, QtGui.QColor(56, 189, 248, 52 if self.dragging else 32))
            halo.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
            painter.setBrush(halo)
            painter.drawEllipse(center, halo_r, halo_r)

        # Frosted dark glass orb body.
        focal = QtCore.QPointF(center.x() - radius * 0.28, center.y() - radius * 0.34)
        gradient = QtGui.QRadialGradient(center, radius * 1.15, focal)
        if self.dragging:
            gradient.setColorAt(0.0, QtGui.QColor("#334157"))
            gradient.setColorAt(0.55, QtGui.QColor("#1D2637"))
            gradient.setColorAt(1.0, QtGui.QColor("#121722"))
        else:
            gradient.setColorAt(0.0, QtGui.QColor("#2A3242"))
            gradient.setColorAt(0.58, QtGui.QColor("#1A1F2B"))
            gradient.setColorAt(1.0, QtGui.QColor("#11151E"))
        painter.setBrush(gradient)
        self._ink(painter, "#B87DD3FC" if self.dragging else "#3BFFFFFF", 1.25)
        painter.drawEllipse(rect)

        # Soft top glass specular sheen.
        sheen_rect = rect.adjusted(radius * 0.16, radius * 0.08, -radius * 0.16, -radius * 0.92)
        sheen = QtGui.QLinearGradient(sheen_rect.topLeft(), sheen_rect.bottomLeft())
        sheen.setColorAt(0.0, QtGui.QColor(255, 255, 255, 46 if self.dragging else 32))
        sheen.setColorAt(1.0, QtGui.QColor(255, 255, 255, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(sheen)
        painter.drawEllipse(sheen_rect)

        # Subtle inner frosted rim.
        inner = rect.adjusted(2.5, 2.5, -2.5, -2.5)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        self._ink(painter, "#267DD3FC" if self.dragging else "#14FFFFFF", 1.0)
        painter.drawEllipse(inner)

        painter.translate(center)
        scale = min(1.55, rect.width() / 60)
        painter.scale(scale, scale)
        if self._cut.state() == QtCore.QAbstractAnimation.State.Running:
            self._saw(painter, QtCore.QPointF(), float(self._cut.currentValue() or 0))
            painter.restore()
            return
        # Clean minimalist layered-diamond emblem.
        self._ink(painter, "#F8FAFC" if self.dragging else "#E2E8F0", 1.65)
        top_layer = [QtCore.QPointF(dx, dy) for dx, dy in ((-10, -2), (0, -9), (10, -2), (0, 5), (-10, -2))]
        painter.drawPolyline(QtGui.QPolygonF(top_layer))
        self._ink(painter, "#93C5FD" if self.dragging else "#94A3B8", 1.45)
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-8.5, 3.5), QtCore.QPointF(0, 9.5), QtCore.QPointF(8.5, 3.5)]))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor("#7DD3FC" if self.dragging else "#CBD5E1"))
        painter.drawEllipse(QtCore.QPointF(0, -2), 1.9, 1.9)
        painter.restore()

    def _draw_task_progress(self, painter, rect):
        progress = self._task_progress
        if not progress.active:
            return
        painter.save()
        ring = rect.adjusted(-3.5, -3.5, 3.5, 3.5)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        self._ink(painter, "#28FFFFFF", 2.0)
        painter.drawEllipse(ring)
        if progress.running:
            self._ink(painter, "#7DD3FC", 2.4)
            if progress.spinning:
                painter.drawArc(ring, (90 - self._progress_phase) * 16, -75 * 16)
            elif progress.percent:
                painter.drawArc(ring, 90 * 16, -round(360 * 16 * progress.percent / 100))
        font = painter.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setWeight(QtGui.QFont.Weight.DemiBold)
        font.setPixelSize(max(10, min(14, round(rect.width() / 6))))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = max(24, metrics.horizontalAdvance(progress.badge) + 10)
        height = metrics.height() + 3
        tag = QtCore.QRectF(rect.center().x() - width / 2, rect.bottom() - height + 3, width, height)
        painter.setBrush(QtGui.QColor("#EB141821"))
        self._ink(painter, "#36FFFFFF", 1.0)
        painter.drawRoundedRect(tag, height / 2, height / 2)
        self._ink(painter, "#F8FAFC")
        painter.drawText(tag, QtCore.Qt.AlignmentFlag.AlignCenter, progress.badge)
        painter.restore()

    def _draw_locate_pulse(self, painter, rect):
        if self._locate_pulse.state() != QtCore.QAbstractAnimation.State.Running:
            return
        phase = float(self._locate_pulse.currentValue() or 0)
        fade = 1 - (phase * 2 % 1)
        radius = 3 + (1 - fade) * 7
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        color = QtGui.QColor("#7DD3FC")
        color.setAlphaF(0.85 * fade)
        self._ink(painter, color, 2.0)
        painter.drawEllipse(rect.adjusted(-radius, -radius, radius, radius))

    def _saw(self, painter, center, phase):
        painter.save()
        painter.translate(center)
        if self._axis == "vertical":
            painter.rotate(90)
        shift = max(0.0, (phase - .70) / .30) * 3.5
        self._ink(painter, "#BAE6FD", 1)
        painter.setBrush(QtGui.QColor("#334155"))
        for side in (-1, 1):
            painter.drawRoundedRect(QtCore.QRectF((-10 if side < 0 else 0) + side * shift, -9, 10, 18), 2, 2)
        if phase < .95:
            y = -11 + min(1.0, phase / .82) * 22
            polygon = []
            for index in range(22):
                angle = index * math.tau / 22 + phase * math.tau * 2
                r = 5.7 if index % 2 else 7.4
                polygon.append(QtCore.QPointF(math.cos(angle) * r, y + math.sin(angle) * r))
            painter.setBrush(QtGui.QColor("#F1F5F9"))
            self._ink(painter, "#64748B")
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
        elif self._dashboard_open:
            # Invisible hit bridge keeps hover continuity without a blocky connector bar.
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor(0, 0, 0, 2))
            painter.drawRoundedRect(self._dashboard_bridge, 5, 5)
            self._ink(painter, "#3DE2E8F0", 1.0)
            painter.drawLine(QtCore.QLineF(self._dashboard_bridge.left(), self.anchor.y(),
                                          self._dashboard_bridge.right(), self.anchor.y()))
        elif _STATUS in orbit.actions:
            self._ink(painter, "#36CBD5E1", 1.0)
            painter.drawPath(connector(orbit.ball, orbit.actions[_STATUS], self.orbit.direction))
            self._chip(painter, orbit.actions[_STATUS], self._brief, muted=True)
        if self.satellites:
            items = self.plugin.clipboard_items()
            first_visible = next((item.key for item in items if item.key in self.satellites), None)
            paint_connections(painter, self._satellite_idle_path, self._satellite_paths.get(self._clip_hover))
            for item in items:
                rect = self.satellites.get(item.key)
                if rect is not None:
                    paint_satellite(painter, item, rect, item.key == self._clip_hover,
                                    item.key == self._clip_flash, newest=item.key == first_visible)
        self._ball(painter, orbit.ball)
        self._draw_locate_pulse(painter, orbit.ball)
        self._draw_task_progress(painter, orbit.ball)
        if self._overflow:
            painter.setBrush(QtGui.QColor("#EB141821"))
            self._ink(painter, "#36FFFFFF", 1.0)
            tag_y = orbit.ball.top() - 2 if self._task_progress.active else orbit.ball.bottom() - 12
            tag = QtCore.QRectF(self.anchor.x() + 6, tag_y, 28, 16)
            painter.drawRoundedRect(tag, 7, 7)
            self._ink(painter, "#CBD5E1")
            font = painter.font()
            font.setPixelSize(10)
            painter.setFont(font)
            painter.drawText(tag, QtCore.Qt.AlignmentFlag.AlignCenter, f"+{self._overflow}")
        if self._satellite_routes:
            paint_ports(painter, self._satellite_routes, self._clip_hover)
        painter.end()
