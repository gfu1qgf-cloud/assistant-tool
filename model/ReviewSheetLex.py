"""Table-specific review rules, separate from approvals, storage and Sheets I/O."""
import re
from types import SimpleNamespace

import app_paths
from model.AppDataStorage import data_file
from model.ReviewSubmissionHistory import canonical_review_link
from model.node_workflow.code_node import signature, validate_script

DEFAULT_RANGE = "A:X"
DEFAULT_CODE = '''# ===== 换表时，一般只改这一段 =====
# 表头在第几行（从 1 开始）。0 = 自动寻找，默认只找前 10 行。
HEADER_ROW = 0
HEADER_SCAN_ROWS = 10

# 每项格式：(可以接受的列名, 同名列取第几个)。顺序换了不用改。
# 例如「审核结果1」改成「复核结果」：把新名字追加到 result1 那一行。
# 可选列不用了，可把列名写成空元组 ()；只是挪到 X 列以外时，改界面上的「读取列范围」。
COLUMNS = {
    "link": (("成品-视频链接", "成品视频链接", "视频链接", "成品链接"), 1),
    "result1": (("审核结果1",), 1),
    "result2": (("审核结果2",), 1),
    "note1": (("文字建议",), 1),      # 第 1 个同名列
    "note2": (("文字建议",), 2),      # 第 2 个同名列
    "severity1": (("严重程度",), 1),
    "severity2": (("严重程度",), 2),
    "rework_link": (("返修链接",), 1),
    "rework_result1": (("返修审核结果1",), 1),
    "rework_result2": (("返修审核结果2",), 1),
    "rework_note1": (("文字建议",), 3),
    "rework_note2": (("文字建议",), 4),
}

# 找不到链接列的别名时，是否用「含成品/视频和链接」的旧规则尝试识别。
ALLOW_LINK_HEADER_FALLBACK = True

# 要参与判定的列。只需要一人审核，就只保留 result1；
# 要加第三人，在 COLUMNS 新增 result3，再把它加入这里。
INITIAL_RESULTS = ("result1", "result2")
REWORK_RESULTS = ("rework_result1", "rework_result2")
INITIAL_NOTES = ("note1", "note2")
INITIAL_SEVERITIES = ("severity1", "severity2")
REWORK_NOTES = ("rework_note1", "rework_note2")

# 表格下拉词改了，在这里加新词。拒绝优先于通过，其他值/空白算待审。
PASS_WORDS = ("可以使用",)
CHANGES_WORDS = ("需要修改",)
# True 延续旧表的「包含关键词」规则。新表用固定下拉选项时，可改 False
# 做完整匹配，避免例如「暂不可以使用」被误认成「可以使用」。
MATCH_STATUS_SUBSTRING = True

# ===== 下方通常不用改 =====
# 输入 inputs.values：从 A1 开始读取的二维数组。
# 输出 rows：link、status、phase、rework_link、note、severity、sheet_row。
# status 只能是 passed / needs_changes / pending；sheet_row 是实际表格行号。

def normalize_header(text):
    return str(text or "").strip().replace(" ", "")


def detect_review_columns(headers):
    """把列名和同名列序号转换成实际列下标。"""
    normalized = [normalize_header(value) for value in headers]

    def locate(aliases, occurrence):
        if type(occurrence) is not int or occurrence < 1:
            raise TypeError("同名列序号必须是从 1 开始的整数。")
        for alias in aliases:
            wanted = normalize_header(alias)
            if not wanted:
                continue
            matches = [i for i, name in enumerate(normalized) if name == wanted]
            if len(matches) >= occurrence:
                return matches[occurrence - 1]
        return None

    columns = {key: locate(*rule) for key, rule in COLUMNS.items()}
    if columns.get("link") is None and ALLOW_LINK_HEADER_FALLBACK:
        columns["link"] = next(
            (
                index
                for index, value in enumerate(normalized)
                if "链接" in value and ("成品" in value or "视频" in value)
                and "返修" not in value
            ),
            None,
        )
    if columns.get("link") is None:
        raise ValueError("审核表中没有找到成品视频链接列")
    if not any(columns.get(name) is not None for name in INITIAL_RESULTS):
        raise ValueError("审核表中没有找到审核结果列")
    return columns


def _cell(row, index):
    if index is None or index < 0 or index >= len(row):
        return ""
    return str(row[index] or "").strip()


def _combine(row, columns, names):
    result = []
    for name in names:
        value = _cell(row, columns.get(name))
        if value and value not in result:
            result.append(value)
    return "；".join(result)


def _review_state(results):
    def matches(value, words):
        return any((word in value if MATCH_STATUS_SUBSTRING else word == value) for word in words if word)

    values = [str(value or "").strip() for value in results]
    nonempty = [value for value in values if value]
    if any(matches(value, CHANGES_WORDS) for value in nonempty):
        return "needs_changes"
    # 只要找到的审核列还有空白或未通过，就保持待审。
    if values and all(value and matches(value, PASS_WORDS) for value in values):
        return "passed"
    return "pending"


def review_status_from_row(row, columns, sheet_row=0):
    rework_link = _cell(row, columns.get("rework_link"))
    rework_results = [
        _cell(row, columns.get(name))
        for name in REWORK_RESULTS
        if columns.get(name) is not None
    ]
    # 返修已经开始时，以返修列为准，不拿初审结果替代。
    use_rework = bool(rework_link or any(rework_results))
    if use_rework:
        return {
            "status": _review_state(rework_results),
            "phase": "返修",
            "rework_link": rework_link,
            "note": _combine(row, columns, REWORK_NOTES),
            "severity": "",
            "sheet_row": sheet_row,
        }
    initial_results = [
        _cell(row, columns.get(name))
        for name in INITIAL_RESULTS
        if columns.get(name) is not None
    ]
    return {
        "status": _review_state(initial_results),
        "phase": "初审",
        "rework_link": "",
        "note": _combine(row, columns, INITIAL_NOTES),
        "severity": _combine(row, columns, INITIAL_SEVERITIES),
        "sheet_row": sheet_row,
    }


def main(inputs, ctx):
    """返回审核行；链接归一化、覆盖顺序和统计由主程序负责。"""
    values = inputs.values
    header_index = None
    if HEADER_ROW:
        if type(HEADER_ROW) is not int or not 1 <= HEADER_ROW <= len(values):
            raise ValueError("指定的表头行超出读取范围。")
        header_index = HEADER_ROW - 1
        columns = detect_review_columns(values[header_index])
    else:
        if type(HEADER_SCAN_ROWS) is not int or HEADER_SCAN_ROWS < 1:
            raise ValueError("表头搜索行数必须是正整数。")
        for index, row in enumerate(values[:HEADER_SCAN_ROWS]):
            try:
                columns = detect_review_columns(row)
            except ValueError:
                continue
            header_index = index
            break
        if header_index is None:
            raise ValueError(f"审核表前 {HEADER_SCAN_ROWS} 行中没有找到可识别的表头")
    rows = []
    for offset, row in enumerate(values[header_index + 1:], start=header_index + 2):
        link = _cell(row, columns["link"])
        if link:
            rows.append({"link": link, **review_status_from_row(row, columns, offset)})
    return {"rows": rows}
'''
SAMPLE = [
    ["成品-视频链接", "审核结果1", "审核结果2", "返修链接", "返修审核结果1", "返修审核结果2"],
    ["https://drive.google.com/file/d/example_pass/view", "可以使用", "可以使用"],
    ["https://drive.google.com/file/d/example_pending/view", "可以使用", ""],
    ["https://drive.google.com/file/d/example_rework/view", "可以使用", "可以使用", "示例返修", "需要修改"],
]
_INPUT = {"id": "values", "name": "values", "title": "审核表原始行", "type": "list", "required": True}
_OUTPUT = {"id": "rows", "name": "rows", "title": "审核记录", "type": "list", "required": True}


