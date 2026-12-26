"""Match scanned Drive filenames to explicitly classified rows in local ODS tables."""

import json
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from model.DailyQuantityCategories import CategoryStore
from model.OdsHelper import ReadTaskOds2
from model.TableRuleLex import active_code
from model.TaskResultExporter import output_filename_max_length
from model.TaskSubmissionHelper import normalize_match_text, task_dates_match
from model.TaskTableSchema import load_task_table_schema


_DATED = re.compile(r"^(?P<owner>.+?)-(?P<day>[0-9]{4})-(?P<id>[0-9]+)-(?P<title>.+)$")
_PLAIN = re.compile(r"^(?P<id>[0-9]+)-(?P<title>.+)$")
_NUMBERED = re.compile(r"-[0-9]+$")
_OUTPUT_WRAPPER = re.compile(r"^(?:\[shana\]|\[节点处理\])\s*", re.IGNORECASE)
LOADED_TASK_TABLE_KEY = "_daily_quantity_loaded_task_table"


class _LookupRow(NamedTuple):
    title: str
    admin: str
    task_date: str
    sheet: str
    category: str
    table_types: tuple


def _stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=12)
def _read_index(path, stamp, schema_text, rule):
    """Cache only matching fields, not complete task records or credentials."""
    index = defaultdict(list)
    for task in ReadTaskOds2(path, schema=json.loads(schema_text), layout_rule=rule):
        if "task_id" in task.defaulted_fields or "task_name" in task.defaulted_fields:
            continue
        index[task.task_id.strip()].append(_LookupRow(
            normalize_match_text(task.task_name), normalize_match_text(task.admin),
            task.task_date, task.daily_stat_sheet, task.daily_stat_category,
            (task.submission_task_type if task.submission_task_type_from_table else "",
             task.task_type if task.task_type_from_table else ""),
        ))
    if stamp != _stamp(path):
        raise OSError("登记表在读取时被修改，请保存后重新检索。")
    return {task_id: tuple(rows) for task_id, rows in index.items()}


def _label(value):
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _mmdd(value):
    try:
        return date.fromisoformat(str(value)).strftime("%m%d")
    except ValueError:
        return ""


