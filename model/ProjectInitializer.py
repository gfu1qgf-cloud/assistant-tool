"""Safe creation of a task project directory from a workbook template."""

from model.AppDataStorage import data_directory, data_file, data_io

import os
import shutil
import uuid
from pathlib import Path

from model.TaskTableAugment import add_daily_stat_headers_to_new_copy


def task_table_template_candidates(app_root, configured_template="", bundle_root=None):
    """Prefer user templates, then source/executable and PyInstaller resources."""
    root = Path(app_root)
    candidates = []
    configured = str(configured_template or "").strip()
    if configured:
        path = Path(configured)
        candidates.append(path if path.is_absolute() else root / path)
    candidates.append(root / "任务登记表格.ods")
    if bundle_root is not None:
        bundled = Path(bundle_root) / "任务登记表格.ods"
        if bundled not in candidates:
            candidates.append(bundled)
    return candidates


def create_task_directories(targets):
    """Create the already resolved task paths without opening or overwriting them."""
    created = existing = 0
    failures = []
    seen = set()
    for target in targets:
        path = Path(target["target_dir"])
        if path in seen:
            continue
        seen.add(path)
        try:
            try:
                data_directory(path).ensure(parents=True, exist_ok=False)
            except FileExistsError:
                if not path.is_dir():
                    raise
                existing += 1
            else:
                created += 1
        except (OSError, ValueError) as error:
            failures.append(f"{target['label']}：{error}")
    return created, existing, failures


def initialize_project_directory(
    project_dir, table_file_name, template_candidates, *,
    add_daily_stat_headers=False, task_schema=None,
):
    project_dir = Path(project_dir)
    table_name = str(table_file_name or "").strip()
    if table_name in {"", ".", ".."} or Path(table_name).name != table_name:
        raise ValueError("任务表格文件名无效。")

    data_directory(project_dir).ensure(parents=True, exist_ok=True)
    data_directory(project_dir / "result").ensure(parents=True, exist_ok=True)
    destination = project_dir / table_name
    if destination.exists():
        if not destination.is_file():
            raise ValueError(f"登记表位置被文件夹占用，请移走该文件夹后重试：{destination}")
        return {
            "project_dir": project_dir,
            "table_path": destination,
            "copied": False,
            "template_path": None,
        }

    template = next(
        (Path(candidate) for candidate in template_candidates if Path(candidate).is_file()),
        None,
    )
    if template is None:
        return {
            "project_dir": project_dir,
            "table_path": destination,
            "copied": False,
            "template_path": None,
            "missing_template": True,
        }

    temporary = destination.with_name(
        f"{destination.name}.{uuid.uuid4().hex}.copying"
    )
    try:
        data_io.copy2(str(template), str(temporary))
        if add_daily_stat_headers:
            add_daily_stat_headers_to_new_copy(temporary, schema=task_schema)
        data_io.replace(str(temporary), str(destination))
    finally:
        try:
            data_file(temporary).unlink()
        except OSError:
            pass
    return {
        "project_dir": project_dir,
        "table_path": destination,
        "copied": True,
        "template_path": template,
    }
