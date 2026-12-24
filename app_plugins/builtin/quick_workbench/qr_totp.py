"""Integrated QR code and temporary TOTP helpers & compact popovers for Quick Workbench."""
import math
from pathlib import Path
import re

from model.AppDataStorage import data_file
from model.BackgroundTasks import BackgroundTaskResultError
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.qr_tools.core import MAX_BYTES, generate as generate_qr, load_image as load_qr_image, recognize as recognize_qr
from app_plugins.builtin.temporary_totp.core import TotpError, TotpSession, code_at, parse_input


HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ECC_CHOICES = (("L · 低", "L"), ("M · 中", "M"), ("Q · 较高", "Q"), ("H · 最高", "H"))
MODE_CHOICES = (("自动", "AUTO"), ("仅数字", "NUMERIC"), ("大写字母和数字", "ALPHANUMERIC"), ("UTF-8 字节", "BYTE"))
TOTP_ALG_CHOICES = (("SHA-1", "SHA1"), ("SHA-256", "SHA256"), ("SHA-512", "SHA512"))
TOTP_DIGIT_CHOICES = (6, 7, 8)

DEFAULT_QR_SETTINGS = {
    "ecc": "M",
    "mode": "AUTO",
    "version": 0,
    "scale": 8,
    "border": 4,
    "foreground": "#000000",
    "background": "#ffffff",
}
DEFAULT_TOTP_SETTINGS = {
    "algorithm": "SHA1",
    "digits": 6,
    "period": 30,
}


def normalize_qr_settings(raw):
    data = raw if isinstance(raw, dict) else {}
    ecc = data.get("ecc", DEFAULT_QR_SETTINGS["ecc"])
    if ecc not in {"L", "M", "Q", "H"}:
        ecc = DEFAULT_QR_SETTINGS["ecc"]
    mode = data.get("mode", DEFAULT_QR_SETTINGS["mode"])
    if mode not in {"AUTO", "NUMERIC", "ALPHANUMERIC", "BYTE"}:
        mode = DEFAULT_QR_SETTINGS["mode"]
    version = data.get("version", DEFAULT_QR_SETTINGS["version"])
    version = max(0, min(40, version)) if type(version) is int else DEFAULT_QR_SETTINGS["version"]
    scale = data.get("scale", DEFAULT_QR_SETTINGS["scale"])
    scale = max(2, min(24, scale)) if type(scale) is int else DEFAULT_QR_SETTINGS["scale"]
    border = data.get("border", DEFAULT_QR_SETTINGS["border"])
    border = max(0, min(16, border)) if type(border) is int else DEFAULT_QR_SETTINGS["border"]
    fg = data.get("foreground", DEFAULT_QR_SETTINGS["foreground"])
    bg = data.get("background", DEFAULT_QR_SETTINGS["background"])
    if not (isinstance(fg, str) and HEX_COLOR_RE.fullmatch(fg)):
        fg = DEFAULT_QR_SETTINGS["foreground"]
    if not (isinstance(bg, str) and HEX_COLOR_RE.fullmatch(bg)):
        bg = DEFAULT_QR_SETTINGS["background"]
    if fg.casefold() == bg.casefold():
        fg, bg = DEFAULT_QR_SETTINGS["foreground"], DEFAULT_QR_SETTINGS["background"]
    return {
        "ecc": ecc,
        "mode": mode,
        "version": version,
        "scale": scale,
        "border": border,
        "foreground": fg,
        "background": bg,
    }


def validate_qr_colors(foreground, background):
    fg = (foreground or "").strip()
    bg = (background or "").strip()
    if not HEX_COLOR_RE.fullmatch(fg) or not HEX_COLOR_RE.fullmatch(bg):
        raise ValueError("二维码前景和背景颜色请输入 #RRGGBB 格式（例如 #000000）。")
    if fg.casefold() == bg.casefold():
        raise ValueError("二维码前景色和背景色不能相同。")
    return fg, bg


