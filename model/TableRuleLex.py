"""Editable table contracts. The LEX worker receives only bounded table data."""
import re
from types import SimpleNamespace

import app_paths
from model.AppDataStorage import data_file
from model.node_workflow.code_node import signature, validate_script

LABELS = {"review_write": "审核表填写", "task_read": "任务表读取", "task_write": "任务表填写"}

REVIEW_WRITE = '''# ===== 审核表填写：换模板时主要改这里 =====
HEADER_ROW = 0  # 0 = 沿用交付设置并在前 10 行查找；也可以直接写表头行号
COLUMN_ALIASES = {
    "date": ["双击选-提交时间", "双击选-提交日期", "提交日期"],
    "submitter": ["提交人员"],
    "link": ["成品-视频链接", "成品-单链接", "成品链接"],
}
PLACEMENT = "top"  # top：在表头下添加；bottom：追加到最后一条数据之后
# 程序负责去重、生成超链接和提交，不在脚本里写 Google 表格。

def main(inputs, ctx):
    data = inputs.data
    values, saved = data["values"], data["aliases"]
    def normalize(value):
        return str(value or "").strip().replace(" ", "")
    def locate(row):
        names = [normalize(value) for value in row]
        result = {}
        for key, aliases in COLUMN_ALIASES.items():
            for alias in [*saved.get(key, []), *aliases]:
                wanted = normalize(alias)
                if wanted and wanted in names:
                    result[key] = names.index(wanted) + 1
                    break
        return result
    candidates = [HEADER_ROW] if HEADER_ROW else range(1, min(10, len(values)) + 1)
    for row in candidates:
        if 1 <= row <= len(values):
            columns = locate(values[row - 1])
            if len(columns) == 3:
                return {"header_row": row, "columns": columns, "placement": PLACEMENT}
    raise ValueError("找不到包含提交日期、提交人、成品链接的表头；请检查顶部列名。")
'''

TASK_READ = r'''# ===== 任务表读取：新增列名、表头移位，改这一段 =====
# ods = 本地任务登记表；google = Google 任务提交表（也用于定位回写列）。
# 0 时沿用现有任务表设置；要固定到第 3 行就改成 3。
HEADER_ROW = {"ods": 0, "google": 0}
ALIASES = {
    "ods": {
        "task_id": ["任务编号"],
        "task_type": ["任务类型"],
        "task_name": ["任务名称"],
        # "task_name": ["中文任务名"], "task_audio_text": ["外语台词"],
    },
    "google": {
        "requester": ["提交人员"], "chinese": ["中文正文"],
        "creator": ["制作人"], "completed_at": ["完成日期"],
        "review_status": ["审核状态"], "product_link": ["成品链接"],
        "task_date": ["任务日期"], "video_type": ["视频类型"],
    },
}
# 此处新增的是优先列名，未匹配时继续尝试「任务表格」现有设置。
# 本地表同一字段可以匹配多列，程序仍会取第一处非空内容。

import re

def main(inputs, ctx):
    data = inputs.data
    source = data["source"]
    settings, values = data["schema"], data["values"]
    def normalize(value):
        return re.sub(r"[\s:：_\-—/\\（）()【】\[\]]+", "", str(value or "")).casefold()
    def locate(row):
        normalized = [normalize(value) for value in row]
        result = {}
        for key, aliases in settings["aliases"].items():
            found = []
            for alias in [*ALIASES[source].get(key, []), *aliases]:
                wanted = normalize(alias)
                found.extend(i for i, name in enumerate(normalized, 1)
                             if wanted and name == wanted and i not in found)
            if found:
                result[key] = found if source == "ods" else found[0]
        return result
    fixed = HEADER_ROW[source] or settings["header_row"]
    candidates = [fixed] if fixed else range(1, min(len(values), settings["scan_rows"]) + 1)
    best = None
    for row in candidates:
        if 1 <= row <= len(values):
            columns = locate(values[row - 1])
            if best is None or len(columns) > len(best["columns"]):
                best = {"header_row": row, "columns": columns}
    if not best or (not fixed and not best["columns"]):
        raise ValueError("未识别到任务表头；请检查表头行号和字段别名。")
    return best
'''

TASK_WRITE = '''# ===== 任务表填写：只调整已经匹配好的字段值 =====
# 比如把旧表的 pending 写成新表的「待复核」：
# VALUE_MAPS = {"review_status": {"pending": "待复核"}}
VALUE_MAPS = {}

# 可改字段：creator 制作人、completed_at 完成日期、
# review_status 审核状态、video_type 视频类型、task_date 任务日期。
# 列名/表头改动在「任务表读取」处理。程序负责匹配任务、去重和保护链接。
# 不要增删目标行或格；这个函数只返回有变化的字段值。
def main(inputs, ctx):
    updates = []
    for cell in inputs.data["cells"]:
        mapped = VALUE_MAPS.get(cell["field"], {}).get(cell["value"], cell["value"])
        if mapped != cell["value"]:
            updates.append({"row": cell["row"], "field": cell["field"], "value": mapped})
    return {"updates": updates}
'''

TEMPLATES = {"review_write": REVIEW_WRITE, "task_read": TASK_READ, "task_write": TASK_WRITE}
_INPUT = {"id": "data", "name": "data", "title": "本地快照与计划", "type": "mapping", "required": True}
_OUTPUT = {"id": "result", "name": "result", "title": "规则输出", "type": "mapping", "required": True}
CURRENT_RULE = object()
ODS_HEADER_LIMIT = 300


def parameters(code):
    return {"code": code, "inputs": [_INPUT], "outputs": [_OUTPUT], "timeout": 8, "memory": 256}


