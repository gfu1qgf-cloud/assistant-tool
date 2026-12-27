
from model.ExternalFFmpeg import find_cli

from model.AppDataStorage import data_io, data_file, data_directory
import json
import os
import re
import shutil
import subprocess
import threading
import traceback
from functools import wraps
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from qt_compat import QtCore

from app_paths import APP_ROOT, DATA_ROOT
from model.DriveUploadQueue import upload_workers
from model.GoogleDriveHelper import (
    load_drive_service,
    print_person_folder_links,
    read_drive_parent_folder_id,
    upload_local_dirs_to_drive_batch,
    upload_routed_changed_files_to_drive_batch,
)
from model.GoogleSheetsHelper import write_review_video_links
from model.ReviewSheetDrafts import review_sheet_auto_write, review_submitter, stage_review_drafts
from model.ReviewSubmissionHistory import read_review_history
from model.OdsHelper import normalize_subcategory_path
from model.TaskExportProfiles import resolve_task_export_profiles
from model.TaskResultExporter import ExportScan, export_one_date
from model.TaskResultFileGuard import FileStillWritingError, check_file_ready, is_copy_temporary
from model.TaskSubmissionHelper import (
    task_sheet_failures_for_records,
    write_task_submission_links,
)
from model.VideoUploadHistory import (
    load_video_upload_history,
    normalize_video_identity,
    preferred_drive_file_ids_by_identity,
    record_video_uploads,
)
from model.VideoCompressor import compress_video
from model import VideoElementDetector as video_element_detector
from model.ThreadOutput import capture_thread_output
from model.VideoElementDetector import (
    detect_video_element,
    is_positive_detection,
    summarize_detection,
)


VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
LEGACY_TASK_RESULT_CONFIG = APP_ROOT / "model" / "task_result_organizer" / "defaults.json"
DEFAULT_PENDING_FILE_STATE = DATA_ROOT / "TaskResultPendingFiles.json"
PENDING_FILE_STATE_VERSION = 1
_PENDING_STATE_LOCK = threading.RLock()


