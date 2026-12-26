"""Account routing controls generated inside a plugin's own settings group."""
from functools import partial

from qt_compat import QtCore, QtWidgets
from model.GoogleAccounts import DISABLED, matches_account_type
from model.GooglePermissions import scope_name
from PYUI.google_accounts_pyui import GoogleAccountsPage, open_google_authorization


class GooglePluginAccountsPage(QtWidgets.QWidget):
    def __init__(self, parent, *, manager, tasks, entries):
        super().__init__(parent)
        self.manager, self.tasks = manager, tasks
        self.controls = {}
        self.saved = {}
        self.snapshot = {}
        self.auth_page = None
        box = QtWidgets.QVBoxLayout(self)
        box.addWidget(GoogleAccountsPage.label('这里只选择本插件使用的账号。其他插件的账号和权限不会被修改。'))
        if any(entry.definition.personal_gmail_only for entry in entries):
            box.addWidget(GoogleAccountsPage.label('网盘所有权转移只支持两个不同的个人 Gmail 账号。'))
        form = QtWidgets.QFormLayout()
        box.addLayout(form)
        for entry in entries:
            definition = entry.definition
            roles = definition.default_roles if definition.select_in_plugin else (('', definition.title),)
            for role, title in roles:
                key = (entry.key, role)
                combo = QtWidgets.QComboBox(self)
                combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                combo.setMinimumContentsLength(18)
                combo.setToolTip('需要：' + '、'.join(map(scope_name, definition.scopes)))
                action = QtWidgets.QPushButton('授权…', self)
                row = QtWidgets.QHBoxLayout()
                row.addWidget(combo, 1)
                row.addWidget(action)
                form.addRow(title, row)
                self.controls[key] = (entry, combo, action)
                combo.currentIndexChanged.connect(self.update_actions)
                action.clicked.connect(partial(self.authorize, key))
        self.status = GoogleAccountsPage.label('')
        box.addWidget(self.status)
        self.save = QtWidgets.QPushButton('保存本插件的账号选择', self)
        self.save.clicked.connect(self.save_choices)
        box.addWidget(self.save, alignment=QtCore.Qt.AlignmentFlag.AlignRight)
        box.addStretch()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def current(self):
        return {key: combo.currentData() or '' for key, (_entry, combo, _action) in self.controls.items()}

    def refresh(self):
        try:
            snapshot = self.manager.snapshot()
        except Exception as error:
            self.status.setText(str(error))
            self.snapshot = {}
            self.update_actions()
            return
        draft = {key: value for key, value in self.current().items()
                 if key in self.saved and value != self.saved[key]}
        self.snapshot = snapshot
        accounts = sorted(snapshot['accounts'], key=lambda row: (row['label'].casefold(), row['email']))
        for key, (entry, combo, _action) in self.controls.items():
            auth_id, role = key
            definition = entry.definition
            if role:
                saved = snapshot['inline_defaults'].get(auth_id, {}).get('roles', {}).get(role, '')
                empty = '不指定默认账号（转移时手动选择）'
            else:
                saved = snapshot['bindings'].get(auth_id, '')
                empty = '使用此插件原有独立授权' if definition.allow_legacy else '未指定'
            self.saved[key] = saved
            selection = draft.get(key, saved)
            with QtCore.QSignalBlocker(combo):
                combo.clear()
                combo.addItem(empty, '')
                if not role:
                    combo.addItem('停用（不回退旧授权）', DISABLED)
                for account in accounts:
                    if not account['email'] or not matches_account_type(definition, account['email']):
                        continue
                    name, email = account['label'], account['email']
                    item = f'{name}（{email}）' if name != email else email
                    if not self.ready(entry, account):
                        item += ' · 待授权'
                    combo.addItem(item, account['id'])
                index = combo.findData(selection)
                if index < 0:
                    combo.addItem('原选择不可用（请重新选择）', selection)
                    index = combo.count() - 1
                combo.setCurrentIndex(index)
        self.update_actions()

    @staticmethod
    def ready(entry, account):
        return bool(account and set(entry.definition.scopes).issubset(account['scopes']))

    def update_actions(self, *_args):
        accounts = {row['id']: row for row in self.snapshot.get('accounts', [])}
        changed, pending = False, False
        for key, (entry, combo, button) in self.controls.items():
            chosen = combo.currentData() or ''
            account = accounts.get(chosen)
            needs = bool(chosen and chosen != DISABLED and not self.ready(entry, account))
            button.setText('补授权…' if needs and account else '添加账号…')
            button.setEnabled(self.tasks is not None and bool(self.snapshot))
            combo.setEnabled(bool(self.snapshot))
            if chosen != self.saved.get(key, ''):
                changed = True
                pending |= needs
        self.save.setEnabled(bool(self.snapshot) and changed and not pending)
        if self.snapshot:
            if pending:
                message = '请先补授权或换一个账号，再保存。'
            elif any(chosen and chosen != DISABLED and not self.ready(entry, accounts.get(chosen))
                     for key, (entry, _combo, _button) in self.controls.items()
                     for chosen in (self.saved.get(key, ''),)):
                message = '原选择还缺权限或账号已移除；可补授权或重新选择。'
            else:
                message = '下拉框选好后，点「保存本插件的账号选择」。'
            self.status.setText(message)

    def authorize(self, key, _checked=False):
        entry, combo, _action = self.controls[key]
        account_id = combo.currentData()
        account = next((row for row in self.snapshot['accounts'] if row['id'] == account_id), None)
        try:
            page = open_google_authorization(self, self.tasks, manager=self.manager, authorization_id=entry.key,
                                             account_id=account_id if account and not self.ready(entry, account) else None)
            if page is not self.auth_page:
                self.auth_page = page
                page.accounts_changed.connect(self.refresh)
        except Exception as error:
            self.status.setText(str(error))

    def save_choices(self):
        if not self.save.isEnabled():
            return
        bindings, defaults = {}, {}
        for (auth_id, role), value in self.current().items():
            if self.saved[(auth_id, role)] == value:
                continue
            if role:
                defaults.setdefault(auth_id, {})[role] = value
            else:
                bindings[auth_id] = value
        if not bindings and not defaults:
            return
        try:
            self.manager.bind_many(bindings, inline_defaults=defaults)
        except Exception as error:
            self.status.setText(str(error))
            return
        self.saved.update({(key, ''): value for key, value in bindings.items()})
        self.saved.update({(key, role): value for key, roles in defaults.items() for role, value in roles.items()})
        self.refresh()
        self.status.setText('本插件的账号选择已保存，新操作会使用它。')
