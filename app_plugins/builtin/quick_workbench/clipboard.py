"""Local clipboard history with encrypted retention for pinned items."""
from base64 import b64decode, b64encode
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path

from model.AIProviderKeys import _dpapi
from model.ClipboardHelper import INTERNAL_CLIPBOARD_MIME
from model.SensitiveData import redact_sensitive_text
from qt_compat import QtCore, QtGui, QtWidgets


CLIP_FILE = "clipboard-history.dpapi"
DEFAULT_LIMIT = 10
MAX_LIMIT = 24
MAX_TEXT = 32000
MAX_FILES = 32
MAX_IMAGE_PIXELS = 4_200_000
MAX_IMAGE_BYTES = 2 * 1024**2
MAX_TOTAL_BYTES = 8 * 1024**2
DEFAULT_PREVIEW = 170


@dataclass(frozen=True)
class Clip:
    key: str
    kind: str
    value: str | tuple | bytes
    size: int
    locked: bool = False


def make_clip(kind, value, locked=False):
    if kind == "text":
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
            return None
        if redact_sensitive_text(value) != value or ("-----BEGIN " in value and "PRIVATE KEY-----" in value):
            return None
        if value.strip().casefold().startswith("otpauth://totp/"):
            return None
        raw = value.encode("utf-8", errors="replace")
    elif kind == "files":
        if not isinstance(value, (list, tuple)) or not 0 < len(value) <= MAX_FILES:
            return None
        if any(not isinstance(item, str) or len(item) > 2048 or not Path(item).is_absolute() for item in value):
            return None
        value = tuple(dict.fromkeys(value))
        raw = json.dumps(value, ensure_ascii=True).encode()
    elif kind == "image":
        if not isinstance(value, bytes) or len(value) > MAX_IMAGE_BYTES or not value.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        raw = value
    else:
        return None
    return Clip(hashlib.sha256(kind.encode() + b":" + raw).hexdigest(), kind, value, len(raw), locked is True)


def _private_mime(mime):
    if mime.hasFormat(INTERNAL_CLIPBOARD_MIME):
        return True
    for name in mime.formats():
        code = name.casefold()
        if "excludeclipboardcontentfrommonitorprocessing" in code or "keepass" in code or "concealedtype" in code:
            return True
        if "canincludeinclipboardhistory" in code and bytes(mime.data(name)).rstrip(b"\x00") == b"":
            return True
    return False


def clip_from_mime(mime):
    if mime is None or _private_mime(mime):
        return None
    if mime.hasUrls():
        files = [url.toLocalFile() for url in mime.urls() if url.isLocalFile() and url.toLocalFile()]
        if files:
            return make_clip("files", files)
    if mime.hasImage():
        image = mime.imageData()
        if isinstance(image, QtGui.QPixmap):
            image = image.toImage()
        if isinstance(image, QtGui.QImage) and not image.isNull() and image.width() * image.height() <= MAX_IMAGE_PIXELS:
            encoded = QtCore.QBuffer()
            encoded.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
            if image.save(encoded, "PNG", 70):
                return make_clip("image", bytes(encoded.data()))
        return None
    return make_clip("text", mime.text()) if mime.hasText() else None


def clip_mime(clip):
    mime = QtCore.QMimeData()
    mime.setData(INTERNAL_CLIPBOARD_MIME, b"1")
    if clip.kind == "text":
        mime.setText(clip.value)
    elif clip.kind == "files":
        # Only well-defined copyable file URLs, never the source's cut/move action.
        mime.setUrls([QtCore.QUrl.fromLocalFile(path) for path in clip.value])
    else:
        image = QtGui.QImage.fromData(clip.value, "PNG")
        if image.isNull():
            return None
        mime.setImageData(image)
    return mime


def copy_clip(clip, clipboard):
    mime = clip_mime(clip)
    if mime is None:
        return False
    clipboard.setMimeData(mime)
    return True


