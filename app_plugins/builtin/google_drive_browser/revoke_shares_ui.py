"""One batch confirmation for owner-only revocation in a specified folder."""
from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from .ownership import folder_id
from .ownership_ui import EMAIL_ROLE, READY_ROLE
from .revoke_shares import AUDIT_PURPOSE, PURPOSE, RESOURCE, counts, run_revoke_shares, run_share_audit

PURPOSE_ROLE = READY_ROLE + 1


class ShareRows(QtCore.QAbstractTableModel):
    headers = ('文件／文件夹', '共享状态', '文件 ID')

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = ()
        self.notes = {}

    def replace(self, rows=(), notes=None):
        self.beginResetModel()
        self.rows, self.notes = rows, notes or {}
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if orientation == QtCore.Qt.Orientation.Horizontal and role == QtCore.Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.ToolTipRole):
            return None
        row, column = self.rows[index.row()], index.column()
        if column == 0:
            return row['name']
        if column == 2:
            return row['id']
        detail = row.get('detail') or self.notes.get(row['id'], {}).get('detail', '')
        details = [detail] if detail else []
        if row.get('changes'):
            details.append(f"{len(row['changes'])} 条共享")
        if row.get('inherited'):
            details.append(f"{row['inherited']} 条继承")
        if row.get('manual') and not detail:
            details.append('发布到网页或特殊权限，需核对')
        return ' · '.join(details)


