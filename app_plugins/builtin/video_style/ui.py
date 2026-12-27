from pathlib import Path
from qt_compat import QtCore, QtGui, QtWidgets
from model.BackgroundTasks import BackgroundTaskHandle, directory_resource
from model.node_workflow.artistic_lut import PRESETS
from .engine import run_job, MODEL

class VideoList(QtWidgets.QListWidget):
    dropped=QtCore.pyqtSignal(object)
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.DropOnly)
    def dragEnterEvent(self,event):
        if any(u.isLocalFile() for u in event.mimeData().urls()): event.acceptProposedAction()
        else: event.ignore()
    def dragMoveEvent(self,event):
        self.dragEnterEvent(event)
    def dropEvent(self,event):
        paths=[u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.dropped.emit(paths);event.acceptProposedAction()
        else: event.ignore()

class StyleDialog(QtWidgets.QDialog):
    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context=context; self.worker=None
        self.setWindowTitle("视频风格化与调色 · 原尺寸")
        self.resize(680,480)
        layout=QtWidgets.QVBoxLayout(self)
        intro=QtWidgets.QLabel("支持批量视频。LUT快速调色无需AI；AI使用原尺寸整帧推理（1080p以内），保留动作但可能改变面部细节。")
        intro.setWordWrap(True); layout.addWidget(intro)
        self.sources=VideoList(); self.sources.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.sources.dropped.connect(self.add_urls)
        layout.addWidget(self.sources,1)
        row=QtWidgets.QHBoxLayout()
        add=QtWidgets.QPushButton("添加多个视频…"); add.clicked.connect(self.add_files); row.addWidget(add)
        remove=QtWidgets.QPushButton("移除选中"); remove.clicked.connect(self.remove_selected); row.addWidget(remove)
        layout.addLayout(row)
        self.mode=QtWidgets.QComboBox()
        for key,label,_ in PRESETS: self.mode.addItem("LUT · "+label,key)
        self.mode.addItem("AI · 高清关键帧传播（推荐试用）","ai_keyframe")
        self.mode.addItem("AI · 高清逐帧时序融合（慢）","ai_frame")
        self.mode.currentIndexChanged.connect(self.mode_changed)
        form=QtWidgets.QFormLayout(); form.addRow("风格",self.mode)
        self.strength=QtWidgets.QSpinBox(); self.strength.setRange(0,100); self.strength.setValue(100);self.strength.setSuffix("%")
        form.addRow("效果强度",self.strength)
        self.protect=QtWidgets.QCheckBox("保留绿色背景（色值保护，不是语义抠像）"); self.protect.setChecked(True);form.addRow(self.protect)
        self.output=QtWidgets.QLineEdit();self.output.setPlaceholderText("首个源视频目录（也可另选）")
        outrow=QtWidgets.QHBoxLayout();outrow.addWidget(self.output,1)
        browse=QtWidgets.QPushButton("选择…");browse.clicked.connect(self.choose_output);outrow.addWidget(browse)
        form.addRow("输出文件夹",outrow);layout.addLayout(form)
        self.progress=QtWidgets.QProgressBar();layout.addWidget(self.progress)
        self.status=QtWidgets.QLabel("可拖入多个视频；保留源文件，重名自动编号。")
        self.status.setWordWrap(True);layout.addWidget(self.status)
        buttons=QtWidgets.QHBoxLayout()
        self.run=QtWidgets.QPushButton("开始后台转换");self.run.clicked.connect(self.start);buttons.addWidget(self.run)
        self.cancel=QtWidgets.QPushButton("取消任务");self.cancel.setEnabled(False);self.cancel.clicked.connect(self.cancel_work);buttons.addWidget(self.cancel)
        self.open_folder=QtWidgets.QPushButton("打开成品文件夹");self.open_folder.clicked.connect(self.reveal);buttons.addWidget(self.open_folder)
        layout.addLayout(buttons)
        self.mode_changed()

    def add_urls(self,paths):
        present={self.sources.item(i).text() for i in range(self.sources.count())}
        for raw in paths:
            p=Path(raw)
            if p.is_file() and p.suffix.lower() in {".mp4",".mov",".mkv",".webm",".avi",".m4v"} and str(p) not in present:
                self.sources.addItem(str(p));present.add(str(p))
                if not self.output.text(): self.output.setText(str(p.parent))
    def add_files(self):
        paths,_=QtWidgets.QFileDialog.getOpenFileNames(self,"选择多个视频","","视频 (*.mp4 *.mov *.mkv *.webm *.avi *.m4v)")
        self.add_urls(paths)
    def remove_selected(self):
        for item in self.sources.selectedItems(): self.sources.takeItem(self.sources.row(item))
    def choose_output(self):
        p=QtWidgets.QFileDialog.getExistingDirectory(self,"选择输出目录",self.output.text())
        if p:self.output.setText(p)
    def mode_changed(self,*_):
        ai=str(self.mode.currentData()).startswith("ai_")
        self.strength.setValue(65 if ai else 100)
        self.status.setText(("AI模型已安装，原尺寸推理，CPU运行速度较慢。" if MODEL.is_file() else "AI模型未安装；LUT仍可用。") if ai else "LUT保留原分辨率、时长和声音，不依赖AI。")
    def start(self):
        if self.worker is not None:return
        sources=[self.sources.item(i).text() for i in range(self.sources.count())]
        directory=self.output.text().strip()
        if not sources or not directory or not Path(directory).is_dir():
            self.status.setText("请添加视频并选择已存在的输出目录。");return
        payload={"sources":sources,"directory":directory,"mode":self.mode.currentData(),"strength":self.strength.value()/100,"protect":self.protect.isChecked()}
        try:
            handle=self.context.submit_background_task(title="视频风格化 · "+str(len(sources))+"个文件",runner=run_job,payload=payload,kind="media",resources=[directory_resource(directory)])
            if not isinstance(handle, BackgroundTaskHandle):
                raise TypeError("后台任务没有返回可用的任务句柄。")
            self.worker=handle
            self.worker.progressChanged.connect(self.progress_changed)
            self.worker.completed.connect(self.completed)
            self.worker.failed.connect(self.failed)
            handle.finished.connect(self._task_finished)
            self.run.setEnabled(False);self.cancel.setEnabled(True);self.progress.setValue(0)
            self.status.setText("已提交后台任务，可关闭窗口。")
        except Exception as e:
            self.worker=None;self.status.setText(str(e))
    def progress_changed(self,message,value):
        self.status.setText(message)
        if value is not None:self.progress.setValue(value)
    def completed(self,result):
        self.status.setText(f"已完成：{len(result.get('paths',[]))} 个视频。")
        self.progress.setValue(100)
    def failed(self,message):self.status.setText(str(message))
    def _task_finished(self):
        self.worker=None;self.run.setEnabled(True);self.cancel.setEnabled(False)
    def cancel_work(self):
        if self.worker is not None:self.worker.requestInterruption();self.status.setText("正在取消…")
    def reveal(self):
        p=Path(self.output.text())
        if self.output.text() and p.is_dir():QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(p.resolve())))
    def closeEvent(self,event):
        if self.worker is not None:self.hide();event.ignore();return
        super().closeEvent(event)
