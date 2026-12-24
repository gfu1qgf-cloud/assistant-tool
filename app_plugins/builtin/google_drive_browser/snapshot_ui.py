from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .google_node_ops import google_id
from .google_nodes import SPECS, account_rows
from .sheet_range_editor import SheetRangeEditor
from .sheet_snapshots import capture, changes, ranges_of


class SnapshotDialog(QtWidgets.QDialog):
    def __init__(self,context,store,parent=None):
        super().__init__(parent)
        self.context,self.store=context,store
        self.job=self.current=None
        self.rows={}
        self.setWindowTitle('Google 表格快照')
        self.resize(840,690)
        layout=QtWidgets.QVBoxLayout(self)
        hint=WrappedHint('手动抓取指定区域后，可在节点里反复使用同一份快照。不自动刷新、不写表。'
                              '每次抓取都形成独立版本，默认只保留在本次会话。')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        controls=QtWidgets.QFormLayout()
        layout.addLayout(controls)
        self.account=QtWidgets.QComboBox()
        account_row=QtWidgets.QHBoxLayout()
        account_row.addWidget(self.account,1)
        self.button(account_row,'登录／补授权…',self.authorize)
        controls.addRow('读取账号',account_row)
        self.resource=QtWidgets.QLineEdit()
        self.resource.setPlaceholderText('粘贴 Google 表格链接或 ID')
        controls.addRow('表格',self.resource)
        self.view=QtWidgets.QComboBox()
        for title,key in (('原值 · 数字、布尔保持类型','UNFORMATTED_VALUE'),
                          ('显示值 · 和网页一致','FORMATTED_VALUE'),('公式','FORMULA')):
            self.view.addItem(title,key)
        controls.addRow('快照数据',self.view)
        self.version=QtWidgets.QCheckBox('同时记整表版本号（仅使用所选账号已有的 Drive 只读权限）')
        controls.addRow(self.version)
        self.regions=QtWidgets.QTabWidget()
        layout.addWidget(self.regions)
        row=QtWidgets.QHBoxLayout()
        layout.addLayout(row)
        self.button(row,'添加区域',self.add_area)
        self.button(row,'移除当前区域',self.remove_area)
        row.addStretch()
        self.refresh_button=self.button(row,'抓取／刷新快照',self.refresh_snapshot)
        self.add_area()
        saved=QtWidgets.QHBoxLayout()
        layout.addLayout(saved)
        self.keys=QtWidgets.QComboBox()
        self.keys.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.keys.setMinimumContentsLength(10)
        saved.addWidget(self.keys,1)
        self.copy_button=self.button(saved,'复制快照编号',self.copy_id)
        self.save_button=self.button(saved,'加密保存',self.save_snapshot)
        self.keys.currentIndexChanged.connect(self.show_selected)
        self.area=QtWidgets.QComboBox()
        self.area.currentIndexChanged.connect(self.show_area)
        layout.addWidget(self.area)
        self.table=QtWidgets.QTableWidget()
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table,1)
        self.status=WrappedHint()
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.set_result_controls(False)

    @staticmethod
    def button(row,title,action):
        button=QtWidgets.QPushButton(title)
        button.clicked.connect(action)
        row.addWidget(button)
        return button

    def add_area(self):
        if self.regions.count()>=8: return
        page=QtWidgets.QWidget()
        form=QtWidgets.QVBoxLayout(page)
        page.sheet=QtWidgets.QLineEdit()
        page.sheet.setPlaceholderText('准确的分页名称')
        page.range_editor=SheetRangeEditor('A1:F100',page)
        form.addWidget(page.sheet)
        form.addWidget(page.range_editor)
        index=self.regions.addTab(page,'')
        self.label_tabs()
        self.regions.setCurrentIndex(index)

    def label_tabs(self):
        for index in range(self.regions.count()):
            self.regions.setTabText(index,f'区域 {index+1}')

    def remove_area(self):
        if self.regions.count()>1:
            index=self.regions.currentIndex()
            page=self.regions.widget(index)
            self.regions.removeTab(index)
            page.deleteLater()
            self.label_tabs()

    def inputs(self):
        return [{'sheet':self.regions.widget(i).sheet.text(),'area':self.regions.widget(i).range_editor.raw}
                for i in range(self.regions.count())]

    def reload_accounts(self,*_args):
        selected=self.account.currentData()
        spec=next(s for s in SPECS if s.service=='sheets' and s.op=='read')
        try:
            self.rows=account_rows(self.context,spec)
        except Exception as error:
            self.status.setText(str(error))
            self.rows={}
        self.account.clear()
        self.account.addItem('请选择读取账号',None)
        for row in self.rows.values():
            self.account.addItem(row['email']+(' · 待授权' if not row['purpose'] else ''),row['id'])
        self.account.setCurrentIndex(max(0,self.account.findData(selected)))

    def authorize(self):
        try:
            page=self.context.open_google_authorization('node_sheets_read',parent=self,account_id=self.account.currentData())
            page.accounts_changed.connect(self.reload_accounts)
        except Exception as error:
            self.status.setText(str(error))

    def showEvent(self,event):
        super().showEvent(event)
        self.reload_accounts()
        self.select_key(self.keys.currentData())

    def refresh_snapshot(self):
        if self.job is not None: return
        key=self.account.currentData()
        row=self.rows.get(key)
        try:
            if not row or not row['purpose']:
                raise ValueError('请选择已有权限的表格账号。')
            resource=google_id(self.resource.text(),'sheets')
            areas=self.inputs()
            ranges_of(areas)
            request=self.context.prepare_google_account(row['purpose'],account_id=key)
            payload=dict(resource=resource,areas=areas,view=self.view.currentData(),google=request)
            if self.version.isChecked():
                payload['version_google']=self.context.prepare_google_account('node_drive_read',account_id=key)
            handle=self.context.submit_background_task(title='抓取 Google 表格快照（只读）',runner=capture,
                payload=payload,kind='network',retryable=False)
        except Exception as error:
            self.status.setText(str(error))
            return
        self.job=handle
        self.refresh_button.setEnabled(False)
        self.status.setText('读取明确指定的区域…')
        handle.completed.connect(self.on_capture)
        handle.failed.connect(self.status.setText)
        handle.finished.connect(self.on_finished)

    def on_finished(self):
        self.job=None
        self.refresh_button.setEnabled(True)

    def on_capture(self,snapshot):
        changed=changes(self.current,snapshot) if self.current is not None else None
        same=self.current is not None and self.current['fingerprint']==snapshot['fingerprint']
        key=self.store.add(snapshot)
        self.select_key(key)
        if changed is not None:
            summary=f' · 与刚才所选快照相比，{changed} 格变化'
            self.status.setText(self.status.text()+summary+('（内容未变）' if same else ''))

    def select_key(self,key):
        try:
            keys=self.store.keys()
        except (OSError,ValueError) as error:
            self.status.setText(str(error))
            return
        with QtCore.QSignalBlocker(self.keys):
            self.keys.clear()
            self.keys.addItem('请选择快照',None)
            for item in keys:
                self.keys.addItem(item,item)
            self.keys.setCurrentIndex(max(0,self.keys.findData(key)))
        self.show_selected()

    def set_result_controls(self,available):
        self.copy_button.setEnabled(available)
        self.save_button.setEnabled(available)

    def show_selected(self,*_):
        key=self.keys.currentData()
        self.current=None
        with QtCore.QSignalBlocker(self.area):
            self.area.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.set_result_controls(False)
        if not key: return
        try:
            self.current=self.store.read(key)
        except (OSError,ValueError) as error:
            self.status.setText(str(error))
            return
        self.set_result_controls(True)
        self.status.setText(f"抓取时间 {self.current['captured_at']} · 指纹 {self.current['fingerprint'][:16]}…"
            + (f" · Drive 版本 {self.current['drive_version']}" if self.current['drive_version'] else ''))
        with QtCore.QSignalBlocker(self.area):
            for i,region in enumerate(self.current['areas'],1):
                self.area.addItem(f"{i} · {region['sheet']}!{region['area']}")
        self.show_area()

    def show_area(self,*_):
        if self.current is None or self.area.currentIndex()<0: return
        region=self.current['areas'][self.area.currentIndex()]
        from .google_node_ops import _letters
        self.table.setUpdatesEnabled(False)
        try:
            self.table.clear()
            self.table.setRowCount(region['height'])
            self.table.setColumnCount(region['width'])
            self.table.setHorizontalHeaderLabels([_letters(region['column']+j) for j in range(region['width'])])
            self.table.setVerticalHeaderLabels([str(region['row']+i) for i in range(region['height'])])
            for i,row in enumerate(region['values']):
                for j,value in enumerate(row):
                    if value is not None:
                        self.table.setItem(i,j,QtWidgets.QTableWidgetItem(str(value)))
        finally:
            self.table.setUpdatesEnabled(True)

    def copy_id(self):
        from model.ClipboardHelper import set_internal_clipboard_text
        set_internal_clipboard_text(self.keys.currentData())

    def save_snapshot(self):
        try:
            self.store.save(self.keys.currentData())
            self.status.setText('快照已加密保存，可跨重启继续在节点里选择。没有保存 Google 凭据。')
        except (OSError,ValueError) as error:
            self.status.setText(str(error))

    def stop(self):
        if self.job is not None:
            self.job.requestInterruption()
        self.hide()


def snapshot_inspector(store,params,changed,parent):
    widget=QtWidgets.QWidget(parent)
    layout=QtWidgets.QVBoxLayout(widget)
    picker=QtWidgets.QComboBox()
    picker.setEditable(True)
    picker.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    picker.setMinimumContentsLength(10)
    picker.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
    picker.addItem('')
    picker.addItems(store.keys())
    picker.setCurrentText(params.get('snapshot',''))
    picker.currentIndexChanged.connect(lambda _i:changed({'snapshot':picker.currentText().strip()}))
    picker.lineEdit().editingFinished.connect(lambda:changed({'snapshot':picker.currentText().strip()}))
    layout.addWidget(QtWidgets.QLabel('快照编号 · 在谷歌网盘助手中抓取'))
    layout.addWidget(picker)
    index=QtWidgets.QSpinBox()
    index.setRange(1,8)
    index.setValue(params.get('area_index',1))
    index.valueChanged.connect(lambda value:changed({'area_index':value}))
    layout.addWidget(QtWidgets.QLabel('区域编号'))
    layout.addWidget(index)
    return widget
