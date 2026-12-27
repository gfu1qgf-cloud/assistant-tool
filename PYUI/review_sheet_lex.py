"""Edit the review adapter without opening the source tree or accessing Sheets."""
import csv
import io
import json

from qt_compat import QtCore, QtGui, QtWidgets
from model.QtThreadLifecycle import connect_thread_finished
from PYUI.wrapped_hint import WrappedHint
from model.ReviewSheetLex import DEFAULT_CODE, DEFAULT_RANGE, checked_range, load_rule, save_rule
from model import TableRuleLex as table_rules
from model.TableRuleSamples import GROUPS, load_sample as load_shared_sample, save_sample as save_shared_sample
from model.TableRuleSamples import shift_merges, validate_merges
from model.TableRuleTrial import MAX_COLUMNS, MAX_ROWS, record_sample, run_trial, sample_for, validate_grid
from .table_rule_test_grid import RuleGrid


def parse_trial_sample(text):
    if len(text.encode("utf-8")) > 4 * 1024 * 1024:
        raise ValueError("测试表单次粘贴最多 4 MB；请只复制要验证的表头和数据范围。")
    first = text.lstrip().partition("\n")[0]
    if first.startswith("[") and "\t" not in first:
        try:
            sample = json.loads(text)
        except json.JSONDecodeError:
            sample = list(csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True))
    else:
        sample = list(csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True))
    validate_grid(sample)
    if not sample:
        raise ValueError("请先粘贴表头和样例数据。")
    return sample


