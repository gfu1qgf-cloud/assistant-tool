"""Run actual read or write planners against a detached in-memory worksheet."""
from copy import deepcopy
import io
import re

from model.TableRuleLex import TASK_READ, active_code, adjust_task_updates

MAX_ROWS = 5000
MAX_COLUMNS = 256
SAMPLE_TASK = {"name": "示例人员DEMO-1205-1-测试视频.mp4", "id": "lex_demo_video",
               "review_routed": True, "remote_prefix": "review"}
TASK_SETTINGS = {"task_submission_creator": "示例制作人", "task_submission_creator_marker": "DEMO",
                 "task_submission_status_text": "pending", "review_folder_name": "review"}
GOOGLE_SAMPLE = [
    ["提交人员", "中文正文", "制作人", "完成日期", "审核状态", "成品链接", "任务日期", "视频类型"],
    ["示例人员", "测试视频", "", "", "", "", "1205", ""],
]
ODS_SAMPLE = [["任务编号", "任务类型", "任务名称"], ["1", "短视频", "测试视频"]]
REVIEW_SAMPLE = [["提交日期", "提交人员", "成品链接"], ["2026-12-01", "旧记录", "旧记录"]]
TEST_SHEET = "本地测试表"


def ods_bytes(values, name):
    """Create an in-memory text-only ODS for the same reader used by the app."""
    from odf.opendocument import OpenDocumentSpreadsheet
    from odf.table import Table, TableCell, TableRow
    from odf.text import P
    doc = OpenDocumentSpreadsheet()
    table = Table(name=name)
    doc.spreadsheet.addElement(table)
    for values_row in values:
        row = TableRow()
        for raw in values_row:
            cell = TableCell(valuetype="string")
            if raw not in ("", None):
                cell.addElement(P(text=str(raw)))
            row.addElement(cell)
        table.addElement(row)
    buffer = io.BytesIO()
    doc.write(buffer)
    return buffer.getvalue()


def sample_for(kind, source="google"):
    if kind in ("review_read", "review_write"):
        from model.ReviewSheetLex import SAMPLE
        return [REVIEW_SAMPLE[0][:2] + SAMPLE[0]] + [
            ["2026-12-01", "示例人员"] + row for row in SAMPLE[1:]
        ]
    return deepcopy(ODS_SAMPLE if source == "ods" else GOOGLE_SAMPLE)


def record_sample(kind):
    if kind == "review_write":
        return {"settings": {"review_sheet_submitter": "示例审核提交人"}, "records": [SAMPLE_TASK]}
    if kind == "task_write":
        return {"settings": TASK_SETTINGS, "records": [SAMPLE_TASK]}
    return {}


def validate_grid(values):
    if (not isinstance(values, list) or len(values) > MAX_ROWS or any(
            not isinstance(row, list) or len(row) > MAX_COLUMNS for row in values)):
        raise ValueError(f"本地测试表最多 {MAX_ROWS} 行、{MAX_COLUMNS} 列。")


def _put(values, row, column, value, changed):
    if not 1 <= row <= MAX_ROWS or not 1 <= column <= MAX_COLUMNS:
        raise ValueError("试写超出本地测试表的大小限制。")
    while len(values) < row:
        values.append([])
    cells = values[row - 1]
    if len(cells) < column:
        cells.extend([""] * (column - len(cells)))
    if cells[column - 1] != value:
        changed.append((row - 1, column - 1))
        cells[column - 1] = value


def apply_plan(values, *, writes, insert_at=0, insert_count=0):
    result, changed = deepcopy(values), []
    if insert_count:
        if len(result) + insert_count > MAX_ROWS:
            raise ValueError("插入后超出本地测试表行数限制。")
        result[insert_at - 1:insert_at - 1] = [[] for _ in range(insert_count)]
    for row, column, value in writes:
        _put(result, row, column, value, changed)
    return result, changed


