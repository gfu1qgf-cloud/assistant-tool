from functools import partial
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AppDataStorage import data_file
from .core import MAX_BYTES, generate, run_scan


def run_generate(payload, context):
    context.check_canceled()
    return generate(**payload)


class QRDialog(QtWidgets.QDialog):
    def __init__(self,context,parent=None):
        super().__init__(parent)
        self.context=context
        self.current=self.source=self.artifact=None
        self.setWindowTitle('二维码工具')
        self.resize(760,640)
        self.setAcceptDrops(True)
        self.finished.connect(self.clear_session)
        root=QtWidgets.QVBoxLayout(self)
        self.tabs=QtWidgets.QTabWidget()
        root.addWidget(self.tabs,1)
        self.status=WrappedHint('默认在本机识别，不会自动打开二维码内容。')
        self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        root.addWidget(self.status)
        scan=self.panel('识别')
        self.buttons(scan,[('选择图片…',self.select_file),('粘贴截图',self.paste_image)])
        self.scan_image=self.image_label(scan,'可拖入图片，也可粘贴剪贴板截图')
        self.results=QtWidgets.QComboBox()
        scan.addWidget(self.results)
        self.value=QtWidgets.QPlainTextEdit(readOnly=True)
        self.value.setMaximumHeight(125)
        scan.addWidget(self.value)
        self.results.currentIndexChanged.connect(lambda _i:self.value.setPlainText(self.results.currentData() or ''))
        self.ai,self.copy_result,self.reuse=self.buttons(scan,[('AI 辅助…',self.ask_ai),
            ('复制当前结果',lambda:QtWidgets.QApplication.clipboard().setText(self.value.toPlainText())),
            ('用结果生成',self.reuse_result)])
        form_panel=self.panel('生成')
        self.text=QtWidgets.QPlainTextEdit()
        self.text.setPlaceholderText('输入要编码的文字、链接或数字')
        self.text.setMaximumHeight(95)
        form_panel.addWidget(self.text)
        form=QtWidgets.QFormLayout()
        form_panel.addLayout(form)
        self.ecc=self.combo([('L · 低','L'),('M · 中','M'),('Q · 较高','Q'),('H · 最高','H')])
        self.ecc.setCurrentIndex(1)
        self.mode=self.combo([('自动','AUTO'),('仅数字','NUMERIC'),('大写字母和数字','ALPHANUMERIC'),('UTF-8 字节','BYTE')])
        self.version=self.spin(0,40,0)
        self.version.setSpecialValueText('自动')
        self.scale,self.border=self.spin(2,24,8),self.spin(0,16,4)
        self.foreground,self.background=QtWidgets.QLineEdit('#000000'),QtWidgets.QLineEdit('#ffffff')
        for label,widgets in [('纠错／编码',(self.ecc,self.mode)),('版本／每格像素／留白格数',
                (self.version,self.scale,self.border)),('前景／背景（#RRGGBB）',(self.foreground,self.background))]:
            row=QtWidgets.QHBoxLayout()
            for widget in widgets: row.addWidget(widget)
            form.addRow(label,row)
        hint=WrappedHint('版本越高，格子越多；纠错越高，可用容量越少。建议至少留 4 格白边，掩模由编码器选。')
        hint.setWordWrap(True)
        form_panel.addWidget(hint)
        _,self.copy_image,self.save_image=self.buttons(form_panel,[('生成预览',self.make_code),
            ('复制图片',self.copy_code),('保存 PNG／SVG…',self.save_code)])
        self.preview=self.image_label(form_panel)
        self.update_actions()

    def panel(self,title):
        panel=QtWidgets.QWidget()
        self.tabs.addTab(panel,title)
        return QtWidgets.QVBoxLayout(panel)

    @staticmethod
    def combo(choices):
        control=QtWidgets.QComboBox()
        for label,key in choices: control.addItem(label,key)
        return control

    @staticmethod
    def spin(low,high,initial):
        control=QtWidgets.QSpinBox()
        control.setRange(low,high)
        control.setValue(initial)
        return control

    @staticmethod
    def buttons(layout,actions):
        row=QtWidgets.QHBoxLayout()
        layout.addLayout(row)
        controls=[]
        for name,func in actions:
            button=QtWidgets.QPushButton(name)
            button.clicked.connect(func)
            row.addWidget(button)
            controls.append(button)
        row.addStretch()
        return controls

    @staticmethod
    def image_label(layout,text=''):
        label=QtWidgets.QLabel(text)
        label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        label.setMinimumHeight(220)
        layout.addWidget(label,1)
        return label

    def update_actions(self):
        ready=self.current is None
        self.tabs.setEnabled(ready)
        self.ai.setEnabled(ready and bool(self.source) and not self.results.count())
        for button in (self.copy_result,self.reuse): button.setEnabled(ready and self.results.count()>0)
        for button in (self.copy_image,self.save_image): button.setEnabled(ready and bool(self.artifact))

    def submit(self,title,runner,payload,receive,kind='cpu'):
        if self.current is not None: return
        try:
            handle=self.context.submit_background_task(title=title,runner=runner,payload=payload,kind=kind,retryable=False)
        except Exception as error:
            self.status.setText(str(error))
            return
        self.current=handle
        self.status.setText(title+'…')
        handle.completed.connect(lambda data:self.current is handle and receive(data))
        handle.failed.connect(lambda error:self.current is handle and self.status.setText(str(error)))
        handle.finished.connect(lambda:self.finish(handle))
        self.update_actions()

    def finish(self,handle):
        if self.current is handle:
            self.current=None
            self.update_actions()

    @staticmethod
    def display(label,raw):
        image=QtGui.QPixmap()
        if image.loadFromData(raw):
            label.setPixmap(image.scaled(max(215,label.width()-5),max(215,label.height()-5),
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,QtCore.Qt.TransformationMode.FastTransformation))

    def select_file(self):
        filename,_=QtWidgets.QFileDialog.getOpenFileName(self,'选择二维码','',
            '图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff);;所有文件 (*)')
        if filename: self.read_file(filename)

    def read_file(self,filename):
        if self.current is not None: return
        try:
            path=Path(filename)
            if not path.is_file() or path.stat().st_size>MAX_BYTES:
                raise ValueError('图片不存在或超过 16 MB。')
            with data_file(path).open('rb') as stream:
                self.scan(stream.read(MAX_BYTES+1))
        except (OSError,ValueError) as error:
            self.status.setText(str(error))

    def paste_image(self):
        image=QtWidgets.QApplication.clipboard().image()
        if image.isNull():
            self.status.setText('剪贴板里没有图片，请先截图或复制图片。')
            return
        if max(image.width(),image.height())>1800:
            image=image.scaled(1800,1800,QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        data=QtCore.QBuffer()
        if data.open(QtCore.QIODevice.OpenModeFlag.WriteOnly) and image.save(data,'PNG'):
            self.scan(bytes(data.data()))

    @staticmethod
    def dropped_file(event):
        urls=event.mimeData().urls()
        return urls[0].toLocalFile() if len(urls)==1 and urls[0].isLocalFile() else ''

    def dragEnterEvent(self,event):
        if self.current is None and self.dropped_file(event): event.acceptProposedAction()

    def dropEvent(self,event):
        if filename:=self.dropped_file(event):
            self.read_file(filename)
            event.acceptProposedAction()

    def scan(self,raw):
        if self.current is not None: return
        self.tabs.setCurrentIndex(0)
        self.source=None
        self.results.clear()
        self.scan_image.setText('识别中…')
        self.submit('本地二维码识别',run_scan,{'image':raw},self.show_scan)

    def show_scan(self,result):
        self.source=result['image']
        self.display(self.scan_image,result.get('repair',self.source))
        self.results.clear()
        for index,value in enumerate(result['values'],1):
            self.results.addItem(f'识别结果 {index}',value)
        if result['values']:
            self.status.setText(f"本地扫码成功：{len(result['values'])} 个不同结果。")
        elif result['assisted']:
            self.status.setText('已按 AI 定位拉正，仍未读到有效二维码。没有采用推测的内容。')
        else:
            self.status.setText('本地未识别。可换图、裁剪二维码附近，或点 AI 辅助。')

    def reuse_result(self):
        self.text.setPlainText(self.value.toPlainText())
        self.tabs.setCurrentIndex(1)

    def ask_ai(self):
        if not self.source or self.current is not None: return
        from model.AIProviderClient import PROVIDERS, validate_model
        from model.OfflineMode import require_online
        box=QtWidgets.QDialog(self)
        box.setWindowTitle('确认发送截图给 AI')
        layout=QtWidgets.QFormLayout(box)
        info=WrappedHint('会把当前图片发送到所选服务商，可能收费。验证码、登录、付款或私人二维码请勿发送。')
        info.setWordWrap(True)
        layout.addRow(info)
        providers=self.combo([(PROVIDERS[key],key) for key in ('openai','gemini','openrouter')])
        model=QtWidgets.QLineEdit()
        model.setPlaceholderText('有图片输入能力的模型 ID')
        layout.addRow('服务商',providers)
        layout.addRow('模型',model)
        buttons=QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                          QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        confirm=buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        confirm.setText('确认发送这张图')
        confirm.setEnabled(False)
        model.textChanged.connect(lambda value:confirm.setEnabled(bool(value.strip())))
        buttons.accepted.connect(box.accept)
        buttons.rejected.connect(box.reject)
        layout.addRow(buttons)
        if box.exec()!=QtWidgets.QDialog.DialogCode.Accepted: return
        try:
            require_online('二维码 AI 辅助')
            provider=providers.currentData()
            name=validate_model(provider,model.text())
            service=self.context.ai_workflows
            binding=service.bind(provider,self.context.load_config())['binding']
        except Exception as error:
            self.status.setText(str(error))
            return
        self.submit('二维码 AI 辅助',partial(run_scan,ai=service),
                    {'image':self.source,'provider':provider,'model':name,'binding':binding},self.show_scan,'network')

    def make_code(self):
        self.artifact=None
        self.preview.clear()
        self.update_actions()
        self.submit('生成二维码',run_generate,dict(text=self.text.toPlainText(),ecc=self.ecc.currentData(),
            version=self.version.value(),mode=self.mode.currentData(),scale=self.scale.value(),border=self.border.value(),
            foreground=self.foreground.text().strip(),background=self.background.text().strip()),self.show_code)

    def show_code(self,result):
        self.artifact=result
        self.display(self.preview,result['png'])
        self.status.setText(f"版本 {result['version']} · {result['modules']}×{result['modules']} 格 · {result['pixels']} px")

    def copy_code(self):
        if self.artifact:
            QtWidgets.QApplication.clipboard().setImage(QtGui.QImage.fromData(self.artifact['png']))

    def save_code(self):
        if not self.artifact: return
        path,kind=QtWidgets.QFileDialog.getSaveFileName(self,'保存二维码','二维码','PNG (*.png);;SVG (*.svg)')
        if not path: return
        suffix='svg' if kind.startswith('SVG') else 'png'
        if not Path(path).suffix:
            path+=f'.{suffix}'
            buttons=QtWidgets.QMessageBox.StandardButton
            if Path(path).exists() and QtWidgets.QMessageBox.question(
                    self,'确认覆盖','该文件已存在，要替换吗？',buttons.Yes|buttons.No,buttons.No)!=buttons.Yes:
                return
        if Path(path).suffix.lower()!=f'.{suffix}':
            self.status.setText(f'文件扩展名应为 .{suffix}；未写入。')
            return
        save=QtCore.QSaveFile(path)
        raw=self.artifact[suffix]
        if not save.open(QtCore.QIODevice.OpenModeFlag.WriteOnly) or save.write(raw)!=len(raw) or not save.commit():
            self.status.setText('保存失败：'+save.errorString())
            return
        self.status.setText('二维码已保存。')

    def clear_session(self,*_):
        if self.current is not None:
            self.current.requestInterruption()
            self.current=None
        self.source=self.artifact=None
        self.results.clear()
        self.value.clear()
        self.text.clear()
        self.scan_image.setText('可拖入图片，也可粘贴剪贴板截图')
        self.preview.clear()
        self.update_actions()
