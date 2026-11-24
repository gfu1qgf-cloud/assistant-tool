"""Embedded Monaco workbench. This web page is offline and never runs Python."""
import copy
import json
from pathlib import Path
import re

from qt_compat import QtCore, QtGui, QtWidgets
from model.node_workflow.code_node import port_specs, signature
from model.node_workflow.lex import describe, KIND
from model.node_workflow.graph import execution_mode
from .node_code_editor import CodeNodeEditor

ASSETS=Path(__file__).resolve().with_name('lex_assets')


class EditorBridge(QtCore.QObject):
    load=QtCore.Signal(str,str)
    updateSchema=QtCore.Signal(str)
    problem=QtCore.Signal(int,str)
    action=QtCore.Signal(str)
    received=QtCore.Signal()
    modified=QtCore.Signal(str)
    oversized=QtCore.Signal()
    requested=QtCore.Signal(str)

    @QtCore.Slot()
    def ready(self): self.received.emit()

    @QtCore.Slot(str)
    def edited(self, code):
        if len(code.encode('utf-8')) <= 256000:
            self.modified.emit(code)
        else:
            self.oversized.emit()

    @QtCore.Slot(str)
    def command(self,name):
        if name in {'save','run'}: self.requested.emit(name)


def editor_view(parent, bridge):
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineUrlRequestInterceptor
    from PySide6.QtWebEngineWidgets import QWebEngineView

    class Requests(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self,info):
            url=info.requestUrl()
            if url.scheme()=='qrc' and url.path()=='/qtwebchannel/qwebchannel.js':
                return
            if url.isLocalFile() and Path(url.toLocalFile()).resolve().is_relative_to(ASSETS.resolve()):
                return
            info.block(True)

    class Page(QWebEnginePage):
        def acceptNavigationRequest(self,url,_kind,is_main):
            return is_main and url.isLocalFile() and Path(url.toLocalFile()).resolve()==ASSETS/'index.html'

    view=QWebEngineView(parent)
    profile=QWebEngineProfile()
    profile._filter=Requests(profile)
    profile.setUrlRequestInterceptor(profile._filter)
    page=Page(profile,view)
    page.destroyed.connect(profile.deleteLater)
    view._profile=profile
    channel=QWebChannel(page)
    channel.registerObject('lex',bridge)
    page.setWebChannel(channel)
    view.setPage(page)
    view.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.NoContextMenu)
    return view