def _file(kind):
    if kind not in TEMPLATES:
        raise ValueError("未知表格规则")
    return data_file(app_paths.DATA_ROOT / "PluginData" / "task_delivery" / ("lex_" + kind + ".json"))


def active_code(kind):
    try:
        obj = _file(kind).read_json()
    except FileNotFoundError:
        return None
    if (not isinstance(obj, dict) or obj.get("version") != 1 or obj.get("kind") != kind
            or not isinstance(obj.get("code"), str) or obj.get("approved") != signature(parameters(obj["code"]))):
        raise ValueError(LABELS[kind] + " LEX 文件未经批准或内容改变；请离线试跑再启用。")
    return obj["code"]


def save_rule(kind, code):
    params = parameters(code)
    validate_script(params)
    _file(kind).write_json({"version": 1, "kind": kind, "code": code, "approved": signature(params)})


def execute_rule(code, data, *, check=lambda: None):
    from model.node_workflow.lex_process import execute
    params = parameters(code)
    validate_script(params)
    context = SimpleNamespace(lex_trial=True, check_canceled=check, report=lambda *_: None)
    try:
        output = execute(params, {"data": data}, {}, context)
    except TimeoutError as error:
        raise ValueError("表格 LEX 超时；未应用本次规则输出。") from error
    if not isinstance(output, dict):
        raise ValueError("LEX main 必须返回字典。")
    return output


def _header(out, values):
    row = out.get("header_row")
    if type(row) is not int or not 1 <= row <= len(values) or not values[row - 1]:
        raise ValueError("LEX 返回的表头行不存在或为空。")
    return row


def review_layout(code, values, config):
    keys = ("date", "submitter", "link")
    aliases = {
        field: [str(config.get("review_sheet_" + field + "_column") or "")]
        for field in keys
    }
    known = values[:ODS_HEADER_LIMIT]
    out = execute_rule(code, {"values": known, "aliases": aliases})
    row = _header(out, known)
    columns = out.get("columns")
    place = out.get("placement")
    if (not isinstance(columns, dict) or set(columns) != set(keys)
            or any(type(i) is not int or not 1 <= i <= len(values[row - 1]) for i in columns.values())
            or len(set(columns.values())) != 3 or place not in ("top", "bottom")):
        raise ValueError("审核填写规则须指定三个不同的有效列和 top / bottom 插入位置。")
    return row, columns, place


def task_layout(code, values, schema, source, *, check=lambda: None):
    from model.TaskTableSchema import SUBMISSION_REQUIRED_FIELDS
    settings = schema if source == "ods" else schema["submission_sheet"]
    out = execute_rule(code, {"source": source, "values": values, "schema": {
        "header_row": settings["header_row"], "scan_rows": settings["header_scan_rows"],
        "aliases": {key: spec["aliases"] for key, spec in settings["fields"].items()},
    }}, check=check)
    row = _header(out, values)
    columns = out.get("columns")
    if not isinstance(columns, dict) or set(columns) - set(settings["fields"]):
        raise ValueError("任务读取规则返回了未知字段。")
    for index in columns.values():
        indices = index if source == "ods" else [index]
        if (not isinstance(indices, list) or not indices or any(
                type(i) is not int or not 1 <= i <= len(values[row - 1])
                for i in indices) or len(set(indices)) != len(indices)):
            raise ValueError("任务读取规则返回了无效或重复的列号。")
    if source == "google" and (set(SUBMISSION_REQUIRED_FIELDS) - set(columns)
                               or len(set(columns.values())) != len(columns)):
        raise ValueError("Google 任务表缺少必填列，或多个字段指向同一列；未继续填写。")
    return row, columns


EDITABLE_FIELDS = {"creator", "completed_at", "review_status", "video_type", "task_date"}


def adjust_task_updates(code, updates, matched, sheet_name, column_map):
    from model.GoogleSheetsHelper import sheet_range
    from model.TaskSubmissionHelper import column_letter
    names = {
        column_letter(column): field for field, column in column_map.items() if field in EDITABLE_FIELDS
    }
    prefix = sheet_range(sheet_name) + "!"
    slots = {}
    for update in updates:
        range_name = update.get("range", "")
        cell = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", range_name[len(prefix):]) if range_name.startswith(prefix) else None
        if cell and cell[1] in names:
            row, field = int(cell[2]), names[cell[1]]
            if (row, field) in slots:
                raise ValueError("任务填写计划有重复单元格，未运行 LEX。")
            slots[row, field] = update
    out = execute_rule(code, {"cells": [
        {"row": row, "field": field, "value": update["values"][0][0]}
        for (row, field), update in slots.items()
    ]})
    changes = out.get("updates")
    if not isinstance(changes, list) or len(changes) > len(slots):
        raise ValueError("任务填写规则应只返回修改已有计划字段的 updates 列表。")
    approved = {}
    for change in changes:
        if (not isinstance(change, dict) or set(change) != {"row", "field", "value"}
                or type(change["row"]) is not int or not isinstance(change["field"], str)
                or not isinstance(change["value"], str) or len(change["value"]) > 50000
                or change["value"].lstrip().startswith("=")):
            raise ValueError("任务填写规则返回了不允许的值（例如新公式），未写入表格。")
        key = (change["row"], change["field"])
        if key not in slots or key in approved or (not change["value"].strip() and slots[key]["values"][0][0]):
            raise ValueError("任务填写规则不能新增目标格、重复修改或清空已有计划值。")
        approved[key] = change["value"]
    for key, value in approved.items():
        slots[key]["values"] = [[value]]
    for row in matched:
        for field in EDITABLE_FIELDS:
            if (row["row"], field) in approved:
                row["planned_after"][field] = approved[row["row"], field]