def checked_range(value):
    value = str(value).strip().upper()
    if not re.fullmatch(r"A:[A-Z]{1,2}", value):
        raise ValueError("读取列范围须从 A 列开始，例如 A:X 或 A:AZ。")
    return value


def parameters(code):
    params = {"code": code, "inputs": [_INPUT], "outputs": [_OUTPUT], "timeout": 8, "memory": 256}
    validate_script(params)
    return params


def rule_file(path=None):
    return data_file(path if path is not None else
                     app_paths.DATA_ROOT / "PluginData" / "task_delivery" / "ReviewSheetLex.json")


def load_rule(path=None):
    file = rule_file(path)
    try:
        rule = file.read_json()
    except FileNotFoundError:
        return DEFAULT_CODE, DEFAULT_RANGE
    if not isinstance(rule, dict) or rule.get("version") != 1:
        raise ValueError("审核表 LEX 规则版本无效；未覆盖现有审核结果。")
    code, area = rule.get("code"), checked_range(rule.get("range"))
    if f"{area}:{signature(parameters(code))}" != rule.get("approved"):
        raise ValueError("审核表 LEX 未经批准或文件已改动，请在编辑器试跑并重新启用。")
    return code, area


def save_rule(code, area, path=None):
    params = parameters(code)
    area = checked_range(area)
    rule_file(path).write_json({
        "version": 1, "code": code, "range": area, "approved": f"{area}:{signature(params)}",
    })


