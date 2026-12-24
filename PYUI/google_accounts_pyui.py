"""Core settings page; OAuth is a cancelable host background task, not a UI wait."""
import json
from functools import partial, wraps
from queue import Empty, SimpleQueue
from weakref import ref

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AppDataStorage import data_file
from model.GoogleAccounts import GoogleAccountManager
from model.GoogleAccountAuth import authorize
from model.GooglePermissions import (CORE_SCOPES, IDENTITY_SCOPES, OPTIONS, PREFIX, SERVICES,
                                     scope_name, service_permissions)


class _AuthorizationLinkMailbox:
    def __init__(self):
        self.pending = SimpleQueue()


def _publish_authorization_url(mailbox_ref, url):
    # The background task history can retain its runner after the window closes.
    mailbox = mailbox_ref()
    if mailbox is not None:
        mailbox.pending.put(url)


def open_google_accounts(parent, tasks, *, registry=None, authorization_id=None):
    """Reuse the core settings page in a host-owned modeless account window."""
    dialog = getattr(parent, '_google_accounts_dialog', None)
    if dialog is None:
        dialog = QtWidgets.QDialog(parent)
        dialog.setWindowTitle('Google 账号 · 主程序管理')
        dialog.resize(880, 700)
        layout = QtWidgets.QVBoxLayout(dialog)
        dialog.account_page = GoogleAccountsPage(dialog, tasks=tasks, registry=registry)
        layout.addWidget(dialog.account_page)
        parent._google_accounts_dialog = dialog
    dialog.account_page.reload()
    dialog.show(); dialog.raise_(); dialog.activateWindow()
    if authorization_id and dialog.account_page.handle is None:
        dialog.account_page.begin_add(authorization_id)
    return dialog


def open_google_authorization(parent, tasks, *, manager, authorization_id, account_id=None):
    entry = manager.registry.resolve(authorization_id)
    if entry is None or entry.key != authorization_id or not manager.registry.owner_enabled(entry.owner):
        raise ValueError('此插件没有可用的 Google 账号授权用途。')
    page = getattr(parent, '_google_authorization_page', None)
    if page is None:
        page = GoogleAccountsPage(parent, tasks=tasks, manager=manager, setup_parent=parent)
        page.hide()
        parent._google_authorization_page = page
    if page.handle is not None:
        page.setup_box.open()
        return page
    page.reload()
    if account_id is None:
        page.begin_add(authorization_id, require_purpose=True)
    else:
        page.authorize_account(account_id, authorization_id=authorization_id)
    return page


def guarded(function):
    @wraps(function)
    def call(self, *_args):
        try: return function(self)
        except Exception as error:
            self.show_status(str(error))
    return call


