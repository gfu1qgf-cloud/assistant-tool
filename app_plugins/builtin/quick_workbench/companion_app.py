"""Standalone companion process for the Quick Workbench floating ball.

Runs in an isolated, lightweight Qt6 process so the floating ball stays
responsive even if the main application freezes, crashes, or restarts.
Persistent configuration and encrypted storage follow the Single Writer
principle: all writes are routed to the main process over local IPC.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from app_paths import APP_ROOT
from model.GlobalHotkey import (
    DEFAULT_QUICK_WORKBENCH_HOTKEY,
    GlobalHotkeyManager,
    QUICK_WORKBENCH_HOTKEY_ID,
    hotkey_setting_changed,
    normalize_hotkey_sequence,
)
from qt_compat import QtCore, QtGui, QtNetwork, QtWidgets
from .clipboard import ClipboardHistory, clip_from_mime, copy_clip
from .galaxy_favorites import GalaxyFavoritesStore, ORBIT_SPECS
from .gesture_config import default_gesture_settings
from .gesture_engine import MouseGestureController
from .ipc import (
    WorkbenchHostClient,
    companion_guard_pipe_name,
    deserialize_clip,
    deserialize_indicator,
    deserialize_operations,
    serialize_clip,
    workbench_pipe_name,
)
from .qr_totp import QuickQRPopover, QuickTotpPopover
from .route_history import RouteHistory, file_kind
from .task_progress import TaskIndicator


DEFAULT_SETTINGS = {
    "startup_mode": "remember",
    "show_at_start": True,
    "ball_size": 76,
    "animate": True,
    "satellite_effects": True,
    "satellite_effects_speed": 1.0,
    "learn_routes": True,
    "clipboard_capture": True,
    "clipboard_limit": 10,
    "clipboard_persist_unlocked": False,
    "locate_hotkey": DEFAULT_QUICK_WORKBENCH_HOTKEY,
    "qr": {
        "ecc": "M",
        "mode": "byte",
        "version": 0,
        "scale": 8,
        "border": 4,
        "foreground": "#000000",
        "background": "#FFFFFF",
    },
    "totp": {
        "algorithm": "SHA1",
        "digits": 6,
        "period": 30,
    },
    "mouse_gestures": default_gesture_settings(),
}


def _default_launch_cmd():
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(APP_ROOT) / "main.py")]


def _is_pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _spawn_detached(cmd, cwd):
    base_kwargs = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        detached = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
        try:
            return subprocess.Popen(cmd, creationflags=detached | CREATE_BREAKAWAY_FROM_JOB, **base_kwargs)
        except OSError:
            return subprocess.Popen(cmd, creationflags=detached, **base_kwargs)
    return subprocess.Popen(cmd, start_new_session=True, **base_kwargs)


def _force_kill_pid(pid):
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        CREATE_NO_WINDOW = 0x08000000
        try:
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
            )
        except Exception:
            pass
    else:
        try:
            os.kill(int(pid), 9)
        except OSError:
            pass


class _EphemeralClipboard(QtCore.QObject):
    """In-memory clipboard watcher for the companion process (never writes to disk)."""

    def __init__(self, on_changed, on_captured, parent=None):
        super().__init__(parent)
        self._on_changed = on_changed
        self._on_captured = on_captured
        self.history = ClipboardHistory()
        self.clipboard = QtWidgets.QApplication.clipboard()
        self.listening = False

    def listen(self, active):
        active = bool(active)
        if active == self.listening:
            return
        self.listening = active
        if active:
            self.clipboard.dataChanged.connect(self._read)
        else:
            try:
                self.clipboard.dataChanged.disconnect(self._read)
            except Exception:
                pass

    def configure(self, limit):
        self.history.limit = max(int(limit), sum(item.locked for item in self.history.items))
        self.history.trim()

    def replace_items(self, items):
        self.history.items = list(items)
        self.history.limit = max(self.history.limit, sum(item.locked for item in self.history.items))
        self.history.trim()
        self._on_changed()

    def _read(self):
        if not self.listening:
            return
        clip = clip_from_mime(self.clipboard.mimeData())
        if clip is None:
            return
        if self.history.add(clip):
            self._on_changed()
            self._on_captured(clip)


class CompanionPluginProxy(QtCore.QObject):
    """Proxy matching QuickWorkbenchPlugin's UI interface inside the companion process."""

    is_companion = True

    def __init__(self, pipe_name, *, host_pid=None, launch_cmd=None, initial_visible=True, initial_anchor=None):
        super().__init__()
        self.pipe_name = pipe_name
        self.host_pid = int(host_pid) if host_pid else None
        self.launch_cmd = list(launch_cmd) if launch_cmd else _default_launch_cmd()
        self.settings = json.loads(json.dumps(DEFAULT_SETTINGS))
        self.operations = {}
        self.history = RouteHistory()
        self.context = SimpleNamespace(parent_widget=None, background_tasks=None, load_config=lambda: {})

        self.window = None
        self._favorites = GalaxyFavoritesStore()
        self._galaxy_overlay = None
        self._qr_popover = None
        self._totp_popover = None
        self._otp_clipboard = None
        self._image_extensions = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
        self._visible = bool(initial_visible)
        self._anchor = initial_anchor

        self.clips = _EphemeralClipboard(self._clips_changed, self._on_local_clip_captured, self)
        self.clips.configure(self.settings["clipboard_limit"])

        self.hotkey_manager = GlobalHotkeyManager(hotkey_id=QUICK_WORKBENCH_HOTKEY_ID)
        self.hotkey_manager.activated.connect(self.locate_ball)
        self.locate_hotkey = DEFAULT_QUICK_WORKBENCH_HOTKEY
        self._register_hotkey(self.locate_hotkey)

        self.gestures = MouseGestureController(self, self.settings.get("mouse_gestures"), self)

        self.ipc = WorkbenchHostClient(pipe_name, self)
        self.ipc.host_state_changed.connect(self._on_host_state_changed)
        self.ipc.message_received.connect(self._on_ipc_message)

        self._restart_timer = QtCore.QTimer(self)
        self._restart_timer.setInterval(300)
        self._restart_timer.timeout.connect(self._poll_graceful_restart)
        self._restarting_pid = None
        self._restart_ticks = 0
        self._restart_quit_self = False

        self._guard_server = QtNetwork.QLocalServer(self)
        self._guard_server.newConnection.connect(self._on_guard_ping)

    @property
    def host_state(self):
        return self.ipc.host_state

    @property
    def host_detail(self):
        return self.ipc.host_detail

    def can_write_config(self):
        return self.ipc.is_connected()

    def start(self):
        guard_name = companion_guard_pipe_name(self.pipe_name)
        QtNetwork.QLocalServer.removeServer(guard_name)
        self._guard_server.listen(guard_name)

        from .ui import WorkbenchWindow
        self.window = WorkbenchWindow(self)
        if self._anchor is not None:
            self.window.anchor = QtCore.QPoint(self._anchor[0], self._anchor[1])
        self.window.set_host_state(self.ipc.host_state, self.ipc.host_detail)
        if self._visible:
            self.set_visible(True, remember=False)
        self.gestures.start()
        self.ipc.start()

    def _on_guard_ping(self):
        while self._guard_server.hasPendingConnections():
            sock = self._guard_server.nextPendingConnection()
            if sock is None:
                continue
            sock.waitForReadyRead(150)
            raw = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
            sock.disconnectFromServer()
            sock.deleteLater()
            try:
                msg = json.loads(raw) if raw else {}
            except Exception:
                msg = {}
            if msg.get("locate"):
                self.locate_ball()
            elif msg.get("visible") and self.window is not None and not self.window.isVisible():
                self.set_visible(True, remember=False)

    # ---- IPC inbound handlers ----

    def _stop_op_ack_timer(self):
        timer = getattr(self, "_op_ack_timer", None)
        if timer is not None:
            timer.stop()

    def _on_op_ack_timeout(self):
        if self.window is not None:
            self.window.set_busy(False)
            self.window.set_status("主程序未确认接单，请重试或检查主程序状态。", brief="未确认接单")

    def _on_host_state_changed(self, state, detail):
        if self.window is not None:
            self.window.set_host_state(state, detail)
            if state != "connected":
                self._stop_op_ack_timer()
                self.window.set_busy(False)
                self.window.set_task_indicator(TaskIndicator())

    def _on_ipc_message(self, msg):
        msg_type = msg.get("type")
        if msg_type == "state_sync":
            self._apply_state_sync(msg)
        elif msg_type == "settings_sync":
            self._apply_settings(msg.get("settings") or {})
        elif msg_type == "clips_sync":
            items = [clip for entry in (msg.get("clips") or ()) if (clip := deserialize_clip(entry)) is not None]
            self.clips.replace_items(items)
        elif msg_type == "favorites_sync":
            self._favorites.load_rows(msg.get("favorites") or ())
            if self._galaxy_overlay is not None and self._galaxy_overlay.isVisible():
                self._galaxy_overlay.refresh_favorites()
        elif msg_type == "progress_sync":
            if self.window is not None:
                self.window.set_task_indicator(deserialize_indicator(msg.get("progress")))
        elif msg_type == "route_history_sync":
            self.history = RouteHistory(msg.get("rows") or [])
        elif msg_type == "set_visible":
            self.set_visible(bool(msg.get("visible")), remember=False, locate=bool(msg.get("locate", False)))
        elif msg_type == "locate_ball":
            self.locate_ball()
        elif msg_type == "busy":
            self._stop_op_ack_timer()
            if self.window is not None:
                self.window.set_busy(bool(msg.get("busy")))
        elif msg_type == "status":
            self._stop_op_ack_timer()
            if self.window is not None:
                self.window.set_status(str(msg.get("message", "")), brief=msg.get("brief"))
        elif msg_type == "operation_result":
            self._stop_op_ack_timer()
            result = msg.get("result") or {}
            if result.get("totp_uri"):
                self.show_totp_popover(secret_text=result["totp_uri"], auto_paste=False)
            if self.window is not None:
                self.window.show_result(result)
        elif msg_type == "shutdown_all":
            self.quit_companion_only()

    def _apply_state_sync(self, msg):
        if msg.get("host_pid"):
            self.host_pid = int(msg["host_pid"])
        if msg.get("launch_cmd"):
            self.launch_cmd = list(msg["launch_cmd"])
        if "operations" in msg:
            self.operations = deserialize_operations(msg["operations"])
            img_op = self.operations.get("image_split")
            if img_op and img_op.extensions:
                self._image_extensions = img_op.extensions
        if "settings" in msg:
            self._apply_settings(msg["settings"])
        if "route_history" in msg:
            self.history = RouteHistory(msg["route_history"] or [])
        if "clips" in msg:
            items = [clip for entry in (msg["clips"] or ()) if (clip := deserialize_clip(entry)) is not None]
            self.clips.replace_items(items)
        if "favorites" in msg:
            self._favorites.load_rows(msg["favorites"] or ())
            if self._galaxy_overlay is not None and self._galaxy_overlay.isVisible():
                self._galaxy_overlay.refresh_favorites()
        if "progress" in msg and self.window is not None:
            self.window.set_task_indicator(deserialize_indicator(msg["progress"]))
        floating = msg.get("floating") or {}
        anchor = floating.get("anchor")
        if self.window is not None and isinstance(anchor, list) and len(anchor) == 2 and self.window.anchor is None:
            self.window.anchor = QtCore.QPoint(int(anchor[0]), int(anchor[1]))
        if "visible" in msg:
            self.set_visible(bool(msg["visible"]), remember=False)

    def set_satellite_effects(self, enabled):
        enabled = bool(enabled)
        self.settings["satellite_effects"] = enabled
        if self.window is not None and hasattr(self.window, "set_satellite_effects"):
            self.window.set_satellite_effects(enabled)
        if self.ipc is not None and self.ipc.is_connected():
            try:
                self.ipc.send({"type": "set_satellite_effects", "enabled": enabled})
            except Exception:
                pass

    def set_satellite_effects_speed(self, speed):
        try:
            val = max(0.25, min(2.0, float(speed)))
        except (TypeError, ValueError):
            val = 1.0
        self.settings["satellite_effects_speed"] = val
        if self.window is not None and hasattr(self.window, "set_satellite_effects_speed"):
            self.window.set_satellite_effects_speed(val)
        if self.ipc is not None and self.ipc.is_connected():
            try:
                self.ipc.send({"type": "set_satellite_effects_speed", "speed": val})
            except Exception:
                pass

    def favorites_store(self):
        return self._favorites

    def favorite_action(self, action, *, item_id=None, target=None, orbit=0, slot=None, name=None, args="", icon_path="", app_id=""):
        changed = False
        if action == "add" and target:
            item, changed = self._favorites.add_target(
                target, orbit=orbit, slot=slot, name=name, args=args, icon_path=icon_path, app_id=app_id
            )
            changed = changed or (item is not None)
        elif action == "move" and item_id:
            changed = self._favorites.move_item(item_id, orbit, slot=slot)
        elif action == "rename" and item_id:
            changed = self._favorites.rename_item(item_id, name)
        elif action == "remove" and item_id:
            changed = self._favorites.remove_item(item_id)
        if changed and self._galaxy_overlay is not None and self._galaxy_overlay.isVisible():
            self._galaxy_overlay.refresh_favorites()
        if self.ipc is not None and self.ipc.is_connected():
            self.ipc.send({
                "type": "favorite_action",
                "action": action,
                "item_id": item_id,
                "target": target,
                "orbit": int(orbit or 0),
                "slot": slot,
                "name": name,
                "args": args,
                "icon_path": icon_path,
                "app_id": app_id,
            })
        return changed

    def toggle_galaxy_overlay(self, anchor=None):
        from .galaxy_ui import GalaxyOverlay
        if self._galaxy_overlay is None:
            self._galaxy_overlay = GalaxyOverlay(self)
        if self._galaxy_overlay.isVisible():
            self._galaxy_overlay.close_galaxy()
            return
        origin = anchor if anchor is not None else (self.window.anchor if self.window is not None else None)
        self._galaxy_overlay.open_from_anchor(origin)

    def _apply_settings(self, new_settings):
        if not isinstance(new_settings, dict):
            return
        self.settings.update(new_settings)
        if self.window is not None and "ball_size" in self.settings:
            self.window.set_ball_size(self.settings["ball_size"])
        if self.window is not None and "satellite_effects" in self.settings and hasattr(self.window, "set_satellite_effects"):
            self.window.set_satellite_effects(self.settings["satellite_effects"])
        if self.window is not None and "satellite_effects_speed" in self.settings and hasattr(self.window, "set_satellite_effects_speed"):
            self.window.set_satellite_effects_speed(self.settings["satellite_effects_speed"])
        self.clips.configure(self.settings.get("clipboard_limit", 10))
        self.clips.listen(bool(self.window and self.window.isVisible() and self.settings.get("clipboard_capture", True)))
        shortcut = self.settings.get("locate_hotkey")
        if shortcut and hotkey_setting_changed(shortcut, self.locate_hotkey):
            self._register_hotkey(shortcut)
        if "mouse_gestures" in new_settings and self.gestures is not None:
            self.gestures.apply_settings(self.settings["mouse_gestures"])

    def _register_hotkey(self, shortcut):
        try:
            normalized = normalize_hotkey_sequence(shortcut)
            if self.hotkey_manager.register(normalized):
                self.locate_hotkey = self.hotkey_manager.sequence
                return True
        except ValueError:
            pass
        return False

    # ---- Plugin UI surface ----

    def _clips_changed(self):
        if self.window is not None and self.window.isVisible():
            self.window.refresh_satellites()

    def _on_local_clip_captured(self, clip):
        if self.ipc.is_connected():
            self.ipc.send({"type": "clip_captured", "clip": serialize_clip(clip)})

    def clipboard_items(self):
        return self.clips.history.items

    def clipboard_action(self, operation, key=None):
        history = self.clips.history
        if operation == "copy":
            item = history.get(key)
            return bool(item and copy_clip(item, self.clips.clipboard))

        # Single Writer Principle: persistent / encrypted writes require main process
        if operation in {"lock", "delete_confirmed"}:
            if not self.ipc.is_connected():
                if self.window is not None:
                    self.window.set_status("主程序离线或无响应，无法写入锁定记录。", brief="需主程序在线")
                return False
            self.ipc.send({"type": "clipboard_action", "operation": operation, "key": key})
            return True

        # Unlocked delete / clear: route to main if connected, else perform locally in memory
        if self.ipc.is_connected():
            self.ipc.send({"type": "clipboard_action", "operation": operation, "key": key})
            return True

        if operation == "delete":
            changed = history.delete(key)
        elif operation == "clear":
            changed = history.clear_unlocked()
        else:
            return False
        if changed:
            self._clips_changed()
        return changed

    def remember_anchor(self, anchor):
        self._anchor = [anchor.x(), anchor.y()]
        if self.ipc.is_connected():
            self.ipc.send({"type": "save_anchor", "anchor": self._anchor})

    def locate_ball(self):
        self.set_visible(True, remember=False, locate=True)

    def set_visible(self, visible, *, remember=True, locate=False):
        visible = bool(visible)
        self._visible = visible
        if not visible:
            if self._qr_popover is not None:
                self._qr_popover.hide()
            if self._totp_popover is not None:
                self._totp_popover.close_and_clear()
            if self.window is not None:
                self.window.hide()
        else:
            if self.window is not None:
                self.window.show_ball(locate=locate)
        self.clips.listen(visible and self.settings.get("clipboard_capture", True))
        if remember and self.ipc.is_connected():
            self.ipc.send({"type": "set_visible", "visible": visible})

    def preferred_route(self, files, actions):
        if not self.settings.get("learn_routes", True):
            return None
        kind = file_kind(files, self._image_extensions)
        if kind is None:
            return None
        allowed = {
            (key, index)
            for key in actions
            for index in range(max(1, len(self.operations[key].choices)))
            if key in self.operations
            and self.operations[key].matches_files(files)
            and all(self.operations[key].matches(path) for path in files)
        }
        return self.history.preferred(kind, allowed)

    def start_operation(self, key, files, choice):
        if key == "galaxy_favorite":
            operation = self.operations.get(key)
            paths = [path for path in files if path]
            if not paths:
                return False
            selected = operation.choices[choice][1] if (operation and operation.choices and 0 <= choice < len(operation.choices)) else {}
            orbit = int(selected.get("orbit", 0))
            for p in paths:
                self.favorite_action("add", target=p, orbit=orbit)
            short = ORBIT_SPECS[max(0, min(len(ORBIT_SPECS) - 1, orbit))]["short"]
            if self.window is not None:
                self.window.set_status(f"已将 {len(paths)} 项收藏到银河{short}，双击主球即可打开。", brief=f"已收藏·{short}")
            return True
        if not self.ipc.is_connected():
            if self.window is not None:
                self.window.set_status("主程序离线或无响应，请先启动或重启主程序。", brief="主程序离线")
            return False
        sent = self.ipc.send({
            "type": "start_operation",
            "key": key,
            "files": list(files),
            "choice": int(choice),
        })
        if sent and self.window is not None:
            self.window.set_busy(True)
            self.window.set_status(f"正在等待主程序确认接单（{len(files)} 个文件）…", brief="正在接单…")
            timer = getattr(self, "_op_ack_timer", None)
            if timer is None:
                timer = QtCore.QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(self._on_op_ack_timeout)
                self._op_ack_timer = timer
            timer.start(5000)
        return sent

    def copy_uuid(self):
        mime = QtCore.QMimeData()
        mime.setText(str(uuid4()))
        self.clips.clipboard.setMimeData(mime)
        if self.window is not None and self.window.isVisible():
            self.window.set_status("已复制新的 UUID v4，可直接粘贴。", brief="UUID 已复制")

    def _ensure_otp_clipboard(self):
        if self._otp_clipboard is None:
            from app_plugins.builtin.temporary_totp.clipboard import OtpClipboard
            self._otp_clipboard = OtpClipboard()
        return self._otp_clipboard

    def _anchor_rect_and_area(self, anchor_rect=None):
        if anchor_rect is not None:
            rect = anchor_rect
        elif self.window is not None and self.window.orbit is not None:
            rect = self.window.orbit.ball
        else:
            center = QtGui.QCursor.pos()
            rect = QtCore.QRectF(center.x() - 36, center.y() - 36, 72, 72)
        screen = QtGui.QGuiApplication.screenAt(rect.center().toPoint()) or QtGui.QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QtCore.QRect(0, 0, 1280, 720)
        return rect, area

    def open_qr_panel(self, initial_text=None, *, tab=1):
        if not self.ipc.is_connected():
            if self.window is not None:
                self.window.set_status("主程序离线或无响应，无法打开完整二维码面板。", brief="需主程序在线")
            return None
        self.ipc.send({"type": "open_qr_panel", "initial_text": initial_text, "tab": int(tab)})
        return None

    def open_totp_dialog(self):
        if not self.ipc.is_connected():
            if self.window is not None:
                self.window.set_status("主程序离线或无响应，请先使用临时弹窗或重启主程序。", brief="需主程序在线")
            return None
        self.ipc.send({"type": "open_totp_dialog"})
        return None

    def show_qr_popover(self, text, anchor_rect=None):
        if not text or not text.strip():
            if self.window is not None:
                self.window.set_status("没有可用于生成二维码的文字。", brief="无文字可编码")
            return None
        if self._qr_popover is None:
            self._qr_popover = QuickQRPopover(lambda initial_text=None: self.open_qr_panel(initial_text, tab=1))
        rect, area = self._anchor_rect_and_area(anchor_rect)
        try:
            self._qr_popover.show_for_text(text, self.settings["qr"], rect, area)
        except ValueError as error:
            if self.window is not None:
                self.window.set_status(f"无法生成二维码：{error}", brief="生成失败")
            return None
        return self._qr_popover

    def show_clipboard_qr(self):
        return self.show_qr_popover(self.clips.clipboard.text())

    def show_totp_popover(self, *, secret_text=None, auto_paste=True):
        if self._totp_popover is None:
            self._totp_popover = QuickTotpPopover(self._ensure_otp_clipboard(), self.open_totp_dialog)
        rect, area = self._anchor_rect_and_area()
        self._totp_popover.open_near(rect, area, self.settings["totp"], secret_text=secret_text, auto_paste=auto_paste)
        return self._totp_popover

    # ---- Host lifecycle actions ----

    def raise_or_launch_main(self):
        if self.ipc.is_connected():
            self.ipc.send({"type": "raise_main"})
            return
        if self.ipc.host_state == "unresponsive":
            self.force_restart_main()
            return
        self._launch_main_process()

    def _launch_main_process(self):
        try:
            _spawn_detached(self.launch_cmd, APP_ROOT)
            if self.window is not None:
                self.window.set_status("正在启动主程序，连接后红叹号将自动恢复。", brief="正在启动…")
        except Exception as error:
            if self.window is not None:
                self.window.set_status(f"启动主程序失败：{error}", brief="启动失败")

    def _launch_main_and_quit_self(self):
        # Close guard pipe, gesture hook, and hotkey BEFORE spawning new main app
        # so the new host sees no stale companion and spawns a fresh floating ball.
        self.cleanup()
        try:
            _spawn_detached(self.launch_cmd, APP_ROOT)
        except Exception:
            pass
        QtWidgets.QApplication.quit()

    def graceful_restart_main(self, *, quit_self=False):
        self._restart_quit_self = bool(quit_self)
        if not self.ipc.is_connected():
            if self.host_pid and _is_pid_alive(self.host_pid):
                self.force_restart_main(quit_self=quit_self)
            elif quit_self:
                self._launch_main_and_quit_self()
            else:
                self._launch_main_process()
            return
        self._restarting_pid = self.host_pid
        self._restart_ticks = 0
        self.ipc.send({"type": "request_restart"})
        if self.window is not None:
            msg = "正在重启主程序与悬浮球，等待安全保存并退出…" if quit_self else "正在温和重启主程序，等待安全保存并退出…"
            self.window.set_status(msg, brief="正在重启…")
        self._restart_timer.start()

    def restart_all(self):
        self.graceful_restart_main(quit_self=True)

    def _poll_graceful_restart(self):
        self._restart_ticks += 1
        pid = self._restarting_pid
        if not pid or not _is_pid_alive(pid):
            self._restart_timer.stop()
            self._restarting_pid = None
            quit_self = self._restart_quit_self
            self._restart_quit_self = False
            if quit_self:
                QtCore.QTimer.singleShot(250, self._launch_main_and_quit_self)
            else:
                QtCore.QTimer.singleShot(350, self._launch_main_process)
            return
        if self._restart_ticks >= 34:  # ~10.2 seconds
            self._restart_timer.stop()
            self._restarting_pid = None
            quit_self = self._restart_quit_self
            self._restart_quit_self = False
            self.force_restart_main(
                reason="主程序超过 10 秒仍未退出，可能被未保存任务阻塞或已卡死。",
                quit_self=quit_self,
            )

    def force_restart_main(self, reason=None, *, quit_self=False):
        box = QtWidgets.QMessageBox(None)
        box.setWindowFlags(box.windowFlags() | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setWindowTitle("强制重启主程序与悬浮球" if quit_self else "强制重启主程序")
        prefix = f"{reason}\n\n" if reason else ""
        box.setText(f"{prefix}确定要强制结束主程序并重新启动吗？\n主程序当前未保存的进度可能会丢失。")
        box.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        if box.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        pid = self.host_pid
        if pid and _is_pid_alive(pid):
            _force_kill_pid(pid)
        if self.window is not None:
            self.window.set_status("已结束旧主程序，正在重新拉起…", brief="正在重启…")
        if quit_self:
            QtCore.QTimer.singleShot(450, self._launch_main_and_quit_self)
        else:
            QtCore.QTimer.singleShot(450, self._launch_main_process)

    def quit_companion_only(self):
        self.cleanup()
        QtWidgets.QApplication.quit()

    def quit_all(self):
        if self.ipc.is_connected():
            self.ipc.send({"type": "request_quit_all"})
            QtCore.QTimer.singleShot(180, self.quit_companion_only)
        else:
            self.quit_companion_only()

    def gestures_menu_state(self):
        if self.gestures is None:
            return False, False
        return self.gestures.is_enabled(), self.gestures.is_paused()

    def toggle_gestures_paused(self):
        if self.gestures is None:
            return
        paused = self.gestures.toggle_paused()
        if self.window is not None:
            if paused:
                self.window.set_status("已临时暂停全局鼠标手势，右键恢复。", brief="手势已暂停")
            else:
                self.window.set_status("已恢复全局鼠标手势。", brief="手势已恢复")

    def cleanup(self):
        self._restart_timer.stop()
        if self.gestures is not None:
            self.gestures.stop()
            self.gestures = None
        self.ipc.stop()
        if self._guard_server.isListening():
            self._guard_server.close()
        if self.hotkey_manager is not None:
            try:
                self.hotkey_manager.activated.disconnect(self.locate_ball)
            except Exception:
                pass
            self.hotkey_manager.close()
            self.hotkey_manager.deleteLater()
            self.hotkey_manager = None
        if self._qr_popover is not None:
            self._qr_popover.close()
            self._qr_popover.deleteLater()
            self._qr_popover = None
        if self._totp_popover is not None:
            self._totp_popover.close_and_clear()
            self._totp_popover.deleteLater()
            self._totp_popover = None
        if self._otp_clipboard is not None:
            self._otp_clipboard.clear_owned()
            self._otp_clipboard.deleteLater()
            self._otp_clipboard = None
        self.clips.listen(False)
        if self._galaxy_overlay is not None:
            self._galaxy_overlay.hide()
            self._galaxy_overlay.deleteLater()
            self._galaxy_overlay = None
        if self.window is not None:
            self.window.hide()
            self.window.deleteLater()
            self.window = None


def _notify_existing_companion(pipe_name, *, visible=False, locate=False):
    guard_name = companion_guard_pipe_name(pipe_name)
    probe = QtNetwork.QLocalSocket()
    probe.connectToServer(guard_name)
    if not probe.waitForConnected(220):
        return False
    payload = json.dumps({"visible": bool(visible), "locate": bool(locate)}).encode("utf-8")
    probe.write(payload)
    probe.flush()
    probe.waitForBytesWritten(150)
    probe.disconnectFromServer()
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Quick Workbench Floating Ball Companion")
    parser.add_argument("--pipe", default="")
    parser.add_argument("--host-pid", type=int, default=0)
    parser.add_argument("--launch-cmd", default="")
    parser.add_argument("--visible", type=int, default=1)
    parser.add_argument("--anchor", default="")
    parser.add_argument("--locate", action="store_true")
    args = parser.parse_args(argv)

    os.chdir(APP_ROOT)
    pipe_name = args.pipe or workbench_pipe_name(APP_ROOT)

    app = QtWidgets.QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    if _notify_existing_companion(pipe_name, visible=bool(args.visible), locate=args.locate):
        return 0

    launch_cmd = None
    if args.launch_cmd:
        try:
            parsed = json.loads(args.launch_cmd)
            if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                launch_cmd = parsed
        except Exception:
            pass

    initial_anchor = None
    if args.anchor and "," in args.anchor:
        try:
            ax, ay = args.anchor.split(",", 1)
            initial_anchor = [int(ax), int(ay)]
        except ValueError:
            pass

    proxy = CompanionPluginProxy(
        pipe_name,
        host_pid=args.host_pid or None,
        launch_cmd=launch_cmd,
        initial_visible=bool(args.visible),
        initial_anchor=initial_anchor,
    )
    proxy.start()
    app.aboutToQuit.connect(proxy.cleanup)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