# Only the immutable, application-provided rule executes in-process. A user
# edit runs via the existing bounded LEX worker with no host capabilities.
_default = {}
exec(compile(DEFAULT_CODE, "<内置审核表LEX>", "exec"), _default)
detect_review_columns = _default["detect_review_columns"]
review_status_from_row = _default["review_status_from_row"]
_FIELDS = {"link", "status", "phase", "rework_link", "note", "severity", "sheet_row"}


def statuses_from_values(values, code=None, check=lambda: None, *, trial=False):
    values = values or []
    check()
    if not isinstance(values, list) or any(not isinstance(row, list) for row in values):
        raise ValueError("审核表快照须为二维行数组。")
    if (code is None or code == DEFAULT_CODE) and not trial:
        output = _default["main"](SimpleNamespace(values=values), SimpleNamespace())
    else:
        from model.node_workflow.lex_process import execute
        scope = SimpleNamespace(lex_trial=True, check_canceled=check, report=lambda *_: None)
        try:
            output = execute(parameters(code if code is not None else DEFAULT_CODE), {"values": values}, {}, scope)
        except TimeoutError as error:
            raise ValueError("审核表 LEX 超时；保留上次审核结果。") from error
    check()
    if not isinstance(output, dict) or set(output) != {"rows"} or not isinstance(output["rows"], list):
        raise ValueError("审核表 LEX 必须返回 {\"rows\": [...]}。")
    rows = output["rows"]
    if len(rows) > len(values):
        raise ValueError("审核表 LEX 的输出条数多于实际表格行数。")
    positions = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != _FIELDS
                or any(not isinstance(row[k], str) for k in _FIELDS - {"sheet_row"})
                or not row["link"].strip() or row["status"] not in {"passed", "needs_changes", "pending"}
                or type(row["sheet_row"]) is not int or not 1 <= row["sheet_row"] <= len(values)
                or row["sheet_row"] in positions):
            raise ValueError("审核表 LEX 返回了无效字段、状态或重复行号，未更新审核结果。")
        positions.add(row["sheet_row"])
    result = {}
    for row in sorted(rows, key=lambda row: row["sheet_row"]):
        key = canonical_review_link(row["link"])
        if key:
            result.setdefault(key, {k: v for k, v in row.items() if k != "link"})
    return result
