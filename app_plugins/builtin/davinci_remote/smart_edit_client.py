"""Call the existing isolated Resolve worker for reviewed edit placement."""

from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from app_paths import APP_ROOT
from davinci_legacy.edit_timing import TIMING_PREFIX, emit_timing
from davinci_remote_worker import RESULT_PREFIX


def _worker_command(mode):
    if getattr(sys, "frozen", False):
        return [sys.executable, "--davinci-worker", mode]
    return [sys.executable, "-B", "-X", "utf8",
            str(Path(APP_ROOT) / "davinci_remote_worker.py"), mode]


def _worker_options():
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PYTHONIOENCODING"] = "utf-8"
    return {"cwd": str(APP_ROOT), "env": env, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _drain_stderr(stream, tail):
    try:
        for line in stream:
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                tail.append(text)
    except Exception:
        pass


def _format_stderr_tail(tail):
    if not tail:
        return ""
    return " 底层信息：" + " | ".join(list(tail)[-3:])


def _run_logged(command, arguments, options, timing_log):
    timing_prefix = TIMING_PREFIX.encode()
    result_prefix = RESULT_PREFIX.encode()
    receipt = b""
    stderr_tail = deque(maxlen=12)
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **options) as worker:
        drainer = threading.Thread(target=_drain_stderr, args=(worker.stderr, stderr_tail), daemon=True)
        drainer.start()
        try:
            with worker.stdin:
                worker.stdin.write(arguments)
        except BrokenPipeError:
            pass
        for line in worker.stdout:
            if line.startswith(timing_prefix):
                message = line[len(timing_prefix):].decode("utf-8", errors="replace").rstrip()
                emit_timing(timing_log, message)
            elif line.startswith(result_prefix):
                receipt = line
        code = worker.wait()
        drainer.join(timeout=1.0)
        stderr_bytes = "\n".join(stderr_tail).encode("utf-8")
        return subprocess.CompletedProcess(command, code, stdout=receipt, stderr=stderr_bytes)


