"""Process-isolated background task runner so native crashes never kill the GUI."""

import importlib
import multiprocessing
import queue
import threading
import time
import traceback

from qt_compat import QtCore
from model.SensitiveData import redact_sensitive_text


def _resolve_runner(runner):
    if callable(runner):
        return runner
    if isinstance(runner, str) and ":" in runner:
        module_name, attr_path = runner.split(":", 1)
        obj = importlib.import_module(module_name)
        for part in attr_path.split("."):
            obj = getattr(obj, part)
        if not callable(obj):
            raise TypeError(f"隔离任务入口不可调用：{runner}")
        return obj
    raise TypeError("隔离任务 runner 必须是可序列化的顶层函数或 'module:func' 路径。")


class _ProcessTaskRunContext:
    """Worker-process counterpart of TaskRunContext; streams updates via IPC Queue."""

    def __init__(self, event_queue, cancel_event, checkpoint=None):
        self._queue = event_queue
        self._cancel_event = cancel_event
        self._checkpoint = checkpoint

    @property
    def checkpoint(self):
        return self._checkpoint

    def is_canceled(self):
        return self._cancel_event.is_set()

    def check_canceled(self):
        if self.is_canceled():
            from model.BackgroundTasks import BackgroundTaskCanceled
            raise BackgroundTaskCanceled("操作已取消。")

    def report(self, message, percent=None):
        self.check_canceled()
        if percent is not None:
            percent = max(0, min(100, int(percent)))
        self._queue.put(("progress", str(message), percent))

    def log(self, message):
        self._queue.put(("log", str(message)))

    def report_item(self, identifier, percent):
        self._queue.put(("item_progress", str(identifier), max(0, min(100, int(percent)))))

    def report_item_stage(self, identifier, stage):
        self._queue.put(("item_stage", str(identifier), str(stage)[:160]))

    def save_checkpoint(self, data):
        self._checkpoint = data
        self._queue.put(("checkpoint", data))


def _child_entry(runner_ref, payload, checkpoint, event_queue, cancel_event):
    from model.BackgroundTasks import (
        BackgroundTaskCanceled,
        BackgroundTaskResultError,
        _normalize_result,
    )

    context = _ProcessTaskRunContext(event_queue, cancel_event, checkpoint=checkpoint)
    try:
        context.check_canceled()
        runner = _resolve_runner(runner_ref)
        result = _normalize_result(runner(payload, context))
        outcome = {
            "status": "canceled" if context.is_canceled() else "succeeded",
            "result": result,
            "checkpoint": context.checkpoint,
        }
    except BackgroundTaskCanceled:
        outcome = {
            "status": "canceled",
            "error": "操作已取消。",
            "checkpoint": context.checkpoint,
        }
    except BackgroundTaskResultError as error:
        outcome = {
            "status": "canceled" if context.is_canceled() else "failed",
            "result": error.result,
            "error": redact_sensitive_text(str(error)),
            "traceback": redact_sensitive_text(traceback.format_exc()),
            "checkpoint": context.checkpoint,
        }
    except Exception as error:
        outcome = {
            "status": "canceled" if context.is_canceled() else "failed",
            "error": redact_sensitive_text(f"{type(error).__name__}: {error}"),
            "traceback": redact_sensitive_text(traceback.format_exc()),
            "checkpoint": context.checkpoint,
        }
    try:
        event_queue.put(("outcome", outcome))
    except Exception:
        pass


class ProcessTaskWorker(QtCore.QThread):
    """Supervises one isolated child process and relays IPC events to Qt signals."""

    progress = QtCore.pyqtSignal(str, str, object)
    itemProgress = QtCore.pyqtSignal(str, str, int)
    itemStage = QtCore.pyqtSignal(str, str, str)
    checkpointSaved = QtCore.pyqtSignal(str, object)
    outcome = QtCore.pyqtSignal(str, object)
    message = QtCore.pyqtSignal(str, str)

    def __init__(
        self,
        task_id,
        runner,
        payload,
        canceled,
        parent,
        *,
        checkpoint=None,
        cancel_grace_seconds=3.0,
    ):
        super().__init__(parent)
        self.task_id = task_id
        self.runner = runner
        self.payload = payload
        self.canceled = canceled
        self.checkpoint = checkpoint
        self.cancel_grace_seconds = max(0.2, float(cancel_grace_seconds))

    def _drain_queue(self, event_queue):
        final_outcome = None
        while True:
            try:
                item = event_queue.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break
            kind = item[0]
            if kind == "progress":
                self.progress.emit(self.task_id, item[1], item[2])
            elif kind == "log":
                self.message.emit(self.task_id, item[1])
            elif kind == "item_progress":
                self.itemProgress.emit(self.task_id, item[1], item[2])
            elif kind == "item_stage":
                self.itemStage.emit(self.task_id, item[1], item[2])
            elif kind == "checkpoint":
                self.checkpoint = item[1]
                self.checkpointSaved.emit(self.task_id, item[1])
            elif kind == "outcome":
                final_outcome = item[1]
        return final_outcome

    def run(self):
        ctx = multiprocessing.get_context("spawn")
        event_queue = ctx.Queue()
        mp_cancel = ctx.Event()
        process = ctx.Process(
            target=_child_entry,
            args=(self.runner, self.payload, self.checkpoint, event_queue, mp_cancel),
            daemon=True,
        )
        final_outcome = None
        cancel_deadline = None
        try:
            process.start()
            while process.is_alive():
                if self.canceled.is_set() and not mp_cancel.is_set():
                    mp_cancel.set()
                    cancel_deadline = time.monotonic() + self.cancel_grace_seconds
                if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                    process.terminate()
                    break
                try:
                    item = event_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                kind = item[0]
                if kind == "progress":
                    self.progress.emit(self.task_id, item[1], item[2])
                elif kind == "log":
                    self.message.emit(self.task_id, item[1])
                elif kind == "item_progress":
                    self.itemProgress.emit(self.task_id, item[1], item[2])
                elif kind == "item_stage":
                    self.itemStage.emit(self.task_id, item[1], item[2])
                elif kind == "checkpoint":
                    self.checkpoint = item[1]
                    self.checkpointSaved.emit(self.task_id, item[1])
                elif kind == "outcome":
                    final_outcome = item[1]
            process.join(timeout=2.0)
            if process.is_alive():
                process.kill()
                process.join(timeout=1.0)
            drained = self._drain_queue(event_queue)
            if drained is not None:
                final_outcome = drained
            if final_outcome is None:
                if self.canceled.is_set():
                    final_outcome = {
                        "status": "canceled",
                        "error": "操作已取消。",
                        "checkpoint": self.checkpoint,
                    }
                else:
                    exit_code = process.exitcode
                    final_outcome = {
                        "status": "failed",
                        "error": f"隔离工作进程异常退出（exitcode={exit_code}），主程序已安全隔离未受影响。",
                        "traceback": "",
                        "checkpoint": self.checkpoint,
                    }
        except Exception as error:
            final_outcome = {
                "status": "canceled" if self.canceled.is_set() else "failed",
                "error": redact_sensitive_text(f"隔离进程启动或通信失败：{type(error).__name__}: {error}"),
                "traceback": redact_sensitive_text(traceback.format_exc()),
                "checkpoint": self.checkpoint,
            }
        finally:
            try:
                event_queue.close()
                event_queue.join_thread()
            except Exception:
                pass
        self.outcome.emit(self.task_id, final_outcome)