def normalize_totp_settings(raw):
    data = raw if isinstance(raw, dict) else {}
    alg = data.get("algorithm", DEFAULT_TOTP_SETTINGS["algorithm"])
    if alg not in {"SHA1", "SHA256", "SHA512"}:
        alg = DEFAULT_TOTP_SETTINGS["algorithm"]
    digits = data.get("digits", DEFAULT_TOTP_SETTINGS["digits"])
    if type(digits) is not int or digits not in TOTP_DIGIT_CHOICES:
        digits = DEFAULT_TOTP_SETTINGS["digits"]
    period = data.get("period", DEFAULT_TOTP_SETTINGS["period"])
    period = max(1, min(3600, period)) if type(period) is int else DEFAULT_TOTP_SETTINGS["period"]
    return {"algorithm": alg, "digits": digits, "period": period}


def is_otpauth_totp(text):
    return isinstance(text, str) and text.strip().casefold().startswith("otpauth://totp/")


def run_qr_scan(payload, context):
    files = tuple(dict.fromkeys(map(Path, payload["files"])))
    result = {
        "paths": [],
        "values": [],
        "totp_uri": None,
        "failures": [],
        "completed": 0,
        "brief": "已识别二维码",
    }
    for index, path in enumerate(files, 1):
        context.check_canceled()
        context.report(f"识别二维码 {index}/{len(files)} · {path.name}", (index - 1) * 100 // max(1, len(files)))
        try:
            if not path.is_absolute():
                raise ValueError("只接收本地图片。")
            safe = no_reparse(path, path.anchor)
            if not safe.is_file() or safe.stat().st_size > MAX_BYTES:
                raise ValueError("图片不存在或超过 16 MB。")
            with data_file(safe).open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            image = load_qr_image(raw)
            values = recognize_qr(image, context.check_canceled)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            message = f"{path.name}：{error}"
            result["failures"].append(message)
            context.log(message)
            continue
        if not values:
            message = f"{path.name}：未识别到有效二维码。"
            result["failures"].append(message)
            context.log(message)
            continue
        result["paths"].append(str(safe))
        result["completed"] += 1
        for value in values:
            if is_otpauth_totp(value):
                if result["totp_uri"] is None:
                    result["totp_uri"] = value.strip()
            elif value not in result["values"]:
                result["values"].append(value)
    if result["totp_uri"]:
        result["brief"] = "已载入 TOTP"
        result["summary"] = "已识别到 TOTP 二维码，已直接打开临时验证码（未写入剪贴板历史）。"
    elif result["values"]:
        result["brief"] = f"已识别 {len(result['values'])} 条" if len(result["values"]) > 1 else "二维码已复制"
        result["summary"] = f"本地扫码成功，已复制 {len(result['values'])} 条结果到剪贴板（未自动打开链接）。"
    else:
        result["brief"] = "未识别二维码"
        result["summary"] = "未在所选图片中识别到二维码；可打开二维码面板使用裁剪或 AI 辅助。"
    if result["failures"] and result["completed"]:
        result["summary"] += f" {len(result['failures'])} 项未完成，请查看详情。"
    context.log(result["summary"])
    if result["failures"] and not result["completed"]:
        raise BackgroundTaskResultError(result["summary"], result)
    return result


def _place_near(widget, anchor_rect, area):
    widget.adjustSize()
    w, h = widget.width(), widget.height()
    right = area.right() - anchor_rect.right()
    left = anchor_rect.left() - area.left()
    x = round(anchor_rect.right() + 12 if right >= w + 12 or right >= left else anchor_rect.left() - 12 - w)
    y = round(anchor_rect.center().y() - h / 2)
    x = max(area.left() + 6, min(x, area.right() - w - 6))
    y = max(area.top() + 6, min(y, area.bottom() - h - 6))
    widget.move(x, y)


class QuickQRPopover(QtWidgets.QFrame):
    """Lightweight floating QR preview card next to the workbench orb."""

    def __init__(self, on_open_panel, parent=None):
        super().__init__(
            parent,
            QtCore.Qt.WindowType.Tool | QtCore.Qt.WindowType.FramelessWindowHint | QtCore.Qt.WindowType.WindowStaysOnTopHint,
        )
        self._on_open_panel = on_open_panel
        self._artifact = None
        self._text = ""
        self.setObjectName("quickQrPopover")
        self.setStyleSheet(
            "#quickQrPopover { background:#111D30; border:1px solid #506D91; border-radius:10px; }"
            "QLabel { color:#EBF8FF; background:transparent; }"
            "#qrSub { color:#879DB8; font-size:11px; }"
            "QPushButton { color:#DAE9FA; background:#1A2B43; border:1px solid #44627E;"
            " border-radius:5px; padding:4px 8px; }"
            "QPushButton:hover { color:#FFFFFF; background:#27445E; border-color:#69F7D7; }"
            "#qrClose { background:transparent; border:none; color:#9EB6D0; padding:2px 6px; }"
            "#qrClose:hover { color:#FFD1D3; background:#583644; }"
        )
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)
        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("二维码预览", self)
        title.setStyleSheet("color:#B6E7FF; font-weight:600;")
        close_btn = QtWidgets.QPushButton("×", self)
        close_btn.setObjectName("qrClose")
        close_btn.setFixedSize(24, 22)
        close_btn.clicked.connect(self.hide)
        header.addWidget(title)
        header.addStretch()
        header.addWidget(close_btn)
        layout.addLayout(header)
        self.image_label = QtWidgets.QLabel(self)
        self.image_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.image_label.setFixedSize(224, 224)
        self.image_label.setStyleSheet("background:#FFFFFF; border-radius:6px;")
        layout.addWidget(self.image_label, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self.caption = QtWidgets.QLabel(self)
        self.caption.setObjectName("qrSub")
        self.caption.setWordWrap(True)
        self.caption.setMaximumWidth(236)
        layout.addWidget(self.caption)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(5)
        self.copy_btn = QtWidgets.QPushButton("复制图片", self)
        self.save_btn = QtWidgets.QPushButton("保存 PNG", self)
        self.panel_btn = QtWidgets.QPushButton("生成面板…", self)
        self.copy_btn.clicked.connect(self._copy)
        self.save_btn.clicked.connect(self._save)
        self.panel_btn.clicked.connect(self._open_full)
        for btn in (self.copy_btn, self.save_btn, self.panel_btn):
            row.addWidget(btn)
        layout.addLayout(row)

    def show_for_text(self, text, qr_settings, anchor_rect, area):
        artifact = generate_qr(text, **normalize_qr_settings(qr_settings))
        self._artifact = artifact
        self._text = text
        pixmap = QtGui.QPixmap()
        pixmap.loadFromData(artifact["png"])
        self.image_label.setPixmap(pixmap.scaled(
            216, 216, QtCore.Qt.AspectRatioMode.KeepAspectRatio, QtCore.Qt.TransformationMode.FastTransformation
        ))
        preview = " ".join(text.split())
        self.caption.setText((preview[:46] + "…") if len(preview) > 46 else preview)
        _place_near(self, anchor_rect, area)
        self.show()
        self.raise_()

    def _copy(self):
        if self._artifact:
            QtWidgets.QApplication.clipboard().setImage(QtGui.QImage.fromData(self._artifact["png"]))
            self.caption.setText("二维码图片已复制到剪贴板。")

    def _save(self):
        if not self._artifact:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "保存二维码", "二维码.png", "PNG (*.png)")
        if not path:
            return
        if not Path(path).suffix:
            path += ".png"
        save = QtCore.QSaveFile(path)
        raw = self._artifact["png"]
        if save.open(QtCore.QIODevice.OpenModeFlag.WriteOnly) and save.write(raw) == len(raw) and save.commit():
            self.caption.setText("已保存 PNG。")
        else:
            self.caption.setText("保存失败：" + save.errorString())

    def _open_full(self):
        text = self._text
        self.hide()
        self._on_open_panel(initial_text=text)

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


