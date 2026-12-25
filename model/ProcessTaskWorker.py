"""Process-isolated background task runner so native crashes never kill the GUI."""

import importlib
import multiprocessing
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
    """Worker-process counterpart of TaskRunContext; writes synchronously over IPC Pipe."""

    def __init__(self, conn, cancel_event, checkpoint=None):
        self._conn = conn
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
        self._conn.send(("progress", str(message), percent))

    def log(self, message):
        self._conn.send(("log", str(message)))

    def report_item(self, identifier, percent):
        self._conn.send(("item_progress", str(identifier), max(0, min(100, int(percent)))))

    def report_item_stage(self, identifier, stage):
        self._conn.send(("item_stage", str(identifier), str(stage)[:160]))

    def save_checkpoint(self, data):
        self._checkpoint = data
        self._conn.send(("checkpoint", data))


def _child_entry(runner_ref, payload, checkpoint, conn, cancel_event):
    from model.BackgroundTasks import (
        BackgroundTaskCanceled,
        BackgroundTaskResultError,
        _normalize_result,
    )

    context = _ProcessTaskRunContext(conn, cancel_event, checkpoint=checkpoint)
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
        conn.send(("outcome", outcome))
    except Exception:
        pass
    finally:
        try:
            conn.close()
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

    def _handle_message(self, item):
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
            return item[1]
        return None

    def _drain_pipe(self, parent_conn):
        final_outcome = None
        while True:
            try:
                if not parent_conn.poll(0):
                    break
                item = parent_conn.recv()
            except (EOFError, OSError):
                break
            result = self._handle_message(item)
            if result is not None:
                final_outcome = result
        return final_outcome

    def run(self):
        ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=False)
        mp_cancel = ctx.Event()
        process = ctx.Process(
            target=_child_entry,
            args=(self.runner, self.payload, self.checkpoint, child_conn, mp_cancel),
            daemon=True,
        )
        final_outcome = None
        cancel_deadline = None
        try:
            process.start()
            child_conn.close()
            while process.is_alive():
                if self.canceled.is_set() and not mp_cancel.is_set():
                    mp_cancel.set()
                    cancel_deadline = time.monotonic() + self.cancel_grace_seconds
                if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                    process.terminate()
                    break
                try:
                    if not parent_conn.poll(0.05):
                        continue
                    item = parent_conn.recv()
                except (EOFError, OSError):
                    break
                result = self._handle_message(item)
                if result is not None:
                    final_outcome = result
            process.join(timeout=2.0)
            if process.is_alive():
                process.kill()
                process.join(timeout=1.0)
            drained = self._drain_pipe(parent_conn)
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
            for endpoint in (child_conn, parent_conn):
                try:
                    endpoint.close()
                except Exception:
                    pass
        self.outcome.emit(self.task_id, final_outcome)
