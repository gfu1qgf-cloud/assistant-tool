"""Call the existing isolated Resolve worker for reviewed edit placement."""

import json
import os
from pathlib import Path
import subprocess
import sys

from app_paths import APP_ROOT
from davinci_legacy.edit_timing import TIMING_PREFIX, emit_timing
from davinci_remote_worker import RESULT_PREFIX


def _run_logged(command, arguments, options, timing_log):
    timing_prefix = TIMING_PREFIX.encode()
    result_prefix = RESULT_PREFIX.encode()
    receipt = b""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, **options) as worker:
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
        return subprocess.CompletedProcess(command, worker.wait(), stdout=receipt)


def request(action, *, timing_log=None, **payload):
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--davinci-worker", "smart_edit"]
    else:
        command = [sys.executable, "-B", "-X", "utf8",
                   str(Path(APP_ROOT) / "davinci_remote_worker.py"), "smart_edit"]
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PYTHONIOENCODING"] = "utf-8"
    writes = action not in {"snapshot", "timelines", "gap_plan"}
    live_timing = writes and callable(timing_log)
    if live_timing:
        payload["timing"] = True
    arguments = json.dumps({"action": action, **payload}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    options = {"cwd": str(APP_ROOT), "env": env, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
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
        raise RuntimeError(f"未取得 Resolve 回执。{suffix}") from error
    if not response.get("ok") or result.returncode:
        raise RuntimeError(response.get("error") or "Resolve 工作进程异常退出。")
    return response["data"]
