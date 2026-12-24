"""Low-volume phase timings shared by the application and its Resolve worker."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from time import perf_counter


TIMING_PREFIX = "__DAVINCI_TIMING__"
_sink = ContextVar("resolve_timing_sink", default=None)
_task = ContextVar("resolve_timing_task", default="")


@contextmanager
def timing_scope(sink):
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


@contextmanager
def timing_task(identifier):
    identifier = str(identifier or "")
    token = _task.set(f"任务 {identifier} · " if identifier.isdecimal() and len(identifier) < 16 else "")
    try:
        yield
    finally:
        _task.reset(token)


def timing_sink():
    return _sink.get()


def emit_timing(sink, message):
    try:
        sink(message)
    except Exception:
        # Logging must not interrupt a write or its recovery.
        pass


@contextmanager
def measure(stage):
    sink = _sink.get()
    if sink is None:
        yield
        return
    label = f"[达芬奇计时] {_task.get()}{stage}"
    started = perf_counter()
    emit_timing(sink, f"{label} · 开始")
    status = "完成"
    try:
        yield
    except BaseException:
        status = "异常"
        raise
    finally:
        elapsed = perf_counter() - started
        emit_timing(sink, f"{label} · {status} · {elapsed:.3f} 秒")


def timed(stage):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with measure(stage):
                return function(*args, **kwargs)
        return wrapped
    return decorate