class SmartEditSession:
    """Keep one isolated Resolve worker process alive across a single export batch."""

    def __init__(self, timing_log=None):
        self._timing_log = timing_log
        self._worker = None
        self._stderr_tail = deque(maxlen=12)
        self._drainer = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _ensure_started(self):
        if self._worker is not None and self._worker.poll() is None:
            return
        self._stderr_tail.clear()
        self._worker = subprocess.Popen(
            _worker_command("smart_edit_session"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_worker_options(),
        )
        self._drainer = threading.Thread(
            target=_drain_stderr, args=(self._worker.stderr, self._stderr_tail), daemon=True
        )
        self._drainer.start()

    def request(self, action, **payload):
        self._ensure_started()
        writes = action not in {"snapshot", "timelines", "gap_plan"}
        live_timing = writes and callable(self._timing_log)
        if live_timing:
            payload["timing"] = True
        line_bytes = (json.dumps({"action": action, **payload}, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        timing_prefix = TIMING_PREFIX.encode()
        result_prefix = RESULT_PREFIX.encode()
        try:
            self._worker.stdin.write(line_bytes)
            self._worker.stdin.flush()
        except OSError as error:
            self.close()
            raise RuntimeError(f"无法向 Resolve 长驻工作进程发送指令：{error}{_format_stderr_tail(self._stderr_tail)}") from error

        import queue

        read_timeout = 180.0 if writes else 50.0
        line_queue = queue.Queue()
        worker = self._worker

        def _pump_stdout():
            try:
                for raw_line in worker.stdout:
                    line_queue.put(raw_line)
                    if raw_line.startswith(result_prefix):
                        break
            except Exception:
                pass
            finally:
                line_queue.put(None)

        reader = threading.Thread(target=_pump_stdout, daemon=True)
        reader.start()

        receipt = b""
        timed_out = False
        while True:
            try:
                raw = line_queue.get(timeout=read_timeout)
            except queue.Empty:
                timed_out = True
                break
            if raw is None:
                break
            if raw.startswith(timing_prefix):
                message = raw[len(timing_prefix):].decode("utf-8", errors="replace").rstrip()
                emit_timing(self._timing_log, message)
            elif raw.startswith(result_prefix):
                receipt = raw
                break

        if timed_out:
            detail = _format_stderr_tail(self._stderr_tail)
            if writes:
                # Never terminate a writer on timeout or auto-retry: signal graceful close
                # on stdin in the background so Resolve can finish/rollback safely and exit.
                stale_worker = self._worker
                self._worker = None
                self._drainer = None

                def _signal_graceful_exit(proc):
                    try:
                        if proc is not None and proc.stdin and not proc.stdin.closed:
                            try:
                                proc.stdin.write(b'{"action":"close"}\n')
                                proc.stdin.flush()
                            except OSError:
                                pass
                            proc.stdin.close()
                    except Exception:
                        pass

                threading.Thread(target=_signal_graceful_exit, args=(stale_worker,), daemon=True).start()
                raise RuntimeError(
                    f"等待 Resolve 回执超时。写入状态未确认，请先在 Resolve 核对原占位和临时轨，不要直接重复导入。{detail}"
                )
            self.close()
            raise RuntimeError(f"等待 Resolve 响应超时，请确认 Resolve 外部脚本连接。{detail}")

        try:
            if not receipt:
                raise StopIteration
            response = json.loads(receipt[len(result_prefix):])
        except (StopIteration, ValueError, UnicodeError) as error:
            suffix = "写入状态未确认，请在 Resolve 核对原占位和临时轨。" if writes else "请确认 Resolve 外部脚本连接。"
            detail = _format_stderr_tail(self._stderr_tail)
            self.close()
            raise RuntimeError(f"未取得 Resolve 回执。{suffix}{detail}") from error

        if not response.get("ok"):
            raise RuntimeError(response.get("error") or f"Resolve 工作进程异常退出。{_format_stderr_tail(self._stderr_tail)}")
        return response["data"]

    def close(self):
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        try:
            if worker.stdin and not worker.stdin.closed:
                try:
                    worker.stdin.write(b'{"action":"close"}\n')
                    worker.stdin.flush()
                except OSError:
                    pass
                worker.stdin.close()
        except Exception:
            pass
        try:
            worker.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if self._drainer is not None:
            self._drainer.join(timeout=1.0)
            self._drainer = None


def request(action, *, timing_log=None, **payload):
    command = _worker_command("smart_edit")
    options = _worker_options()
    writes = action not in {"snapshot", "timelines", "gap_plan"}
    live_timing = writes and callable(timing_log)
    if live_timing:
        payload["timing"] = True
    arguments = json.dumps({"action": action, **payload}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    try:
        # Never terminate a writer on timeout or when its originating window
        # closes. The Resolve process must have a chance to roll back in place.
        result = (_run_logged(command, arguments, options, timing_log) if live_timing else
                  subprocess.run(command, input=arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=None if writes else 50, **options))
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("读取 Resolve 时间线超时，请确认外部脚本连接。") from error
    prefix = RESULT_PREFIX.encode()
    try:
        line = next(line for line in reversed(result.stdout.splitlines()) if line.startswith(prefix))
        response = json.loads(line[len(prefix):])
    except (StopIteration, ValueError, UnicodeError) as error:
        suffix = "写入状态未确认，请在 Resolve 核对原占位和临时轨。" if writes else "请确认 Resolve 外部脚本连接。"
        stderr_lines = [s.strip() for s in (result.stderr or b"").decode("utf-8", errors="replace").splitlines() if s.strip()]
        detail = (" 底层信息：" + " | ".join(stderr_lines[-3:])) if stderr_lines else ""
        raise RuntimeError(f"未取得 Resolve 回执。{suffix}{detail}") from error
    if not response.get("ok") or result.returncode:
        raise RuntimeError(response.get("error") or "Resolve 工作进程异常退出。")
    return response["data"]