def _write_cells(updates):
    from model.GoogleSheetsHelper import sheet_range
    prefix = sheet_range(TEST_SHEET) + "!"
    for update in updates:
        target = update["range"]
        match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", target[len(prefix):]) if target.startswith(prefix) else None
        if not match or len(update["values"]) != 1 or len(update["values"][0]) != 1:
            raise ValueError("试跑只允许写到本地测试表的单个计划单元格。")
        column = 0
        for char in match[1]:
            column = column * 26 + ord(char) - 64
        yield int(match[2]), column, update["values"][0][0]


def run_trial(kind, code, values, *, source="google", request=None, area="A:X"):
    validate_grid(values)
    if kind == "review_read":
        from model.ReviewSheetLex import checked_range, statuses_from_values
        end = 0
        for digit in checked_range(area)[2:]:
            end = end * 26 + ord(digit) - 64
        statuses = statuses_from_values([row[:end] for row in values], code, trial=True)
        return {"rows": values, "changed": [], "count": len(statuses), "details": [
            {"key": key, **row} for key, row in list(statuses.items())[:40]]}
    if kind == "task_read":
        from model.TaskSubmissionHelper import parse_task_submission_values
        from model.TaskTableSchema import load_task_table_schema
        schema = load_task_table_schema(migrate_legacy=False)
        if source == "ods":
            from model.OdsHelper import ReadTaskOds2
            from model.TaskTableSchema import FIELD_ORDER
            schema.update(sheet_name=TEST_SHEET, sheet_index=0)
            tasks, report = ReadTaskOds2(None, schema, True, layout_rule=code,
                                       source_bytes=ods_bytes(values, TEST_SHEET))
            details = [{"行": task.source_row, **{field: getattr(task, field, "") for field in FIELD_ORDER}}
                       for task in tasks[:40]]
            return {"rows": values, "changed": [], "count": len(tasks),
                    "details": {"表头行": report["header_row"], "匹配到的列": report["matched_headers"], "映射预览": details}}
        row, parsed, columns = parse_task_submission_values(values, schema, layout_rule=code)
        return {"rows": values, "changed": [], "count": len(parsed),
                "details": {"表头行": row, "字段列": columns, "映射预览": parsed[:40]}}
    if kind not in {"review_write", "task_write"}:
        raise ValueError("未知试跑规则。")
    if (not isinstance(request, dict) or not isinstance(request.get("settings"), dict)
            or not isinstance(request.get("records"), list) or len(request["records"]) > 1000
            or not all(isinstance(r, dict) for r in request["records"])):
        raise ValueError("模拟提交数据需要 settings 字典与 records 列表，最多 1000 条。")
    config, records = request["settings"], request["records"]
    if kind == "review_write":
        from model.GoogleSheetsHelper import prepare_review_write
        rows, _submitted, start, insert_count, insert_at = prepare_review_write(
            config, records, values, code=code, history_items={})
        result, changed = apply_plan(values, insert_at=insert_at, insert_count=insert_count, writes=(
            (i, j, value) for i, row in enumerate(rows, start) for j, value in enumerate(row, 1)
        ))
        return {"rows": result, "changed": changed, "count": len(rows),
                  "insert_at": insert_at, "insert_count": insert_count,
                "details": {"起写行": start, "插入行数": insert_count}}
    from model.TaskSubmissionHelper import build_task_sheet_updates, parse_task_submission_values
    from model.TaskTableSchema import load_task_table_schema
    schema = load_task_table_schema(migrate_legacy=False)
    read_code = active_code("task_read") or TASK_READ
    header, rows, columns = parse_task_submission_values(
        values, schema, include_incomplete=True, layout_rule=read_code)
    failures = []
    updates, matched = build_task_sheet_updates(
        config, records, rows, TEST_SHEET, columns, failed_files=failures, first_data_row=header + 1)
    adjust_task_updates(code, updates, matched, TEST_SHEET, columns)
    result, changed = apply_plan(values, writes=_write_cells(updates))
    return {"rows": result, "changed": changed, "count": len(matched), "details": {
        "匹配行": [row["row"] for row in matched], "未填写": failures[:40],
    }}