class QuickTotpPopover(QtWidgets.QFrame):
    """Disposable in-memory TOTP popover anchored next to the floating orb."""

    def __init__(self, clipboard_guard, on_open_full, parent=None):
        super().__init__(
            parent,
            QtCore.Qt.WindowType.Tool | QtCore.Qt.WindowType.FramelessWindowHint | QtCore.Qt.WindowType.WindowStaysOnTopHint,
        )
        self.guard = clipboard_guard
        self._on_open_full = on_open_full
        self.session = TotpSession()
        self._defaults = dict(DEFAULT_TOTP_SETTINGS)
        self.destroyed.connect(self.session.clear)
        self.setObjectName("quickTotpPopover")
        self.setStyleSheet(
            "#quickTotpPopover { background:#111D30; border:1px solid #506D91; border-radius:10px; }"
            "QLabel { color:#EBF8FF; background:transparent; }"
            "#totpSub { color:#879DB8; font-size:11px; }"
            "QLineEdit { background:#18283F; color:#EBF8FF; border:1px solid #44627E; border-radius:5px; padding:4px 6px; }"
            "QPushButton { color:#DAE9FA; background:#1A2B43; border:1px solid #44627E;"
            " border-radius:5px; padding:4px 8px; }"
            "QPushButton:hover { color:#FFFFFF; background:#27445E; border-color:#69F7D7; }"
            "#totpCode { font-size:24px; font-weight:700; color:#8FF0F9; background:#0D1829;"
            " border:1px solid #497592; border-radius:7px; padding:8px 12px; }"
            "#totpCode:hover { border-color:#69F7D7; color:#FFFFFF; }"
            "#totpClose { background:transparent; border:none; color:#9EB6D0; padding:2px 6px; }"
            "#totpClose:hover { color:#FFD1D3; background:#583644; }"
            "QProgressBar { background:#18283F; border:none; border-radius:3px; height:6px; }"
            "QProgressBar::chunk { background:#69F7D7; border-radius:3px; }"
            "QProgressBar[urgent=\"true\"]::chunk { background:#FB7185; }"
        )
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(6)
        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("临时 TOTP 验证码", self)
        title.setStyleSheet("color:#B6E7FF; font-weight:600;")
        close_btn = QtWidgets.QPushButton("×", self)
        close_btn.setObjectName("totpClose")
        close_btn.setFixedSize(24, 22)
        close_btn.clicked.connect(self.close_and_clear)
        header.addWidget(title)
        header.addStretch()
        header.addWidget(close_btn)
        layout.addLayout(header)
        input_row = QtWidgets.QHBoxLayout()
        self.input = QtWidgets.QLineEdit(self)
        self.input.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.input.setMaxLength(8192)
        self.input.setPlaceholderText("粘贴 Base32 密钥或 otpauth 链接")
        self.input.setInputMethodHints(
            QtCore.Qt.InputMethodHint.ImhHiddenText
            | QtCore.Qt.InputMethodHint.ImhSensitiveData
            | QtCore.Qt.InputMethodHint.ImhNoPredictiveText
        )
        self.input.returnPressed.connect(self.generate_from_input)
        self.paste_btn = QtWidgets.QPushButton("粘贴算码", self)
        self.paste_btn.clicked.connect(self.paste_and_generate)
        input_row.addWidget(self.input, 1)
        input_row.addWidget(self.paste_btn)
        layout.addLayout(input_row)
        self.account = QtWidgets.QLabel(self)
        self.account.setObjectName("totpSub")
        self.account.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.account.hide()
        layout.addWidget(self.account)
        self.code_btn = QtWidgets.QPushButton("— — —  — — —", self)
        self.code_btn.setObjectName("totpCode")
        font = QtGui.QFont("Consolas", 22)
        font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
        self.code_btn.setFont(font)
        self.code_btn.setEnabled(False)
        self.code_btn.setToolTip("点击复制验证码（约 20 秒或到期自动清理）")
        self.code_btn.clicked.connect(self.copy_code)
        layout.addWidget(self.code_btn)
        self.progress = QtWidgets.QProgressBar(self)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 30000)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status = QtWidgets.QLabel("只在当前会话生成，关闭即清空。", self)
        self.status.setObjectName("totpSub")
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QtWidgets.QHBoxLayout()
        clear_btn = QtWidgets.QPushButton("清空会话", self)
        clear_btn.clicked.connect(self.clear_session)
        full_btn = QtWidgets.QPushButton("完整窗口…", self)
        full_btn.clicked.connect(self._open_full_dialog)
        footer.addWidget(clear_btn)
        footer.addStretch()
        footer.addWidget(full_btn)
        layout.addLayout(footer)
        self.setFixedWidth(292)
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)

    def open_near(self, anchor_rect, area, totp_defaults, *, secret_text=None, auto_paste=False):
        self._defaults = normalize_totp_settings(totp_defaults)
        _place_near(self, anchor_rect, area)
        self.show()
        self.raise_()
        if secret_text:
            self.load_secret(secret_text)
        elif auto_paste:
            text = self.guard.clipboard.text()
            if text and text.strip():
                self.load_secret(text, silent_error=True)

    def load_secret(self, raw_text, *, silent_error=False):
        self.clear_session()
        try:
            settings = parse_input(
                raw_text,
                algorithm=self._defaults["algorithm"],
                digits=self._defaults["digits"],
                period=self._defaults["period"],
            )
        except TotpError as error:
            if not silent_error:
                self.status.setText(str(error))
            return False
        self.session.settings = settings
        self.input.setText("")
        if settings.label:
            self.account.setText(settings.label)
            self.account.show()
        self.timer.start()
        if self._tick() is None:
            return False
        self.status.setText("点击验证码即可安全复制；关闭即销毁密钥。")
        return True

    def generate_from_input(self):
        self.load_secret(self.input.text())

    def paste_and_generate(self):
        self.load_secret(self.guard.clipboard.text())

    def _tick(self):
        settings = self.session.settings
        if settings is None:
            return None
        try:
            code, remaining, _counter = code_at(settings)
        except TotpError as error:
            self.clear_session()
            self.status.setText(str(error))
            return None
        split = 3 if len(code) == 6 else 4
        self.code_btn.setText(code[:split] + " " + code[split:])
        self.code_btn.setEnabled(True)
        self.progress.setRange(0, settings.period * 1000)
        self.progress.setValue(max(1, math.ceil(remaining * 1000)))
        urgent = remaining <= 5
        if self.progress.property("urgent") != urgent:
            self.progress.setProperty("urgent", urgent)
            self.progress.style().unpolish(self.progress)
            self.progress.style().polish(self.progress)
        return code, remaining

    def copy_code(self):
        current = self._tick()
        if current is None:
            return
        try:
            ms = self.guard.copy_code(*current)
        except (ValueError, RuntimeError):
            self.status.setText("复制失败，请重试。")
            return
        self.status.setText(f"已复制验证码，约 {math.ceil(ms / 1000)} 秒后自动清理。")

    def clear_session(self):
        self.timer.stop()
        self.session.clear()
        self.input.setText("")
        self.account.clear()
        self.account.hide()
        self.code_btn.setText("— — —  — — —")
        self.code_btn.setEnabled(False)
        self.progress.setValue(0)
        self.status.setText("只在当前会话生成，关闭即清空。")

    def close_and_clear(self):
        self.clear_session()
        self.hide()

    def _open_full_dialog(self):
        self.close_and_clear()
        self._on_open_full()

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.close_and_clear()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        self.clear_session()
        event.accept()