def _pending_state_locked(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with _PENDING_STATE_LOCK:
            return function(*args, **kwargs)
    return locked
DEFAULT_ORAL_SOURCE_DIR_NAME = "口播"

TASK_RESULT_DEFAULTS = {
    "run_export": True,
    "run_upload": True,
    "open_result_dir": True,
    "wsp_export": False,
    "upload_only_changed_files": True,
    "enable_video_review_detection": True,
    "video_detection_mode": "ask",
    "review_min_confidence": 0.4,
    "detection_failure_goes_to_review": True,
    "review_folder_name": "review",
    "compress_enabled": True,
    "compress_name_keywords": [],
    "gemini_api_keys": [],
    "gemini_model": "gemini-2.5-flash-lite",
    "drive_parent_folder_id": "",
    "upload_date_override": "",
    "upload_slot_override": "",
    "review_sheet_auto_write": False,
    "review_status_monitor_enabled": True,
    "review_status_monitor_poll_seconds": 300,
    "task_submission_sheet_enabled": True,
    "video_upload_history_enabled": True,
    "video_upload_history_retention_days": 31,
    "video_upload_replace_old_enabled": True,
    "task_output_filename_max_length": 50,
}

MIGRATED_FILE_NAMES = {
    "review_sheet_credentials_file": "GoogleSheetsCredentials.json",
    "review_sheet_token_file": "GoogleSheetsToken.json",
    "task_submission_sheet_credentials_file": "GoogleSheetsCredentials.json",
    "task_submission_sheet_token_file": "GoogleSheetsToken.json",
    "task_submission_log_file": "TaskSubmissionLog.jsonl",
}


def config_bool(config: Dict[str, Any], name: str, default: bool) -> bool:
    value = config.get(name, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on", "是"}
    return bool(value)


def config_str(config: Dict[str, Any], name: str, default: str = "") -> str:
    value = config.get(name, default)
    return str(value).strip() if value is not None else default


def config_list(config: Dict[str, Any], name: str) -> List[str]:
    value = config.get(name) or []
    if isinstance(value, str):
        return [part for part in re.split(r"[\s,，;；]+", value) if part]
    if isinstance(value, Iterable):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def load_effective_config(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = dict(TASK_RESULT_DEFAULTS)
    if isinstance(overrides, dict):
        config.update(overrides)
    return config


def migrate_legacy_task_result_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """One-time migration from the old copied subproject into the main config."""
    target = Path(config_path or APP_ROOT / "config.json")
    if not target.is_absolute():
        target = APP_ROOT / target

    config = {}
    if target.exists():
        config = json.loads(data_file(target).read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise ValueError(f"主配置必须是 JSON 对象：{target}")

    if not LEGACY_TASK_RESULT_CONFIG.exists():
        return config

    legacy = json.loads(data_file(LEGACY_TASK_RESULT_CONFIG).read_text(encoding="utf-8-sig"))
    if not isinstance(legacy, dict):
        raise ValueError(f"旧整理配置必须是 JSON 对象：{LEGACY_TASK_RESULT_CONFIG}")

    changed = False
    for key, value in legacy.items():
        value = MIGRATED_FILE_NAMES.get(key, value)
        if key not in config:
            config[key] = value
            changed = True

    for key, value in MIGRATED_FILE_NAMES.items():
        if key in config and config[key] != value:
            config[key] = value
            changed = True

    if changed:
        temporary = target.with_name(f"{target.name}.task-result-migration.tmp")
        data_file(temporary).write_text_direct(
            json.dumps(config, ensure_ascii=False, indent=4),
            encoding="utf-8",
        )
        data_io.replace(temporary, target)
    return config


def parse_task_date(text: str) -> date:
    raw_text = str(text or "").strip()
    if not raw_text:
        raise ValueError("日期不能为空")

    lowered = raw_text.lower()
    if lowered in {"today", "今天"}:
        return date.today()
    if lowered in {"yesterday", "昨天"}:
        return date.today() - timedelta(days=1)

    numbers = [int(part) for part in re.findall(r"\d+", raw_text)]
    if len(numbers) == 1 and len(raw_text) == 4:
        return date(date.today().year, int(raw_text[:2]), int(raw_text[2:]))
    if len(numbers) == 2:
        return date(date.today().year, numbers[0], numbers[1])
    if len(numbers) == 3:
        return date(numbers[0], numbers[1], numbers[2])
    raise ValueError(f"无法识别日期：{text}")


def get_upload_batch(config: Dict, now: Optional[datetime] = None) -> Tuple[date, str]:
    override_date = config_str(config, "upload_date_override")
    override_slot = config_str(config, "upload_slot_override")
    if override_date or override_slot:
        if not override_date or not override_slot:
            raise ValueError("指定上传批次时，日期和批次必须同时填写")
        if override_slot not in {"01", "02", "03"}:
            raise ValueError("上传批次只能是 01、02 或 03")
        return parse_task_date(override_date), override_slot

    current = now or datetime.now()
    if current.hour < 7:
        return current.date() - timedelta(days=1), "03"
    if current.hour < 12:
        return current.date(), "01"
    if current.hour < 18:
        return current.date(), "02"
    return current.date(), "03"


def is_video_file(file_path: Path) -> bool:
    return Path(file_path).suffix.lower() in VIDEO_SUFFIXES


def is_compressed_video(file_path: Path) -> bool:
    return Path(file_path).name.startswith("[SHANA]")


def file_identity(file_path: Path) -> str:
    path = Path(file_path)
    try:
        # resolve() also expands Windows 8.3 aliases (for example RUNNER~1),
        # so the same file cannot be queued twice under short and long paths.
        path = path.resolve(strict=False)
    except (OSError, RuntimeError):
        path = Path(os.path.abspath(str(path)))
    return os.path.normcase(os.path.abspath(str(path)))


def task_for_file(task_by_file: Optional[Dict[str, Any]], file_path: Path):
    if not task_by_file:
        return None
    return task_by_file.get(file_identity(file_path))


def task_source_dir_name(task, config: Optional[Dict[str, Any]] = None) -> str:
    """Return the effective source directory used to export one local task."""

    if task is None:
        return ""
    profiles = resolve_task_export_profiles(config, strict=False)
    profile = profiles.get(str(getattr(task, "task_type", "") or "").strip())
    if not isinstance(profile, dict):
        return ""
    return str(profile.get("task_dir") or "").strip()


def task_uses_oral_source_dir(task, config: Optional[Dict[str, Any]] = None) -> bool:
    """Identify oral tasks from the export source directory, not their filename."""

    effective_config = config if isinstance(config, dict) else {}
    oral_dir_name = config_str(
        effective_config,
        "task_oral_source_dir_name",
        DEFAULT_ORAL_SOURCE_DIR_NAME,
    ) or DEFAULT_ORAL_SOURCE_DIR_NAME
    source_dir = task_source_dir_name(task, effective_config)
    source_parts = [
        part.strip().casefold()
        for part in re.split(r"[\\/]+", source_dir)
        if part.strip()
    ]
    return oral_dir_name.strip().casefold() in source_parts


def local_video_duration_millis(
    file_path: Path,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Read a local video's duration without introducing another dependency."""

    path = Path(file_path)
    effective_config = config if isinstance(config, dict) else {}
    configured_probe = config_str(effective_config, "task_result_ffprobe_path")
    probe_path = configured_probe or find_cli("ffprobe") or ""
    if probe_path and Path(probe_path).is_file():
        try:
            completed = subprocess.run(
                [
                    str(probe_path),
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode == 0:
                seconds = float((completed.stdout or "").strip())
                if seconds >= 0:
                    return int(round(seconds * 1000))
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            pass

    capture = None
    try:
        import cv2

        capture = cv2.VideoCapture(str(path))
        if not capture.isOpened():
            return None
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        frame_count = float(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if fps <= 0 or frame_count <= 0:
            return None
        return int(round(frame_count / fps * 1000))
    except (ImportError, OSError, TypeError, ValueError):
        return None
    finally:
        if capture is not None:
            capture.release()


def review_override_for_file(
    task_by_file: Optional[Dict[str, Any]],
    file_path: Path,
) -> Optional[bool]:
    task = task_for_file(task_by_file, file_path)
    value = getattr(task, "review_required", None) if task is not None else None
    return value if isinstance(value, bool) else None


def subcategory_path_for_file(
    task_by_file: Optional[Dict[str, Any]],
    file_path: Path,
) -> Path:
    task = task_for_file(task_by_file, file_path)
    if task is None:
        return Path(".")
    normalized = normalize_subcategory_path(getattr(task, "subcategory", ""))
    if not normalized:
        return Path(".")
    return Path(*normalized.split("/"))


def updated_files_from_batches(
    changed_file_batches: Iterable[Tuple[Path, Iterable[Path]]],
) -> List[Path]:
    """Return each updated file once while preserving the export order."""
    updated_files = []
    seen = set()
    for _root_dir, files in changed_file_batches:
        for file_path in files:
            path = Path(file_path)
            key = os.path.normcase(os.path.abspath(str(path)))
            if key in seen:
                continue
            seen.add(key)
            updated_files.append(path)
    return updated_files


def merge_changed_file_batches(
    *batch_groups: Iterable[Tuple[Path, Iterable[Path]]],
) -> List[Tuple[Path, List[Path]]]:
    """Merge batches without losing their original order or duplicating files."""
    merged = []
    batch_indexes = {}
    seen_files = set()
    for batches in batch_groups:
        for root_dir, files in batches:
            root_path = Path(root_dir)
            root_key = file_identity(root_path)
            if root_key not in batch_indexes:
                batch_indexes[root_key] = len(merged)
                merged.append((root_path, []))
            target_files = merged[batch_indexes[root_key]][1]
            for file_path in files:
                path = Path(file_path)
                file_key = file_identity(path)
                if file_key in seen_files:
                    continue
                seen_files.add(file_key)
                target_files.append(path)
    return [(root, files) for root, files in merged if files]


def pending_file_state_path(config: Dict) -> Path:
    configured = config_str(config, "task_result_pending_file")
    path = Path(configured) if configured else DEFAULT_PENDING_FILE_STATE
    if not path.is_absolute():
        path = APP_ROOT / path
    return path


def _pending_scope_key(base_dir: Path, task_dates: Iterable[date]) -> str:
    dates = sorted(
        item.isoformat() if hasattr(item, "isoformat") else str(item)
        for item in task_dates
    )
    return "{}|{}".format(file_identity(base_dir), ",".join(dates))


def _read_pending_file_state(state_path: Path) -> Dict:
    try:
        state = json.loads(data_file(state_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError, TypeError) as error:
        print(f"读取待上传文件列表失败，已忽略损坏记录：{error}")
        state = {}
    scopes = state.get("scopes") if isinstance(state, dict) else None
    return {
        "version": PENDING_FILE_STATE_VERSION,
        "scopes": scopes if isinstance(scopes, dict) else {},
    }


def _write_pending_file_state(state_path: Path, state: Dict) -> None:
    data_directory(state_path.parent).ensure(parents=True, exist_ok=True)
    temp_path = state_path.with_name(state_path.name + ".tmp")
    data_file(temp_path).write_text_direct(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    data_io.replace(temp_path, state_path)


@_pending_state_locked
def load_pending_changed_file_batches(
    config: Dict,
    base_dir: Path,
    task_dates: Iterable[date],
) -> List[Tuple[Path, List[Path]]]:
    state = _read_pending_file_state(pending_file_state_path(config))
    scope = state["scopes"].get(_pending_scope_key(base_dir, task_dates), {})
    batches = []
    for item in scope.get("batches", []) if isinstance(scope, dict) else []:
        if not isinstance(item, dict):
            continue
        root_dir = Path(str(item.get("root_dir") or ""))
        files = [
            Path(str(file_path))
            for file_path in item.get("files", [])
            if str(file_path).strip() and Path(str(file_path)).is_file()
        ]
        if files:
            batches.append((root_dir, files))
    return merge_changed_file_batches(batches)


@_pending_state_locked
def save_pending_changed_file_batches(
    config: Dict,
    base_dir: Path,
    task_dates: Iterable[date],
    changed_file_batches: Iterable[Tuple[Path, Iterable[Path]]],
) -> int:
    valid_batches = []
    for root_dir, files in merge_changed_file_batches(changed_file_batches):
        valid_files = [Path(file_path) for file_path in files if Path(file_path).is_file()]
        if valid_files:
            valid_batches.append((Path(root_dir), valid_files))

    state_path = pending_file_state_path(config)
    state = _read_pending_file_state(state_path)
    scope_key = _pending_scope_key(base_dir, task_dates)
    if not valid_batches:
        state["scopes"].pop(scope_key, None)
    else:
        state["scopes"][scope_key] = {
            "base_dir": str(Path(base_dir).resolve()),
            "task_dates": [
                item.isoformat() if hasattr(item, "isoformat") else str(item)
                for item in task_dates
            ],
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "batches": [
                {
                    "root_dir": str(root_dir.resolve()),
                    "files": [str(file_path.resolve()) for file_path in files],
                }
                for root_dir, files in valid_batches
            ],
        }
    _write_pending_file_state(state_path, state)
    return len(updated_files_from_batches(valid_batches))


@_pending_state_locked
def clear_pending_changed_file_batches(
    config: Dict,
    base_dir: Path,
    task_dates: Iterable[date],
) -> None:
    state_path = pending_file_state_path(config)
    state = _read_pending_file_state(state_path)
    state["scopes"].pop(_pending_scope_key(base_dir, task_dates), None)
    if state["scopes"]:
        _write_pending_file_state(state_path, state)
    else:
        try:
            data_file(state_path).unlink()
        except FileNotFoundError:
            pass


def resolve_ask_detection_mode(
    config: Dict,
    changed_file_batches: Iterable[Tuple[Path, Iterable[Path]]],
    resolver: Optional[Callable[[List[Path]], str]] = None,
    task_by_file: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve the interactive video-review choice after export has finished."""
    detection_mode = config_str(config, "video_detection_mode", "ai").lower()
    if (
        detection_mode != "ask"
        or not config_bool(config, "enable_video_review_detection", True)
    ):
        return detection_mode

    updated_files = updated_files_from_batches(changed_file_batches)
    has_detectable_video = any(
        is_video_file(file_path)
        and not is_compressed_video(file_path)
        and review_override_for_file(task_by_file, file_path) is not False
        for file_path in updated_files
    )
    if not has_detectable_video:
        return detection_mode

    selected_mode = "ai" if resolver is None else str(resolver(updated_files) or "")
    selected_mode = selected_mode.strip().lower()
    if selected_mode == "cancel":
        return selected_mode
    if selected_mode not in {"ai", "skip", "manual"}:
        raise ValueError(f"不支持的视频检测方式：{selected_mode or '空'}")
    config["video_detection_mode"] = selected_mode
    return selected_mode


def get_upload_person_name(file_path: Path, root_dir: Path, creator_marker: str) -> Optional[str]:
    file_path = Path(file_path)
    root_dir = Path(root_dir)
    try:
        relative_path = file_path.relative_to(root_dir)
    except ValueError:
        relative_path = Path(file_path.name)

    name = relative_path.parts[0] if len(relative_path.parts) > 1 else relative_path.name
    if name.startswith("[SHANA]"):
        name = name[len("[SHANA]") :]

    match = re.match(
        rf"^(?P<person>.+?){re.escape(creator_marker)}-\d{{4}}-",
        name,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    return match.group("person").strip().strip(". ") or None


def build_routed_batches(
    changed_file_batches: Iterable[Tuple[Path, Iterable[Path]]],
    config: Dict,
    task_by_file: Optional[Dict[str, Any]] = None,
    review_plan_resolver=None,
    review_decisions=None,
    gemini_keys=None,
) -> List[Tuple[Path, List[Path], Path]]:
    changed_file_batches = [(Path(root), list(files)) for root, files in changed_file_batches]
    routed = []
    review_plan = []
    api_keys = None
    detection_enabled = config_bool(config, "enable_video_review_detection", True)
    detection_mode = config_str(config, "video_detection_mode", "ai").lower()
    if detection_mode == "ask":
        # The main window resolves "ask" before starting the worker. This fallback
        # keeps programmatic callers deterministic.
        detection_mode = "ai"
    review_folder_name = config_str(config, "review_folder_name", "review") or "review"
    min_confidence = float(config.get("review_min_confidence", 0.4) or 0.4)
    failure_goes_to_review = config_bool(config, "detection_failure_goes_to_review", True)
    creator_marker = config_str(config, "video_filename_creator_marker")
    if not creator_marker:
        raise ValueError("未配置 video_filename_creator_marker，无法按文件名分流")

    for root_dir, changed_files in changed_file_batches:
        root_dir = Path(root_dir)
        normal_files = []
        review_files = []

        for file_path in changed_files:
            file_path = Path(file_path)
            review_override = review_override_for_file(task_by_file, file_path)
            is_detectable_video = (
                is_video_file(file_path) and not is_compressed_video(file_path)
            )
            if is_detectable_video and review_override is False:
                normal_files.append(file_path)
                review_plan.append({"file_path": str(file_path), "decision": "normal_upload",
                                    "summary": "本地任务设置为无需审核", "review_required": False, "result": {}})
                print(f"本地任务设置为无需审核，已跳过检测：{file_path.name}")
                continue

            effective_mode = detection_mode
            if is_detectable_video and review_override is True:
                if not detection_enabled or detection_mode == "skip":
                    effective_mode = "manual"
                    print(f"本地任务强制审核，已改为人工审核：{file_path.name}")
                else:
                    print(f"本地任务要求审核，按本轮方式处理：{file_path.name}")

            should_detect = is_detectable_video and (
                review_override is True
                or (detection_enabled and effective_mode != "skip")
            )
            if should_detect:
                print(f"\n开始检测视频元素：{file_path.name}")
                try:
                    if effective_mode == "ai" and api_keys is None and gemini_keys is None:
                        configured_keys = config_list(config, "gemini_api_keys")
                        if not configured_keys:
                            raise RuntimeError("没有可用的 Gemini API Key，请在程序设置中添加")
                        api_keys = video_element_detector.read_gemini_api_keys(configured_keys)
                    if effective_mode == "manual" and review_plan_resolver is not None:
                        result = video_element_detector.read_cached_detection(file_path, "manual")
                        if result is None:
                            result = {"found": True, "confidence": 1.0, "mode": "manual",
                                      "manual_pending": True, "summary": "待人工标记（默认需要审核）"}
                    else:
                        result = detect_video_element(
                            file_path, api_keys=api_keys, detection_mode=effective_mode,
                            **({"gemini_keys": gemini_keys} if gemini_keys is not None else {}),
                        )
                    result_summary = result.get("summary") if result.get("manual_pending") else summarize_detection(result)
                    print(f"检测结果：{result_summary}")
                    if result.get("skip_upload"):
                        review_plan.append({"file_path": str(file_path), "decision": "skip_upload",
                                            "summary": summarize_detection(result), "review_required": review_override, "result": result})
                        print(f"人工审核标记为视频有问题，本轮不上传：{file_path.name}")
                        continue
                    # A task-table requirement is an upload route, not an AI
                    # detection hint. Only the user's final list choice may
                    # override it; a negative/cached detector result may not.
                    if review_override is True or is_positive_detection(result, min_confidence):
                        review_files.append(file_path)
                        decision = "review"
                        print(f"进入人工检查队列：{file_path.name}")
                    else:
                        normal_files.append(file_path)
                        decision = "normal_upload"
                    review_plan.append({"file_path": str(file_path), "decision": decision,
                                        "summary": ("本地表格：需要审核；" if review_override is True else "") + str(result_summary or ""),
                                        "review_required": review_override, "result": result})
                except BaseException as error:
                    print(f"视频检测失败：{file_path.name} -> {type(error).__name__}: {error}")
                    needs_review = review_override is True or failure_goes_to_review
                    if needs_review:
                        review_files.append(file_path)
                        print(f"检测失败，按保守策略进入人工检查队列：{file_path.name}")
                    else:
                        normal_files.append(file_path)
                    review_plan.append({"file_path": str(file_path),
                                        "decision": "review" if needs_review else "normal_upload",
                                        "summary": ("本地表格：需要审核；" if review_override is True else "") + f"检测失败：{type(error).__name__}: {error}",
                                        "review_required": review_override, "result": {}})
            else:
                normal_files.append(file_path)
                if is_detectable_video:
                    review_plan.append({"file_path": str(file_path), "decision": "normal_upload",
                                        "summary": "本轮未检测", "result": {}})

        normal_file_groups = {}
        for normal_file in normal_files:
            person_name = get_upload_person_name(normal_file, root_dir, creator_marker)
            remote_prefix = Path(person_name) if person_name else Path(".")
            subcategory_path = subcategory_path_for_file(task_by_file, normal_file)
            if person_name and str(subcategory_path) not in {"", "."}:
                remote_prefix = remote_prefix / subcategory_path
            normal_file_groups.setdefault(remote_prefix, []).append(normal_file)

        for remote_prefix, grouped_files in normal_file_groups.items():
            routed.append((root_dir, grouped_files, remote_prefix))
        if review_files:
            routed.append((root_dir, review_files, Path(review_folder_name)))
    if review_plan_resolver is not None and review_plan:
        choices = review_plan_resolver(review_plan)
        if choices is None:
            raise TaskResultReviewCancelled()
        selected_results = {
            file_identity(path): value.get("result")
            for path, value in choices.items() if isinstance(value, dict) and value.get("result")
        }
        by_identity = {
            file_identity(path): value.get("decision") if isinstance(value, dict) else value
            for path, value in choices.items()
        }
        allowed = {"normal_upload", "review", "skip_upload"}
        for entry in review_plan:
            identity = file_identity(entry["file_path"])
            if by_identity.get(identity) not in allowed:
                raise ValueError("审核清单没有返回完整的有效选择，已停止上传")
        # Persist only explicit edits/new manual choices after the whole list
        # is accepted. Closing the table leaves previous cached decisions intact.
        for entry in review_plan:
            decision = by_identity[file_identity(entry["file_path"])]
            detail_result = selected_results.get(file_identity(entry["file_path"]))
            if decision != entry["decision"] or entry["result"].get("manual_pending") or detail_result:
                video_element_detector.save_detection_report(Path(entry["file_path"]), {
                    **(detail_result or entry["result"]), "mode": "manual", "found": decision == "review",
                    "skip_upload": decision == "skip_upload", "confidence": 1.0,
                })
        if review_decisions is not None:
            review_decisions.update(by_identity)
        routed = []
        for root_dir, files in changed_file_batches:
            groups = {}
            for file_path in files:
                file_path = Path(file_path)
                decision = by_identity.get(file_identity(file_path), "normal_upload")
                if decision == "skip_upload":
                    continue
                if decision == "review":
                    prefix = Path(review_folder_name)
                else:
                    person = get_upload_person_name(file_path, root_dir, creator_marker)
                    prefix = Path(person) if person else Path(".")
                    subcategory = subcategory_path_for_file(task_by_file, file_path)
                    if person and str(subcategory) not in {"", "."}:
                        prefix /= subcategory
                groups.setdefault(prefix, []).append(file_path)
            routed.extend((root_dir, files, prefix) for prefix, files in groups.items())
    return routed


class TaskResultReviewCancelled(Exception):
    """The review list was closed before confirming the upload plan."""


def compress_routed_batches(
    routed_batches: List[Tuple[Path, List[Path], Path]],
    config: Dict,
    task_by_file: Optional[Dict[str, Any]] = None,
    upload_task_by_file: Optional[Dict[str, Any]] = None,
    review_decisions=None,
    upload_review_decisions=None,
    postprocessor=None,
) -> List[Tuple[Path, List[Path], Path]]:
    compressed_batches = []
    for root_dir, file_list, remote_prefix in routed_batches:
        upload_root = Path(root_dir).with_name(Path(root_dir).name + '-processed') if postprocessor else root_dir
        upload_files = []
        for file_path in file_list:
            source_path = Path(file_path)
            upload_path = postprocessor(source_path, Path(root_dir), remote_prefix) if postprocessor and is_video_file(source_path) else (
                compress_video(source_path, config)
                if is_video_file(source_path)
                else source_path
            )
            if postprocessor and not is_video_file(source_path):
                from model.TaskResultFileGuard import copy_if_ready_and_updated
                upload_path = Path(upload_root) / source_path.relative_to(root_dir)
                copy_if_ready_and_updated(source_path, upload_path)
            upload_files.append(upload_path)
            task = task_for_file(task_by_file, source_path)
            if task is not None and upload_task_by_file is not None:
                upload_task_by_file[file_identity(upload_path)] = task
            decision = (review_decisions or {}).get(file_identity(source_path))
            if decision and upload_review_decisions is not None:
                upload_review_decisions[file_identity(upload_path)] = decision
        if upload_files:
            if postprocessor and all(Path(out).resolve() == Path(source).resolve()
                                     for source, out in zip(file_list, upload_files)):
                upload_root = Path(root_dir)
            compressed_batches.append((upload_root, upload_files, remote_prefix))
    return compressed_batches


def attach_local_task_metadata(
    uploaded_records: Iterable[Dict],
    upload_task_by_file: Optional[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> None:
    for record in uploaded_records:
        local_file = record.get("local_file")
        if not local_file:
            continue
        task = task_for_file(upload_task_by_file, Path(str(local_file)))
        if task is None:
            continue
        # Routing type and submission type are separate local columns.  Only
        # the explicit submission type may be sent to Google's video-type
        # column; an empty submission cell deliberately leaves Google as-is.
        has_submission_field = hasattr(task, "submission_task_type")
        if bool(getattr(task, "submission_task_type_from_table", False)):
            submission_task_type = str(
                getattr(task, "submission_task_type", "") or ""
            ).strip()
            if submission_task_type:
                record["local_task_type"] = submission_task_type
        elif not has_submission_field and bool(
            getattr(task, "task_type_from_table", False)
        ):
            # Compatibility for callers still providing the pre-split TaskData
            # shape.  Newly parsed task sheets always take the branch above.
            legacy_task_type = str(getattr(task, "task_type", "") or "").strip()
            if legacy_task_type:
                record["local_task_type"] = legacy_task_type
        review_required = getattr(task, "review_required", None)
        if isinstance(review_required, bool):
            record["review_required_override"] = review_required
        source_row = getattr(task, "source_row", None)
        if source_row is not None:
            record["local_task_row"] = source_row
        # The review sheet itself does not contain the local administrator.
        # Keep this metadata beside the submitted Drive link so a later
        # approval can tell the user exactly who should receive the result.
        record["local_admin"] = str(getattr(task, "admin", "") or "").strip()
        record["local_task_name"] = str(
            getattr(task, "task_name", "") or ""
        ).strip()
        record["local_task_id"] = str(
            getattr(task, "task_id", "") or ""
        ).strip()
        record["local_task_date"] = str(
            getattr(task, "task_date", "") or ""
        ).strip()
        if task_uses_oral_source_dir(task, config):
            record["local_is_oral"] = True
            duration_millis = local_video_duration_millis(Path(str(local_file)), config)
            if duration_millis is None:
                print(f"口播视频时长读取失败：{Path(str(local_file)).name}")
            else:
                record["local_video_duration_millis"] = duration_millis
                print(
                    f"口播视频时长：{Path(str(local_file)).name} -> "
                    f"{duration_millis / 1000:.3f} 秒"
                )


def is_review_upload_record(record: Dict, review_folder_name: str) -> bool:
    review_key = str(review_folder_name or "review").strip().casefold()
    for field_name in ("remote_prefix", "relative_path"):
        parts = [
            part
            for part in re.split(r"[\\/]+", str(record.get(field_name) or ""))
            if part
        ]
        if parts:
            return parts[0].casefold() == review_key
    return False


def pending_review_recovery_records(config: Dict) -> List[Dict]:
    """Recover in-place Drive updates that previously missed the review sheet."""
    if review_sheet_auto_write(config) and not config_str(
        config, "review_sheet_url"
    ):
        return []
    history = read_review_history().get("items", {})
    latest = {}
    for item in load_video_upload_history(config).get("records", []):
        file_id = str(item.get("drive_file_id") or "").strip()
        modified = str(item.get("drive_modified_at") or "").strip()
        if not file_id or not modified or not str(item.get("drive_action") or "").startswith("updated"):
            continue
        if "google:" + file_id not in history:
            continue
        if modified > str(latest.get(file_id, {}).get("drive_modified_at") or ""):
            latest[file_id] = item

    pending = []
    for file_id, item in latest.items():
        if item.get("final_review_decision") == "normal_upload":
            continue
        previous = history["google:" + file_id]
        modified = str(item["drive_modified_at"])
        revision = "time:" + modified
        if previous.get("review_revision") == revision:
            continue
        if not previous.get("review_revision"):
            try:
                remote_time = datetime.fromisoformat(modified.replace("Z", "+00:00"))
                if remote_time.tzinfo is None:
                    remote_time = remote_time.replace(tzinfo=timezone.utc)
                if remote_time.timestamp() <= float(previous.get("submitted_at") or 0) + 1:
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
        pending.append({
            "id": file_id,
            "name": str(item.get("file_name") or previous.get("name") or ""),
            "webViewLink": str(item.get("drive_link") or previous.get("link") or ""),
            "modifiedTime": modified,
            "md5Checksum": str(item.get("md5") or ""),
            "action": "updated_previous_batch",
            "review_routed": False,
        })
    return pending


def save_review_delivery_rows(config, records, summary):
    """Default to the local paste queue, even if an old config enabled cloud writes."""
    if not records:
        return 0
    online = review_sheet_auto_write(config) and bool(config_str(config, "review_sheet_url")) and bool(review_submitter(config))
    if online:
        count = write_review_video_links(
            {**config, "review_sheet_enabled": True, "review_sheet_submitter": review_submitter(config)}, records)
        summary["review_sheet_count"] = count
    else:
        count = stage_review_drafts(config, records)
        summary["review_draft_count"] = count
        if count:
            print(f"今日审核表：已在本地保存 {count} 条，未填写云端。")
    return count


def run_task_result_organizer(
    task_dates: Iterable[date],
    base_dir: Path,
    config: Optional[Dict] = None,
    detection_mode_resolver: Optional[Callable[[List[Path]], str]] = None,
    review_plan_resolver=None,
    gemini_keys=None,
    prepare_only=False,
    upload_work_dir=None,
    claimed_versions=None,
) -> Dict:
    config = load_effective_config(config)
    video_element_detector.set_runtime_config(config)
    base_dir = Path(base_dir)
    task_dates = list(task_dates)
    if not task_dates:
        raise ValueError("没有要整理的任务日期")
    if not base_dir.is_dir():
        raise ValueError(f"任务路径不是一个目录：{base_dir}")

    run_export = config_bool(config, "run_export", True)
    run_upload = config_bool(config, "run_upload", True)
    only_changed = config_bool(config, "upload_only_changed_files", True)
    wsp_export = config_bool(config, "wsp_export", False)
    review_folder_name = config_str(config, "review_folder_name", "review") or "review"
    result_dirs = []
    changed_file_batches = []
    task_by_file = {}
    deferred_files = {}
    deferred_outputs = set()
    waiting_batches = []
    reported_deferred_count = 0
    queued_before_export = (load_pending_changed_file_batches(config, base_dir, task_dates)
                            if run_export and run_upload and only_changed else ())
    export_scan = ExportScan(fast=not run_upload or only_changed,
                             pending=(path for _, paths in queued_before_export for path in paths))

    def defer_file(source, output, reason):
        deferred_files[file_identity(source)] = {
            "source": str(source), "output": str(output), "reason": reason,
        }
        deferred_outputs.add(file_identity(output))

    def finish_pending():
        # Do not mark an old queued output done while its replacement renders.
        if waiting_batches:
            save_pending_changed_file_batches(config, base_dir, task_dates, waiting_batches)
        else:
            clear_pending_changed_file_batches(config, base_dir, task_dates)

    def remember_exported_task(file_path, task):
        task_by_file[file_identity(file_path)] = task

    def journal_updated_file(file_path, task):
        if not run_upload:
            return
        path = Path(file_path).resolve()
        roots = [base_dir / f'{day.month:02d}{day.day:02d}' / str(config.get(key) or default)
                 for day in task_dates for key, default in
                 (('task_result_output_dir', 'result'), ('task_result_wsp_output_dir', 'result-wsp'))]
        root = next((candidate.resolve() for candidate in roots if path.is_relative_to(candidate.resolve())), None)
        if root is None:
            raise ValueError('成品不在本轮整理输出目录中，未登记待上传：' + str(path))
        # Journal each committed copy, not merely the completed whole date.
        # Preserve older pending files and concurrent background completions.
        with _PENDING_STATE_LOCK:
            previous = load_pending_changed_file_batches(config, base_dir, task_dates)
            save_pending_changed_file_batches(config, base_dir, task_dates,
                merge_changed_file_batches(previous, [(root, [path])]))
        if export_scan.fast:
            export_scan.protect(path)

    if run_export:
        for task_date in task_dates:
            result = export_one_date(
                task_date,
                base_dir=base_dir,
                wsp_export=wsp_export,
                config=config,
                exported_file_callback=remember_exported_task,
                deferred_file_callback=defer_file,
                updated_file_callback=journal_updated_file,
                scan=export_scan,
            )
            if result:
                result_dirs.append(result.output_dir)
                if result.updated_files:
                    changed_file_batches.append((result.output_dir, result.updated_files))
    else:
        result_dirs = [base_dir / f"{item.month:02d}{item.day:02d}" / "result" for item in task_dates]

    summary = {
        "result_dirs": [str(path) for path in result_dirs],
        "changed_file_count": sum(len(files) for _, files in changed_file_batches),
        "uploaded_file_count": 0,
        "message": "整理完成",
        "deferred_files": [],
        "deferred_file_count": 0,
    }

    ready_exports = {file_identity(path) for path in updated_files_from_batches(changed_file_batches)}

    def ready_for_upload(path):
        identity = file_identity(path)
        if is_copy_temporary(path):
            return False
        if identity in deferred_outputs:
            return False
        if identity not in ready_exports:
            try:
                check_file_ready(path)
            except FileStillWritingError as error:
                defer_file(path, path, str(error))
                print(f"[整理暂缓] {path}：{error}；待上传记录保留，下次重试。")
                return False
        return True

    def update_deferred_summary():
        nonlocal reported_deferred_count
        summary["deferred_files"] = list(deferred_files.values())
        summary["deferred_file_count"] = len(deferred_files)
        if len(deferred_files) > reported_deferred_count:
            print(f"[整理暂缓] 本轮 {len(deferred_files)} 个文件仍在写入或尚未稳定；不上传、不计为失败，下次整理重试。")
            reported_deferred_count = len(deferred_files)

    update_deferred_summary()
    if not run_upload:
        summary["message"] = "整理完成，设置中已关闭上传。"
        if config_str(config, 'task_delivery_postprocess_workflow') and prepare_only and changed_file_batches:
            from model.TaskDeliveryBackground import snapshot_upload_plan
            ready_batches = [(root, [p for p in paths if ready_for_upload(p)], Path('.'))
                             for root, paths in changed_file_batches]
            summary['postprocess_plan'] = snapshot_upload_plan(ready_batches, task_by_file, {}, config,
                summary, base_dir, task_dates, upload_work_dir, only_changed)
        return summary

    if only_changed:
        pending_batches = load_pending_changed_file_batches(
            config,
            base_dir,
            task_dates,
        )
        pending_count = len(updated_files_from_batches(pending_batches))
        safe_pending = []
        for root, files in pending_batches:
            ready, waiting = [], []
            for path in files:
                (ready if ready_for_upload(path) else waiting).append(path)
            if ready:
                safe_pending.append((root, ready))
            if waiting:
                waiting_batches.append((root, waiting))
        changed_file_batches = merge_changed_file_batches(
            safe_pending,
            changed_file_batches,
        )
        if prepare_only and claimed_versions:
            from model.TaskDeliveryBackground import version_of
            changed_file_batches = [(root, [path for path in files
                if version_of(path) not in claimed_versions.get(file_identity(path), [])])
                for root, files in changed_file_batches]
            changed_file_batches = [(root, files) for root, files in changed_file_batches if files]
        update_deferred_summary()
        summary["changed_file_count"] = len(
            updated_files_from_batches(changed_file_batches)
        )
        if not changed_file_batches:
            summary["message"] = "没有本次新增或更新的文件，已跳过 Google Drive 上传。"
            if summary["deferred_file_count"]:
                summary["message"] = "本轮没有已就绪的新成品；仍在写入或尚未稳定的文件已暂缓，下次整理重试。"
            recovery_records = pending_review_recovery_records(config)
            if prepare_only and recovery_records and review_sheet_auto_write(config):
                from model.TaskDeliveryBackground import snapshot_upload_plan
                summary["upload_plan"] = snapshot_upload_plan(
                    [], {}, {}, config, summary, base_dir, task_dates, upload_work_dir, True)
                summary["message"] = "审核表补填已准备好进入后台队列。"
                return summary
            if recovery_records:
                try:
                    recovered = save_review_delivery_rows(config, recovery_records, summary)
                    if recovered:
                        summary["message"] += (f" 已补存本地审核表 {recovered} 条。" if "review_draft_count" in summary
                                               else f" 已补填审核表 {recovered} 条。")
                except Exception as error:
                    print(f"保存审核表记录失败：{type(error).__name__}: {error}")
                    summary["review_sheet_error"] = str(error)
            return summary
        if pending_count:
            print(f"已恢复上次保留的待处理文件：{pending_count} 个")
        save_pending = save_pending_changed_file_batches
        if prepare_only:
            from model.TaskDeliveryBackground import merge_pending_batches
            save_pending = merge_pending_batches
        saved_count = save_pending(
            config,
            base_dir,
            task_dates,
            merge_changed_file_batches(changed_file_batches, waiting_batches),
        )
        print(f"已保存本轮待处理文件列表：{saved_count} 个")

        selected_mode = resolve_ask_detection_mode(
            config,
            changed_file_batches,
            resolver=detection_mode_resolver,
            task_by_file=task_by_file,
        )
        if selected_mode == "cancel":
            summary["cancelled"] = True
            summary["message"] = (
                f"已取消本次操作，{saved_count} 个待处理文件已保留，"
                "下次点击“整理任务结果”会继续显示。"
            )
            print(summary["message"])
            return summary

    routed_batches = None
    review_decisions = {}
    if only_changed:
        try:
            routed_batches = build_routed_batches(
                changed_file_batches, config, task_by_file=task_by_file,
                review_plan_resolver=review_plan_resolver,
                review_decisions=review_decisions,
                **({"gemini_keys": gemini_keys} if gemini_keys is not None else {}),
            )
        except TaskResultReviewCancelled:
            summary["cancelled"] = True
            summary["message"] = "已取消审核清单；待处理文件已保留，下次整理可继续，尚未上传。"
            print(summary["message"])
            return summary
        if not routed_batches:
            if not prepare_only:
                finish_pending()
            else:
                from model.TaskDeliveryBackground import discard_review_skips
                discard_review_skips(config, base_dir, task_dates, changed_file_batches)
            summary["message"] = "没有需要上传的文件。"
            return summary

    if not only_changed:
        # Full-directory mode must not upload a stale output (or its compressed
        # sibling) while its source is rendering. It also ignores abandoned
        # private copy temporaries after an interrupted process.
        deferred_names = {
            (file_identity(Path(item["output"]).parent), normalize_video_identity(Path(item["output"]).name))
            for item in deferred_files.values()
        }
        safe_count = 0
        for root in result_dirs:
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                if (is_compressed_video(path)
                        and (file_identity(path.parent), normalize_video_identity(path.name)) in deferred_names):
                    deferred_outputs.add(file_identity(path))
                if ready_for_upload(path):
                    safe_count += 1
        update_deferred_summary()
        if not safe_count:
            summary["message"] = "没有已就绪的文件，已跳过 Google Drive 上传。"
            return summary

    batch_date, batch_slot = get_upload_batch(config)
    if prepare_only:
        from model.TaskDeliveryBackground import snapshot_upload_plan
        if not only_changed:
            routed_batches = [(root, [path for path in root.rglob("*")
                               if path.is_file() and file_identity(path) not in deferred_outputs
                               and not is_copy_temporary(path)], Path("."))
                              for root in result_dirs if root.is_dir()]
        plan = snapshot_upload_plan(
            routed_batches, task_by_file, review_decisions, config, summary,
            base_dir, task_dates, upload_work_dir, only_changed)
        if only_changed:
            from model.TaskDeliveryBackground import discard_review_skips
            included = {file_identity(path) for _root, files, _prefix in routed_batches for path in files}
            discard_review_skips(config, base_dir, task_dates,
                                 [(root, [path for path in files if file_identity(path) not in included])
                                  for root, files in changed_file_batches])
        summary["upload_plan"] = plan
        summary["message"] = "本地整理与审核已完成，上传已准备好进入后台队列。"
        return summary

    plan = {"config": config, "summary": summary, "only_changed": only_changed,
            "batches": routed_batches or [(root, [], Path(".")) for root in result_dirs],
            "batch_date": batch_date.isoformat(), "batch_slot": batch_slot,
            "files": {}, "deferred_outputs": deferred_outputs, "legacy_task_by_file": task_by_file,
            "legacy_review_decisions": review_decisions}
    result = execute_task_result_upload(plan)
    if only_changed:
        finish_pending()
    return result


def execute_task_result_upload(plan, context=None, *, postprocessor=None):
    """Execute only a confirmed batch; replacement IDs are read at execution time."""
    from types import SimpleNamespace
    from model.TaskDeliveryBackground import complete_pending_versions
    from model.GoogleDriveHelper import observed_upload_records
    from model.BackgroundTasks import BackgroundTaskCanceled

    config = load_effective_config(plan["config"])
    summary = dict(plan["summary"])
    only_changed = plan["only_changed"]
    review_folder_name = config_str(config, "review_folder_name", "review") or "review"
    result_dirs = [Path(row[0]) for row in plan["batches"]]
    routed_batches = [(Path(root), [Path(value) for value in files], Path(prefix))
                      for root, files, prefix in plan["batches"]]
    task_by_file = {key: SimpleNamespace(**value["task"])
                    for key, value in plan.get("files", {}).items() if value.get("task") is not None}
    review_decisions = {key: value["decision"] for key, value in plan.get("files", {}).items()
                        if value.get("decision")}
    task_by_file.update(plan.get("legacy_task_by_file", {}))
    review_decisions.update(plan.get("legacy_review_decisions", {}))
    deferred_outputs = set(plan.get("deferred_outputs", ()))
    batch_date = date.fromisoformat(plan["batch_date"])
    batch_slot = plan["batch_slot"]
    source_aliases = {}

    def finish_pending():
        if plan.get("files"):
            complete_pending_versions(plan, uploaded_records)

    configured_parent = config_str(config, "drive_parent_folder_id")
    if not configured_parent:
        raise ValueError("Google Drive 父目录不能为空，请在程序设置中填写")
    parent_folder_id = read_drive_parent_folder_id(configured_parent)
    service = load_drive_service()
    summary["upload_batch"] = f"{batch_date:%m%d}/{batch_slot}"
    summary["upload_date"] = batch_date.isoformat()
    summary["upload_slot"] = batch_slot

    if only_changed or postprocessor is not None:
        upload_task_by_file = {}
        upload_review_decisions = {}
        preferred_file_ids = {}
        file_ids_by_identity = (preferred_drive_file_ids_by_identity(config)
            if config_bool(config, "video_upload_replace_old_enabled", True) else {})

        def prepared_batches():
            # Preparation is serial: node context and staging maps never leave
            # this thread. Only prepared file transfers enter the upload queue.
            for root, originals, prefix in routed_batches:
                for original in originals:
                    if context is not None:
                        context.check_canceled()
                    prepared = compress_routed_batches(
                        [(root, [original], prefix)], config,
                        task_by_file=task_by_file, upload_task_by_file=upload_task_by_file,
                        review_decisions=review_decisions,
                        upload_review_decisions=upload_review_decisions,
                        postprocessor=postprocessor)
                    upload_root, uploads, remote = prepared[0]
                    changed_file = uploads[0]
                    source = plan.get('files', {}).get(file_identity(original), {})
                    source_aliases[file_identity(changed_file)] = source
                    file_id = file_ids_by_identity.get(normalize_video_identity(
                        Path(source.get('original') or original).name), '')
                    if file_id:
                        preferred_file_ids[Path(changed_file).name] = file_id
                    yield upload_root, uploads, remote

        try:
            uploaded_records = upload_routed_changed_files_to_drive_batch(
                service,
                prepared_batches(),
                parent_folder_id,
                batch_date=batch_date,
                batch_slot=batch_slot,
                preferred_file_ids=preferred_file_ids,
                workers=upload_workers(config),
            )
        except BackgroundTaskCanceled:
            uploaded_records = observed_upload_records()
            summary["cancelled_upload"] = True
        except Exception as error:
            # A folder/metadata request can fail after earlier files committed.
            # Persist those successes before leaving the remaining files pending.
            uploaded_records = observed_upload_records()
            if not uploaded_records:
                raise
            summary["upload_error"] = f"{type(error).__name__}: {error}"
            print(f"上传中断，正在保存此前成功的记录：{summary['upload_error']}")

        attach_local_task_metadata(uploaded_records, upload_task_by_file, config)
        for record in uploaded_records:
            decision = upload_review_decisions.get(file_identity(record.get("local_file") or ""))
            if decision:
                record["final_review_decision"] = decision
        summary["uploaded_file_count"] = len(uploaded_records)
        summary["shortcut_created_count"] = sum(
            bool(record.get("shortcut_id")) for record in uploaded_records
        )
        summary["shortcut_failed_files"] = [
            {"file_name": str(record.get("name") or ""),
             "error": str(record.get("shortcut_error") or "")}
            for record in uploaded_records if record.get("shortcut_error")
        ]

        successful_sources = set()
        for record in uploaded_records:
            identity = file_identity(record.get("local_file") or "")
            source = source_aliases.get(identity, {})
            if source:
                successful_sources.add(file_identity(source["original"]))
                # The compressed copy is private to this job and will be removed.
                # History must point at the real local result, not a nonexistent
                # compressed sibling; the remote name stays in record['name'].
                record["local_file"] = source["original"]
                record["root_dir"] = source["root"]
                record["upload_source_file"] = source["original"]
                if postprocessor is not None:
                    record['logical_source_name'] = Path(source['original']).name
        summary["upload_failed_files"] = [
            {"file_name": Path(item["original"]).name, "local_file": item["original"]}
            for item in plan.get("files", {}).values()
            if file_identity(item["original"]) not in successful_sources
        ]

        task_sheet_report = {}
        if context is not None and not context.is_canceled():
            context.report("网盘已同步，正在填写任务提交表", 92)
        try:
            task_sheet_count = write_task_submission_links(
                config,
                uploaded_records,
                result_report=task_sheet_report,
                drive_service=service,
                completion_date=batch_date,
            )
            print(f"任务提交表格：已填写 {task_sheet_count} 条")
            summary["task_sheet_count"] = task_sheet_count
        except Exception as error:
            print(f"写入任务提交表格失败：{type(error).__name__}: {error}")
            summary["task_sheet_error"] = str(error)
            if not task_sheet_report.get("failed_files"):
                task_sheet_report["failed_files"] = task_sheet_failures_for_records(
                    uploaded_records,
                    f"任务提交表格处理失败：{type(error).__name__}: {error}",
                )
        if task_sheet_report.get("failed_files"):
            summary["task_sheet_failed_files"] = task_sheet_report["failed_files"]
        if task_sheet_report.get("successful_files"):
            summary["task_sheet_successful_files"] = task_sheet_report[
                "successful_files"
            ]

        for record in uploaded_records:
            record["review_routed"] = is_review_upload_record(
                record, review_folder_name
            )
        if context is not None and not context.is_canceled():
            context.report("保存上传历史和审核记录", 96)
        try:
            upload_history_result = record_video_uploads(
                config,
                uploaded_records,
                batch_date,
                batch_slot,
                task_sheet_report=task_sheet_report,
                drive_service=service,
            )
            summary["video_upload_history"] = upload_history_result
            if upload_history_result.get("migrated"):
                print(
                    "视频上传历史：已从旧任务提交日志回填 "
                    f"{upload_history_result['migrated']} 条"
                )
            if upload_history_result.get("saved"):
                print(
                    f"视频上传历史：本次保存 {upload_history_result['saved']} 条"
                )
            if upload_history_result.get("archived"):
                print(
                    "视频上传历史：已将一个月外的记录按月压缩归档 "
                    f"{len(upload_history_result['archived'])} 个文件"
                )
            if upload_history_result.get("trashed"):
                print(
                    "视频上传历史：已将同一成品的旧网盘版本移入回收站 "
                    f"{len(upload_history_result['trashed'])} 个"
                )
            for cleanup_error in upload_history_result.get("errors", []):
                print(
                    "视频上传历史：旧版本清理失败，已保留记录 -> "
                    f"{cleanup_error.get('file_name')}: {cleanup_error.get('error')}"
                )
        except Exception as error:
            print(f"视频上传历史保存失败：{type(error).__name__}: {error}")
            summary["video_upload_history_error"] = str(error)

        review_sheet_records = uploaded_records + pending_review_recovery_records(config)
        if review_sheet_records:
            try:
                save_review_delivery_rows(config, review_sheet_records, summary)
            except Exception as error:
                print(f"保存审核表记录失败：{type(error).__name__}: {error}")
                summary["review_sheet_error"] = str(error)
        summary["person_folder_links"] = print_person_folder_links(
            uploaded_records,
            review_folder_name,
        )
        finish_pending()
    else:
        print("整目录上传模式不会做视频检测分流。")
        if plan.get("files"):
            try:
                uploaded_records = upload_routed_changed_files_to_drive_batch(
                    service, routed_batches, parent_folder_id, batch_date=batch_date, batch_slot=batch_slot,
                    workers=upload_workers(config))
            except BackgroundTaskCanceled:
                uploaded_records = observed_upload_records()
                summary["cancelled_upload"] = True
            except Exception as error:
                uploaded_records = observed_upload_records()
                if not uploaded_records:
                    raise
                summary["upload_error"] = f"{type(error).__name__}: {error}"
            successes = {file_identity(row.get("local_file") or "") for row in uploaded_records}
            summary["uploaded_file_count"] = len(uploaded_records)
            summary["upload_failed_files"] = [
                {"file_name": Path(item["original"]).name, "local_file": item["original"]}
                for identity, item in plan["files"].items() if identity not in successes]
        else:
            upload_local_dirs_to_drive_batch(
                service, result_dirs, parent_folder_id, batch_date=batch_date,
                batch_slot=batch_slot, excluded_files=deferred_outputs)

    summary["message"] = f"Google Drive 上传完成：{batch_date:%m%d}/{batch_slot}"
    if summary.get("shortcut_failed_files"):
        summary["message"] += "；部分跨天修改视频的当日快捷方式创建失败，请查看日志"
    return summary



class _SignalWriter:
    def __init__(self, signal):
        self.signal = signal
        self.buffer = ""

    def write(self, text):
        if not text:
            return 0
        self.buffer += str(text).replace("\r", "\n")
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            if line.strip():
                self.signal.emit(line)
        return len(text)

    def flush(self):
        if self.buffer.strip():
            self.signal.emit(self.buffer.rstrip())
        self.buffer = ""


class TaskResultOrganizerThread(QtCore.QThread):
    log = QtCore.pyqtSignal(str)
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)
    detection_choice_requested = QtCore.pyqtSignal(object)
    review_plan_requested = QtCore.pyqtSignal(object)

    def __init__(
        self,
        task_dates,
        base_dir,
        config,
        parent=None,
        interactive_detection_choice=False,
        gemini_keys=None,
        prepare_only=False,
        upload_work_dir=None,
        claimed_versions=None,
    ):
        super().__init__(parent)
        self.task_dates = list(task_dates)
        self.base_dir = Path(base_dir)
        self.config = dict(config or {})
        self.gemini_keys = gemini_keys
        self.prepare_only = bool(prepare_only)
        self.upload_work_dir = upload_work_dir
        self.claimed_versions = claimed_versions
        self.interactive_detection_choice = bool(interactive_detection_choice)
        self._detection_choice = "cancel"
        self._detection_choice_event = threading.Event()
        self._review_plan_choice = None
        self._review_plan_event = threading.Event()

    def set_detection_choice(self, detection_mode):
        selected_mode = str(detection_mode or "cancel").strip().lower()
        if selected_mode not in {"ai", "skip", "manual", "cancel"}:
            selected_mode = "cancel"
        self._detection_choice = selected_mode
        self._detection_choice_event.set()

    def _request_detection_choice(self, updated_files):
        self._detection_choice = "cancel"
        self._detection_choice_event.clear()
        self.detection_choice_requested.emit(
            [str(Path(file_path)) for file_path in updated_files]
        )
        while not self._detection_choice_event.wait(0.2):
            if self.isInterruptionRequested():
                return "cancel"
        return self._detection_choice

    def set_review_plan(self, choices):
        self._review_plan_choice = choices
        self._review_plan_event.set()

    def _request_review_plan(self, entries):
        self._review_plan_choice = None
        self._review_plan_event.clear()
        self.review_plan_requested.emit(entries)
        while not self._review_plan_event.wait(0.2):
            if self.isInterruptionRequested():
                return None
        return self._review_plan_choice

    def run(self):
        writer = _SignalWriter(self.log)
        try:
            resolver = (
                self._request_detection_choice
                if self.interactive_detection_choice
                else None
            )
            with capture_thread_output(writer):
                result = run_task_result_organizer(
                    self.task_dates,
                    self.base_dir,
                    self.config,
                    detection_mode_resolver=resolver,
                    review_plan_resolver=(self._request_review_plan if self.interactive_detection_choice else None),
                    prepare_only=self.prepare_only,
                    upload_work_dir=self.upload_work_dir,
                    claimed_versions=self.claimed_versions,
                    **({"gemini_keys": self.gemini_keys} if self.gemini_keys is not None else {}),
                )
            writer.flush()
            self.completed.emit(result)
        except BaseException as error:
            writer.flush()
            self.log.emit(traceback.format_exc())
            self.failed.emit(f"{type(error).__name__}: {error}")