class GoogleAccountsPage(QtWidgets.QWidget):
    accounts_changed = QtCore.pyqtSignal()

    def __init__(self, parent=None, *, tasks=None, manager=None, registry=None, setup_parent=None):
        super().__init__(parent)
        self.manager = manager or GoogleAccountManager(registry=registry)
        self.registry = self.manager.registry
        self.tasks, self.handle, self.loaded = tasks, None, False
        self.rows = {}
        self.reauth = None
        self.required_scopes = set()
        self.link_mailbox = None
        self.authorization_url = ''
        self.link_timer = QtCore.QTimer(self)
        self.link_timer.setInterval(120)
        self.link_timer.timeout.connect(self.receive_authorization_url)
        self.setObjectName('google_accounts_page')
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.label('这里查看账号已保存的权限。要给插件选择账号，请到对应插件的设置。'))
        actions = QtWidgets.QHBoxLayout()
        self.login_button = QtWidgets.QPushButton('＋ 添加账号…', self)
        primary_font = self.login_button.font()
        primary_font.setBold(True)
        self.login_button.setFont(primary_font)
        self.reauthorize_button = QtWidgets.QPushButton('重新授权…', self)
        self.rename_button = QtWidgets.QPushButton('改备注名…', self)
        self.remove_button = QtWidgets.QPushButton('移除…', self)
        self.cancel_button = QtWidgets.QPushButton('取消本次登录', self)
        self.copy_background_link = QtWidgets.QPushButton('复制授权链接', self)
        self.login_button.setToolTip('打开登录引导，从浏览器选择要添加的 Google 账号。')
        for button in (self.login_button, self.reauthorize_button, self.rename_button, self.remove_button):
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(self.copy_background_link)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)
        self.empty_note = self.label('还没有账号。点「＋ 添加账号」，按弹窗提示登录 Google。')
        layout.addWidget(self.empty_note)
        self.accounts = QtWidgets.QTableWidget(0, 3 + len(SERVICES), self)
        self.accounts.setHorizontalHeaderLabels(['账号名字', '授权状态', '登录邮箱', *(name for name, _ in SERVICES)])
        self.accounts.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.accounts.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.accounts.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.accounts.verticalHeader().hide()
        self.accounts.setAlternatingRowColors(True)
        header = self.accounts.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Interactive)
        header.resizeSection(2, 205)
        for column in range(3, self.accounts.columnCount()):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.accounts, 1)

        self.setup_box = QtWidgets.QDialog(setup_parent if setup_parent is not None else self)
        self.setup_box.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        self.setup_box.setMinimumWidth(440)
        setup = QtWidgets.QVBoxLayout(self.setup_box)
        self.setup_heading = self.label('')
        heading_font = self.setup_heading.font()
        heading_font.setBold(True)
        heading_font.setPointSizeF(heading_font.pointSizeF() + 2)
        self.setup_heading.setFont(heading_font)
        setup.addWidget(self.setup_heading)
        self.setup_tip = self.label('')
        setup.addWidget(self.setup_tip)
        self.client_details = QtWidgets.QToolButton(self.setup_box)
        self.client_details.setCheckable(True)
        self.client_details.setText('OAuth 客户端设置…')
        setup.addWidget(self.client_details, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
        self.client_row = QtWidgets.QWidget(self.setup_box)
        row = QtWidgets.QHBoxLayout(self.client_row)
        row.setContentsMargins(0,0,0,0)
        self.clients = QtWidgets.QComboBox(self.client_row)
        self.extra_client_button = QtWidgets.QPushButton('另行导入…', self.client_row)
        row.addWidget(QtWidgets.QLabel('桌面 OAuth 客户端'))
        row.addWidget(self.clients, 1); row.addWidget(self.extra_client_button)
        setup.addWidget(self.client_row)
        self.client_details.toggled.connect(self.client_row.setVisible)
        self.client_row.hide()
        scope_group = QtWidgets.QGroupBox('允许软件访问哪些 Google 服务', self.setup_box)
        self.scope_layout = QtWidgets.QGridLayout(scope_group)
        self.permissions = {}
        self.scope_signature = None
        self.scope_scroll = QtWidgets.QScrollArea(self.setup_box)
        self.scope_scroll.setWidgetResizable(True)
        self.scope_scroll.setWidget(scope_group)
        self.scope_scroll.setMinimumHeight(100)
        self.scope_scroll.setMaximumHeight(176)
        setup.addWidget(self.scope_scroll)
        self.profile_name = QtWidgets.QCheckBox('使用 Google 资料中的显示名字（可选）')
        self.profile_name.setChecked(True)
        setup.addWidget(self.profile_name)
        self.setup_status = self.label('')
        self.setup_status.hide()
        setup.addWidget(self.setup_status)
        controls = QtWidgets.QHBoxLayout()
        controls.addStretch()
        self.dismiss_setup = QtWidgets.QPushButton('返回列表', self.setup_box)
        self.cancel_setup_login = QtWidgets.QPushButton('取消本次登录', self.setup_box)
        self.copy_setup_link = QtWidgets.QPushButton('复制授权链接', self.setup_box)
        self.import_button = QtWidgets.QPushButton('导入 OAuth 客户端 JSON…', self.setup_box)
        self.continue_button = QtWidgets.QPushButton('在浏览器登录 Google', self.setup_box)
        for button in (self.dismiss_setup, self.cancel_setup_login, self.copy_setup_link,
                       self.import_button, self.continue_button):
            button.setAutoDefault(False)
            controls.addWidget(button)
        setup.addLayout(controls)

        self.status = self.label('授权加密保存在本机，不保存 Google 密码。')
        layout.addWidget(self.status)
        self.import_button.clicked.connect(self.import_client)
        self.extra_client_button.clicked.connect(self.import_client)
        self.login_button.clicked.connect(lambda: self.begin_add())
        self.reauthorize_button.clicked.connect(self.begin_reauth)
        self.rename_button.clicked.connect(self.rename_account)
        self.continue_button.clicked.connect(self.login)
        self.dismiss_setup.clicked.connect(self.setup_box.reject)
        self.setup_box.finished.connect(self.setup_closed)
        self.cancel_setup_login.clicked.connect(self.cancel_login)
        self.copy_setup_link.clicked.connect(self.copy_authorization_url)
        self.copy_background_link.clicked.connect(self.copy_authorization_url)
        self.cancel_button.clicked.connect(self.cancel_login)
        self.remove_button.clicked.connect(self.remove_account)
        self.accounts.itemSelectionChanged.connect(self.update_buttons)
        self.clients.currentIndexChanged.connect(self.update_buttons)
        if tasks is not None and hasattr(tasks, 'changed'):
            tasks.changed.connect(self.host_changed)
        self._sync_permissions()
        self.update_buttons()

    @staticmethod
    def label(text):
        widget = WrappedHint(text)
        widget.setWordWrap(True)
        widget.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return widget

    def _sync_permissions(self):
        available = CORE_SCOPES | self.required_scopes
        available |= {scope for entry in self.registry.entries(active_only=True) for scope in entry.definition.scopes}
        if self.reauth:
            available |= set(self.reauth['scopes'])
        available -= IDENTITY_SCOPES
        if available == self.scope_signature: return
        selected = {key for key, box in self.permissions.items() if box.isChecked()}
        while self.scope_layout.count():
            widget = self.scope_layout.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.permissions, self.scope_signature = {}, available

        def add(scope, name, tip, row, column):
            box = QtWidgets.QCheckBox(name)
            box.setToolTip(tip)
            box.setChecked(scope in selected)
            self.permissions[scope] = box
            self.scope_layout.addWidget(box, row, column)

        for row, (service, keys) in enumerate(SERVICES):
            self.scope_layout.addWidget(self.label(service), row, 0)
            for column, key in enumerate(keys, 1):
                add(PREFIX + key, *OPTIONS[key], row, column)
        for row, scope in enumerate(sorted(available - CORE_SCOPES), len(SERVICES)):
            self.scope_layout.addWidget(self.label('其他权限'), row, 0)
            add(scope, scope_name(scope), scope, row, 1)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.loaded:
            self.loaded = True
            self.reload()

    @guarded
    def reload(self):
        self._sync_permissions()
        errors = self.manager.integrate_legacy()
        state = self.manager.snapshot()
        self.loaded = True
        selected = self.clients.currentData()
        blocker = QtCore.QSignalBlocker(self.clients)
        self.clients.clear()
        for item in state['clients']: self.clients.addItem(item['name'], item['id'])
        index = self.clients.findData(selected)
        if index >= 0: self.clients.setCurrentIndex(index)
        del blocker
        account = self.selected_account()
        self.rows = {item['id']:item for item in state['accounts']}
        rows = sorted(state['accounts'], key=lambda item:(not bool(item['email']),item['label'].casefold(),item['email']))
        with QtCore.QSignalBlocker(self.accounts):
            self.accounts.clearContents()
            self.accounts.setRowCount(len(rows))
            for row, item in enumerate(rows):
                granted = set(item['scopes']) - IDENTITY_SCOPES
                status = ('旧授权 · 未核验' if not item['email'] else '已保存授权' if granted else '已登录 · 待补权限')
                per_service = [service_permissions(granted, keys) for _, keys in SERVICES]
                for column, value in enumerate((item['label'], status, item['email'] or '—',
                                                *(summary for summary, _ in per_service))):
                    cell = QtWidgets.QTableWidgetItem(value)
                    if column == 0:
                        cell.setData(QtCore.Qt.ItemDataRole.UserRole, item['id'])
                    if column == 1:
                        if item['email'] and not granted:
                            cell.setToolTip('账号已登录，但尚未授权操作表格或网盘。选中账号点「重新授权」，勾选需要的功能。')
                        else:
                            tip = ('本地记录，不实时验证 Google 令牌。' if item['email'] else
                                   '保留原有独立授权；如需核验身份，请从“添加账号”登录。')
                            other = sorted(granted - CORE_SCOPES)
                            cell.setToolTip(tip + ('\n其他权限：' + '、'.join(map(scope_name, other)) if other else ''))
                    if column >= 3:
                        cell.setToolTip(per_service[column - 3][1])
                    self.accounts.setItem(row,column,cell)
                if account and item['id'] == account['id']:
                    self.accounts.selectRow(row)
        self.empty_note.setVisible(not rows)
        self.update_buttons()
        if errors: self.status.setText('；'.join(errors))
        self.accounts_changed.emit()

    def selected_account(self):
        item = self.accounts.item(self.accounts.currentRow(), 0)
        return self.rows.get(item.data(QtCore.Qt.ItemDataRole.UserRole)) if item else None

    def begin_add(self, authorization_id=None, *, require_purpose=False):
        if self.handle is not None:
            return
        self.reauth = None
        wanted = self.purpose_scopes(authorization_id)
        self.required_scopes = wanted if require_purpose else set()
        self._sync_permissions()
        self.setup_box.setWindowTitle('添加 Google 账号')
        self.profile_name.setChecked(True)
        for key, box in self.permissions.items():
            box.setChecked(key in wanted)
        self.open_setup()

    @guarded
    def begin_reauth(self):
        account = self.selected_account()
        if account and account['email'] and self.handle is None:
            self.authorize_account(account['id'])

    def authorize_account(self, account_id, *, authorization_id=None):
        if self.handle is not None:
            return
        account = self.rows.get(account_id)
        if not account or not account['email']:
            raise ValueError('该账号已移除或未验证身份，请重新选择。')
        index = self.clients.findData(account['client_id'])
        if index < 0:
            raise ValueError('这个账号原用的 OAuth 客户端已不存在，请点「添加账号」重新登录。')
        self.reauth = account
        self.required_scopes = self.purpose_scopes(authorization_id)
        self._sync_permissions()
        self.clients.setCurrentIndex(index)
        self.setup_box.setWindowTitle('重新授权 · '+account['label'])
        self.profile_name.setChecked(True)
        for scope, box in self.permissions.items():
            box.setChecked(scope in self.required_scopes or scope in account['scopes'])
        self.open_setup()

    def purpose_scopes(self, authorization_id):
        if not authorization_id:
            return set()
        entry = self.registry.resolve(authorization_id)
        if not entry or not self.registry.owner_enabled(entry.owner):
            raise ValueError('该 Google 授权用途未启用。')
        return set(entry.definition.scopes)

    def open_setup(self):
        self.client_details.setChecked(False)
        self.setup_status.hide()
        self.update_buttons()
        self.setup_box.adjustSize()
        self.setup_box.open()
        self.focus_setup_action()

    def focus_setup_action(self):
        button = self.continue_button if self.clients.currentData() else self.import_button
        (button if button.isEnabled() else self.dismiss_setup).setFocus()

    def setup_closed(self, _result):
        if self.handle is None:
            self.reauth = None
            self.required_scopes = set()
            self.update_buttons()

    def show_status(self, message):
        self.status.setText(message)
        if self.setup_box.isVisible():
            self.setup_status.setText(message)
            self.setup_status.setVisible(bool(message))

    def receive_authorization_url(self):
        if self.link_mailbox is None:
            return
        try:
            self.authorization_url = self.link_mailbox.pending.get_nowait()
        except Empty:
            return
        self.link_mailbox = None
        self.link_timer.stop()
        self.update_buttons()

    def forget_authorization_url(self):
        self.link_timer.stop()
        self.link_mailbox = None
        self.authorization_url = ''
        self.update_buttons()

    def copy_authorization_url(self):
        if self.handle is not None and self.authorization_url:
            QtWidgets.QApplication.clipboard().setText(self.authorization_url)
            self.show_status('授权链接已复制。请尽快粘贴到本机的其他浏览器中打开，不要转发。')

    def login_progress(self, stage, _percent):
        if self.sender() is self.handle:
            self.show_status(stage)

    def update_setup_tip(self):
        required = '、'.join(scope_name(scope) for scope in sorted(self.required_scopes))
        if self.handle is not None:
            heading = '正在等待浏览器完成登录'
            tip = ('请在浏览器中操作。默认浏览器打不开时，点「复制授权链接」，在本机其他浏览器中打开。'
                   '返回列表不会中断本次登录。')
        elif self.reauth:
            heading = '在浏览器中确认此账号'
            tip = '请选择 '+self.reauth['email']+'。原有权限会保留。'
            if required:
                tip += '本次需要：'+required+'。'
        elif not self.clients.currentData():
            heading = '第一次使用：先导入登录配置'
            tip = '请选择从 Google Cloud 下载的「桌面应用」OAuth 客户端 JSON。只需导入一次，之后可以直接登录其他账号。'
        else:
            heading = '在浏览器中选择要添加的账号'
            tip = (f'登录后请允许：{required}。' if required else
                   '点下方「在浏览器登录 Google」。不勾选也能添加账号，之后可以补充授权。')
        self.setup_heading.setText(heading)
        self.setup_tip.setText(tip)

    def update_buttons(self, *_args):
        busy = self.handle is not None  # Keep ownership until native task finish.
        account = self.selected_account()
        has_client = bool(self.clients.currentData())
        self.update_setup_tip()
        self.client_details.setVisible(has_client and self.reauth is None)
        self.client_details.setEnabled(not busy)
        self.client_row.setVisible(has_client and self.reauth is None and self.client_details.isChecked())
        self.scope_scroll.setVisible(has_client)
        self.profile_name.setVisible(has_client)
        self.import_button.setEnabled(not busy and self.reauth is None)
        self.import_button.setVisible(not busy and not has_client)
        self.import_button.setDefault(not busy and not has_client)
        self.extra_client_button.setEnabled(not busy and self.reauth is None)
        self.clients.setEnabled(not busy and self.reauth is None)
        self.login_button.setEnabled(not busy and self.tasks is not None)
        self.reauthorize_button.setEnabled(bool(not busy and self.tasks is not None and account and account['email']))
        self.rename_button.setEnabled(bool(not busy and account))
        self.continue_button.setEnabled(not busy and self.tasks is not None and has_client)
        self.continue_button.setVisible(not busy and has_client)
        self.continue_button.setDefault(self.continue_button.isEnabled())
        self.dismiss_setup.setText('返回列表' if busy else '取消')
        self.cancel_setup_login.setVisible(busy)
        self.cancel_setup_login.setEnabled(busy)
        for button in (self.copy_setup_link, self.copy_background_link):
            button.setVisible(busy)
            button.setEnabled(busy and bool(self.authorization_url))
        self.profile_name.setEnabled(not busy)
        self.cancel_button.setVisible(busy)
        self.cancel_button.setEnabled(busy)
        self.remove_button.setEnabled(not busy and self.accounts.currentRow() >= 0)
        locked = self.required_scopes | (set(self.reauth['scopes']) if self.reauth else set())
        for key, box in self.permissions.items(): box.setEnabled(not busy and key not in locked)
        if self.tasks is None: self.login_button.setToolTip('请从主程序设置打开，登录交由主程序后台任务管理。')

    @guarded
    def import_client(self):
        parent = self.setup_box if self.setup_box.isVisible() else self
        source, _ = QtWidgets.QFileDialog.getOpenFileName(parent, 'Google Cloud 桌面应用 OAuth 客户端', '', 'JSON (*.json)')
        if not source: return
        with data_file(source).open('r', encoding='utf-8-sig') as stream:
            raw = stream.read(262145)
        if len(raw) > 262144: raise ValueError('客户端 JSON 过大。')
        try: value = json.loads(raw)
        except ValueError: raise ValueError('客户端文件不是有效的 JSON。') from None
        key = self.manager.add_client(value, '桌面客户端 ' + str(self.clients.count() + 1))
        self.reload(); self.clients.setCurrentIndex(self.clients.findData(key))
        self.client_details.setChecked(False)
        self.show_status('登录配置已加密保存。现在可以在浏览器登录 Google。')
        if self.setup_box.isVisible(): self.focus_setup_action()

    @guarded
    def login(self):
        if self.handle is not None: raise ValueError('当前登录尚未结束，请先完成或取消。')
        scopes = {scope for scope, box in self.permissions.items() if box.isChecked()}
        if not self.required_scopes.issubset(scopes):
            raise ValueError('该功能需要授权后才能使用，请重新打开授权窗口。')
        if self.reauth:
            scopes.update(set(self.reauth['scopes']) - IDENTITY_SCOPES)
        explicit_setup = not self.setup_box.isHidden()
        if not scopes and not explicit_setup:
            raise ValueError('请至少勾选一项功能权限。')
        if self.tasks is None or not self.clients.currentData(): raise ValueError('请先导入桌面客户端，并从主程序设置启动登录。')
        if any(item['owner'] == 'google_accounts' and item['status'] in {'queued', 'running', 'canceling'}
               for item in self.tasks.records()):
            raise ValueError('已有 Google 登录在后台处理；请先完成，或在“后台任务”中取消，不重复打开授权。')
        payload = {'client_id': self.clients.currentData(), 'scopes': sorted(scopes),
                   'read_profile_name': explicit_setup and self.profile_name.isChecked()}
        if not scopes:
            payload['identity_only'] = True
        if self.reauth:
            payload.update(expected_account_id=self.reauth['id'], client_id=self.reauth['client_id'])
        mailbox = _AuthorizationLinkMailbox()
        publish_url = partial(_publish_authorization_url, ref(mailbox))
        self.handle = self.tasks.submit(owner='google_accounts', title='Google 账号登录',
            runner=partial(authorize, publish_url=publish_url),
            payload=payload, kind='network',
            execution='parallel', resources=['google-accounts:login'], retryable=False)
        self.link_mailbox = mailbox
        self.link_timer.start()
        self.handle.progressChanged.connect(self.login_progress)
        self.handle.completed.connect(self.completed)
        self.handle.failed.connect(self.failed)
        self.handle.finished.connect(self.finished)
        self.show_status('浏览器打开后，请选择账号并完成 Google 授权。')
        self.update_buttons()

    def completed(self, result):
        self.reload()
        for row in range(self.accounts.rowCount()):
            if self.accounts.item(row,0).data(QtCore.Qt.ItemDataRole.UserRole) == result.get('account_id'):
                self.accounts.selectRow(row)
                break
        self.setup_box.accept()
        self.reauth = None
        self.required_scopes = set()
        self.status.setText('Google 账号及权限已加密保存。使用账号的插件可在自己的设置里选择。')

    def failed(self, message): self.show_status(message)

    def finished(self):
        if self.sender() is not self.handle: return
        self.handle = None
        if self.setup_box.isHidden():
            self.reauth = None
            self.required_scopes = set()
        self.forget_authorization_url()
        if self.setup_box.isVisible(): self.focus_setup_action()

    def host_changed(self, task_id):
        record = self.tasks.get(task_id)
        if record['owner'] == 'google_accounts' and record['status'] == 'succeeded':
            self.reload()

    @guarded
    def cancel_login(self):
        if self.handle:
            self.show_status('已请求取消；等待当前网络步骤结束，不影响已有账号。')
            self.forget_authorization_url()
            self.handle.requestInterruption()

    @guarded
    def rename_account(self):
        account = self.selected_account()
        if not account or self.handle is not None:
            return
        alias, ok = QtWidgets.QInputDialog.getText(self, '改备注名', '只在本机显示，留空恢复默认名字：',
                                                   text=account['alias'])
        if ok:
            self.manager.set_account_alias(account['id'], alias)
            self.reload()
            self.status.setText('账号备注名已保存；Google 账号和授权未改动。')

    @guarded
    def remove_account(self):
        row = self.accounts.currentRow()
        if row < 0: return
        item = self.accounts.item(row, 0)
        if QtWidgets.QMessageBox.question(self, '移除本地授权',
                '移除该账号，并停用它绑定的功能？不会回退使用旧账号，也不会删除云端文件。\n'
                '不会撤销其他应用的 Google 授权。') != QtWidgets.QMessageBox.StandardButton.Yes: return
        self.manager.remove(item.data(QtCore.Qt.ItemDataRole.UserRole))
        self.reload()
        self.status.setText('本地账号已移除，其绑定功能已停用；旧版独立授权文件未修改，也不会自动回退使用。')
