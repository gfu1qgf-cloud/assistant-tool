"""Limits for file transfers within a batch (not the background task count)."""
from collections.abc import Mapping

FILE_TRANSFER_CONFIG_KEY = "file_transfer_workers"
MAX_FILE_WORKERS = 6
FILE_WORKER_DEFAULTS = {"inventory": 4, "references": 3, "agent": 3}


def file_workers(kind, value=None):
    default = FILE_WORKER_DEFAULTS[kind]
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return default
    try:
        return min(MAX_FILE_WORKERS, max(1, int(value)))
    except (ValueError, OverflowError):
        return default


def transfer_limits(config):
    value = config.get(FILE_TRANSFER_CONFIG_KEY) if isinstance(config, Mapping) else None
    return {
        kind: file_workers(kind, value.get(kind) if isinstance(value, Mapping) else None)
        for kind in FILE_WORKER_DEFAULTS
    }
