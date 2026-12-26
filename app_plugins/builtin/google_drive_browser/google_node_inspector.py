"""Qt parameter panel for Google nodes, using the existing account manager."""
from functools import partial

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from PYUI.node_input_bindings import lock_wired_parameter
from .google_nodes import ACCOUNT, account_rows, purpose
from .sheet_range_editor import ColumnSpinBox, SheetRangeEditor


class GoogleNodeInspector(QtWidgets.QWidget):
    def __init__(self,context,spec,parameters,params,changed,parent):
        super().__init__(parent)
        self.context,self.spec,self.changed = context,spec,changed
        self.parameter_sources = getattr(parent, 'workflow_parameter_sources', {})
        self.selected = params.get(ACCOUNT.key,'')
        self.auth_page = None
        form = QtWidgets.QVBoxLayout(self)
        form.setContentsMargins(0,0,0,0)
        self.account = QtWidgets.QComboBox(self)
        self.account.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.account.setMinimumContentsLength(7)
        self.account.setAccessibleName(ACCOUNT.title)
        self.authorize = QtWidgets.QPushButton('登录／补授权…',self)
        self.authorize.clicked.connect(self.open_authorization)
        form.addWidget(QtWidgets.QLabel(ACCOUNT.title,self))
        form.addWidget(self.account)
        form.addWidget(self.authorize,alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
        self.status = WrappedHint(self)
        self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        form.addWidget(self.status)
        for parameter in parameters:
            if parameter.key==ACCOUNT.key:
                continue
            value = params.get(parameter.key,parameter.default)
            setter = partial(self.set_value,parameter.key)
            if spec.service=='sheets' and parameter.key=='area':
                control = SheetRangeEditor(value,self)
                control.changed.connect(setter)
            elif spec.service=='sheets' and parameter.key=='start_col':
                control = ColumnSpinBox(self)
                control.setValue(value)
                control.valueChanged.connect(setter)
            elif parameter.kind=='integer':
                control = QtWidgets.QSpinBox(self)
                control.setRange(parameter.minimum,parameter.maximum)
                control.setValue(value)
                control.valueChanged.connect(setter)
            elif parameter.kind=='choice':
                control = QtWidgets.QComboBox(self)
                control.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                control.setMinimumContentsLength(10)
                control.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,control.sizePolicy().verticalPolicy())
                for key,label in parameter.choices:
                    control.addItem(label,key)
                control.setCurrentIndex(max(0,control.findData(value)))
                control.currentIndexChanged.connect(lambda _,c=control,s=setter:s(c.currentData()))
                control.setToolTip(control.currentText())
                control.currentTextChanged.connect(control.setToolTip)
            elif parameter.kind=='multiline':
                control = QtWidgets.QPlainTextEdit(value,self)
                control.setMinimumHeight(72)
                if parameter.key=='rows':
                    control.setPlaceholderText('[["任务01","完成"]]')
                control.textChanged.connect(lambda c=control,s=setter:s(c.toPlainText()))
            else:
                control = QtWidgets.QLineEdit(value,self)
                control.textChanged.connect(setter)
            label = WrappedHint(parameter.title,self)
            label.setWordWrap(True)
            label.setBuddy(control)
            form.addWidget(label)
            form.addWidget(control)
            locked = lock_wired_parameter(self.parameter_sources, parameter.key, control)
            if locked is not None:
                form.addWidget(locked)
        self.account.currentIndexChanged.connect(self.change_account)
        self.refresh()

    def set_value(self,key,value):
        if key not in self.parameter_sources:
            self.changed({key:value})

    def change_account(self,*_):
        self.selected = self.account.currentData() or ''
        self.set_value(ACCOUNT.key,self.selected)
        self.update_hint()

    def refresh(self):
        self.rows = {}
        try:
            self.rows = account_rows(self.context,self.spec)
        except Exception as error:
            self.status.setText(str(error))
            self.account.setEnabled(False)
            return
        self.account.setEnabled(True)
        with QtCore.QSignalBlocker(self.account):
            self.account.clear()
            self.account.addItem('请选择账号','')
            for entry in sorted(self.rows.values(),key=lambda row:row['email'].casefold()):
                name,email = entry.get('label') or entry['email'],entry['email']
                label = email if name==email else f'{name}（{email}）'
                if not entry['purpose']:
                    label += ' · 待授权'
                self.account.addItem(label,entry['id'])
            if self.selected and self.account.findData(self.selected)<0:
                self.account.addItem('原账号已移除 · 请重新选择',self.selected)
            self.account.setCurrentIndex(max(0,self.account.findData(self.selected)))
        self.update_hint()

    def update_hint(self):
        chosen = self.rows.get(self.selected)
        ready = bool(chosen and chosen['purpose'])
        self.authorize.setEnabled(not ready)
        if ready:
            self.status.setText('本节点使用这个账号，不自动换号。')
        elif chosen:
            self.status.setText('此账号尚缺本节点所需权限，请点上方「登录／补授权」。')
        else:
            self.status.setText('请选择已有账号，或登录添加。凭据不会保存到工作流。')

    def open_authorization(self):
        try:
            page = self.context.open_google_authorization(purpose(self.spec.service,self.spec.read),parent=self.window(),
                account_id=self.selected if self.selected in self.rows else None)
            if page is not self.auth_page:
                self.auth_page = page
                page.accounts_changed.connect(self.refresh)
        except Exception as error:
            self.status.setText(str(error))
