"""Shared production name, with optional per-sheet overrides."""

DEFAULT_CREATOR_KEY = "default_task_creator"
TASK_SHEET_CREATOR_KEY = "task_submission_creator"
REVIEW_CREATOR_KEY = "review_sheet_submitter"
DEFAULT_CREATOR_LOCATION = "程序设置 → 通用资料 → 默认任务制作人"


def _name(config, key):
    value = config.get(key)
    return value.strip() if isinstance(value, str) else ""


def default_task_creator(config):
    if DEFAULT_CREATOR_KEY in config:
        return _name(config, DEFAULT_CREATOR_KEY)
    return _name(config, TASK_SHEET_CREATOR_KEY) or _name(config, REVIEW_CREATOR_KEY)


def task_sheet_creator(config):
    return _name(config, TASK_SHEET_CREATOR_KEY) or default_task_creator(config)


def review_sheet_creator(config):
    return _name(config, REVIEW_CREATOR_KEY) or default_task_creator(config)


def migrate_task_identity(config):
    """Lift a legacy default without losing distinct, explicitly configured aliases."""
    if DEFAULT_CREATOR_KEY in config:
        return dict(config)
    result = dict(config)
    creator = default_task_creator(config)
    if creator:
        result[DEFAULT_CREATOR_KEY] = creator
        for key in (TASK_SHEET_CREATOR_KEY, REVIEW_CREATOR_KEY):
            if _name(result, key) == creator:
                result[key] = ""
    return result
