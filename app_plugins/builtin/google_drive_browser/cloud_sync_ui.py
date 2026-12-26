"""Configure a read-only Drive folder provider; never own the worker process."""
from pathlib import Path
from time import monotonic
from uuid import uuid4

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.DriveCloudFiles import NativeCloud
from model.DriveSyncWorker import launch, read, settings, worker_running
from model.DriveVideoSync import DEFAULT_SUFFIXES, PURPOSE, parse_folder, root_stamp, suffixes
from model.OfflineMode import require_online


class CloudSyncDialog(QtWidgets.QDialog):
    READY = QtCore.Qt.ItemDataRole.UserRole + 1

    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context = context
        self.store = context.storage.directory('cloud_sync')
        self.auth_page, self.child = None, None
        self.start_deadline = 0.
        self.setWindowTitle('谷歌网盘助手 · 本地同步与按需文件')
        self.resize(720, 385)
        layout = QtWidgets.QVBoxLayout(self)

        self.notice = self.label('保留云端目录结构。匹配后缀的文件自动下载，其他普通文件读取时才下载。'
                                 '云端只读，云端删除也不会自动删除本地副本。')
        layout.addWidget(self.notice)
        form = QtWidgets.QFormLayout()
        self.account = QtWidgets.QComboBox(self)
        auth = QtWidgets.QPushButton('登录／补授权…', self)
        auth.clicked.connect(self.authorize)
        account = QtWidgets.QHBoxLayout()
        account.addWidget(self.account, 1)
        account.addWidget(auth)
        form.addRow('Google 账号', account)
        self.folder = QtWidgets.QLineEdit(self)
        self.folder.setPlaceholderText('粘贴 Google Drive 文件夹链接')
        form.addRow('云端文件夹', self.folder)
        self.root = QtWidgets.QLineEdit(self)
        self.root.setPlaceholderText('首次请选择本地 NTFS 盘的一个空文件夹')
        choose = QtWidgets.QPushButton('选择…', self)
        choose.clicked.connect(self.choose)
        destination = QtWidgets.QHBoxLayout()
        destination.addWidget(self.root, 1)
        destination.addWidget(choose)
        form.addRow('本地同步目录', destination)
        self.filters = QtWidgets.QLineEdit(DEFAULT_SUFFIXES, self)
        self.filters.setPlaceholderText('留空：全部按需下载')
        self.filters.setToolTip('支持 .mp4、*.mov 或 MKV 等写法，不区分大小写；可用逗号、空格或分号分隔。')
        form.addRow('自动下载后缀', self.filters)
        layout.addLayout(form)
        self.scope_controls = (self.account, self.folder, self.root, choose)
        layout.addWidget(self.label('首次会建立文件清单。之后后台约每 10 秒查变更；退出主程序不停止。'
                                    'Google 文档等没有普通文件内容时保留为网页链接。'))
        row = QtWidgets.QHBoxLayout()
        self.start_button = QtWidgets.QPushButton('保存并启动', self)
        self.now_button = QtWidgets.QPushButton('立即同步', self)
        self.stop_button = QtWidgets.QPushButton('停止后台', self)
        self.open_button = QtWidgets.QPushButton('打开本地目录', self)
        for button, callback in ((self.start_button, self.save_start), (self.now_button, self.sync_now),
                                 (self.stop_button, self.stop_worker), (self.open_button, self.open_folder)):
            button.clicked.connect(callback)
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.status = self.label('')
        self.messages = self.label('')
        layout.addWidget(self.status)
        layout.addWidget(self.messages)
        layout.addStretch(1)
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(1150)
        self.timer.timeout.connect(self.refresh_status)
        self.saved = read(self.store, 'settings.json', {})
        self.load_initial()

    @staticmethod
    def label(text):
        label = WrappedHint(text)
        label.setWordWrap(True)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    def load_initial(self):
        self.folder.setText(self.saved.get('folder', ''))
        self.root.setText(self.saved.get('root', ''))
        self.filters.setText(self.saved.get('suffixes', DEFAULT_SUFFIXES))
        self.refresh_accounts(self.saved.get('google', {}).get('account_id'))

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh_status()
        self.timer.start()

    def hideEvent(self,event):
        self.timer.stop()
        super().hideEvent(event)

    def refresh_accounts(self, expected=None):
        key = expected or self.account.currentData()
        try:
            choices = self.context.google_account_choices(PURPOSE, include_unready=True)
        except Exception as error:
            self.messages.setText(str(error))
            return
        with QtCore.QSignalBlocker(self.account):
            self.account.clear()
            self.account.addItem('请选择 Google 账号', None)
            for entry in choices:
                self.account.addItem(entry['email'] + ('' if entry['ready'] else ' · 待补授权'), entry['id'])
                self.account.setItemData(self.account.count()-1, bool(entry['ready']), self.READY)
            self.account.setCurrentIndex(max(0,self.account.findData(key)))

    def authorize(self):
        try:
            page = self.context.open_google_authorization(PURPOSE, parent=self, account_id=self.account.currentData())
            if page is not self.auth_page:
                self.auth_page = page
                page.accounts_changed.connect(lambda *_: self.refresh_accounts())
        except Exception as error:
            self.messages.setText(str(error))

    def choose(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择本地 NTFS 盘的一个空文件夹', self.root.text())
        if path:
            self.root.setText(path)

    def write(self, config):
        self.store.file('settings.json').write_json(config)
        self.saved = config

    def save_start(self):
        try:
            require_online('Google Drive 本地同步')
            key = self.account.currentData()
            if not key or not self.account.currentData(self.READY):
                raise ValueError('请先选择已授权账号，或点「登录／补授权」。')
            request = self.context.prepare_google_account(PURPOSE, account_id=key)
            target = parse_folder(self.folder.text())
            root = Path(self.root.text().strip())
            if not self.root.text().strip() or not root.is_absolute():
                raise ValueError('请选择本地同步目录。')
            same = (self.saved.get('folder') == target
                    and self.saved.get('google', {}).get('account_id') == key
                    and Path(self.saved.get('root', '')) == root)
            running = worker_running()
            if (not same or not self.saved.get('enabled')) and running:
                raise ValueError('同步后台已经运行。若由另一套配置启动，请切回那套配置停止后台，再修改同步位置或重新启动。')
            native = NativeCloud()
            stamp = root_stamp(root, empty=not same)
            native.validate_volume(root)
            if same and stamp != self.saved.get('root_stamp'):
                raise ValueError('本地目录身份已变化。请另选一个空目录，原目录内容不会被改动。')
            filters = ', '.join(suffixes(self.filters.text()))
            value = dict(id=self.saved['id'] if same else uuid4().hex, root=str(root), folder=target,
                         google=request, root_stamp=stamp, suffixes=filters, command=uuid4().hex, enabled=True)
            settings(value, self.store.storage)
            self.write(value)
            if not running:
                storage = self.store.storage
                marker = getattr(storage.guard, 'marker', None)
                self.child = launch(storage.root, marker['storage_id'] if marker else None)
                self.start_deadline = monotonic()+8
            self.messages.clear()
            self.refresh_status()
        except Exception as error:
            self.messages.setText(str(error))

    def sync_now(self):
        try:
            if self.saved.get('enabled') and worker_running():
                self.write(dict(self.saved, command=uuid4().hex))
                self.status.setText('已通知后台立即检查变更。')
        except Exception as error:
            self.messages.setText(str(error))

    def stop_worker(self):
        try:
            if self.saved:
                self.write(dict(self.saved, enabled=False))
            self.refresh_status()
        except Exception as error:
            self.messages.setText(str(error))

    def refresh_status(self):
        try:
            running = worker_running()
            starting = not running and monotonic() < self.start_deadline and self.child and self.child.poll() is None
            if running or not starting:
                self.child = None
            saved = read(self.store, 'settings.json', {})
            if saved:
                self.saved = saved
            status = read(self.store, 'status.json', {}) or {}
            if status.get('profile') != self.saved.get('id'):
                status = {}
            locked = bool(running or starting)
            for widget in self.scope_controls:
                widget.setEnabled(not locked)
            stopping = locked and not self.saved.get('enabled', False)
            self.start_button.setEnabled(not stopping and not starting)
            self.start_button.setText('保存后缀规则' if running and not stopping else '保存并启动')
            self.stop_button.setEnabled(locked and not stopping)
            self.now_button.setEnabled(running and not stopping)
            self.open_button.setEnabled(bool(self.saved.get('root')))
            if starting:
                text = '后台正在启动…'
            elif stopping:
                text = '正在停止，已下载文件会保留…'
            elif running:
                text = status.get('message') or '后台正在准备…'
                if status.get('files') is not None:
                    text += f"  ·  文件 {status['files']:,}"
                if status.get('pending') is not None:
                    text += f"  ·  待下载 {status['pending']:,}"
            elif status and not status.get('running'):
                text = status.get('message') or '后台未运行。'
            else:
                text = '后台未运行；保存并启动后才连接 Google。'
            if status.get('problems'):
                text += '\n' + '\n'.join(status['problems'][:3])
            self.status.setText(text)
        except Exception as error:
            self.status.setText(str(error))

    def open_folder(self):
        root = Path(self.saved['root'])
        try:
            if root_stamp(root) != self.saved.get('root_stamp'):
                raise ValueError('同步目录身份变化，请检查磁盘。')
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(root)))
        except (OSError, ValueError) as error:
            self.messages.setText(str(error))
