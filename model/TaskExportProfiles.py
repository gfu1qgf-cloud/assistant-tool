"""Built-in local delivery rules; no credentials or destination settings."""

from copy import deepcopy


def standard_task_video_template(task_type):
    """File name shared by timeline producers and the delivery importer."""
    if task_type in {"口播", "reels"}:
        return "{year}年{month}月{day}日-" + task_type + ".mp4"
    return ""


def _single_profile(task_type, versions, **options):
    base = standard_task_video_template(task_type)
    return {
        "mode": "single",
        "task_dir": task_type,
        "candidate_names": [base, *(f"{base[:-4]}{number}.mp4" for number in versions)],
        **options,
    }


_BUILTIN_PROFILES = {
    "口播": _single_profile("口播", range(2, 5)),
    "reels": _single_profile(
        "reels", range(1, 11), wsp_candidate="{year}年{month}月{day}日-reels-wsp.mp4"
    ),
    "祷告词": {"mode": "all_videos", "task_dir": "reels"},
    "sora2": {"mode": "copy_tree", "task_dir": "reels"},
}


def resolve_task_export_profiles(config=None, *, strict=True):
    """Fill missing types, without merging fields into a user-defined rule."""
    overrides = config.get("task_export_profiles") if isinstance(config, dict) else None
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        if strict:
            raise ValueError("task_export_profiles 必须是对象")
        return {}
    # A type explicitly set to null or an empty object still opts out. The
    # defaults are in-memory only, so no profile migration or write is needed.
    return {**deepcopy(_BUILTIN_PROFILES), **overrides}
