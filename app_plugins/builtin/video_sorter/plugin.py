"""Video assignment UI and worker ownership, separate from the main window."""
import os
import threading
from pathlib import Path
from qt_compat import QtCore, QtWidgets, QMessageBox
from app_plugins.api import MAIN_MENU, TASK_CONTEXT_MENU, PluginCommand, PluginSettingsPage
from model.QtThreadLifecycle import connect_thread_finished, thread_is_active
from .settings import VideoSorterSettingsPage, folder_value, saved_source, saved_threshold
from .watch import WATCH_KEY, SortWatchThread, make_plan
from .worker import VideoAssignmentThread


class VideoSorterPlugin(QtCore.QObject):
    legacy_state_changed = QtCore.pyqtSignal()
    plugin_id = 'video_sorter'
    display_name = '分拣视频'
    version = '1.1'
    required_api_version = 2

    def __init__(self):
        super().__init__()
        self.context = self.dialog = None
        self.task_dialog = None
        self.assign_video_thread = None
        self._legacy_stopping = None
        self._assign_video_button_text = '分拣视频'
        self._last_video_assign_result = None
        self.sort_operation = threading.Lock()
        self._legacy_owns_operation = False
        self._watch_thread = None
        self._watch_saved = False

    def register(self, context):
        self.context = context
        self.setParent(context.parent_widget)
        context.register_command(PluginCommand('open', '分拣视频…', lambda _rows: self.open_dialog(),
            frozenset({MAIN_MENU}), order=43))
        context.register_command(PluginCommand(
            'sort_into_selected_tasks', '按参考图分拣到所选任务…', self.open_for_tasks,
            frozenset({TASK_CONTEXT_MENU}), order=44, enabled=lambda rows: bool(rows),
            tooltip='从分拣站或指定视频中寻找与所选任务参考图匹配的成品，确认后才移动。'))
        context.register_command(PluginCommand(
            'watch_task_sorting', '监视并分拣到所选任务…', self.open_watch,
            frozenset({TASK_CONTEXT_MENU}), order=45, enabled=lambda rows: bool(rows),
            tooltip='持续看一个分拣目录，只移动能明确匹配所选任务的新视频。'))
        context.register_command(PluginCommand(
            'stop_task_sort_watch', '停止视频分拣监视', lambda _rows: self.cancel_watch(),
            frozenset({MAIN_MENU, TASK_CONTEXT_MENU}), order=46,
            enabled=lambda _rows: self._watch_thread is not None or self._watch_saved,
            tooltip='停止当前监视，同时取消下次自动恢复；不会撤销已移动的文件。'))
        context.register_settings_page(PluginSettingsPage(
            'defaults', '分拣视频', VideoSorterSettingsPage, order=206))

    def open_dialog(self):
        if self.dialog is None:
            from .ui import VideoSorterDialog
            self.dialog = VideoSorterDialog(self, self.context.parent_widget)
        elif not self.legacy_sort_active():
            self.dialog.refresh_defaults(self.context.load_config())
        self.dialog.show(); self.dialog.raise_(); self.dialog.activateWindow()
        return self.dialog

    def _selected_scope(self, rows):
        items = self.context.task_targets(rows, require_loaded=True)
        project = self.context.current_project_directory()
        if not items or project is None:
            return None, []
        targets = [{key: item[key] for key in ('target_dir', 'label')}
                   | {'task_id': item['task'].task_id, 'task_type': item['task'].task_type}
                   for item in items]
        return Path(project), targets

    def start(self):
        config = self.context.load_config()
        plan = config.get(WATCH_KEY)
        self._watch_saved = bool(plan)
        if isinstance(plan, dict) and plan:
            self._launch_watch(plan)

    def open_watch(self, rows):
        if self._watch_thread is not None:
            plan = self._watch_thread.plan
            QMessageBox.information(self.context.parent_widget, '分拣监视',
                f"正在监视（或正在停止）：{plan['source']}\n"
                '如需另选目录或任务，先点「停止视频分拣监视」。')
            return None
        project, targets = self._selected_scope(rows)
        if not targets:
            return None
        from .watch_ui import SortWatchDialog
        config = self.context.load_config()
        threshold = saved_threshold(config)
        dialog = SortWatchDialog(self.context.parent_widget, project, targets,
                                 saved_source(config), threshold)
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return None
            return self.start_watch(project, targets, folder_value(dialog.source.text()),
                                    threshold, persist=dialog.persist.isChecked())
        except (OSError, RuntimeError, ValueError) as error:
            self.Critical(f'未开启监视：{error}')
            return None
        finally:
            dialog.deleteLater()

    def start_watch(self, project, targets, source, threshold, *, persist=False):
        if self._watch_thread is not None:
            raise ValueError('请先停止当前监视。')
        plan = make_plan(source, project, targets, threshold)
        config = self.context.load_config()
        if persist or config.get(WATCH_KEY):
            if not self.context.patch_config({WATCH_KEY: plan if persist else None}, expected=config):
                raise OSError('监视设置未保存，请重试。')
        self._watch_saved = bool(persist)
        return self._launch_watch(plan)

    def _launch_watch(self, plan):
        thread = SortWatchThread(plan, self.sort_operation, self)
        thread.notice.connect(self._watch_notice)
        connect_thread_finished(thread, self, '_watch_thread', self._watch_finished)
        self._watch_thread = thread
        thread.start()
        return thread

    @QtCore.pyqtSlot(str)
    def _watch_notice(self, text):
        self.appendLog(f'分拣监视：{text}')

    def _watch_finished(self):
        self._watch_notice('已结束。')

    def _stop_watch_thread(self):
        thread = self._watch_thread
        if thread_is_active(thread):
            thread.requestInterruption()
            # An idle poll wakes immediately; don't wait on a large active move.
            thread.wait(40)
        return not thread_is_active(thread)

    def cancel_watch(self):
        stopped = self._stop_watch_thread()
        try:
            config = self.context.load_config()
            if config.get(WATCH_KEY):
                if not self.context.patch_config({WATCH_KEY: None}, expected=config):
                    raise OSError('未能清除下次启动时的监视设置。')
            self._watch_saved = False
        except (OSError, RuntimeError, ValueError) as error:
            self.Critical(f'已请求停止本次监视，但持久化设置未清除：{error}')
            return False
        self._watch_notice('已停止。' if stopped else '正在停止，当前文件会安全收尾。')
        return True

    def open_for_tasks(self, rows):
        if self.task_dialog is None or not self.task_dialog.busy:
            project, targets = self._selected_scope(rows)
            if not targets:
                return None
            config = self.context.load_config()
            if self.task_dialog is None:
                from .task_ui import TaskVideoSorterDialog
                self.task_dialog = TaskVideoSorterDialog(self, self.context.parent_widget)
            self.task_dialog.set_scope(project, targets, config)
        self.task_dialog.show()
        self.task_dialog.legacy_state_changed()
        self.task_dialog.raise_()
        self.task_dialog.activateWindow()
        return self.task_dialog

    def legacy_sort_active(self):
        return thread_is_active(self.assign_video_thread)

    def legacy_state(self):
        thread = self.assign_video_thread
        if not thread_is_active(thread):
            return 'idle', ''
        phase = getattr(thread, 'phase', '')
        return ('stopping' if self._legacy_stopping is thread else 'running',
                phase if isinstance(phase, str) else '')

    def request_legacy_stop(self):
        thread = self.assign_video_thread
        if not thread_is_active(thread):
            return None
        if self._legacy_stopping is not thread:
            self._legacy_stopping = thread
            thread.requestInterruption()
            if self.dialog is not None:
                self.dialog.run_button.setText('正在停止…')
                self.dialog.run_button.setEnabled(False)
            self.appendLog('已请求停止整批分拣；当前操作安全收尾后停止。')
            self.legacy_state_changed.emit()
        return thread

    @property
    def assign_video_btn(self):
        if self.dialog is None:
            from .ui import VideoSorterDialog
            self.dialog = VideoSorterDialog(self, self.context.parent_widget)
        return self.dialog.run_button

    def getTodayDir(self):
        if self.dialog is not None: return self.dialog.target.text().strip() or None
        return self.context.current_project_directory(require_loaded=False)

    def source_directory(self):
        if self.dialog is not None: return self.dialog.source.text().strip()
        return saved_source(self.context.load_config())

    def load_config(self):
        config = self.context.load_config()
        if self.dialog is not None: config['video_match_ratio_threshold'] = self.dialog.threshold.value()
        return config

    def Critical(self, message): QMessageBox.critical(self.context.parent_widget, '分拣视频', message)

    def appendLog(self, message):
        self.context.log(message)
        if self.dialog is not None: self.dialog.log.appendPlainText(message)

    def can_close(self):
        if not self._stop_watch_thread():
            return False, '视频分拣监视正在停止，请等当前文件安全收尾后再退出。'
        self.request_legacy_stop()
        if self.legacy_sort_active():
            return False, '整批分拣正在停止，请等当前操作结束后再退出。'
        return True, ''

    def stop(self):
        if not self._stop_watch_thread():
            return False
        self.request_legacy_stop()
        if self.legacy_sort_active():
            return False
        if self.dialog is not None: self.dialog.close()
        if self.task_dialog is not None: self.task_dialog.close()
        return True

    def assignVideo(self, *, worker_factory=None):
        if isinstance(self, VideoSorterPlugin) and self.task_dialog is not None and self.task_dialog.busy:
            self.Critical('所选任务的分拣正在运行，请等它结束后再开始整批分拣。')
            return None
        if self.assign_video_thread is not None and thread_is_active(self.assign_video_thread):
            if isinstance(self, VideoSorterPlugin):
                return self.request_legacy_stop()
            self.assign_video_thread.requestInterruption()
            self.assign_video_btn.setEnabled(False)
            self.assign_video_btn.setText("正在停止…")
            self.appendLog("已请求停止视频分拣，等待当前文件处理完成...")
            return self.assign_video_thread

        today_dir = self.getTodayDir()
        source = getattr(type(self), 'source_directory', None)
        if callable(source):
            VIDEO_ROOT_DIR = source(self)
        else:
            from globalValue import globalValue
            VIDEO_ROOT_DIR = globalValue.videoSortingStationPath()

        if today_dir is None:
            return None
        if not str(VIDEO_ROOT_DIR or "").strip():
            self.Critical("没有配置视频来源目录。")
            return None

        try:
            MATCH_RATIO_THRESHOLD = float(
                self.load_config().get("video_match_ratio_threshold", 0.03)
            )
        except (TypeError, ValueError):
            MATCH_RATIO_THRESHOLD = 0.03
        MATCH_RATIO_THRESHOLD = min(1.0, max(0.0, MATCH_RATIO_THRESHOLD))

        if not os.path.exists(VIDEO_ROOT_DIR) or not os.path.exists(today_dir):
            self.Critical("视频来源目录或当前任务目录配置错误。")
            return None

        if not self._assign_video_button_text:
            self._assign_video_button_text = self.assign_video_btn.text() or "分拣视频"
        self.assign_video_btn.setText("停止分拣")
        self.assign_video_btn.setEnabled(True)

        thread = (worker_factory or VideoAssignmentThread)(
            today_dir=today_dir,
            video_root_dir=VIDEO_ROOT_DIR,
            match_ratio_threshold=MATCH_RATIO_THRESHOLD,
            parent=self,
        )
        if isinstance(self, VideoSorterPlugin):
            thread.recycle_duplicates = True
            self._legacy_stopping = None
        thread.log.connect(self.appendLog)
        thread.completed.connect(self.onAssignVideoCompleted)
        thread.failed.connect(self.onAssignVideoFailed)
        connect_thread_finished(thread, self, 'assign_video_thread', self.onAssignVideoFinished)

        self.assign_video_thread = thread
        if isinstance(self, VideoSorterPlugin):
            if not self.sort_operation.acquire(blocking=False):
                self.onAssignVideoFinished()
                self.Critical('分拣监视正在处理视频，请稍后再试，或先停止监视。')
                return None
            self._legacy_owns_operation = True
        if getattr(self, 'dialog', None) is not None: self.dialog.busy(True)
        try:
            thread.start()
        except Exception:
            self.onAssignVideoFinished()
            raise
        if isinstance(self, VideoSorterPlugin):
            self.legacy_state_changed.emit()
        return thread

    def onAssignVideoCompleted(self, matched_count, total_count):
        self._last_video_assign_result = (matched_count, total_count)

    def onAssignVideoFailed(self, message, traceback_text):
        self.appendLog(f"分拣视频发生异常：\n{traceback_text}")
        QMessageBox.critical(getattr(getattr(self, 'context', None), 'parent_widget', self), "分拣视频失败", f"分拣视频过程中出现错误：\n{message}")

    def onAssignVideoFinished(self, matched_count=None, total_count=None, *args, **kwargs):
        thread = self.assign_video_thread
        self.assign_video_thread = None
        if isinstance(self, VideoSorterPlugin) and self._legacy_owns_operation:
            self._legacy_owns_operation = False
            self.sort_operation.release()
        if getattr(self, 'dialog', None) is not None: self.dialog.busy(False)
        if hasattr(self, "assign_video_btn") and self.assign_video_btn is not None:
            self.assign_video_btn.setEnabled(True)
            self.assign_video_btn.setText(self._assign_video_button_text or "分拣视频")
        if (
            matched_count is not None
            and total_count is not None
            and not isinstance(matched_count, QtCore.QObject)
        ):
            self._last_video_assign_result = (matched_count, total_count)
        if thread is not None:
            delete_later = getattr(thread, "deleteLater", None)
            if callable(delete_later):
                delete_later()
        if isinstance(self, VideoSorterPlugin):
            self._legacy_stopping = None
            self.legacy_state_changed.emit()
