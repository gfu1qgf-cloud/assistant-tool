from functools import partial
from pathlib import Path

from model.MediaStorage import require_media_output
from model.AppDataStorage import require_managed_file
from model.SensitiveData import redact_sensitive_text
from qt_compat import QtCore, QtGui, QtWidgets
from .client import ssh_arguments
from .gpu_ui import GpuPanel
from .workflow import bind, choices, read_graph, suggested


FIELDS = {"image": "参考图", "text": "正向提示词", "output": "保存 MP4 的节点", "seconds": "时长（秒）",
          "frames": "帧数（24 fps）", "width": "宽度", "height": "高度"}


def label(text, *, wrap=True):
    widget = QtWidgets.QLabel(text)
    widget.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    return widget


class PacketDialog(QtWidgets.QDialog):
    def __init__(self, plugin, parent):
        super().__init__(parent)
        self.plugin = plugin
        self.setWindowTitle("Packet.ai 云端视频")
        self.resize(770, 680)
        self.graph = None
        self.last_folder = None
        self.profile_file = plugin.context.storage.file("connection.json")
        try:
            data = self.profile_file.read_json()
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, OSError, RuntimeError, ValueError):
            data = {}
        layout = QtWidgets.QVBoxLayout(self)
        tabs = QtWidgets.QTabWidget()
        layout.addWidget(tabs)
        video = QtWidgets.QWidget()
        tabs.addTab(video, "图生视频")
        self.gpu = GpuPanel(plugin)
        tabs.addTab(self.gpu, "GPU 管理")
        content = QtWidgets.QVBoxLayout(video)
        content.addWidget(label("通过 SSH 使用已有 ComfyUI：选参考图、填提示词，自动收取带音轨的竖屏 MP4。无需 Packet Key。"))
        connection = QtWidgets.QGroupBox("SSH 连接")
        content.addWidget(connection)
        connection_form = QtWidgets.QFormLayout(connection)
        self.host = QtWidgets.QLineEdit(str(data.get("host", "")))
        self.host.setPlaceholderText("GPU 控制台给出的 SSH 主机名或 IP")
        self.user = QtWidgets.QLineEdit(str(data.get("user", "ubuntu")))
        self.ssh_port = self._number(1, 65535, 22, data.get("ssh_port"))
        self.comfy_port = self._number(1, 65535, 8188, data.get("comfy_port"))
        connection_form.addRow("主机", self.host)
        connection_form.addRow("用户名", self.user)
        connection_form.addRow("SSH 端口", self.ssh_port)
        connection_form.addRow("远端 ComfyUI 端口", self.comfy_port)
        self.identity = self._path(connection_form, "本机 SSH 私钥", data.get("identity", ""))
        self.check = QtWidgets.QPushButton("测试连接")
        self.check.clicked.connect(partial(self._submit, "check"))
        connection_form.addRow("", self.check)

        generation = QtWidgets.QGroupBox("生成设置")
        content.addWidget(generation, 1)
        form = QtWidgets.QFormLayout(generation)
        self.source = self._path(form, "参考图", "", "图片 (*.png *.jpg *.jpeg *.webp)")
        self.target = self._path(form, "下载目录", data.get("directory", ""), directory=True)
        self.workflow = self._path(form, "可信工作流 · API JSON", data.get("workflow", ""), "JSON (*.json)")
        self.workflow.textChanged.connect(self._load_graph)
        self.prompt = QtWidgets.QPlainTextEdit()
        self.prompt.setPlaceholderText("描述画面运动和要生成的声音，例如：瀑布持续落下，只有真实的水声，没有音乐。")
        self.prompt.setMinimumHeight(78)
        form.addRow("提示词", self.prompt)
        dimensions = QtWidgets.QHBoxLayout()
        self.seconds = self._number(2, 15, 6, data.get("seconds"))
        self.width = self._number(128, 1536, 576, data.get("width"), 32)
        self.height = self._number(160, 2048, 1024, data.get("height"), 32)
        for text, widget in (("秒", self.seconds), ("宽", self.width), ("高", self.height)):
            dimensions.addWidget(label(text))
            dimensions.addWidget(widget)
        form.addRow("竖屏 / 时长", dimensions)
        self.mapping = {}
        self.map_toggle = QtWidgets.QCheckBox("显示工作流参数映射")
        self.map_panel = QtWidgets.QWidget()
        map_form = QtWidgets.QFormLayout(self.map_panel)
        for kind, name in FIELDS.items():
            combo = self.mapping[kind] = QtWidgets.QComboBox()
            map_form.addRow(name, combo)
            combo.currentIndexChanged.connect(self._update_dimensions)
        self.map_panel.hide()
        self.map_toggle.toggled.connect(self.map_panel.setVisible)
        form.addRow(self.map_toggle)
        form.addRow(self.map_panel)
        self._load_graph(saved=data.get("fields"))
        actions = QtWidgets.QHBoxLayout()
        content.addLayout(actions)
        self.generate = QtWidgets.QPushButton("生成并下载")
        self.generate.clicked.connect(partial(self._submit, "generate"))
        self.resume = QtWidgets.QPushButton("继续收取")
        self.resume.clicked.connect(partial(self._submit, "resume"))
        self.cancel = QtWidgets.QPushButton("停止本地等待")
        self.cancel.clicked.connect(self._cancel)
        self.clear = QtWidgets.QPushButton("清除未完成记录…")
        self.clear.clicked.connect(self._clear)
        self.open_output = QtWidgets.QPushButton("打开成品目录")
        self.open_output.clicked.connect(lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(self.last_folder))))
        for button in (self.generate, self.resume, self.cancel, self.clear, self.open_output):
            actions.addWidget(button)
        self.status = label("先在远端启动只监听 127.0.0.1 的 ComfyUI，再载入「导出（API）」的可信图生视频工作流。")
        content.addWidget(self.status)
        self.progress = QtWidgets.QProgressBar()
        self.progress.hide()
        content.addWidget(self.progress)
        self.refresh()

    @staticmethod
    def _number(lo, hi, default, stored, step=1):
        box = QtWidgets.QSpinBox()
        box.setRange(lo, hi)
        box.setSingleStep(step)
        box.setValue(stored if type(stored) is int else default)
        return box

    def _path(self, form, caption, value, filters="", directory=False):
        line = QtWidgets.QLineEdit(str(value or ""))
        button = QtWidgets.QPushButton("选择…")
        def browse():
            path = (QtWidgets.QFileDialog.getExistingDirectory(self, caption, line.text()) if directory
                    else QtWidgets.QFileDialog.getOpenFileName(self, caption, line.text(), filters)[0])
            if path:
                line.setText(path)
        button.clicked.connect(browse)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(line, 1)
        row.addWidget(button)
        form.addRow(caption, row)
        return line

    def _load_graph(self, _path=None, *, saved=None):
        try:
            self.graph = read_graph(self.workflow.text().strip())
        except (OSError, ValueError) as exc:
            self.graph = None
            self.workflow.setToolTip(str(exc))
        else:
            self.workflow.setToolTip("加载成功；只使用你信任的工作流。")
        if not isinstance(saved, dict):
            saved = {}
        for kind, combo in self.mapping.items():
            combo.clear()
            combo.addItem("请选择" if kind in {"image", "text", "output"} else "沿用工作流", None)
            if self.graph is None:
                continue
            for key, name in choices(self.graph, kind):
                combo.addItem(name, tuple(key) if isinstance(key, list) else key)
            wanted = saved.get(kind, suggested(self.graph, kind))
            if isinstance(wanted, list):
                wanted = tuple(wanted)
            for index in range(combo.count()):
                data = combo.itemData(index)
                if (tuple(data) if isinstance(data, list) else data) == wanted:
                    combo.setCurrentIndex(index)
                    break
        # Default to seconds over frame count if both were guessed.
        if self.mapping["seconds"].currentData() and self.mapping["frames"].currentData():
            self.mapping["frames"].setCurrentIndex(0)
        self._update_dimensions()

    def _update_dimensions(self, _index=None):
        for kind, box in (("width", self.width), ("height", self.height)):
            editable = self.mapping[kind].currentData() is not None
            box.setEnabled(editable)
            box.setToolTip("写入工作流" if editable else "未映射：使用工作流原设置")
        modifies = self.mapping["seconds"].currentData() is not None or self.mapping["frames"].currentData() is not None
        self.seconds.setToolTip("写入工作流且验收实际时长" if modifies else "仅验收实际时长；生成时长沿用工作流")

    def _profile(self):
        result = {"host": self.host.text().strip(), "user": self.user.text().strip(),
                  "identity": self.identity.text().strip(), "ssh_port": self.ssh_port.value(),
                  "comfy_port": self.comfy_port.value()}
        ssh_arguments(result, 12345)
        return result

    def use_launched_ssh(self, info):
        profile = {"host": info["host"], "user": info["user"], "ssh_port": info["port"], "identity": info["identity"],
                   "comfy_port": 8188}
        ssh_arguments(profile, 12345)
        try:
            previous = self.profile_file.read_json()
        except FileNotFoundError:
            previous = None
        self.profile_file.write_json({**(previous if isinstance(previous, dict) else {}), **profile})
        self.host.setText(profile["host"])
        self.user.setText(profile["user"])
        self.ssh_port.setValue(profile["ssh_port"])
        self.comfy_port.setValue(profile["comfy_port"])
        self.identity.setText(profile["identity"])

    def _pending(self):
        try:
            return self.plugin.receipt.read_json()
        except FileNotFoundError:
            return None

    def _submit(self, action, _checked=False):
        try:
            if action == "resume":
                pending = self._pending()
                if not isinstance(pending, dict):
                    raise ValueError("没有可以继续收取的任务。")
                self.plugin.submit(action, {"receipt": pending})
                return
            profile = self._profile()
            fields = {name: box.currentData() for name, box in self.mapping.items()}
            width, height, seconds = self.width.value(), self.height.value(), self.seconds.value()
            directory = self.target.text().strip()
            if action == "generate":
                if self._pending() is not None:
                    raise ValueError("还有未收取任务。请先继续收取，避免重复生成。")
                graph = read_graph(self.workflow.text().strip())
                try:
                    bind(graph, fields, {})
                except ValueError:
                    self.map_toggle.setChecked(True)
                    raise
                image, prompt = self.source.text().strip(), self.prompt.toPlainText().strip()
                if not Path(image).is_file() or not prompt or len(prompt) > 24000:
                    raise ValueError("请选择有效参考图并填写提示词（最多 24,000 字符）。")
                if redact_sensitive_text(prompt) != prompt:
                    raise ValueError("提示词含疑似凭据，未上传，请删除后重试。")
                if ((fields["width"] and width % 32) or (fields["height"] and height % 32)
                        or (fields["width"] and fields["height"] and width >= height)):
                    raise ValueError("竖屏宽度必须小于高度，且宽高须是 32 的倍数。")
                if not directory or not Path(directory).is_dir():
                    raise ValueError("请选择已有的本地下载目录。")
                directory = str(Path(directory).resolve())
                require_media_output(Path(directory) / "成片.mp4")
                values = {"text": prompt, "width": width, "height": height, "seconds": seconds, "frames": seconds * 24 + 1}
                payload = {"profile": profile, "graph": graph, "fields": fields, "values": values, "image": image,
                           "seconds": seconds, "directory": directory}
            else:
                payload = {"profile": profile}
            self.profile_file.write_json({**profile, "fields": fields, "width": width, "height": height, "seconds": seconds,
                                          "directory": directory, "workflow": self.workflow.text().strip()})
            self.plugin.submit(action, payload)
        except (OSError, ValueError, RuntimeError) as exc:
            self.show_error(str(exc))

    def _cancel(self):
        if self.plugin.task is not None:
            self.plugin.task.manager.cancel(self.plugin.task.task_id)
            self.status.setText("正在停止本地等待，远端任务仍可能在运行。")

    def _clear(self):
        if self.plugin.task is not None:
            return
        if QtWidgets.QMessageBox.question(
                self, "清除本地收取记录", "仅清除本机任务 ID，不会取消远端计算、删除成片或终止实例。继续？",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            require_managed_file(self.plugin.receipt).unlink(missing_ok=True)
        except (OSError, ValueError, RuntimeError) as exc:
            self.show_error(str(exc))
        self.refresh()

    def refresh(self):
        active = self.plugin.task is not None
        available = not active and not self.gpu.busy
        try:
            pending = self._pending() is not None
        except (OSError, ValueError, RuntimeError):
            pending = True
        self.check.setEnabled(available)
        self.generate.setEnabled(available and not pending)
        self.resume.setEnabled(available and pending)
        self.clear.setVisible(pending and not active)
        self.cancel.setEnabled(active)
        self.open_output.setEnabled(self.last_folder is not None)
        if not active:
            self.progress.hide()
        self.gpu.update_buttons()

    def show_progress(self, stage, percent):
        self.status.setText(stage)
        self.progress.setRange(0, 100 if percent is not None else 0)
        if percent is not None:
            self.progress.setValue(percent)
        self.progress.show()

    def show_result(self, result):
        self.status.setText(result["message"] + ("。若不再生成，请到 GPU 管理终止实例。" if result["paths"] else "。"))
        if result["paths"]:
            self.last_folder = Path(result["paths"][0]).parent

    def show_error(self, message):
        self.status.setText(str(message)[:600])
