
from model.AppDataStorage import data_io, data_file, data_directory
import json
import os
import threading
from pathlib import Path

from faster_whisper import WhisperModel

from app_paths import DATA_ROOT as APP_ROOT
from model.OfflineMode import is_offline


class WhisperModelRestartRequired(RuntimeError):
    """A different Whisper model is already resident in this process."""


class GlobalValue:
    def __init__(self):
        self.__whisper_model = None
        self.__cuda_whisper = threading.local()
        self.__whisper_model_name = ""
        self.__whisper_model_error = ""
        self.__whisper_model_lock = threading.RLock()

    def videoSortingStationPath(self):
        config_path = APP_ROOT / "config.json"
        if not config_path.exists():
            return ""
        try:
            config = json.loads(data_file(config_path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return ""
        return str(config.get("video_sorting_station_path") or "").strip()

    @staticmethod
    def _normalize_whisper_model_name(value):
        value = str(value or "base").strip().lower()
        return value if value in {"base", "small", "medium", "large-v3"} else "base"

    def _configured_whisper_model_name(self):
        config_path = APP_ROOT / "config.json"
        try:
            config = json.loads(data_file(config_path).read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, OSError, ValueError, TypeError):
            return "base"
        smart_settings = config.get("smart_video_editor")
        if not isinstance(smart_settings, dict):
            return "base"
        return self._normalize_whisper_model_name(
            smart_settings.get("whisper_model_size")
        )

    @staticmethod
    def _cached_large_v3_snapshot():
        """Reuse either official or already-installed CT2 large-v3 files."""
        hf_home = Path(
            os.environ.get("HF_HOME")
            or (Path.home() / ".cache" / "huggingface")
        )
        hub = hf_home / "hub"
        repositories = (
            "models--Systran--faster-whisper-large-v3",
            "models--LukeJacob2023--whisper-large-v3-ct2",
        )
        for repository in repositories:
            root = hub / repository
            candidates = []
            try:
                revision = data_file(root / "refs" / "main").read_text(
                    encoding="utf-8"
                ).strip()
                if revision:
                    candidates.append(root / "snapshots" / revision)
            except (FileNotFoundError, OSError, ValueError):
                pass
            snapshots = root / "snapshots"
            try:
                candidates.extend(
                    path for path in snapshots.iterdir() if path.is_dir()
                )
            except (FileNotFoundError, OSError):
                pass
            for candidate in candidates:
                if all((candidate / name).is_file() for name in (
                    "model.bin", "config.json", "tokenizer.json"
                )):
                    return str(candidate)
        return "large-v3"

    def get_whisper_model(self, model_name=None, *, device="cpu"):
        if device not in {"cpu", "cuda"}:
            raise ValueError(f"未知的 Whisper 设备：{device}")
        requested = self._normalize_whisper_model_name(
            model_name or self._configured_whisper_model_name()
        )
        with self.__whisper_model_lock:
            if self.__whisper_model_name:
                # Keep the same model size across CPU alignment and CUDA recognition.
                if model_name is not None and requested != self.__whisper_model_name:
                    raise WhisperModelRestartRequired(
                        f"当前已加载 {self.__whisper_model_name}，已选择 {requested}。"
                        "请保存设置并重启程序后使用新模型。"
                    )
                requested = self.__whisper_model_name
            cached = getattr(self.__cuda_whisper, "model", None) if device == "cuda" else self.__whisper_model
            if cached is not None:
                return cached
            source = self._model_source(requested)
            try:
                if device == "cuda":
                    try:
                        import ctranslate2
                        supported = set(ctranslate2.get_supported_compute_types("cuda"))
                        compute_type = "float16" if "float16" in supported else "int8_float32"
                    except Exception:
                        compute_type = "int8_float32"
                else:
                    compute_type = "int8"
                replacement = WhisperModel(
                    source,
                    device=device,
                    compute_type=compute_type,
                    **({"local_files_only": True} if device == "cuda" or is_offline() else {}),
                )
            except Exception as error:
                self.__whisper_model_error = (
                    f"{requested} 加载失败：{type(error).__name__}: {error}"
                )
                raise RuntimeError(self.__whisper_model_error) from error

            if device == "cuda":
                # The native CUDA model must live and be used on its worker thread.
                self.__cuda_whisper.model = replacement
            else:
                self.__whisper_model = replacement
            self.__whisper_model_name = requested
            self.__whisper_model_error = ""
            return replacement

    def release_cuda_whisper_model(self):
        with self.__whisper_model_lock:
            self.__cuda_whisper.model = None
            if self.__whisper_model is None:
                self.__whisper_model_name = ""

    def _model_source(self, model_name):
        return (
            self._cached_large_v3_snapshot()
            if model_name == "large-v3" else model_name
        )

    def whisper_model_name(self):
        return self.__whisper_model_name or self._configured_whisper_model_name()

    def loaded_whisper_model_name(self):
        """Return the actual model in memory, not the saved next-launch choice."""
        with self.__whisper_model_lock:
            return self.__whisper_model_name


globalValue = GlobalValue()
