from qt_compat import QtCore, QtGui, QtWidgets
from model.AIProviderKeys import _dpapi
from .gpu import HOST, NON_TERMINABLE, check_key, management_job


class GpuPanel(QtWidgets.QWidget):
    def __init__(self, plugin):
        super().__init__()
        self.plugin, self.handle = plugin, None
        self.keyfile = plugin.context.storage.file("management-key.dpapi")
        layout = QtWidgets.QVBoxLayout(self)
        note = QtWidgets.QLabel("GPU 管理 Key 仅用于 Packet 的普通按需实例。查实时库存、小时价和实例，可填入 SSH 地址或明确终止。"
                                "创建实例请在控制台确认价格及单实例公钥选项；插件不会自动添加账户级公钥或开机。")
        note.setWordWrap(True)
        layout.addWidget(note)
        key_row = QtWidgets.QHBoxLayout()
        layout.addLayout(key_row)
        self.key = QtWidgets.QLineEdit()
        self.key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("GPU 管理 Key（默认只在本次运行使用）")
        self.key.setMaxLength(220)
        key_row.addWidget(self.key, 1)
        self.save = QtWidgets.QPushButton("加密记住")
        self.save.clicked.connect(self._save)
        key_row.addWidget(self.save)
        self.forget = QtWidgets.QPushButton("移除本机 Key")
        self.forget.clicked.connect(self._forget)
        key_row.addWidget(self.forget)
        self.refresh_button = QtWidgets.QPushButton("刷新库存和实例")
        self.refresh_button.clicked.connect(lambda: self._submit("refresh"))
        key_row.addWidget(self.refresh_button)
        layout.addWidget(QtWidgets.QLabel("GPU · 实时库存与费率"))
        self.offers = self._table(("GPU", "显存", "可用数量", "美元/小时", "2 小时参考"))
        layout.addWidget(self.offers, 1)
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
        self.terminate = QtWidgets.QPushButton("终止所选实例…")
        self.terminate.clicked.connect(self._terminate)
        buttons.addWidget(self.terminate)
        self.status = QtWidgets.QLabel("只读查询不会启动实例。")
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        try:
            if self.keyfile.exists():
                self.key.setText(check_key(_dpapi(self.keyfile.read_bytes(), decrypt=True).decode("ascii")))
        except (OSError, RuntimeError, ValueError):
            self.status.setText("无法解密本机保存的 Key，请重新在本机输入。")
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

    def _selected(self):
        row = self.instances.currentRow()
        item = self.instances.item(row, 0)
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None

    def update_buttons(self):
        active = not self.busy
        self.key.setEnabled(active)
        self.save.setEnabled(active)
        self.forget.setEnabled(active)
        self.refresh_button.setEnabled(active)
        row = self._selected()
        self.ssh.setEnabled(active and bool(row))
        self.terminate.setEnabled(active and self.plugin.task is None and bool(
            row and row["status"] != "—" and row["status"] not in NON_TERMINABLE))

    def _ssh(self):
        if row := self._selected():
            self._submit("ssh", row["id"])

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

    def _submit(self, action, identifier=None):
        if self.busy:
            return
        try:
            one_use = [check_key(self.key.text().strip())]
            def runner(payload, ctx):
                return management_job(action, one_use.pop(), payload, ctx)
            self.handle = self.plugin.context.submit_background_task(
                title={"refresh": "Packet.ai · 查询 GPU 库存", "ssh": "Packet.ai · 查询 SSH 地址",
                       "terminate": "Packet.ai · 请求终止实例"}[action],
                runner=runner, payload={"id": identifier}, kind="network", retryable=False)
            self.handle.completed.connect(self._result)
            self.handle.failed.connect(self.status.setText)
            self.handle.finished.connect(lambda: self._finished(one_use))
            self.status.setText("已加入后台任务。")
            self.plugin.dialog.refresh()
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.setText(str(exc))

    def _finished(self, one_use):
        one_use.clear()
        self.handle = None
        self.plugin.dialog.refresh()

    @staticmethod
    def _row(table, values):
        row = table.rowCount()
        table.insertRow(row)
        for column, value in enumerate(values):
            table.setItem(row, column, QtWidgets.QTableWidgetItem(str(value)))
        return table.item(row, 0)

    def _result(self, data):
        if "offers" in data:
            self.offers.setRowCount(0)
            for offer in data["offers"]:
                cents, vram, stock = offer["cents"], offer["vram"], offer["stock"]
                self._row(self.offers, (offer["name"], f"{vram} GB" if vram else "—", "—" if stock is None else stock,
                                       f"${cents / 100:.2f}" if cents is not None else "—",
                                       f"${cents / 50:.2f}" if cents is not None else "—"))
            self.instances.setRowCount(0)
            for row in data["instances"]:
                self._row(self.instances, (row["id"], row["name"], row["gpu"], row["status"])).setData(
                    QtCore.Qt.ItemDataRole.UserRole, row)
            self.status.setText("库存与实例已刷新；实际收费以 Packet 控制台为准。")
        elif "ssh" in data:
            dialog = self.plugin.dialog
            dialog.host.setText(data["ssh"]["host"])
            dialog.user.setText(data["ssh"]["user"])
            dialog.ssh_port.setValue(data["ssh"]["port"])
            self.status.setText("已填入主机、用户名和端口；请在图生视频页选择本机私钥。")
        elif "requested" in data:
            self.status.setText(f"实例 {data['requested']} 的终止请求已受理。请刷新或在控制台确认计费已停止，再撤销临时 Key。")
            self.instances.setRowCount(0)