class ReviewSheetRulesSettingsPage(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        intro = WrappedHint(
            "换表时先改脚本顶部的中文参数。用本地测试表试读、试写，"
            "同一张表的读取和填写共用一份保存的样例。测试不加载凭据、不写真正的表格。", self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.buttons = {}
        for title, keys in (("审核表", ("review_read", "review_write")), ("任务表", ("task_read", "task_write"))):
            section = QtWidgets.QGroupBox(title, self)
            content = QtWidgets.QVBoxLayout(section)
            for key in keys:
                label = "审核表读取" if key == "review_read" else table_rules.LABELS[key]
                button = QtWidgets.QPushButton("编辑" + label + "规则…", section)
                self.buttons[key] = button
                content.addWidget(button, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
                button.clicked.connect(lambda _=False, kind=key: self.open_editor(kind))
            layout.addWidget(section)
        self.edit_button = self.buttons["review_read"]
        layout.addStretch()

    def open_editor(self, kind="review_read"):
        ReviewSheetLexDialog(self, kind).exec()


class RuleTrial(QtCore.QThread):
    result = QtCore.Signal(object, str)

    def __init__(self, code, sample, kind, source, request, area, parent):
        super().__init__(parent)
        self.code, self.sample = code, sample
        self.kind, self.source, self.request, self.area = kind, source, request, area

    def run(self):
        try:
            result = run_trial(self.kind, self.code, self.sample, source=self.source,
                               request=self.request, area=self.area)
        except Exception as error:
            self.result.emit(None, str(error))
        else:
            self.result.emit(result, "")


class ReviewSheetLexDialog(QtWidgets.QDialog):
    def __init__(self, parent, kind="review_read"):
        super().__init__(parent)
        self.kind = kind
        self.default_code = DEFAULT_CODE if kind == "review_read" else table_rules.TEMPLATES[kind]
        self.is_write = kind.endswith("_write")
        label = "审核表读取" if kind == "review_read" else table_rules.LABELS[kind]
        self.setWindowTitle("LEX · " + label + "规则")
        self.resize(1050, 720)
        self.trial = None
        self.tested = None
        self.bridge = None
        self.web_ready = False
        self.source_valid = True
        self.sample_dirty = False
        self.saved_sample = False
        self.preview_available = False
        self.sample_label = "审核表" if GROUPS[kind] == "review" else "任务表"
        message = "一般只改顶部参数区。可把表头和数据直接粘贴到本地测试表。F5 只操作本地副本，绿色是试写改变。"
        try:
            self.source, area = (load_rule() if kind == "review_read" else
                                 (table_rules.active_code(kind) or self.default_code, DEFAULT_RANGE))
        except (ValueError, OSError) as error:
            self.source, area = self.default_code, DEFAULT_RANGE
            message = "已显示内置草稿；原规则未覆盖。读取失败：" + str(error)
        layout = QtWidgets.QVBoxLayout(self)
        intro = WrappedHint(message)
        intro.setWordWrap(True)
        intro.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        layout.addWidget(intro)
        form = QtWidgets.QFormLayout()
        self.area = QtWidgets.QLineEdit(area)
        if kind == "review_read":
            form.addRow("读取列范围", self.area)
        else:
            self.area.hide()
        self.source_combo = QtWidgets.QComboBox(self)
        self.source_combo.addItem("Google 任务提交表", "google")
        self.source_combo.addItem("本地 ODS 任务登记表", "ods")
        if kind == "task_read":
            form.addRow("试跑目标", self.source_combo)
            self.source_combo.currentIndexChanged.connect(self.trial_target_changed)
        else:
            self.source_combo.hide()
        layout.addLayout(form)

        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.code = QtWidgets.QPlainTextEdit(self.source)
        self.code.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.tabs.addTab(self.code, "脚本")
        self.code.textChanged.connect(lambda: self.changed(self.code.toPlainText()))
        grid_page = QtWidgets.QWidget(self.tabs)
        grid_layout = QtWidgets.QVBoxLayout(grid_page)
        commands = QtWidgets.QHBoxLayout()
        self.load_sample = QtWidgets.QPushButton("载入内置例子")
        self.save_sample = QtWidgets.QPushButton("保存共享样例")
        self.undo_preview = QtWidgets.QPushButton("返回样例")
        self.save_sample.setToolTip("保存当前样例；同一张表的读取和填写都会自动载入。")
        self.load_sample.setToolTip("只替换当前草稿。已保存的样例不会被覆盖，除非再点保存。")
        self.undo_preview.setEnabled(False)
        for button in (self.save_sample, self.load_sample, self.undo_preview):
            commands.addWidget(button)
        commands.addStretch()
        grid_layout.addLayout(commands)
        hint = WrappedHint(f"Ctrl+V 粘贴，Ctrl+C 复制，双击编辑，右键可增删或合并。"
                                f"最多 {MAX_ROWS} 行 × {MAX_COLUMNS} 列；公式不执行。")
        hint.setWordWrap(True)
        grid_layout.addWidget(hint)
        self.sample_status = WrappedHint()
        self.sample_status.setWordWrap(True)
        self.sample_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        grid_layout.addWidget(self.sample_status)
        values, merges = sample_for(kind, self.source_combo.currentData()), []
        load_error = ""
        try:
            loaded = load_shared_sample(kind)
            if loaded is not None:
                values, merges = loaded
                self.saved_sample = True
        except (ValueError, OSError) as error:
            load_error = "无法载入已保存样例，已显示内置例子：" + str(error)
        self.grid_stack = QtWidgets.QStackedWidget(grid_page)
        self.sample = RuleGrid(values, parse_trial_sample, self.grid_stack, merges=merges)
        self.preview = RuleGrid([], parse_trial_sample, self.grid_stack, locked=True)
        self.grid_stack.addWidget(self.sample)
        self.grid_stack.addWidget(self.preview)
        grid_layout.addWidget(self.grid_stack)
        self.grid_page = grid_page
        self.tabs.addTab(grid_page, "本地测试表")
        self.sample.edited.connect(self.grid_edited)
        self.sample.pasted.connect(self.sample_message)
        self.load_sample.clicked.connect(self.reload_sample)
        self.save_sample.clicked.connect(self.persist_sample)
        self.undo_preview.clicked.connect(self.revert_preview)
        self.sample_message(load_error)
        self.request = QtWidgets.QPlainTextEdit(json.dumps(record_sample(kind), ensure_ascii=False, indent=2), self)
        if self.is_write:
            self.request.setToolTip("模拟程序提交的 settings 和 records。不会上传或写入其中的链接。")
            self.tabs.addTab(self.request, "模拟提交数据")
            self.request.textChanged.connect(self.invalidate)
        else:
            self.request.hide()
        self.output = QtWidgets.QPlainTextEdit(readOnly=True)
        self.tabs.addTab(self.output, "试跑结果")
        self.area.textChanged.connect(self.invalidate)

        buttons = QtWidgets.QHBoxLayout()
        self.restore = QtWidgets.QPushButton("载入内置模板")
        self.restore.setToolTip("只替换编辑器草稿，不会覆盖已启用的规则；试跑后仍需手动启用。")
        self.run = QtWidgets.QPushButton("试跑 · F5")
        self.enable = QtWidgets.QPushButton("启用已试跑规则")
        self.enable.setEnabled(False)
        close = QtWidgets.QPushButton("关闭")
        for button in (self.restore, self.run, self.enable, close):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.restore.clicked.connect(self.restore_rule)
        self.run.clicked.connect(self.request_trial)
        self.enable.clicked.connect(self.request_enable)
        close.clicked.connect(self.reject)
        self.shortcut = QtGui.QShortcut(QtGui.QKeySequence("F5"), self)
        self.shortcut.activated.connect(self.request_trial)
        self.attach_lex_editor()

    def attach_lex_editor(self):
        # Reuse the existing offline Monaco editor; retain a native editor if
        # the optional offline assets or QtWebEngine are unavailable.
        from .lex_studio import ASSETS, EditorBridge, editor_view
        if not (ASSETS / "vendor/vs/loader.js").is_file():
            return
        try:
            bridge = EditorBridge(self)
            web = editor_view(self, bridge)
        except (ImportError, RuntimeError):
            return
        self.bridge, self.web = bridge, web
        bridge.received.connect(self.lex_loaded)
        bridge.modified.connect(self.changed)
        bridge.oversized.connect(self.reject_large_source)
        bridge.requested.connect(self.editor_command)
        web.load(QtCore.QUrl.fromLocalFile(str(ASSETS / "index.html")))

    def lex_loaded(self):
        self.web_ready = True
        self.lex_refresh()
        self.tabs.removeTab(0)
        self.tabs.insertTab(0, self.web, "LEX 脚本")
        self.tabs.setCurrentIndex(0)

    def invalidate(self):
        self.tested = None
        self.enable.setEnabled(False)

    def grid_edited(self):
        self.sample_dirty = True
        self.revert_preview()
        self.invalidate()

    def sample_message(self, message=""):
        if self.grid_stack.currentWidget() is self.preview:
            label = "F5 临时副本（只读），绿色为试写改动，不会保存到共享样例。"
        elif self.sample_dirty:
            label = self.sample_label + " · 有未保存的样例改动"
        elif self.saved_sample:
            label = self.sample_label + " · 正在使用已保存的共享样例"
        else:
            label = self.sample_label + " · 内置例子，可以替换并保存"
        self.sample_status.setText(label + (f"  |  {message}" if message else ""))

    def trial_target_changed(self):
        if not self.sample_dirty and not self.saved_sample:
            self.sample.set_values(sample_for(self.kind, self.source_combo.currentData()))
        self.revert_preview()
        self.invalidate()

    def reload_sample(self):
        self.sample.set_values(sample_for(self.kind, self.source_combo.currentData()))
        self.request.setPlainText(json.dumps(record_sample(self.kind), ensure_ascii=False, indent=2))
        self.grid_edited()

    def persist_sample(self):
        if self.trial is not None or self.grid_stack.currentWidget() is self.preview:
            return
        try:
            save_shared_sample(self.kind, self.sample.values(), self.sample.merges)
        except (ValueError, OSError) as error:
            QtWidgets.QMessageBox.warning(self, "没有保存样例", str(error))
            return
        self.sample_dirty, self.saved_sample = False, True
        self.sample_message("保存成功，读取和填写入口均可用。")

    def revert_preview(self):
        if self.preview_available:
            self.grid_stack.setCurrentWidget(self.sample)
            self.preview.set_values([])
            self.preview_available = False
        self.undo_preview.setEnabled(False)
        self.save_sample.setEnabled(self.trial is None)
        self.sample_message()

    def changed(self, code):
        self.source_valid = True
        self.run.setEnabled(self.trial is None)
        if self.source != code:
            self.source = code
            self.invalidate()

    def reject_large_source(self):
        self.source_valid = False
        self.invalidate()
        self.run.setEnabled(False)
        self.output.setPlainText("LEX 脚本不能超过 256 KB。")

    def restore_rule(self):
        self.changed(self.default_code)
        self.area.setText(DEFAULT_RANGE)
        if self.web_ready:
            self.lex_refresh()
        else:
            self.code.setPlainText(self.source)
        self.invalidate()

    def lex_refresh(self):
        name = "values" if self.kind == "review_read" else "data"
        self.bridge.load.emit(self.source, json.dumps({
            "api": [], "inputs": [{"id": name, "name": name, "title": "表格快照",
                                  "type": "list" if name == "values" else "mapping", "required": True}],
        }))

    def request_trial(self):
        if self.web_ready:
            self.bridge.action.emit("run")
        else:
            self.start_trial()

    def request_enable(self):
        if self.web_ready:
            self.bridge.action.emit("save")
        else:
            self.enable_rule()

    def editor_command(self, action):
        if action == "run":
            self.start_trial()
        elif action == "save":
            self.enable_rule()

    def start_trial(self):
        if self.trial is not None or not self.source_valid:
            return
        self.invalidate()
        self.tabs.setCurrentWidget(self.output)
        try:
            self.trial_area = checked_range(self.area.text())
            sample = self.sample.values()
            if not sample:
                raise ValueError("测试表没有数据。请粘贴表头和几行样例。")
            request = json.loads(self.request.toPlainText()) if self.is_write else None
        except (ValueError, csv.Error) as error:
            self.output.setPlainText(str(error))
            return
        self.revert_preview()
        self.output.setPlainText("正在离线试跑…")
        self.run.setEnabled(False)
        self.restore.setEnabled(False)
        self.area.setEnabled(False)
        self.sample.setEnabled(False)
        self.save_sample.setEnabled(False)
        self.load_sample.setEnabled(False)
        self.undo_preview.setEnabled(False)
        self.request.setReadOnly(True)
        self.source_combo.setEnabled(False)
        self.trial = RuleTrial(self.source, sample, self.kind, self.source_combo.currentData(),
                               request, self.trial_area, self)
        self.trial.result.connect(self.show_trial)
        connect_thread_finished(self.trial, self, "trial", self.finish_trial)
        self.trial.start()

    def show_trial(self, result, error):
        if error:
            self.output.setPlainText(error)
        else:
            count, changed = result["count"], result["changed"]
            if self.is_write:
                merges = self.sample.merges
                try:
                    if result.get("insert_count"):
                        merges = shift_merges(merges, 0, result["insert_at"] - 1, result["insert_count"])
                    covered = validate_merges(merges)
                    if any(cell in covered and covered[cell] != cell for cell in map(tuple, changed)):
                        raise ValueError("试写目标落在合并区域的非左上角。请在样例中取消合并，或调整填写列。")
                    self.preview.set_values(result["rows"], changed, merges=merges)
                except ValueError as error:
                    self.output.setPlainText(str(error))
                    return
            if count:
                self.tested = (self.trial.code, self.trial_area)
            summary = f"通过：{count} 条；试写 {len(changed)} 个单元格。"
            if not count:
                summary += "没有可验证的记录，请换样例后试跑再启用。"
            self.output.setPlainText(summary + "\n" + json.dumps(result["details"], ensure_ascii=False, indent=2))
            if self.is_write:
                self.preview_available = True
                self.grid_stack.setCurrentWidget(self.preview)
                self.sample_message()
                self.tabs.setCurrentWidget(self.grid_page)
                if changed:
                    self.preview.setCurrentCell(*changed[0])

    def finish_trial(self):
        # The lifecycle gate has joined this exact native thread, and owns deletion.
        self.trial = None
        self.run.setEnabled(self.source_valid)
        self.restore.setEnabled(True)
        self.area.setEnabled(True)
        self.sample.setEnabled(True)
        self.load_sample.setEnabled(True)
        self.save_sample.setEnabled(not self.preview_available)
        self.undo_preview.setEnabled(self.preview_available)
        self.request.setReadOnly(False)
        self.source_combo.setEnabled(True)
        self.enable.setEnabled(self.source_valid and self.tested == (self.source, self.area.text().strip().upper()))

    def enable_rule(self):
        if (self.trial is not None or not self.source_valid
                or self.tested != (self.source, self.area.text().strip().upper())):
            return
        effect = ("之后正式填写时会应用这份规则；现在只保存规则，不会写真表。" if self.is_write
                  else "之后正式读取时会应用这份规则；现在只保存规则。")
        answer = QtWidgets.QMessageBox.question(
            self, "启用本地 LEX 代码", "只运行你自己写或明确可信的代码。" + effect + "继续？",
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            if self.kind == "review_read":
                save_rule(*self.tested)
            else:
                table_rules.save_rule(self.kind, self.tested[0])
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "规则未启用", str(error))
            return
        self.accept()

    def reject(self):
        if self.trial is None:
            super().reject()