class LexStudio(QtWidgets.QDialog):
    """Native workbench chrome; official embedded Monaco editor in the center."""

    def __init__(self, workspace, node):
        super().__init__(workspace)
        self.setWindowTitle('LEX · 脚本工作台')
        self.setWindowFlag(QtCore.Qt.WindowType.WindowMaximizeButtonHint)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(1180,760)
        self.workspace, self.node_id=workspace,node['id']
        self.trial_host, self.trial_id=workspace.lex_trial_target(self.node_id)
        self.params=copy.deepcopy(node['params'])
        self.saved=copy.deepcopy(self.params)
        self.source=self.params['code']
        self.api=describe(workspace.registry,execution_mode(self.trial_host.graph))
        self.bridge=EditorBridge(self)
        self.editor_ready=False
        self.source_valid=True
        self.trial_source=None
        self.ready_capabilities={e['name']:e for e in self.api}
        root=QtWidgets.QVBoxLayout(self)
        row=QtWidgets.QHBoxLayout()
        root.addLayout(row)
        self.save_button=QtWidgets.QPushButton('保存到节点 · Ctrl+S')
        self.run_button=QtWidgets.QPushButton('试跑 · F5')
        self.stop_button=QtWidgets.QPushButton('停止试跑')
        for button in (self.save_button,self.run_button,self.stop_button): row.addWidget(button)
        self.stop_button.setEnabled(False)
        row.addStretch()
        self.status=QtWidgets.QLabel('正在加载本地编辑器…')
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        row.addWidget(self.status)
        split=QtWidgets.QSplitter()
        body=QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        root.addWidget(body,1)
        body.addWidget(split)
        left=QtWidgets.QWidget()
        left_layout=QtWidgets.QVBoxLayout(left)
        search=QtWidgets.QLineEdit()
        search.setPlaceholderText('搜索插件能力…')
        self.capabilities=QtWidgets.QListWidget()
        self.help=QtWidgets.QPlainTextEdit(readOnly=True)
        for item in (search,self.capabilities,self.help): left_layout.addWidget(item)
        split.addWidget(left)
        self.save_button.setEnabled(False)
        self.run_button.setEnabled(False)
        if (ASSETS/'vendor/vs/loader.js').is_file():
            try:
                self.web=editor_view(self,self.bridge)
                split.addWidget(self.web)
                self.web.loadFinished.connect(self._load_finished)
                self.web.load(QtCore.QUrl.fromLocalFile(str(ASSETS/'index.html')))
                QtCore.QTimer.singleShot(15000,self,self._startup_deadline)
            except (ImportError,RuntimeError) as error:
                self._unavailable(split,str(error))
        else:
            self._unavailable(split,'缺少离线编辑器资产。请从程序目录运行 python tools/fetch_lex_editor.py。')
        side=QtWidgets.QTabWidget()
        self.io=QtWidgets.QTreeWidget()
        self.io.setHeaderLabels(['端口','连接／最近运行值'])
        side.addTab(self.io,'输入 / 输出')
        self.ports=CodeNodeEditor(self.params,self.change_ports)
        self.ports.code.hide()
        self.ports.approve.hide()
        side.addTab(self.ports,'端口设置')
        split.addWidget(side)
        split.setSizes([250,640,290])
        self.console=QtWidgets.QPlainTextEdit(readOnly=True)
        self.console.setPlaceholderText('运行日志、错误和结果')
        self.console.setMaximumBlockCount(240)
        body.addWidget(self.console)
        body.setSizes([610,115])
        self.bridge.received.connect(self.loaded)
        self.bridge.modified.connect(self.edited)
        self.bridge.oversized.connect(self.reject_large_source)
        self.bridge.requested.connect(self.command)
        search.textChanged.connect(self.list_capabilities)
        self.capabilities.currentTextChanged.connect(self.show_capability)
        self.save_button.clicked.connect(lambda: self.bridge.action.emit('save'))
        self.run_button.clicked.connect(lambda: self.bridge.action.emit('run'))
        self.stop_button.clicked.connect(self.stop_trial)
        self.list_capabilities('')
        self.show_io()

    def _unavailable(self, parent, message):
        self.web=None
        label=QtWidgets.QLabel(message)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        parent.addWidget(label)
        self.status.setText('编辑器未就绪')

    def _load_finished(self,success):
        if not success: self.status.setText('离线编辑器加载失败')

    def _startup_deadline(self):
        if not self.editor_ready:
            self.status.setText('编辑器未能启动；可关闭重开。如仍失败，请检查 Monaco 资产和 Qt WebEngine。')

    def schema(self):
        return json.dumps({'api':self.api,'inputs':port_specs(self.params,'inputs')},ensure_ascii=False,allow_nan=False)

    @QtCore.Slot()
    def loaded(self):
        self.editor_ready=True
        self.bridge.load.emit(self.source,self.schema())
        self.status.setText('就绪')
        self.save_button.setEnabled(True)
        self.run_button.setEnabled(True)

    @QtCore.Slot(str)
    def edited(self,source):
        self.source_valid=True
        self.source=source
        self.save_button.setEnabled(True)
        self.run_button.setEnabled(True)
        if source!=self.saved['code']:
            self.status.setText('脚本未保存')
        self.bridge.problem.emit(0,'')

    @QtCore.Slot()
    def reject_large_source(self):
        self.source_valid=False
        self.save_button.setEnabled(False)
        self.run_button.setEnabled(False)
        self.status.setText('脚本超过 256 KB；请缩短后再保存或试跑')

    def change_ports(self,params):
        self.params.update({key:copy.deepcopy(params[key]) for key in ('inputs','outputs','timeout','memory')})
        self.bridge.updateSchema.emit(self.schema())
        self.show_io()
        return True

    def list_capabilities(self, filter_text):
        self.capabilities.clear()
        text=filter_text.casefold()
        self.capabilities.addItems([name for name,item in self.ready_capabilities.items()
                                    if text in (name+' '+item['title']+' '+item['description']).casefold()])
        if self.capabilities.count(): self.capabilities.setCurrentRow(0)

    def show_capability(self,name):
        value=self.ready_capabilities.get(name)
        if value:
            params='\n'.join(a['name']+' · '+a['type']+' · '+a['description'] for a in value['args'])
            self.help.setPlainText(value['title']+'\n\n'+value['description']+'\n\n'+params)
        else:
            self.help.clear()

    def show_io(self, values=None):
        self.io.clear()
        scene=self.workspace.scene.nodes
        for direction,label in (('inputs','输入'),('outputs','输出')):
            actual=(values or {}).get(direction,{})
            category=QtWidgets.QTreeWidgetItem(self.io,[label,''])
            for port in port_specs(self.params,direction):
                edges=(e for e in self.workspace.graph['connections']
                       if (e[2],e[3])==(self.node_id,port['id']) and direction=='inputs'
                       or (e[0],e[1])==(self.node_id,port['id']) and direction=='outputs')
                titles=[]
                for a,b,c,d in edges:
                    sibling=scene.get(a if direction=='inputs' else c)
                    titles.append(sibling.definition.title if sibling else '节点')
                default=port.get('default')
                link='、'.join(titles) or ('缺少必填输入' if direction=='inputs' and port['required'] and default is None
                                          else '默认：'+str(default)[:130] if direction=='inputs' else '未连接')
                trace=link+(' ｜ '+actual[port['name']] if port['name'] in actual else '')
                QtWidgets.QTreeWidgetItem(category,[port['name']+' · '+port['type'],trace])
        self.io.expandAll()

    def save(self, *, authorize=False):
        node=next((n for n in self.workspace.graph['nodes'] if n['id']==self.node_id and n['kind']==KIND),None)
        if node is None or node['params']!=self.saved:
            self.show_error('节点已更改或删除，请重新打开编辑器，未覆盖已有内容。')
            return False
        params={**self.params,'code':self.source}
        try:
            if len(self.source.encode('utf-8'))>256000: raise ValueError('LEX 代码最多256KB。')
            approved=signature(params)
            if authorize and params.get('approved')!=approved:
                buttons=QtWidgets.QMessageBox.StandardButton
                if QtWidgets.QMessageBox.question(self,'授权本地脚本',
                        '只运行你自己写的、或已检查过的代码。子进程不是安全沙箱，代码拥有本机用户权限。\n'
                        '授权此版本并试跑吗？',buttons.Yes|buttons.No,buttons.No)!=buttons.Yes:
                    return False
                params['approved']=approved
            elif params.get('approved')!=approved:
                params['approved']=''
            if params!=self.saved and not self.workspace.set_node_parameters(node,params):
                raise ValueError('节点未保存：检查现有连线和端口类型。')
            self.params=self.saved=copy.deepcopy(params)
            self.status.setText('已保存到工作流草稿')
            return True
        except (TypeError,ValueError) as error:
            self.show_error(str(error))
            return False

    def command(self,name):
        if not self.editor_ready or not self.source_valid or self.stop_button.isEnabled(): return
        if not self.save(authorize=name=='run'): return
        if name=='run':
            self.console.clear()
            if self.trial_host.preview_handle and self.trial_host.preview_handle.isRunning():
                self.show_error('另一个节点正在预览，请结束后再试跑。')
                return
            self.workspace.preview_node(self.node_id)

    def trial_started(self,handle):
        self.trial_source=self.source
        self.stop_button.setEnabled(True)
        self.status.setText('正在试跑…')
        handle.progressChanged.connect(self.receive_progress)
        handle.finished.connect(self.trial_done)

    @QtCore.Slot(str,object)
    def receive_progress(self,message,_progress):
        self.console.appendPlainText(str(message))

    @QtCore.Slot()
    def trial_done(self):
        self.stop_button.setEnabled(False)
        if self.status.text().startswith('正在'):
            self.status.setText('试跑已停止')

    def stop_trial(self):
        if self.trial_host._active_preview_node==self.trial_id and self.trial_host.preview_handle:
            self.trial_host.preview_handle.requestInterruption()
            self.status.setText('正在安全停止…')

    def show_result(self,result):
        self.show_io(result.get('lex_io'))
        self.console.appendPlainText(result.get('text',''))
        suffix = ' · 编辑器已有新修改' if self.source!=self.trial_source else ''
        self.status.setText('试跑完成 · '+('模拟输入' if result.get('simulation') else '当前工作流输入')+suffix)

    def show_error(self,error):
        text=str(error)
        self.status.setText('未完成 · 查看底部详情')
        self.console.appendPlainText(text)
        match=re.search(r'(?:LEX|Python)\s*第\s*(\d+)\s*行',text)
        if match and (not self.stop_button.isEnabled() or self.source==self.trial_source):
            self.bridge.problem.emit(int(match[1]),text)

    def closeEvent(self,event):
        if not self.source_valid or self.source!=self.saved['code'] or self.params!=self.saved:
            buttons=QtWidgets.QMessageBox.StandardButton
            if QtWidgets.QMessageBox.question(self,'关闭 LEX','放弃此窗口尚未保存的修改？',
                                               buttons.Yes|buttons.No,buttons.No)!=buttons.Yes:
                event.ignore()
                return
        self.stop_trial()
        super().closeEvent(event)
