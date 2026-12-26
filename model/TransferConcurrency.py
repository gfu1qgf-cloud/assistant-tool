"""Limits for file transfers within a batch (not the background task count)."""
from collections.abc import Mapping

FILE_TRANSFER_CONFIG_KEY = "file_transfer_workers"
LEGACY_UPLOAD_WORKERS_KEY = "task_delivery_upload_workers"
MAX_FILE_WORKERS = 6
DEFAULT_UPLOAD_WORKERS = 3
DEFAULT_DOWNLOAD_WORKERS = 3
FILE_WORKER_DEFAULTS = {"inventory": 4, "references": 3, "agent": 3}


def _clamp_workers(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return default
    try:
        return min(MAX_FILE_WORKERS, max(1, int(value)))
    except (ValueError, OverflowError):
        return default


def file_workers(kind, value=None):
    default = FILE_WORKER_DEFAULTS.get(kind, DEFAULT_DOWNLOAD_WORKERS)
    return _clamp_workers(value, default)


def unified_download_workers(config):
    raw = config.get(FILE_TRANSFER_CONFIG_KEY) if isinstance(config, Mapping) else None
    if isinstance(raw, Mapping):
        if "download" in raw:
            return _clamp_workers(raw.get("download"), DEFAULT_DOWNLOAD_WORKERS)
        for legacy_key in ("references", "inventory", "agent"):
            if legacy_key in raw:
                return _clamp_workers(raw.get(legacy_key), DEFAULT_DOWNLOAD_WORKERS)
    return DEFAULT_DOWNLOAD_WORKERS


def unified_upload_workers(config):
    if isinstance(config, Mapping):
        raw = config.get(FILE_TRANSFER_CONFIG_KEY)
        if isinstance(raw, Mapping) and "upload" in raw:
            return _clamp_workers(raw.get("upload"), DEFAULT_UPLOAD_WORKERS)
        if LEGACY_UPLOAD_WORKERS_KEY in config:
            return _clamp_workers(config.get(LEGACY_UPLOAD_WORKERS_KEY), DEFAULT_UPLOAD_WORKERS)
    return DEFAULT_UPLOAD_WORKERS


def transfer_limits(config):
    value = config.get(FILE_TRANSFER_CONFIG_KEY) if isinstance(config, Mapping) else None
    upload = unified_upload_workers(config)
    if isinstance(value, Mapping) and "download" in value:
        download = _clamp_workers(value.get("download"), DEFAULT_DOWNLOAD_WORKERS)
        result = {kind: download for kind in FILE_WORKER_DEFAULTS}
        result["download"] = download
        result["upload"] = upload
        return result
    result = {
        kind: file_workers(kind, value.get(kind) if isinstance(value, Mapping) else None)
        for kind in FILE_WORKER_DEFAULTS
    }
    result["download"] = unified_download_workers(config)
    result["upload"] = upload
    return result