class LocalTaskClassifications:
    """Use dated tables and the exact workbook open in the task list."""

    def __init__(self, config, root):
        self.config = config
        self.root = Path(root).resolve()
        table_name = str(config.get("task_table_file_name") or "").strip()
        self.table_names = (table_name,) if table_name else ("tasks.ods", "任务登记表格.ods")
        self.marker = str(config.get("video_filename_creator_marker")
                          or config.get("task_submission_creator_marker") or "").strip()
        self.max_length = output_filename_max_length(config)
        self.loaded_table = config.get(LOADED_TASK_TABLE_KEY)
        self.tables = {}
        self.schema_text = None
        self.rule = None
        self.table_paths = {}
        self.candidate_paths = {}
        self.labels = None

    def _dated_table(self, folder):
        if folder not in self.table_paths:
            try:
                self.table_paths[folder] = next((self.root / folder / name for name in self.table_names
                    if name not in {".", ".."} and not re.search(r"[/\\:]", name)
                    and (self.root / folder / name).is_file()), None)
            except OSError:
                self.table_paths[folder] = None
        return self.table_paths[folder]

    def _candidates(self, folders):
        if folders in self.candidate_paths:
            return self.candidate_paths[folders]
        paths = [self._dated_table(folder) for folder in folders]
        if self.loaded_table:
            paths.append(Path(self.loaded_table))
        unique = {}
        for path in paths:
            try:
                resolved = path.resolve() if path is not None else None
                if resolved is not None and resolved.suffix.casefold() == ".ods" and resolved.is_relative_to(self.root):
                    unique.setdefault(resolved, path.parent.name)
            except (OSError, RuntimeError, ValueError):
                continue
        self.candidate_paths[folders] = tuple(unique.items())
        return self.candidate_paths[folders]

    def _table(self, path):
        if path not in self.tables:
            try:
                if not path.is_file():
                    self.tables[path] = {}
                else:
                    if self.schema_text is None:
                        schema = self.config.get("task_table_schema") or load_task_table_schema(migrate_legacy=False)
                        self.rule = active_code("task_read")
                        self.schema_text = json.dumps(schema, ensure_ascii=False, sort_keys=True)
                    self.tables[path] = _read_index(path, _stamp(path), self.schema_text, self.rule)
            except Exception:
                self.tables[path] = {}
                logging.getLogger(__name__).warning("读取本地任务分类失败：%s", path.parent.name, exc_info=True)
        return self.tables[path]

    def _classification(self, task):
        sheet, category = task.sheet, task.category
        if sheet and category:
            # These are explicit statistical labels, not the broad routing type.
            return sheet, category
        if self.labels is None:
            self.labels = defaultdict(list)
            try:
                categories = CategoryStore(self.config).load()[0]
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("无法加载本地数量类别", exc_info=True)
                categories = {}
            for label_sheet, names in categories.items():
                for name in names:
                    self.labels[_label(name)].append((label_sheet, name))
        # A broad type such as 口播/reels is never translated into a subtype.
        # An explicit table type can be reused only when it is itself a catalog label.
        values = (category,) if category else task.table_types
        matches = {pair for value in values for pair in self.labels.get(_label(value), ())
                   if not sheet or _label(sheet) == _label(pair[0])}
        return next(iter(matches)) if len(matches) == 1 else None

    def match(self, filename, delivery_day):
        original = Path(filename)
        stem = original.stem.strip()
        while _OUTPUT_WRAPPER.match(stem):
            stem = _OUTPUT_WRAPPER.sub("", stem, count=1)
        # Prefixes are recognized before the short form (an owner can be numeric).
        match = _DATED.fullmatch(stem) or _PLAIN.fullmatch(stem)
        if match is None:
            return None, "文件名没有可核对的任务编号和标题"
        info = match.groupdict()
        named_day = info.get("day", "")
        if named_day and (not _mmdd(f"2000-{named_day[:2]}-{named_day[2:]}")
                          or (self.marker and not info["owner"].casefold().endswith(self.marker.casefold()))):
            return None, "文件名的任务日期或人员标记与本项目不符"
        folders = tuple(dict.fromkeys(filter(None, (named_day, _mmdd(delivery_day)))))
        title = info["title"]
        titles = {normalize_match_text(title), normalize_match_text(_NUMBERED.sub("", title))} - {""}
        truncated = self.max_length > 0 and len(stem) + len(original.suffix) == self.max_length
        exact, shortened = [], []
        for workbook, folder in self._candidates(folders):
            for task in self._table(workbook).get(info["id"], ()):
                if named_day:
                    if not task_dates_match(task.task_date or folder, named_day):
                        continue
                    if task.admin and not normalize_match_text(info["owner"]).startswith(task.admin):
                        continue
                if task.title in titles:
                    exact.append(task)
                elif truncated and any(len(key) >= 8 and task.title.startswith(key) for key in titles):
                    shortened.append(task)
        hits = exact or shortened
        if not hits:
            return None, "本地任务表未找到编号、标题和日期相符的任务"
        if len(hits) != 1:
            return None, "编号、标题相同的本地任务不止一行，需核对"
        pair = self._classification(hits[0])
        return (pair, "") if pair else (None, "任务已匹配，但本地表没有明确的每日统计类别")

    def apply(self, entry, filename=None, day=None):
        if (entry.get("manual_classification") or entry.get("upload_history")
                or entry.get("quantity_ignored") or entry.get("possible_revision")
                or entry.get("missing_from_daily") or entry.get("outside_daily_scan")
                or entry.get("missing_from_folder")
                or (entry.get("sheet") and entry.get("category"))):
            return entry
        pair, reason = self.match(str(filename or entry.get("file_name") or ""),
                                  day or entry.get("batch_date"))
        if pair and all(not entry.get(field) or _label(entry[field]) == _label(value)
                        for field, value in zip(("sheet", "category"), pair)):
            entry.update(sheet=pair[0], category=pair[1], classification_source="local_task")
            entry.pop("local_classification_issue", None)
        else:
            entry["local_classification_issue"] = reason or "本地分类与清单已有的分类不一致"
        return entry
