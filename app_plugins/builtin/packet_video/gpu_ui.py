import time
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AIProviderKeys import _dpapi
from model.AppDataStorage import data_file
from .gpu import HOST, NON_TERMINABLE, RELEASED, check_key, management_job
from .deploy import deploy_environment
from .idle_release import IdleRelease, release_if_idle
from .launch import boot_5090, public_line, read_receipt, refresh_launch
from .ltx_models import LICENSE_URL, TOKEN_URL, check_token, verify_access


class GpuPanel(QtWidgets.QWidget):
    def __init__(self, plugin):
        super().__init__()
        self.plugin, self.handle = plugin, None
        self.policy = None
        self.action = None
        self.keyfile = plugin.context.storage.file("management-key.dpapi")
        self.hf_file = plugin.context.storage.file("huggingface-token.dpapi")
        self.launch_file = plugin.context.storage.file("launch-pending.json")
        self.polls_left = 0
        self.launch_block = ""
        self.instances_stale = False
        layout = QtWidgets.QVBoxLayout(self)
        note = WrappedHint("按 Packet 控制台文档，普通 Pod 点 Stop 仍计 GPU 费，Terminate 才释放 GPU 并清空临时盘。"
                                "持久卷独立计费；插件不会购买或删除持久卷。")
        note.setWordWrap(True)
        layout.addWidget(note)
        key_row = QtWidgets.QHBoxLayout()
        layout.addLayout(key_row)
        self.key = QtWidgets.QLineEdit()
        self.key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("GPU 管理 Key（默认只在本次运行使用）")
        self.key.setMaxLength(220)
        self.key.textChanged.connect(self._key_changed)
        key_row.addWidget(self.key, 1)
        self.save = QtWidgets.QPushButton("加密记住")
        self.save.clicked.connect(self._save)
        key_row.addWidget(self.save)
        self.forget = QtWidgets.QPushButton("移除本机 Key")
        self.forget.clicked.connect(self._forget)
        key_row.addWidget(self.forget)
        self.refresh_button = QtWidgets.QPushButton("查库存与实例")
        self.refresh_button.clicked.connect(lambda: self._submit("refresh"))
        key_row.addWidget(self.refresh_button)
        model_row = QtWidgets.QHBoxLayout()
        layout.addLayout(model_row)
        model_links = QtWidgets.QLabel(f'模型下载授权：<a href="{LICENSE_URL}">开通模型</a> · <a href="{TOKEN_URL}">获取只读 Token</a>')
        model_links.setOpenExternalLinks(True)
        model_row.addWidget(model_links)
        self.hf_token = QtWidgets.QLineEdit()
        self.hf_token.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.hf_token.setMaxLength(253)
        self.hf_token.setPlaceholderText("Hugging Face 只读 Token")
        model_row.addWidget(self.hf_token, 1)
        self.hf_save = QtWidgets.QPushButton("验证并加密记住")
        self.hf_save.clicked.connect(lambda: self._submit("model_save"))
        model_row.addWidget(self.hf_save)
        self.hf_forget = QtWidgets.QPushButton("移除")
        self.hf_forget.setToolTip("仅删除本机 Hugging Face Token，不影响 Packet 管理 Key 或实例")
        self.hf_forget.clicked.connect(self._forget_hf)
        model_row.addWidget(self.hf_forget)
        self.hf_status = WrappedHint("开机前会重新检查模型下载权限；已运行实例的查询和终止不依赖这个 Token。")
        self.hf_status.setWordWrap(True)
        layout.addWidget(self.hf_status)
        layout.addWidget(QtWidgets.QLabel("GPU · 实时库存与费率"))
        self.offers = self._table(("GPU", "显存", "可用数量", "美元/小时", "报价状态"))
        self.offers.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.offers, 1)
        launch_row = QtWidgets.QHBoxLayout()
        layout.addLayout(launch_row)
        self.pool = QtWidgets.QComboBox()
        self.pool.addItem("请先查询 RTX 5090 报价", None)
        self.pool.currentIndexChanged.connect(self.update_buttons)
        launch_row.addWidget(self.pool, 1)
        self.boot = QtWidgets.QPushButton("开机 · RTX 5090…")
        self.boot.clicked.connect(self._confirm_boot)
        launch_row.addWidget(self.boot)
        self.clear_boot = QtWidgets.QPushButton("解除开机核对…")
        self.clear_boot.clicked.connect(self._clear_boot)
        launch_row.addWidget(self.clear_boot)
        storage_note = WrappedHint("持久卷公开参考价：$0.10/GB/月（50 GB ≈ $5，100 GB ≈ $10）。按地区实际报价为准，本次开机不买卷。")
        storage_note.setWordWrap(True)
        layout.addWidget(storage_note)
        layout.addWidget(QtWidgets.QLabel("已创建实例"))
        self.instances = self._table(("实例 ID", "名称", "GPU", "状态"))
        self.instances.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.instances, 1)
        buttons = QtWidgets.QHBoxLayout()
        layout.addLayout(buttons)
        dashboard = QtWidgets.QPushButton("打开 Packet 控制台 ↗")
        dashboard.clicked.connect(lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl(f"https://{HOST}/")))
        buttons.addWidget(dashboard)
        self.ssh = QtWidgets.QPushButton("填入 SSH 连接")
        self.ssh.clicked.connect(self._ssh)
        buttons.addWidget(self.ssh)
        self.prepare = QtWidgets.QPushButton("安装 ComfyUI + LTX")
        self.prepare.setToolTip("仅向所选、已核对 SSH 指纹且使用专用公钥的实例发送本次模型下载所需的只读 Token，不在实例保存。")
        self.prepare.clicked.connect(self._prepare)
        buttons.addWidget(self.prepare)
        self.copy_public = QtWidgets.QPushButton("复制专用公钥")
        self.copy_public.clicked.connect(self._copy_public)
        buttons.addWidget(self.copy_public)
        self.terminate = QtWidgets.QPushButton("终止所选实例…")
        self.terminate.clicked.connect(self._terminate)
        buttons.addWidget(self.terminate)
        idle_row = QtWidgets.QHBoxLayout()
        layout.addLayout(idle_row)
        self.idle_minutes = QtWidgets.QSpinBox()
        self.idle_minutes.setRange(2, 180)
        self.idle_minutes.setValue(10)
        self.idle_minutes.setSuffix(" 分钟")
        idle_row.addWidget(self.idle_minutes)
        self.arm = QtWidgets.QPushButton("为所选实例启用空闲释放…")
        self.arm.clicked.connect(self._arm)
        idle_row.addWidget(self.arm)
        self.disarm = QtWidgets.QPushButton("取消空闲释放")
        self.disarm.clicked.connect(self.stop_policy)
        idle_row.addWidget(self.disarm)
        idle_row.addStretch()
        self.release_status = WrappedHint("默认关闭；只在本程序运行期间管理一台明确指定的实例。")
        self.release_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.release_status.setWordWrap(True)
        layout.addWidget(self.release_status)
        self.idle_timer = QtCore.QTimer(self)
        self.idle_timer.setInterval(5000)
        self.idle_timer.timeout.connect(self._idle_tick)
        self.launch_timer = QtCore.QTimer(self)
        self.launch_timer.setSingleShot(True)
        self.launch_timer.setInterval(8000)
        self.launch_timer.timeout.connect(self._poll_boot)
        self.status = WrappedHint("只读查询不会启动实例。")
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        try:
            if self.keyfile.exists():
                self.key.setText(check_key(_dpapi(self.keyfile.read_bytes(), decrypt=True).decode("ascii")))
        except (OSError, RuntimeError, ValueError):
            self.status.setText("无法解密本机保存的 Key，请重新在本机输入。")
        try:
            if self.hf_file.exists():
                self.hf_token.setText(check_token(_dpapi(self.hf_file.read_bytes(), decrypt=True).decode("ascii")))
                self.hf_status.setText("已加载本机加密保存的模型授权，开机前会重新验证。")
        except (OSError, RuntimeError, ValueError):
            self.hf_status.setText("无法解密本机保存的模型授权，请重新输入 Hugging Face 只读 Token。")
        self.hf_token.textChanged.connect(lambda _: self.update_buttons())
        self.update_buttons()

    @property
    def busy(self):
        return self.handle is not None

    @staticmethod
    def _table(headers):
        table = QtWidgets.QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    def _save(self):
        try:
            self.keyfile.write_bytes(_dpapi(check_key(self.key.text().strip()).encode("ascii")))
            self.status.setText("Key 已按当前 Windows 用户加密保存。")
        except (OSError, RuntimeError, ValueError):
            self.status.setText("无法保存，请核对 Key 格式和本机加密数据目录；未保存明文。")

    def _forget(self):
        self.key.clear()
        self.instances.setRowCount(0)
        self.offers.setRowCount(0)
        try:
            self.keyfile.unlink(missing_ok=True)
            self.status.setText("已移除本机 Key。若要使 Key 失效，还需在 Packet 控制台撤销。")
        except (OSError, RuntimeError, ValueError):
            self.status.setText("本机加密副本无法移除；请先在控制台撤销该 Key。")

    def _forget_hf(self):
        try:
            self.hf_file.unlink(missing_ok=True)
            self.hf_token.clear()
            self.hf_status.setText("已移除本机模型授权副本。如需令 Token 失效，请在 Hugging Face 撤销。")
        except (OSError, RuntimeError, ValueError):
            self.hf_status.setText("本机加密副本无法移除；可前往 Hugging Face 撤销该 Token。")

    def _has_model_token(self):
        try:
            check_token(self.hf_token.text().strip())
            return True
        except RuntimeError:
            return False

    def _selected(self):
        row = self.instances.currentRow()
        item = self.instances.item(row, 0)
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None

    def update_buttons(self):
        active = not self.busy
        model_token = self._has_model_token()
        self.key.setEnabled(active)
        self.save.setEnabled(active)
        self.forget.setEnabled(active)
        self.refresh_button.setEnabled(active)
        self.hf_token.setEnabled(active)
        self.hf_save.setEnabled(active and model_token)
        self.hf_forget.setEnabled(active)
        row = None if self.instances_stale else self._selected()
        self.ssh.setEnabled(active and bool(row))
        self.prepare.setEnabled(active and self.plugin.task is None and model_token and bool(
            row and row["status"] in {"running", "active"}))
        self.terminate.setEnabled(active and self.plugin.task is None and bool(
            row and row["status"] != "—" and row["status"] not in NON_TERMINABLE))
        self.arm.setEnabled(active and self.plugin.task is None and bool(row and row["status"] in {"running", "active"}))
        self.disarm.setEnabled(self.policy is not None)
        self.idle_minutes.setEnabled(self.policy is None and active)
        try:
            pending = read_receipt(self.launch_file) is not None
        except (OSError, ValueError, RuntimeError):
            pending = True
        quote = self.pool.currentData()
        self.pool.setEnabled(active)
        self.boot.setEnabled(active and self.plugin.task is None and model_token and not pending and not self.launch_block
                             and bool(quote and quote["stock"]))
        self.boot.setToolTip(self.launch_block or ("" if model_token else "先输入模型下载授权，避免租卡后不能下载。"))
        self.clear_boot.setVisible(pending)
        self.clear_boot.setEnabled(active)

    def _key_changed(self, _):
        self.launch_block = ""
        self.instances_stale = False
        self.instances.setToolTip("")
        self.pool.clear()
        self.pool.addItem("请先查询 RTX 5090 报价", None)
        self.offers.setRowCount(0)
        self.instances.setRowCount(0)
        self.launch_timer.stop()
        self.polls_left = 0
        if self.policy is not None:
            self._disarm("管理 Key 已变更，原空闲释放授权已取消。")

    def _confirm_boot(self):
        quote = self.pool.currentData()
        if not self.boot.isEnabled() or not quote:
            return
        cents = quote["cents"]
        prompt = QtWidgets.QMessageBox(self)
        prompt.setWindowTitle("确认按小时开机")
        prompt.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        prompt.setText(f"1 × RTX 5090（32 GB） · {quote['region']}\n"
                       f"报价：${cents/100:.2f}/小时，钱包需至少 ${quote['hold']/100:.2f}。\n"
                       f"可用数量：{quote['stock']}。按用时计费，终止才释放 GPU。\n"
                       "只有模型权限复核通过才会开机。不会安装账户级公钥或购买存储。"
                       "核对实例 SSH 后，点「安装 ComfyUI + LTX」即可部署，不用在终端再次输入 Token。")
        prompt.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.Cancel)
        proceed = prompt.button(QtWidgets.QMessageBox.StandardButton.Yes)
        proceed.setText("确认开机")
        prompt.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        if prompt.exec() == QtWidgets.QMessageBox.StandardButton.Yes:
            self._submit("boot", profile={"quote": quote, "confirmed": True})

    def _copy_public(self):
        identity = Path(self.plugin.dialog.identity.text())
        try:
            root = Path.home() / ".ssh" / "packet-video"
            if identity.parent.resolve() != root.resolve() or not identity.name.startswith("assistant-5090-"):
                raise ValueError
            with data_file(identity.with_suffix(".pub")).open("rb") as stream:
                data = stream.read(512).decode("ascii")
            line = public_line(data)
        except (OSError, ValueError, RuntimeError):
            self.status.setText("当前没有可复制的专用公钥；请先核对新实例。")
            return
        QtWidgets.QApplication.clipboard().setText(line)
        self.status.setText("已复制公钥。请仅在该实例网页终端内把它加入 SSH 用户的 authorized_keys。")

    def _poll_boot(self):
        if self.polls_left <= 0:
            return
        if self.busy or self.plugin.task is not None:
            self.launch_timer.start()
            return
        self.polls_left -= 1
        self._submit("refresh")

    def _clear_boot(self):
        if self.busy:
            return
        consent = QtWidgets.QMessageBox.question(
            self, "解除开机核对", "请先核对 Packet 实例列表，确认上一次未创建或已终止。"
            "解除只清除本机核对记录，不会停费或删除云端实例。继续？",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        if consent == QtWidgets.QMessageBox.StandardButton.Yes:
            try:
                self.launch_file.unlink(missing_ok=True)
            except (OSError, ValueError, RuntimeError) as exc:
                self.status.setText(str(exc))
            self.launch_timer.stop()
            self.polls_left = 0
            self.update_buttons()

    def _disarm(self, message):
        self.policy = None
        self.idle_timer.stop()
        self.release_status.setText(message)
        self.update_buttons()

    def stop_policy(self):
        if self.action == "idle_terminate" and self.handle is not None:
            self.handle.manager.cancel(self.handle.task_id)
            self._disarm("已停止自动释放等待；若终止请求已发出，请刷新确认，无法撤回。")
        elif self.policy is not None:
            self._disarm("已取消自动释放。")

    def note_video_activity(self):
        if self.policy is not None:
            self.policy.idle_since = None

    def _arm(self):
        row = self._selected()
        if self.busy or self.plugin.task is not None or not row or row["status"] not in {"running", "active"}:
            return
        try:
            check_key(self.key.text().strip())
            profile = self.plugin.dialog._profile()
        except (OSError, ValueError, RuntimeError) as exc:
            self.release_status.setText(str(exc))
            return
        identifier, minutes = row["id"], self.idle_minutes.value()
        answer = QtWidgets.QMessageBox.question(
            self, "允许空闲时释放这一台 GPU",
            f"允许插件在空闲 {minutes} 分钟后终止实例 {identifier}（{profile['host']}）？\n\n"
            "请确认这是本插件独占的按小时实例，且没有其他程序使用或需要保留的临时盘文件。"
            "本插件有未下载成片或远端 ComfyUI 队列非空时不会终止；临时盘会被删除，持久卷不会删除。"
            "退出本程序后此授权失效；不会自动续租。",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            self.policy = IdleRelease(identifier, profile, minutes * 60)
            self.idle_timer.start()
            self._idle_tick()
            self.update_buttons()

    def _idle_tick(self):
        policy = self.policy
        if policy is None:
            return
        if self.busy:
            policy.remaining(blocked=True, now=time.monotonic())
            return
        try:
            blocked = self.plugin.task is not None or self.plugin.receipt.exists()
        except (OSError, ValueError, RuntimeError):
            blocked = True
        remaining = policy.remaining(blocked=blocked, now=time.monotonic())
        if remaining is None:
            self.release_status.setText(f"实例 {policy.identifier} · 有后台操作或未收取成片，暂停倒计时。")
        elif remaining:
            self.release_status.setText(f"实例 {policy.identifier} · {remaining // 60}:{remaining % 60:02d} 后复核并释放。")
        else:
            self.release_status.setText(f"实例 {policy.identifier} · 正在确认 SSH 归属和远端队列。")
            self._submit("idle_terminate", policy.identifier, profile=policy.profile)

    def _ssh(self):
        if row := self._selected():
            self._submit("ssh", row["id"])

    def _prepare(self):
        row = self._selected()
        if not row or not self.prepare.isEnabled():
            return
        try:
            self._submit("deploy", row["id"], profile=self.plugin.dialog._profile())
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.setText(str(exc))

    def _terminate(self):
        row = self._selected()
        if not row or self.plugin.task is not None or self.busy or row["status"] in NON_TERMINABLE | {"—"}:
            return
        if QtWidgets.QMessageBox.question(
                self, "确认终止 Packet 实例",
                f"终止实例 {row['id']}？实例临时磁盘（含未下载的成品）可能永久删除。先确认成片和工作流已保存。",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) == QtWidgets.QMessageBox.StandardButton.Yes:
            self._submit("terminate", row["id"])

    def _submit(self, action, identifier=None, *, profile=None):
        if self.busy:
            return
        one_use, model_use = [], []
        try:
            if action != "model_save":
                one_use.append(check_key(self.key.text().strip()))
            if action in {"boot", "model_save", "deploy"}:
                model_use.append(check_token(self.hf_token.text().strip()))
            receipt = self.plugin.receipt if action == "idle_terminate" else None
            launch_file = self.launch_file
            hf_file = self.hf_file

            def runner(payload, ctx):
                if action == "model_save":
                    token = model_use.pop()
                    verify_access(token, ctx)
                    hf_file.write_bytes(_dpapi(token.encode("ascii")))
                    return {"model_saved": True}
                if action == "deploy":
                    return deploy_environment(one_use.pop(), payload["id"], payload["profile"], model_use.pop(), ctx)
                if action == "idle_terminate":
                    return release_if_idle(one_use.pop(), payload, ctx, receipt)
                if action == "boot":
                    return boot_5090(one_use.pop(), payload["profile"], ctx, launch_file, model_token=model_use.pop())
                if action == "refresh":
                    return refresh_launch(one_use.pop(), payload, ctx, launch_file)
                return management_job(action, one_use.pop(), payload, ctx)
            self.handle = self.plugin.context.submit_background_task(
                title={"refresh": "Packet.ai · 查询 GPU 库存", "ssh": "Packet.ai · 查询 SSH 地址",
                       "terminate": "Packet.ai · 请求终止实例", "idle_terminate": "Packet.ai · 复核并尝试空闲释放",
                       "boot": "Packet.ai · 核对模型权限并开机 RTX 5090",
                       "model_save": "Packet.ai · 验证模型下载权限",
                       "deploy": "Packet.ai · 安装 ComfyUI 和 LTX‑2.5"}[action],
                runner=runner, payload={"id": identifier, "profile": profile}, kind="network", retryable=False)
            self.action = action
            self.handle.completed.connect(self._result)
            if action in {"model_save", "boot", "deploy"}:
                self.handle.progressChanged.connect(lambda stage, _percent: self.status.setText(stage))
            if action == "idle_terminate":
                self.handle.failed.connect(self._release_failed)
            elif action == "boot":
                self.handle.failed.connect(self._boot_failed)
            else:
                self.handle.failed.connect(self.status.setText)
            self.handle.finished.connect(lambda: self._finished(one_use, model_use))
            self.status.setText("已加入后台任务。")
            self.plugin.dialog.refresh()
        except (OSError, RuntimeError, ValueError) as exc:
            one_use.clear()
            model_use.clear()
            if action == "idle_terminate":
                self._release_failed(str(exc))
            else:
                self.status.setText(str(exc))

    def _release_failed(self, message):
        self._disarm("自动释放已解除，未确认 GPU 已停费。请刷新实例状态。")
        self.status.setText(message)
        self.plugin.context.notify("Packet.ai", "未确认 GPU 已停费，请刷新实例状态。")

    def _boot_failed(self, message):
        self.status.setText(message)
        try:
            if read_receipt(self.launch_file):
                self.polls_left = 12   # Read-only reconciliation, never another POST.
        except (OSError, ValueError, RuntimeError):
            pass

    def _finished(self, one_use, model_use):
        one_use.clear()
        model_use.clear()
        self.handle = self.action = None
        self.plugin.dialog.refresh()
        if self.polls_left > 0:
            self.launch_timer.start()

    @staticmethod
    def _row(table, values):
        row = table.rowCount()
        table.insertRow(row)
        for column, value in enumerate(values):
            table.setItem(row, column, QtWidgets.QTableWidgetItem(str(value)))
        return table.item(row, 0)

    def _result(self, data):
        if data.get("model_saved") is True:
            self.hf_status.setText("官方权重下载权限已验证，已为当前 Windows 用户加密保存。")
            self.status.setText("模型下载授权可用；没有租用 GPU。")
        elif data.get("model_deployed") is True:
            self.status.setText("ComfyUI 和官方 LTX‑2.5 权重已就绪；未向公网开放端口。")
        elif "offers" in data:
            self.launch_block = data.get("launch_block") or data.get("instance_error") or data.get("quote_error") or ""
            self.offers.setRowCount(0)
            for offer in data["offers"]:
                cents, vram, stock = offer["cents"], offer["vram"], offer["stock"]
                self._row(self.offers, (offer["name"], f"{vram} GB" if vram else "—", "—" if stock is None else stock,
                                       f"${cents / 100:.2f}" if cents is not None else "—",
                                       offer.get("status", "—")))
            self.instances_stale = bool(data.get("instance_error"))
            self.instances.setToolTip("查询失败：以下是上次结果，不代表当前状态或已经停费。" if self.instances_stale else "")
            if not self.instances_stale:
                self.instances.setRowCount(0)
                for row in data["instances"]:
                    self._row(self.instances, (row["id"], row["name"], row["gpu"], row["status"])).setData(
                        QtCore.Qt.ItemDataRole.UserRole, row)
            errors = [f"{label}：{data[key]}" for key, label in (("instance_error", "实例列表"), ("quote_error", "5090 报价"))
                      if data.get(key)]
            self.status.setText("；".join(errors) or self.launch_block or data.get("quote_status")
                                or "库存与实例已刷新；实际收费以 Packet 控制台为准。")
            previous = self.pool.currentData() or {}
            old = (previous.get("product"), previous.get("region_id")) if previous else None
            self.pool.clear()
            for quote in data.get("quotes", ()):
                self.pool.addItem(
                    f"5090 · {quote['region']} · ${quote['cents']/100:.2f}/小时 · 余 {quote['stock']}", quote)
                if (quote["product"], quote["region_id"]) == old:
                    self.pool.setCurrentIndex(self.pool.count() - 1)
            if self.pool.count() == 0:
                hint = "5090 报价查询失败，见下方原因" if data.get("quote_error") else data.get("quote_status")
                self.pool.addItem(hint or "没有可核对的 RTX 5090 报价", None)
            elif old is None:
                self.pool.setCurrentIndex(next((i for i in range(self.pool.count()) if self.pool.itemData(i)["stock"]), 0))
            self.pool.setToolTip(data.get("quote_status") or data.get("quote_error") or "")
            if "launch_warning" in data:
                self.status.setText(data["launch_warning"])
                self.polls_left = 0
            elif "launched_ssh" in data:
                try:
                    self.plugin.dialog.use_launched_ssh(data["launched_ssh"])
                    self.launch_file.unlink(missing_ok=True)
                    self.polls_left = 0
                    self.status.setText("新 5090 已运行，SSH 已填入。点「复制专用公钥」，仅在本实例网页终端安装，再核对主机指纹。")
                except (OSError, ValueError, RuntimeError):
                    self.status.setText("新实例已运行，但本机连接设置无法保存；请保留开机核对记录。")
                    self.polls_left = 0
            elif row := data.get("launch_row"):
                self.status.setText(f"新实例 {row['id']} · {row['status']}。SSH 未就绪可稍后刷新，不会重复开机。")
                if row["status"] in RELEASED:
                    try:
                        self.launch_file.unlink(missing_ok=True)
                    except (OSError, ValueError, RuntimeError):
                        pass
                    self.polls_left = 0
                elif row["status"] in {"failed", "error"}:
                    self.polls_left = 0
            elif data.get("launch_pending"):
                self.status.setText("上次开机状态待核对，请勿重复租用。")
        elif "booted" in data:
            self.status.setText(f"开机已受理 · 实例 {data['booted']['id']}；正在等待 SSH 地址。")
            self.polls_left = 12
        elif "ssh" in data:
            dialog = self.plugin.dialog
            dialog.host.setText(data["ssh"]["host"])
            dialog.user.setText(data["ssh"]["user"])
            dialog.ssh_port.setValue(data["ssh"]["port"])
            self.status.setText("已填入主机、用户名和端口；请在图生视频页选择本机私钥。")
        elif "requested" in data:
            if self.policy and self.policy.identifier == data["requested"]:
                self._disarm("终止请求已提交；请刷新或打开控制台确认停费。")
                self.plugin.context.notify("Packet.ai", "自动释放请求已受理；请确认实例终止，避免继续计费。")
            self.status.setText(f"实例 {data['requested']} 的终止请求已受理。请刷新或在控制台确认计费已停止，再撤销临时 Key。")
            self.instances.setRowCount(0)
        elif "released" in data:
            self._disarm(f"已确认实例 {data['released']} 终止。持久卷如有保留，仍独立计费。")
            self.plugin.context.notify("Packet.ai", "已确认实例终止；持久卷如有保留，仍独立计费。")
            self.instances.setRowCount(0)
        elif "held" in data and self.policy:
            self.policy.remaining(blocked=True, now=time.monotonic())
            self.release_status.setText(data["held"])
