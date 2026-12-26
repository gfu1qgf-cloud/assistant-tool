"""Explicit preview, sender approval and recipient consent for Drive ownership."""
from collections import Counter

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from .ownership import (ITEM_STATUS, PURPOSE, RESOURCE, folder_id,
                        run_transfer, summarize)

EMAIL_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 1
READY_ROLE = EMAIL_ROLE + 1
READ_ONLY = {'scan', 'receive_scan'}


class OwnershipDialog(QtWidgets.QDialog):
    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context = context
        self.handle = self.plan = self.bindings = None
        self.operation = None
        self.stopping = self.received_outcome = False
        self.task_watch = QtCore.QTimer(self)
        self.task_watch.setInterval(500)
        self.task_watch.timeout.connect(self.recover_terminal_task)
        self.authorization_page = None
        self.setWindowTitle('Google Drive · 批量转移所有权')
        self.resize(870, 560)
        box = QtWidgets.QVBoxLayout(self)
        intro = self._label(
            '只转移选中目录内旧账号拥有的原文件，保留文件 ID 和链接，不下载、不复制。'
            '发起转移时选两个个人 Gmail；如果邀请已发出，只选接收账号，再点「只用新账号查邀请」。')
        box.addWidget(intro)
        settings = QtWidgets.QFormLayout()
        self.source_account = QtWidgets.QComboBox()
        self.target_account = QtWidgets.QComboBox()
        self.account_controls = []
        for title, combo in (('发起账号（仅发起时需要）', self.source_account), ('接收账号（新）', self.target_account)):
            row = QtWidgets.QHBoxLayout()
            row.addWidget(combo, 1)
            authorize = QtWidgets.QPushButton('补授权…')
            authorize.clicked.connect(lambda _checked, picker=combo: self.open_accounts(picker.currentData()))
            self.account_controls.append((combo, authorize))
            row.addWidget(authorize)
            settings.addRow(title, row)
        self.root = QtWidgets.QLineEdit()
        self.root.setPlaceholderText('粘贴 Google Drive 文件夹链接')
        settings.addRow('要转移的文件夹', self.root)
        self.identity = self._label('扫描时向 Google 核对实际登录的两个账号。')
        settings.addRow('账号身份', self.identity)
        box.addLayout(settings)
        actions = QtWidgets.QHBoxLayout()
        self.accounts = QtWidgets.QPushButton('添加 Google 账号…')
        self.scan = QtWidgets.QPushButton('扫描可发起项目')
        self.scan.setToolTip('用旧账号扫描可转移的原文件，为「批量发起」准备清单。')
        self.invite = QtWidgets.QPushButton('批量发起…')
        self.receive_scan = QtWidgets.QPushButton('只用新账号查邀请')
        self.accept = QtWidgets.QPushButton('新账号批量接收…')
        self.cancel = QtWidgets.QPushButton('停止后续操作')
        for widget in (self.accounts, self.scan, self.invite, self.receive_scan, self.accept, self.cancel):
            actions.addWidget(widget)
        box.addLayout(actions)
        self.summary = self._label('只读扫描不会修改云端。若关闭或重启，可重新扫描同一目录恢复当前状态。')
        box.addWidget(self.summary)
        self.table = QtWidgets.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['文件／文件夹', '当前状态', '文件 ID'])
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.resizeSection(2, 190)
        box.addWidget(self.table, 1)
        self.status = self._label('')
        box.addWidget(self.status)
        self.root.textChanged.connect(self.invalidate)
        self.source_account.currentIndexChanged.connect(self.invalidate)
        self.target_account.currentIndexChanged.connect(self.invalidate)
        self.accounts.clicked.connect(lambda: self.open_accounts())
        self.scan.clicked.connect(self.start_scan)
        self.receive_scan.clicked.connect(self.start_receive_scan)
        self.invite.clicked.connect(self.start_invite)
        self.accept.clicked.connect(self.start_accept)
        self.cancel.clicked.connect(self.stop)
        self.update_buttons()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_accounts()

    def refresh_accounts(self):
        if self.handle is not None:
            return
        combos = (self.source_account, self.target_account)
        selected = tuple(combo.currentData() for combo in combos)
        ready_before = tuple(combo.currentData(READY_ROLE) for combo in combos)
        message = ''
        try:
            rows = self.context.google_account_choices(PURPOSE, include_unready=True)
            rows = [row for row in rows if row['email'].casefold().endswith(('@gmail.com','@googlemail.com'))]
            defaults = self.context.google_account_defaults(PURPOSE)
        except Exception as error:
            rows = []
            defaults = {}
            message = str(error)
        else:
            if len({row['email'].casefold() for row in rows}) < 2:
                message = '发起转移才需要两个账号；已发邀请只用接收账号即可查询并接收。'
        counts = Counter(row['email'].casefold() for row in rows)
        for role, combo, key in zip(('source', 'target'), combos, selected):
            with QtCore.QSignalBlocker(combo):
                combo.clear()
                combo.addItem('请选择账号', None)
                for row in sorted(rows, key=lambda v:(v['email'].casefold(),v.get('client',''),v['id'])):
                    email = row['email']
                    name = row.get('label')
                    label = f'{name}（{email}）' if name and name != email else email
                    if counts[email.casefold()] > 1:
                        label += f" · {row.get('client') or '登录配置'}"
                    ready = row['ready'] is True
                    if not ready:
                        label += ' · 待授权'
                    combo.addItem(label, row['id'])
                    combo.setItemData(combo.count()-1, email.casefold(), EMAIL_ROLE)
                    combo.setItemData(combo.count()-1, ready, READY_ROLE)
                combo.setCurrentIndex(max(0, combo.findData(key or defaults.get(role))))
        ready_after = tuple(combo.currentData(READY_ROLE) for combo in combos)
        if selected != tuple(combo.currentData() for combo in combos) or ready_before != ready_after:
            self.invalidate()
        else:
            self.update_buttons()
        if message:
            self.status.setText(message)
        elif any(before is False and after is True for before, after in zip(ready_before, ready_after)):
            self.status.setText('授权成功，已保留所选账号。')

    @staticmethod
    def _label(text):
        label = WrappedHint(text)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def invalidate(self, *_args):
        self.plan = self.bindings = None
        self.table.setRowCount(0)
        self.identity.setText('发起时核对两账号；仅接收时只核对新账号。')
        self.summary.setText('已发邀请？选择接收账号、填写这次转移的文件夹，再点「只用新账号查邀请」。')
        self.status.clear()
        self.update_buttons()

    def update_buttons(self):
        idle = self.handle is None
        self.root.setEnabled(idle)
        self.accounts.setEnabled(idle)
        for combo, authorize in self.account_controls:
            combo.setEnabled(idle)
            ready = combo.currentData(READY_ROLE) is True
            authorize.setEnabled(idle and bool(combo.currentData()))
            authorize.setText('重新授权…' if ready else '补授权…')
        source, target = self.source_account.currentData(), self.target_account.currentData()
        distinct = self._distinct_selection()
        missing = self._missing_authorizations()
        have_target = bool(target and self.target_account.currentData(READY_ROLE) is True)
        if idle and source and target and not distinct:
            self.status.setText('发起账号和接收账号必须不同。')
        if idle and self.plan is None:
            self.identity.setText(f'{"、".join(missing)}尚未授权网盘转移，请点账号旁边的「补授权」。' if missing else
                                  '发起时核对两账号；仅接收时只核对新账号。')
        self.scan.setEnabled(bool(idle and distinct and not missing and self.root.text().strip()))
        eligible = (idle and distinct and not missing and self.plan and self.plan['source'] is not None
                    and not self.plan.get('stopped'))
        self.receive_scan.setEnabled(bool(idle and have_target and self.root.text().strip()))
        statuses = {row['status'] for row in self.plan['rows']} if self.plan else set()
        self.invite.setEnabled(bool(eligible and 'ready' in statuses))
        self.accept.setEnabled(bool(idle and have_target and self.plan and not self.plan.get('stopped')
                                    and 'pending' in statuses))
        self.cancel.setEnabled(not idle and not self.stopping)

    def open_accounts(self, account_id=None):
        try:
            page = self.context.open_google_authorization(PURPOSE, parent=self, account_id=account_id)
            if page is not self.authorization_page:
                self.authorization_page = page
                page.accounts_changed.connect(self.refresh_accounts)
        except Exception as error:
            self.status.setText(str(error))

    def _bindings(self):
        source, target = self.source_account.currentData(), self.target_account.currentData()
        if not self._distinct_selection():
            raise ValueError('请在此窗口选择两个不同的账号。')
        missing = self._missing_authorizations()
        if missing:
            raise ValueError('、'.join(missing) + '尚未授权，请先点账号旁边的「补授权」。')
        requests = {}
        for role, label, key in (('source','发起账号',source), ('target','接收账号',target)):
            try:
                requests[f'{role}_ref'] = self.context.prepare_google_account(PURPOSE, account_id=key)
            except ValueError as error:
                raise ValueError(f'{label}：{error}') from None
        return requests

    def _missing_authorizations(self):
        return [role for role, combo in (('发起账号', self.source_account), ('接收账号', self.target_account))
                if combo.currentData() and combo.currentData(READY_ROLE) is not True]

    def _distinct_selection(self):
        source, target = self.source_account.currentData(), self.target_account.currentData()
        return bool(source and target and source != target and
                    self.source_account.currentData(EMAIL_ROLE) != self.target_account.currentData(EMAIL_ROLE))

    def start_scan(self):
        if self.handle is not None:
            return
        self.invalidate()
        try:
            root = folder_id(self.root.text())
            bindings = self._bindings()
            self.submit('scan', bindings, root=root)
            self.bindings = bindings
        except Exception as error:
            self.status.setText(str(error))

    def _recipient_binding(self):
        key = self.target_account.currentData()
        if not key or self.target_account.currentData(READY_ROLE) is not True:
            raise ValueError('请选择已授予网盘权限的接收账号。')
        return {'target_ref': self.context.prepare_google_account(PURPOSE, account_id=key)}

    def start_receive_scan(self):
        if not self.receive_scan.isEnabled():
            return
        self.invalidate()
        try:
            root = folder_id(self.root.text())
            bindings = self._recipient_binding()
            self.submit('receive_scan', bindings, root=root, expected_email=self.target_account.currentData(EMAIL_ROLE))
            self.bindings = bindings
        except Exception as error:
            self.status.setText(str(error))

    def start_invite(self):
        self.confirm('invite', 'ready')

    def start_accept(self):
        self.confirm('accept', 'pending')

    def confirm(self, operation, expected):
        plan = self.plan
        if self.handle is not None or not plan or plan.get('stopped'):
            return
        count = sum(row['status'] == expected for row in plan['rows'])
        if not count:
            return
        title = '确认发起所有权转移' if operation == 'invite' else '以新账号确认接收所有权'
        explanation = ('这一步会给新账号编辑权限并发起所有权邀请，Google 可能逐项发送邮件。'
                       if operation == 'invite' else
                       '我确认有权代表新账号接收这批文件。接收后旧账号降为编辑者，新账号会承担相应存储占用。')
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        accounts = (f"{plan['source']['email']} → {plan['target']['email']}" if operation == 'invite' else
                    f"仅用接收账号：{plan['target']['email']}")
        box.setText(f"{accounts}\n"
                    f"文件夹 ID：{plan['root']}\n本次最多处理 {count} 项。\n\n"
                    f'{explanation}\n已写入的操作不会因停止而撤销。')
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        if box.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            bindings = self._bindings() if operation == 'invite' else self._recipient_binding()
            root = folder_id(self.root.text())
            if (plan is not self.plan or not self.bindings or any(self.bindings.get(key) != value
                    for key, value in bindings.items()) or root != plan['root']):
                self.invalidate()
                raise ValueError('所选账号或目录已变更，请重新扫描。')
            extra = {'root': root, 'expected_email': self.target_account.currentData(EMAIL_ROLE)} if operation == 'accept' else {}
            self.submit(operation, bindings, plan=plan, **extra)
        except Exception as error:
            self.status.setText(str(error))

    def submit(self, operation, bindings, **values):
        title = {'scan': '只读扫描', 'invite': '发起所有权邀请',
                 'receive_scan': '只用接收账号查询邀请', 'accept': '接收并核对所有权'}[operation]
        handle = self.context.submit_background_task(title='网盘所有权 · '+title, runner=run_transfer,
            payload={**bindings, **values, 'operation': operation}, kind='network',
            resources=[RESOURCE], retryable=False)
        self.handle = handle
        self.operation = operation
        self.stopping = self.received_outcome = False
        handle.completed.connect(self.completed)
        handle.failed.connect(self.failed)
        handle.progressChanged.connect(self.report)
        handle.finished.connect(self._task_finished)
        self.task_watch.start()
        self.status.setText('后台执行：'+title)
        self.update_buttons()

    def report(self, message, _percent):
        if not self.stopping:
            self.status.setText(message)

    def completed(self, plan):
        self.plan = plan
        receiver_only = plan['source'] is None
        self.identity.setText(f"仅接收：{plan['target']['email']}" if receiver_only else
                              f"旧：{plan['source']['email']}    →    新：{plan['target']['email']}")
        free = plan['free_bytes']
        size = plan['estimated_bytes']/1024**3
        quota = f'扫描时估算待转移占用 {size:.2f} GiB；新账号余量 '
        quota += '未返回' if free is None else f'{free/1024**3:.2f} GiB'
        if free is not None and plan['estimated_bytes'] > free:
            quota += '（可能不足，建议先腾出空间）'
        self.summary.setText(summarize(plan)+'\n'+quota+'。以 Google 实际配额为准。')
        # Full plan stays intact; limit widget allocations for very large folders.
        visible = sorted(plan['rows'], key=lambda row: row['status'] not in {
            'unknown','blocked','changed','moved','deferred','foreign_unreadable','receive_unreadable','pending'})[:500]
        self.table.setRowCount(len(visible))
        for index, row in enumerate(visible):
            for column, text in enumerate((row['name'], ITEM_STATUS[row['status']], row['id'])):
                item = QtWidgets.QTableWidgetItem(text)
                if row.get('detail'):
                    item.setToolTip(row['detail'])
                self.table.setItem(index, column, item)
        extra = '（大目录仅显示前 500 项，优先显示异常）' if len(plan['rows']) > 500 else ''
        guidance = ('这里只显示新账号能看到的邀请；普通共享不等于所有权邀请。'
                    if receiver_only else '转移后可点「只用新账号查邀请」复核，不需要旧凭据。')
        if receiver_only and not any(row['status'] == 'pending' for row in plan['rows']):
            guidance = '该目录没有可接收的邀请。要发起转移，请点「扫描可发起项目」。'
        elif not receiver_only and any(row['status'] == 'ready' for row in plan['rows']):
            guidance = '有原文件可发起转移。请点「批量发起…」，核对后确认。'
        self.status.setText(plan.get('stopped') or '已核对本次结果。'+extra+guidance)
        self.received_outcome = True
        self.update_buttons()

    def failed(self, message):
        self.status.setText(message+' 请先重新扫描；不会自动重试。')
        if self.plan:
            self.plan['stopped'] = message
        self.received_outcome = True
        self.update_buttons()

    @QtCore.pyqtSlot()
    def _task_finished(self):
        self.handle = None
        self.operation = None
        self.stopping = False
        self.task_watch.stop()
        self.update_buttons()

    def recover_terminal_task(self):
        handle = self.handle
        if handle is None or handle.isSettled() is not True:
            return
        if not self.received_outcome:
            self.invalidate()
            self.status.setText('后台任务已结束，未收到结果。请重新扫描核对。')
        self._task_finished()

    def stop(self):
        self.recover_terminal_task()
        handle = self.handle
        if handle is None or self.stopping:
            return
        self.stopping = True
        message = '正在停止只读扫描，等待当前 Google 请求结束。' if self.operation in READ_ONLY else (
            '正在停止，等待当前 Google 请求结束。已完成的云端操作会保留。')
        self.status.setText(message)
        self.update_buttons()
        handle.requestInterruption()
