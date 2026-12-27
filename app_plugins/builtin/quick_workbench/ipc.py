"""Local IPC transport between the main application and the companion floating ball."""
from base64 import b64decode, b64encode
from dataclasses import dataclass
import getpass
import hashlib
import json
from pathlib import Path
import time

from qt_compat import QtCore, QtNetwork
from .clipboard import Clip, make_clip
from .task_progress import TaskIndicator


MAX_IPC_LINE_BYTES = 12 * 1024 * 1024
HEARTBEAT_INTERVAL_MS = 2000
HEARTBEAT_TIMEOUT_SEC = 6.5
RECONNECT_INTERVAL_MS = 1200


def workbench_pipe_name(app_root):
    """Return a stable per-user, per-workspace QLocalServer pipe name."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    resolved = str(Path(app_root).resolve()).lower()
    digest = hashlib.sha1(f"{user}|{resolved}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"assistant-tool-qw-{digest}"


def companion_guard_pipe_name(pipe_name):
    return f"{pipe_name}-companion"


@dataclass(frozen=True)
class RemoteFileOperation:
    """Lightweight metadata mirror of plugin.FileOperation used in the companion process."""
    key: str
    title: str
    description: str
    extensions: frozenset | None
    run_label: str
    choices: tuple = ()
    glyph: str = ""
    kind: str = "media"
    min_files: int = 1
    animate_cut: bool = False

    def matches(self, path):
        is_url = str(path).lower().startswith(("http://", "https://"))
        if is_url:
            return self.key == "galaxy_favorite"
        if self.extensions is None:
            return True
        return Path(path).suffix.casefold() in self.extensions

    def matches_files(self, paths):
        return sum(1 for path in paths if self.matches(path)) >= self.min_files


def serialize_operations(operations):
    rows = []
    for op in operations.values():
        rows.append({
            "key": op.key,
            "title": op.title,
            "description": op.description,
            "extensions": sorted(op.extensions) if op.extensions is not None else None,
            "run_label": op.run_label,
            "choices": [[label, dict(values)] for label, values in op.choices],
            "glyph": op.glyph,
            "kind": op.kind,
            "min_files": op.min_files,
            "animate_cut": bool(op.animate_cut),
        })
    return rows


def deserialize_operations(rows):
    ops = {}
    for row in rows or ():
        if not isinstance(row, dict) or not row.get("key"):
            continue
        exts = row.get("extensions")
        choices = tuple(
            (str(label), dict(values or {}))
            for label, values in (row.get("choices") or ())
        )
        op = RemoteFileOperation(
            key=str(row["key"]),
            title=str(row.get("title", "")),
            description=str(row.get("description", "")),
            extensions=frozenset(exts) if exts is not None else None,
            run_label=str(row.get("run_label", "")),
            choices=choices,
            glyph=str(row.get("glyph", "")),
            kind=str(row.get("kind", "media")),
            min_files=int(row.get("min_files", 1)),
            animate_cut=bool(row.get("animate_cut", False)),
        )
        ops[op.key] = op
    return ops


def serialize_clip(clip):
    if clip.kind == "image":
        value = b64encode(clip.value).decode("ascii")
    elif clip.kind == "files":
        value = list(clip.value)
    else:
        value = clip.value
    return {
        "key": clip.key,
        "kind": clip.kind,
        "value": value,
        "locked": bool(clip.locked),
    }


def deserialize_clip(entry):
    if not isinstance(entry, dict):
        return None
    kind = entry.get("kind")
    value = entry.get("value")
    locked = bool(entry.get("locked", False))
    if kind == "image":
        if not isinstance(value, str):
            return None
        try:
            value = b64decode(value, validate=True)
        except Exception:
            return None
    return make_clip(kind, value, locked)


def serialize_indicator(ind):
    return {
        "running": int(ind.running),
        "queued": int(ind.queued),
        "title": str(ind.title or ""),
        "stage": str(ind.stage or ""),
        "percent": ind.percent,
        "paused": int(ind.paused),
    }


def deserialize_indicator(data):
    if not isinstance(data, dict):
        return TaskIndicator()
    percent = data.get("percent")
    if percent is not None:
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            percent = None
    return TaskIndicator(
        running=int(data.get("running", 0) or 0),
        queued=int(data.get("queued", 0) or 0),
        title=str(data.get("title", "") or ""),
        stage=str(data.get("stage", "") or ""),
        percent=percent,
        paused=int(data.get("paused", 0) or 0),
    )


def _encode_frame(payload):
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class _JsonLineSocketMixin:
    def _init_line_buffer(self):
        self._rx_buffer = bytearray()

    def _drain_frames(self, socket, on_message):
        if socket is None:
            return
        chunk = bytes(socket.readAll())
        if not chunk:
            return
        self._rx_buffer.extend(chunk)
        if len(self._rx_buffer) > MAX_IPC_LINE_BYTES:
            self._rx_buffer.clear()
            return
        while True:
            idx = self._rx_buffer.find(b"\n")
            if idx < 0:
                break
            raw = bytes(self._rx_buffer[:idx])
            del self._rx_buffer[:idx + 1]
            if not raw:
                continue
            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(msg, dict):
                on_message(msg)

    @staticmethod
    def _write_frame(socket, payload):
        if socket is None:
            return False
        if socket.state() != QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            return False
        try:
            data = _encode_frame(payload)
            written = socket.write(data)
            socket.flush()
            return written > 0
        except Exception:
            return False


class WorkbenchHostServer(QtCore.QObject, _JsonLineSocketMixin):
    """Named-pipe server hosted inside the main application process."""

    client_connected = QtCore.Signal()
    client_disconnected = QtCore.Signal()
    message_received = QtCore.Signal(dict)

    def __init__(self, pipe_name, parent=None):
        super().__init__(parent)
        self._init_line_buffer()
        self.pipe_name = pipe_name
        self._server = QtNetwork.QLocalServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._client = None

    def start(self):
        if self._server.isListening():
            return True
        QtNetwork.QLocalServer.removeServer(self.pipe_name)
        return self._server.listen(self.pipe_name)

    def has_client(self):
        return (
            self._client is not None
            and self._client.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState
        )

    def send(self, payload):
        return self._write_frame(self._client, payload)

    def flush_and_stop(self, wait_ms=150):
        client = self._client
        self._client = None
        if client is not None:
            for sig in (client.readyRead, client.disconnected):
                try:
                    sig.disconnect()
                except Exception:
                    pass
            try:
                if client.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
                    client.flush()
                    client.waitForBytesWritten(wait_ms)
                client.disconnectFromServer()
            except Exception:
                pass
            try:
                client.deleteLater()
            except Exception:
                pass
        if self._server.isListening():
            self._server.close()

    def _on_new_connection(self):
        while self._server.hasPendingConnections():
            incoming = self._server.nextPendingConnection()
            if incoming is None:
                continue
            if self._client is not None and self._client is not incoming:
                try:
                    self._client.readyRead.disconnect()
                    self._client.disconnected.disconnect()
                except Exception:
                    pass
                self._client.abort()
                self._client.deleteLater()
            self._client = incoming
            self._rx_buffer.clear()
            self._client.readyRead.connect(self._on_ready_read)
            self._client.disconnected.connect(self._on_client_disconnected)
            self.client_connected.emit()

    def _on_ready_read(self):
        self._drain_frames(self._client, self.message_received.emit)

    def _on_client_disconnected(self):
        sender = self.sender()
        if sender is not self._client:
            return
        self._client.deleteLater()
        self._client = None
        self._rx_buffer.clear()
        self.client_disconnected.emit()


class WorkbenchHostClient(QtCore.QObject, _JsonLineSocketMixin):
    """Named-pipe client with heartbeat & auto-reconnect hosted in the floating-ball process."""

    host_state_changed = QtCore.Signal(str, str)
    message_received = QtCore.Signal(dict)

    def __init__(self, pipe_name, parent=None):
        super().__init__(parent)
        self._init_line_buffer()
        self.pipe_name = pipe_name
        self._socket = QtNetwork.QLocalSocket(self)
        self._socket.connected.connect(self._on_connected)
        self._socket.disconnected.connect(self._on_disconnected)
        self._socket.readyRead.connect(self._on_ready_read)
        self._socket.errorOccurred.connect(self._on_error)

        self._host_state = "offline"
        self._host_detail = "正在连接主程序…"
        self._host_clean_close = False
        self._last_activity = 0.0
        self._running = False

        self._reconnect_timer = QtCore.QTimer(self)
        self._reconnect_timer.setInterval(RECONNECT_INTERVAL_MS)
        self._reconnect_timer.timeout.connect(self._try_connect)

        self._heartbeat_timer = QtCore.QTimer(self)
        self._heartbeat_timer.setInterval(HEARTBEAT_INTERVAL_MS)
        self._heartbeat_timer.timeout.connect(self._send_ping)

        self._watchdog_timer = QtCore.QTimer(self)
        self._watchdog_timer.setInterval(1000)
        self._watchdog_timer.timeout.connect(self._check_heartbeat)

    @property
    def host_state(self):
        return self._host_state

    @property
    def host_detail(self):
        return self._host_detail

    def is_connected(self):
        return (
            self._host_state == "connected"
            and self._socket.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState
        )

    def start(self):
        self._running = True
        self._try_connect()
        self._reconnect_timer.start()
        self._watchdog_timer.start()

    def stop(self):
        self._running = False
        self._reconnect_timer.stop()
        self._heartbeat_timer.stop()
        self._watchdog_timer.stop()
        if self._socket.state() != QtNetwork.QLocalSocket.LocalSocketState.UnconnectedState:
            self._socket.abort()

    def send(self, payload):
        if self._host_state != "connected":
            return False
        return self._write_frame(self._socket, payload)

    def send_raw(self, payload):
        """Send even during initial handshake or unresponsive state."""
        return self._write_frame(self._socket, payload)

    def _set_state(self, state, detail):
        if state == self._host_state and detail == self._host_detail:
            return
        self._host_state = state
        self._host_detail = detail
        self.host_state_changed.emit(state, detail)

    def _try_connect(self):
        if not self._running:
            return
        if self._socket.state() == QtNetwork.QLocalSocket.LocalSocketState.UnconnectedState:
            self._socket.connectToServer(self.pipe_name)

    def _on_connected(self):
        self._rx_buffer.clear()
        self._host_clean_close = False
        self._last_activity = time.monotonic()
        self._heartbeat_timer.start()
        self._set_state("connected", "主程序已连接")
        self.send_raw({"type": "hello", "pid": QtCore.QCoreApplication.applicationPid()})

    def _on_disconnected(self):
        self._heartbeat_timer.stop()
        self._rx_buffer.clear()
        detail = "主程序已退出（离线）" if self._host_clean_close else "主程序已离线"
        self._set_state("offline", detail)

    def _on_error(self, _error):
        if self._socket.state() == QtNetwork.QLocalSocket.LocalSocketState.UnconnectedState:
            if self._host_state != "offline":
                self._set_state("offline", "主程序已离线")

    def _on_ready_read(self):
        self._drain_frames(self._socket, self._handle_message)

    def _handle_message(self, msg):
        self._last_activity = time.monotonic()
        msg_type = msg.get("type")
        if self._host_state == "unresponsive":
            self._set_state("connected", "主程序已恢复响应")
        if msg_type == "pong":
            return
        if msg_type == "host_closing":
            self._host_clean_close = True
            self._set_state("offline", "主程序已退出（离线）")
        elif msg_type == "host_restarting":
            self._host_clean_close = True
            self._set_state("offline", "主程序正在重启…")
        self.message_received.emit(msg)

    def _send_ping(self):
        if self._socket.state() == QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            self.send_raw({"type": "ping", "ts": time.monotonic()})

    def _check_heartbeat(self):
        if self._socket.state() != QtNetwork.QLocalSocket.LocalSocketState.ConnectedState:
            return
        if self._last_activity > 0 and (time.monotonic() - self._last_activity) > HEARTBEAT_TIMEOUT_SEC:
            self._set_state("unresponsive", "主程序无响应，可能已卡死")
