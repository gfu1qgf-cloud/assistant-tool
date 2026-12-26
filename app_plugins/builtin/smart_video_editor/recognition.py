"""GPU-first Whisper operations for smart video editing."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import ctranslate2

from globalValue import WhisperModelRestartRequired, globalValue


# Windows CTranslate2 can fail at teardown when one CUDA model is used from
# multiple threads. A single worker owns it across background analysis jobs.
_CUDA_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smart-video-whisper")


class CudaWhisperUnavailable(RuntimeError):
    pass


def run_cuda_whisper(model_name, operation, *, check_canceled):
    """Run under the caller's inference guard, on the CUDA model's owner thread."""
    return _CUDA_WORKER.submit(_run_cuda, model_name, operation, check_canceled).result()


def _run_cuda(model_name, operation, check_canceled):
    try:
        check_canceled()
        if ctranslate2.get_cuda_device_count() == 0:
            raise RuntimeError("未检测到可用的 CUDA 设备。")
        model = globalValue.get_whisper_model(model_name, device="cuda")
        check_canceled()
        result = operation(model)
        check_canceled()
        return result
    except (InterruptedError, WhisperModelRestartRequired):
        raise
    except (OSError, RuntimeError) as error:
        reason = str(error)

    # Drop the operation's traceback and its model reference before releasing CUDA.
    model = None
    globalValue.release_cuda_whisper_model()
    raise CudaWhisperUnavailable(reason)


class SmartVideoRecognizer:
    """Use the shared Whisper models under the engine's inference guard."""

    def __init__(self, model_name, progress, cancelled):
        self._model_name = model_name
        self._progress = progress
        self._cancelled = cancelled
        self._use_cpu = False

    def transcribe(self, audio, **options):
        self._check_canceled()
        if not self._use_cpu:
            self._progress(f"[智能剪辑] GPU 语音识别：{Path(audio).name}")
            try:
                return run_cuda_whisper(self._model_name, partial(self._transcribe_cuda, audio, options),
                                        check_canceled=self._check_canceled)
            except CudaWhisperUnavailable as error:
                self._use_cpu = True
                self._check_canceled()
                self._progress(f"[智能剪辑] GPU 识别不可用，本批切换 CPU：{error}")

        self._progress(f"[智能剪辑] CPU 语音识别：{Path(audio).name}")
        return globalValue.get_whisper_model(self._model_name).transcribe(audio, **options)

    def _transcribe_cuda(self, audio, options, model):
        segments, info = model.transcribe(audio, **options)
        # Native inference is lazy. Expose results only after the whole clip
        # succeeds so the retry can't mix partial CUDA output with CPU output.
        completed = []
        try:
            for segment in segments:
                self._check_canceled()
                completed.append(segment)
        finally:
            close = getattr(segments, "close", None)
            if callable(close):
                close()
        return completed, info

    def _check_canceled(self):
        if self._cancelled():
            raise InterruptedError("已取消视频语音识别。")
