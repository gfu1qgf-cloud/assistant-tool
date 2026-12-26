"""Explicit preview and confirmation for personal Drive cloud copies."""
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from .folder_clone import PURPOSE, RESOURCE, STATUS, run_folder_clone, summary
from .ownership import folder_id
from .ownership_ui import EMAIL_ROLE, READY_ROLE


class FolderCloneDialog(QtWidgets.QDialog):
    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context = context
        self.handle = self.plan = self.reference = self.auth_page = None
        self.setWindowTitle('谷歌网盘助手 · 文件夹克隆')
        self.resize(845, 535)
        box = QtWidgets.QVBoxLayout(self)
        box.addWidget(self.label('目标账号直接在云端复制。跨账号请先把源文件夹共享给目标账号；不需要旧账号凭据，不移动或删除原文件。'))
        form = QtWidgets.QFormLayout()
        self.account = QtWidgets.QComboBox(self)
        self.auth = QtWidgets.QPushButton('添加账号…',self)
        account_row = QtWidgets.QHBoxLayout()
        account_row.addWidget(self.account,1)
        account_row.addWidget(self.auth)
        form.addRow('目标账号',account_row)
        self.source = QtWidgets.QLineEdit(self)
        self.source.setPlaceholderText('粘贴要复制的 Google Drive 文件夹链接')
        self.target = QtWidgets.QLineEdit(self)
        self.target.setPlaceholderText('留空复制到目标账号「我的云端硬盘」')
        self.name = QtWidgets.QLineEdit(self)
        self.name.setPlaceholderText('留空使用「源文件夹名（副本）」')
        for title, edit in (('源文件夹',self.source),('目标目录',self.target),('副本名称',self.name)):
            form.addRow(title,edit)
            edit.textChanged.connect(self.invalidate)
        box.addLayout(form)
        actions = QtWidgets.QHBoxLayout()
        self.preview = QtWidgets.QPushButton('预览复制范围',self)
        self.copy = QtWidgets.QPushButton('开始云端复制…',self)
        self.stop_button = QtWidgets.QPushButton('停止后续复制',self)
        self.open_result = QtWidgets.QPushButton('打开目标副本',self)
        for button in (self.preview,self.copy,self.stop_button,self.open_result):
            actions.addWidget(button)
        actions.addStretch()
        box.addLayout(actions)
        self.summary = self.label('')
        box.addWidget(self.summary)
        self.table = QtWidgets.QTableWidget(0,3,self)
        self.table.setHorizontalHeaderLabels(['源项目','状态','副本 ID'])
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0,QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().resizeSection(1,190)
        self.table.horizontalHeader().resizeSection(2,170)
        box.addWidget(self.table,1)
        self.status = self.label('')
        box.addWidget(self.status)
        self.account.currentIndexChanged.connect(self.invalidate)
        self.auth.clicked.connect(self.open_auth)
        self.preview.clicked.connect(self.start_preview)
        self.copy.clicked.connect(self.start_copy)
        self.stop_button.clicked.connect(self.stop)
        self.open_result.clicked.connect(self.open_copy)
        self.invalidate()

    @staticmethod
    def label(text):
        label = WrappedHint(text)
        label.setWordWrap(True)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh_accounts()

    def refresh_accounts(self):
        if self.handle is not None:
            return
        before = (self.account.currentData(),self.account.currentData(READY_ROLE))
        try:
            rows = self.context.google_account_choices(PURPOSE,include_unready=True)
        except Exception as error:
            rows = []
            message = str(error)
        else:
            message = ''
        with QtCore.QSignalBlocker(self.account):
            self.account.clear()
            self.account.addItem('请选择要保存副本的账号',None)
            for row in sorted(rows,key=lambda row:row['email'].casefold()):
                email, name = row['email'], row.get('label') or row['email']
                label = email if email == name else f'{name}（{email}）'
                if not row['ready']:
                    label += ' · 待授权'
                self.account.addItem(label,row['id'])
                self.account.setItemData(self.account.count()-1,email.casefold(),EMAIL_ROLE)
                self.account.setItemData(self.account.count()-1,bool(row['ready']),READY_ROLE)
            self.account.setCurrentIndex(max(0,self.account.findData(before[0])))
        if before != (self.account.currentData(),self.account.currentData(READY_ROLE)):
            self.invalidate()
        if message:
            self.status.setText(message)
        self.update_buttons()

    def invalidate(self,*_):
        self.plan = self.reference = None
        self.table.setRowCount(0)
        self.status.clear()
        self.summary.setText('副本使用目标账号的空间、获得新链接，并继承目标目录的共享权限。先预览，再确认复制。')
        self.update_buttons()

    def update_buttons(self):
        idle = self.handle is None
        for widget in (self.account,self.auth,self.source,self.target,self.name):
            widget.setEnabled(idle)
        ready = self.account.currentData(READY_ROLE) is True
        self.auth.setText(('重新授权…' if ready else '补授权…') if self.account.currentData() else '添加账号…')
        self.preview.setEnabled(bool(idle and ready and self.source.text().strip()))
        possible = (self.plan and self.plan['phase']=='preview'
                    and any(row['status'] in {'folder','copy'} for row in self.plan['rows'])
                    and (self.plan['free'] is None or self.plan['bytes'] <= self.plan['free']))
        self.copy.setEnabled(bool(idle and ready and possible))
        self.stop_button.setEnabled(not idle)
        self.open_result.setEnabled(bool(idle and self.plan and self.plan.get('root_copy')))

    def open_auth(self):
        try:
            page = self.context.open_google_authorization(PURPOSE,parent=self,account_id=self.account.currentData())
            if page is not self.auth_page:
                self.auth_page = page
                page.accounts_changed.connect(self.refresh_accounts)
        except Exception as error:
            self.status.setText(str(error))

    def options(self):
        return {'source':folder_id(self.source.text()),
                'target':folder_id(self.target.text()) if self.target.text().strip() else '',
                'name':self.name.text().strip(), 'email':self.account.currentData(EMAIL_ROLE)}

    def start_preview(self):
        if not self.preview.isEnabled():
            return
        self.invalidate()
        try:
            self.reference = self.context.prepare_google_account(PURPOSE, account_id=self.account.currentData())
            self.submit('scan',self.options())
        except Exception as error:
            self.status.setText(str(error))

    def start_copy(self):
        if not self.copy.isEnabled():
            return
        plan = self.plan
        count = sum(row['status'] in {'copy','folder'} for row in plan['rows'])
        dialog = QtWidgets.QMessageBox(self)
        dialog.setWindowTitle('确认云端复制')
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        dialog.setText(f"目标账号：{plan['actor']['email']}\n目标目录 ID：{plan['parent']}\n"
                       f"副本名称：{plan['name']}\n本次最多新建 {count} 项。\n\n"
                       '副本有新链接，继承目标目录共享权限并使用目标账号空间。源文件不变。')
        dialog.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes|QtWidgets.QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        if dialog.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            if plan is not self.plan or self.reference != self.context.prepare_google_account(
                    PURPOSE,account_id=self.account.currentData()):
                raise ValueError('账号或预览已改变，请重新预览。')
            self.submit('clone',self.options(),plan=plan)
            self.plan = None
        except Exception as error:
            self.status.setText(str(error))

    def submit(self,operation,options,**extra):
        title = '预览文件夹克隆' if operation=='scan' else '云端复制文件夹'
        handle = self.context.submit_background_task(title='网盘 · '+title,runner=run_folder_clone,
            payload={'operation':operation,'reference':self.reference,**options,**extra},
            kind='network',resources=[RESOURCE],retryable=False)
        self.handle = handle
        handle.completed.connect(self.completed)
        handle.failed.connect(self.status.setText)
        handle.progressChanged.connect(self.progress)
        handle.finished.connect(self.finished)
        self.status.setText(title+'已提交到后台。')
        self.update_buttons()

    def progress(self,message,_percent):
        self.status.setText(message)

    def completed(self,plan):
        self.plan = plan
        text = f"{plan['actor']['email']} · {plan['name']}\n{summary(plan)}"
        if plan['phase']=='preview':
            text += f"\n预计新增 {plan['bytes']/1024**3:.2f} GiB"
            if plan['unknown_sizes']:
                text += f"；{plan['unknown_sizes']} 个文件未返回大小"
            if plan['free'] is not None:
                text += f"；目标剩余 {plan['free']/1024**3:.2f} GiB"
                if plan['bytes'] > plan['free']:
                    text += '（不足，未开启复制）'
            if plan['root_copy']:
                text += '；发现可续做的副本，不覆盖已有项目'
        visible = sorted(plan['rows'],key=lambda row:row['status'] not in {
            'shortcut','restricted','unreadable','changed','deferred','blocked','unknown'})[:500]
        self.table.setRowCount(len(visible))
        for i,row in enumerate(visible):
            for j,value in enumerate((row['name'],STATUS[row['status']],row['copy_id'])):
                cell = QtWidgets.QTableWidgetItem(value)
                cell.setToolTip(row.get('detail') or value)
                self.table.setItem(i,j,cell)
        self.summary.setText(text+('\n仅显示前 500 项，优先显示异常。' if len(plan['rows']) > 500 else ''))
        message = ('核对后可确认复制。' if plan['phase']=='preview' else
                   '本次操作结束，请查看已复制、跳过和未处理项；需要时可重新预览同一目标续做。')
        self.status.setText(plan.get('stopped') or message)

    def finished(self):
        self.handle = None
        self.update_buttons()

    def stop(self):
        if self.handle is not None:
            self.handle.requestInterruption()
            self.status.setText('已请求停止，已复制的项目会保留。')
            self.stop_button.setEnabled(False)

    def open_copy(self):
        if self.plan and self.plan.get('root_copy'):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl('https://drive.google.com/drive/folders/'+self.plan['root_copy']))