class ClipboardHistory:
    def __init__(self):
        self.limit = DEFAULT_LIMIT
        self.items = []

    def _fits(self, items):
        return len(items) <= self.limit and sum(item.size for item in items) <= MAX_TOTAL_BYTES

    def trim(self):
        while not self._fits(self.items):
            remove = next((i for i in range(len(self.items) - 1, -1, -1) if not self.items[i].locked), None)
            if remove is None:
                break
            self.items.pop(remove)

    def add(self, clip):
        if clip is None:
            return False
        existing = next((item for item in self.items if item.key == clip.key), None)
        if existing is not None:
            return False
        proposed = [clip, *self.items]
        while not self._fits(proposed):
            remove = next((i for i in range(len(proposed) - 1, 0, -1) if not proposed[i].locked), None)
            if remove is None:
                return False
            proposed.pop(remove)
        self.items = proposed
        return True

    def get(self, key):
        return next((item for item in self.items if item.key == key), None)

    def toggle_lock(self, key):
        for i, item in enumerate(self.items):
            if item.key == key:
                self.items[i] = replace(item, locked=not item.locked)
                self.trim()
                return True
        return False

    def delete(self, key, *, confirm_locked=False):
        item = self.get(key)
        if item is None or (item.locked and not confirm_locked):
            return False
        self.items.remove(item)
        return True

    def clear_unlocked(self):
        old_count = len(self.items)
        self.items = [item for item in self.items if item.locked]
        return len(self.items) != old_count

    def serialized(self, *, locked_only=False):
        return json.dumps({"version": 1, "items": [
            {"kind": entry.kind, "locked": entry.locked,
             "value": b64encode(entry.value).decode("ascii") if entry.kind == "image" else entry.value}
            for entry in self.items if entry.locked or not locked_only
        ]}, ensure_ascii=True).encode("utf-8")

    def load(self, content, *, locked_only=False):
        data = json.loads(content)
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("items"), list):
            raise ValueError("不支持的剪贴板存储格式。")
        restored = []
        for entry in data["items"][:MAX_LIMIT]:
            if not isinstance(entry, dict):
                continue
            if locked_only and entry.get("locked") is not True:
                continue
            kind, value = entry.get("kind"), entry.get("value")
            if kind == "image":
                if not isinstance(value, str) or len(value) > (MAX_IMAGE_BYTES * 4 // 3 + 4):
                    continue
                value = b64decode(value, validate=True)
            item = make_clip(kind, value, entry.get("locked"))
            if item and not any(duplicate.key == item.key for duplicate in restored):
                restored.append(item)
        self.items = restored
        self.trim()


class ClipboardCollection(QtCore.QObject):
    def __init__(self, context, changed):
        super().__init__()
        self.context = context
        self.changed = changed
        self.history = ClipboardHistory()
        self.clipboard = QtWidgets.QApplication.clipboard()
        self.listening = self.persist_unlocked = False
        self._saved = ()
        self.save_timer = QtCore.QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(320)
        self.save_timer.timeout.connect(self.flush)

    def listen(self, active):
        if bool(active) == self.listening:
            return
        self.listening = bool(active)
        if self.listening:
            self.clipboard.dataChanged.connect(self._read)
        else:
            self.clipboard.dataChanged.disconnect(self._read)

    def _read(self):
        if self.listening and self.history.add(clip_from_mime(self.clipboard.mimeData())):
            self.updated()

    def configure(self, limit, persist_unlocked, *, initial=False):
        self.persist_unlocked = persist_unlocked
        self.history.limit = limit
        if initial:
            try:
                file = self.context.storage.file(CLIP_FILE)
                if file.exists() and file.path.stat().st_size <= MAX_TOTAL_BYTES * 2:
                    disk = ClipboardHistory()
                    disk.limit = MAX_LIMIT
                    disk.load(_dpapi(file.read_bytes(), decrypt=True))
                    self._saved = tuple((item.key, item.locked) for item in disk.items)
                    self.history.items = [item for item in disk.items if item.locked or persist_unlocked]
            except (OSError, RuntimeError, ValueError):
                self.context.log("快捷工作台：无法读取加密剪贴板记录。")
        self.history.limit = max(limit, sum(item.locked for item in self.history.items))
        self.history.trim()
        self.updated()

    def _signature(self):
        return tuple((item.key, item.locked) for item in self.history.items if item.locked or self.persist_unlocked)

    def updated(self, *, immediate=False):
        saved = True
        if self._signature() != self._saved:
            if immediate:
                saved = self.flush()
            else:
                self.save_timer.start()
        self.changed()
        return saved

    def flush(self):
        self.save_timer.stop()
        current = self._signature()
        if current == self._saved:
            return True
        try:
            file = self.context.storage.file(CLIP_FILE)
            if current:
                file.write_bytes(_dpapi(self.history.serialized(locked_only=not self.persist_unlocked)))
            else:
                file.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError):
            # Do not log content and never fall back to plaintext.
            self.context.log("快捷工作台：剪贴板记录未能加密保存。")
            return False
        else:
            self._saved = current
            return True

    def stop(self):
        self.listen(False)
        self.flush()
        self.history.items.clear()