class RevokeSharesDialog(QtWidgets.QDialog):
    def __init__(self, context, parent=None, *, audit_only=False):
        super().__init__(parent)
        self.context = context
        self.audit_only = audit_only
        self.handle = self.plan = self.reference = self.auth_page = None
        self.setWindowTitle('谷歌网盘助手 · 检查文件夹共享' if audit_only else '谷歌网盘助手 · 撤销指定文件夹共享')
        self.resize(830, 490)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.label(
            '只读查看指定文件夹内自有项目的共享对象、角色和来源。不会下载原件或修改任何权限。'
            if audit_only else '只清理指定文件夹及其下由该账号拥有的项目。不会扫描整个网盘，不删除、不移动文件。'))
        account_row = QtWidgets.QHBoxLayout()
        account_row.addWidget(QtWidgets.QLabel('操作账号：'))
        self.account = QtWidgets.QComboBox(self)
        account_row.addWidget(self.account, 1)
        self.authorization = QtWidgets.QPushButton('添加账号…', self)
        account_row.addWidget(self.authorization)
        layout.addLayout(account_row)
        folder_row = QtWidgets.QFormLayout()
        self.folder = QtWidgets.QLineEdit(self)
        self.folder.setPlaceholderText('粘贴要检查的 Google Drive 文件夹链接' if audit_only else
                                       '粘贴要清理的 Google Drive 文件夹链接')
        folder_row.addRow('文件夹：', self.folder)
        layout.addLayout(folder_row)
        actions = QtWidgets.QHBoxLayout()
        self.preview = QtWidgets.QPushButton('检查共享' if audit_only else '只读扫描', self)
        self.revoke = QtWidgets.QPushButton('撤销此文件夹的共享…', self)
        self.cancel = QtWidgets.QPushButton('停止后续操作', self)
        for button in (self.preview, self.revoke, self.cancel):
            actions.addWidget(button)
        self.revoke.setVisible(not audit_only)
        actions.addStretch()
        layout.addLayout(actions)
        self.summary = self.label('')
        layout.addWidget(self.summary)
        self.table = QtWidgets.QTableView(self)
        self.table_model = ShareRows(self.table)
        self.table.setModel(self.table_model)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().resizeSection(1, 240)
        self.table.horizontalHeader().resizeSection(2, 170)
        layout.addWidget(self.table, 1)
        if audit_only:
            self.share_detail = QtWidgets.QPlainTextEdit(self)
            self.share_detail.setReadOnly(True)
            self.share_detail.setPlaceholderText('从上方选一个项目，查看共享对象和权限。')
            self.share_detail.setMaximumHeight(135)
            detail_row = QtWidgets.QHBoxLayout()
            detail_row.addWidget(self.label('共享对象和权限'))
            detail_row.addStretch()
            self.copy_access = QtWidgets.QPushButton('复制本项权限', self)
            self.copy_access.setEnabled(False)
            self.copy_access.clicked.connect(self.copy_access_details)
            detail_row.addWidget(self.copy_access)
            layout.addLayout(detail_row)
            layout.addWidget(self.share_detail)
            self.table.selectionModel().currentChanged.connect(self.show_access_details)
        self.status = self.label('')
        layout.addWidget(self.status)
        self.account.currentIndexChanged.connect(self.invalidate)
        self.folder.textChanged.connect(self.invalidate)
        self.authorization.clicked.connect(self.open_authorization)
        self.preview.clicked.connect(self.start_scan)
        self.revoke.clicked.connect(self.start_revoke)
        self.cancel.clicked.connect(self.stop)
        self.invalidate()

    @staticmethod
    def label(text):
        label = WrappedHint(text)
        label.setWordWrap(True)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_accounts()

    def refresh_accounts(self):
        if self.handle is not None:
            return
        previous = (self.account.currentData(), self.account.currentData(PURPOSE_ROLE))
        try:
            rows = self.context.google_account_choices(PURPOSE, include_unready=True)
            readonly = ({row['id'] for row in self.context.google_account_choices(AUDIT_PURPOSE, include_unready=True)
                         if row['ready']} if self.audit_only else set())
        except Exception as error:
            self.invalidate()
            with QtCore.QSignalBlocker(self.account):
                self.account.clear()
            self.status.setText(str(error))
            self.update_buttons()
            return
        with QtCore.QSignalBlocker(self.account):
            self.account.clear()
            self.account.addItem('请选择检查账号' if self.audit_only else '请选择要撤权的个人 Gmail', None)
            for row in sorted(rows, key=lambda item: item['email'].casefold()):
                email, label = row['email'], row.get('label') or row['email']
                text = email if label == email else f'{label}（{email}）'
                purpose = AUDIT_PURPOSE if row['id'] in readonly else PURPOSE if row['ready'] else None
                if not purpose:
                    text += ' · 待授权'
                self.account.addItem(text, row['id'])
                index = self.account.count() - 1
                self.account.setItemData(index, bool(purpose), READY_ROLE)
                self.account.setItemData(index, purpose, PURPOSE_ROLE)
                self.account.setItemData(index, email.casefold(), EMAIL_ROLE)
            self.account.setCurrentIndex(max(0, self.account.findData(previous[0])))
        if previous != (self.account.currentData(), self.account.currentData(PURPOSE_ROLE)):
            self.invalidate()
        self.update_buttons()

    def invalidate(self, *_args):
        self.plan = self.reference = None
        self.table_model.replace()
        if self.audit_only:
            self.show_access_details(QtCore.QModelIndex())
        self.status.clear()
        self.summary.setText('选择账号和文件夹，检查现有共享。不改动网盘。' if self.audit_only else
                             '选择账号、填写具体文件夹后先只读扫描；确认后才修改权限。')
        self.update_buttons()

    def update_buttons(self):
        idle = self.handle is None
        ready = self.account.currentData(READY_ROLE) is True
        selected = self.account.currentData() is not None
        self.account.setEnabled(idle)
        self.folder.setEnabled(idle)
        try:
            root = folder_id(self.folder.text())
        except ValueError:
            root = None
        self.preview.setEnabled(bool(idle and ready and root))
        self.revoke.setEnabled(bool(not self.audit_only and idle and ready and root and self.plan and self.plan['root'] == root
                                    and self.plan['phase'] == 'preview'
                                    and counts(self.plan)[0]))
        self.cancel.setEnabled(not idle)
        self.authorization.setText(('重新授权…' if ready else '补授权…') if selected else '添加账号…')
        self.authorization.setEnabled(idle)

    def open_authorization(self):
        try:
            purpose = (self.account.currentData(PURPOSE_ROLE) or AUDIT_PURPOSE) if self.audit_only else PURPOSE
            page = self.context.open_google_authorization(purpose, parent=self, account_id=self.account.currentData())
            if page is not self.auth_page:
                self.auth_page = page
                page.accounts_changed.connect(self.refresh_accounts)
        except Exception as error:
            self.status.setText(str(error))

    def start_scan(self):
        if not self.preview.isEnabled():
            return
        self.invalidate()
        try:
            reference = self.context.prepare_google_account(self.account.currentData(PURPOSE_ROLE),
                                                            account_id=self.account.currentData())
            self.submit('audit' if self.audit_only else 'scan', reference)
            self.reference = reference
        except Exception as error:
            self.status.setText(str(error))

    def start_revoke(self):
        if self.audit_only or not self.revoke.isEnabled():
            return
        plan = self.plan
        direct, inherited, manual = counts(plan)
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle('确认撤销指定文件夹共享')
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        box.setText(f"操作账号：{plan['actor']['email']}\n"
                    f"文件夹：{plan['root_name']}\n"
                    f"文件夹 ID：{plan['root']}\n"
                    '范围：此文件夹及其下由此账号拥有的项目。\n'
                    f"本次最多撤销 {direct} 条共享；另有 {inherited} 条继承、{manual} 条需核对。\n\n"
                    '人员、群组及公开链接都可能失效，包括共享给下层文件的继承访问。'
                    '不会删除文件。撤权后不会自动恢复。')
        box.addButton('确认撤销', QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.exec()
        chosen = box.clickedButton()
        if chosen is None or box.buttonRole(chosen) != QtWidgets.QMessageBox.ButtonRole.AcceptRole:
            return
        try:
            reference = self.context.prepare_google_account(PURPOSE, account_id=self.account.currentData())
            if plan is not self.plan or reference != self.reference or folder_id(self.folder.text()) != plan['root']:
                raise ValueError('当前账号、文件夹或扫描预览已变更，请重新扫描。')
            self.submit('revoke', reference, plan=plan)
        except Exception as error:
            self.status.setText(str(error))

    def submit(self, operation, reference, **values):
        title = {'audit':'检查文件夹共享', 'scan':'只读扫描共享', 'revoke':'批量撤销共享'}[operation]
        runner = run_share_audit if self.audit_only else run_revoke_shares
        handle = self.context.submit_background_task(title='网盘 · '+title, runner=runner,
            payload={**values, 'operation': operation, 'reference': reference,
                     'expected_email': self.account.currentData(EMAIL_ROLE), 'root': folder_id(self.folder.text())},
            kind='network', resources=[RESOURCE], retryable=False)
        self.handle = handle
        if operation == 'revoke':
            self.plan = self.reference = None
        handle.completed.connect(self.completed)
        handle.failed.connect(self.failed)
        handle.progressChanged.connect(self.report)
        handle.finished.connect(self.finished)
        self.status.setText(title+'已提交到后台。')
        self.update_buttons()

    def report(self, text, _percent):
        self.status.setText(text)

    def completed(self, result):
        self.plan = result
        actor = result['actor']['email']
        direct, inherited, manual = counts(result)
        text = f"{actor} · {result['root_name']} · 已检查 {result['checked']} 项。"
        if self.audit_only:
            text += f'{len(result["rows"])} 项有共享或待核对；{inherited} 条继承，{manual} 条需另行核对。'
        elif result['phase'] == 'preview':
            text += f'可撤销 {direct} 条共享；{inherited} 条继承，{manual} 条需另行核对。'
        else:
            text += f"本次确认撤销 {result['removed']} 条。"
            if result['stopped']:
                text += '未完成复扫；下方不是最终结果。'
            elif not (direct or inherited or manual):
                text += '复扫未发现剩余共享。'
            else:
                text += f'复扫剩余 {direct} 条共享，{inherited} 条继承，{manual} 条需另行核对。'
        notes = {row['id']: row for row in result.get('notes', ())}
        rows = sorted(result['rows'], key=lambda row: not (row['manual'] or row['inherited'] or row['id'] in notes))
        listed = {row['id'] for row in rows}
        rows = [row for key, row in notes.items() if key not in listed] + rows
        self.summary.setText(text)
        self.table_model.replace(rows, notes)
        if self.audit_only:
            if rows:
                self.table.setCurrentIndex(self.table_model.index(0, 0))
            self.status.setText('检查完成，未修改网盘。点击一行查看共享对象。' if rows else
                                '在已检查的自有项目上没有发现共享。')
            return
        self.status.setText(result.get('stopped') or ('可以核对后批量撤销。' if result['phase'] == 'preview' and direct
                            else '无可自动撤销的权限。' if result['phase'] == 'preview'
                            else '如有剩余，请查看上方列表；没有自动重试或删除文件。'))

    def failed(self, message):
        self.status.setText(message)

    def show_access_details(self, current, _previous=None):
        row = self.table_model.rows[current.row()] if current.isValid() else None
        if row:
            details = row.get('access') or [row.get('detail') or 'Google 未提供共享明细。']
            self.share_detail.setPlainText('\n'.join([row['name'], f"文件 ID：{row['id']}", *details]))
        else:
            self.share_detail.clear()
        self.copy_access.setEnabled(bool(row))

    def copy_access_details(self):
        if self.share_detail.toPlainText():
            QtWidgets.QApplication.clipboard().setText(self.share_detail.toPlainText())

    def finished(self):
        self.handle = None
        self.update_buttons()

    def stop(self):
        if self.handle is not None:
            self.handle.requestInterruption()
            self.status.setText('已请求停止检查。' if self.audit_only else '已请求停止；已经生效的撤权不会自动恢复。')
            self.cancel.setEnabled(False)
