import io
import re
import time
import unicodedata
from zipfile import ZipFile

from odf.opendocument import load
from odf.table import Table, TableRow, TableCell
from odf.text import A, P

from model.TaskTableSchema import (
    FIELD_ORDER,
    TaskTableSchemaError,
    field_label,
    load_task_table_schema,
    normalize_header,
    normalize_task_table_schema,
    render_field_default,
)
from model.TableRuleLex import CURRENT_RULE, ODS_HEADER_LIMIT, active_code, task_layout


MAX_TABLE_COLUMNS = 512
MAX_TASK_ODS_BYTES = 32 * 1024 * 1024
MAX_TASK_ODS_EXPANDED_BYTES = 128 * 1024 * 1024


def _load_task_document(doc_path, source_bytes=None):
    """Apply the header editor's size limits to the actual task import too.

    Validate and parse one immutable snapshot, so replacement of the path
    cannot substitute an unchecked ZIP between validation and parsing.
    odfpy uses defusedxml; these limits additionally bound ZIP expansion.
    """
    if source_bytes is None:
        with open(doc_path, 'rb') as source:
            source_bytes = source.read(MAX_TASK_ODS_BYTES + 1)
    if len(source_bytes) > MAX_TASK_ODS_BYTES:
        raise TaskTableSchemaError('表格超过32MiB，请使用较小的任务表。')
    snapshot = io.BytesIO(source_bytes)
    with ZipFile(snapshot) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_TASK_ODS_EXPANDED_BYTES:
            raise TaskTableSchemaError('表格解压内容超过128MiB，未继续解析。')
    snapshot.seek(0)
    return load(snapshot)


def cell_text_values(cell, include_hrefs=False):
    """Read visible text plus optional hyperlink targets from an ODS cell."""
    values = []
    for paragraph in cell.getElementsByType(P):
        visible_text = str(paragraph).strip()
        if visible_text and visible_text not in values:
            values.append(visible_text)
        if include_hrefs:
            for link in paragraph.getElementsByType(A):
                href = str(link.getAttribute("href") or "").strip()
                if href and href not in values:
                    values.append(href)
    return values


def _repeat_count(cell, attribute, maximum):
    raw = cell.getAttribute(attribute)
    try:
        value = int(raw) if raw else 1
    except (TypeError, ValueError):
        value = 1
    return min(maximum, max(1, value))


def _row_records(row, max_columns=MAX_TABLE_COLUMNS, *, link_columns=()):
    records = []
    for cell in row.getElementsByType(TableCell):
        start = len(records)
        if start >= max_columns:
            break
        repeat = _repeat_count(cell, "numbercolumnsrepeated", max_columns - start)
        visible = "\n".join(cell_text_values(cell)).strip()
        with_links = ("\n".join(cell_text_values(cell, include_hrefs=True)).strip()
                      if any(start <= column < start + repeat for column in link_columns) else visible)
        records.extend([(visible, with_links)] * repeat)
    return records


def _copy_text(row, columns):
    from odf import teletype

    fields = ('task_name', 'task_audio_text')
    needed = {column for field in fields for column in columns[field]}
    values = {}
    index = 0
    for cell in row.getElementsByType(TableCell):
        if not needed or index > max(needed):
            break
        repeat = _repeat_count(cell, 'numbercolumnsrepeated', MAX_TABLE_COLUMNS - index)
        positions = [column for column in needed if index <= column < index + repeat]
        if positions:
            value = "\n".join(teletype.extractText(p) for p in cell.getElementsByType(P))
            if value.strip():
                values.update(dict.fromkeys(positions, value))
            needed.difference_update(positions)
        index += repeat
    return {field: next(values[column] for column in columns[field] if column in values)
            for field in fields if any(column in values for column in columns[field])}


def _trim_headers(records):
    headers = [visible.strip() for visible, _with_links in records]
    while headers and not headers[-1]:
        headers.pop()
    return headers


def _select_sheet(doc, schema):
    sheets = doc.getElementsByType(Table)
    if not sheets:
        raise TaskTableSchemaError("任务表格中没有工作表")
    wanted_name = str(schema.get("sheet_name", "") or "").strip()
    if wanted_name:
        wanted_key = normalize_header(wanted_name)
        for sheet in sheets:
            actual_name = str(sheet.getAttribute("name") or "")
            if normalize_header(actual_name) == wanted_key:
                return sheet, actual_name
        available = "、".join(str(sheet.getAttribute("name") or "") for sheet in sheets[:10])
        raise TaskTableSchemaError(
            "找不到工作表“{}”。现有工作表：{}".format(wanted_name, available or "无名称")
        )
    index = int(schema.get("sheet_index", 0))
    if index >= len(sheets):
        raise TaskTableSchemaError(
            "工作表序号 {} 超出范围，文件中只有 {} 张工作表".format(index, len(sheets))
        )
    sheet = sheets[index]
    return sheet, str(sheet.getAttribute("name") or "工作表{}".format(index + 1))


def _header_match_score(headers, schema):
    header_keys = {normalize_header(header) for header in headers if header}
    score = 0
    for spec in schema["fields"].values():
        if any(normalize_header(alias) in header_keys for alias in spec["aliases"]):
            score += 1
    return score


def _find_header(rows, schema):
    configured = int(schema.get("header_row", 0))
    if configured:
        if configured > len(rows):
            raise TaskTableSchemaError(
                "指定的表头行 {} 超出表格范围（共 {} 行）".format(configured, len(rows))
            )
        headers = _trim_headers(_row_records(rows[configured - 1]))
        if not headers:
            raise TaskTableSchemaError("指定的第 {} 行没有表头内容".format(configured))
        return configured - 1, headers, _header_match_score(headers, schema)

    best = None
    scan_count = min(len(rows), int(schema.get("header_scan_rows", 20)))
    for index in range(scan_count):
        headers = _trim_headers(_row_records(rows[index]))
        score = _header_match_score(headers, schema)
        if best is None or score > best[2]:
            best = (index, headers, score)
    if best is None or best[2] < 2:
        raise TaskTableSchemaError(
            "前 {} 行中没有识别到任务表头；请打开“程序设置 → 任务表格”设置表头行和字段别名。".format(
                scan_count
            )
        )
    return best


def _field_columns(headers, schema):
    normalized_headers = [normalize_header(header) for header in headers]
    result = {}
    matched_headers = {}
    for field_name in FIELD_ORDER:
        columns = []
        names = []
        for alias in schema["fields"][field_name]["aliases"]:
            alias_key = normalize_header(alias)
            for index, header_key in enumerate(normalized_headers):
                if alias_key and header_key == alias_key and index not in columns:
                    columns.append(index)
                    names.append(headers[index])
        result[field_name] = columns
        matched_headers[field_name] = names
    return result, matched_headers


def normalize_review_required(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    text = unicodedata.normalize(
        "NFKC",
        str(value if value is not None else ""),
    ).strip().casefold()
    compact = re.sub(r"[\s_\-—/\\（）()【】\[\]]+", "", text)
    if compact in {
        "是", "需要", "需要审核", "要审核", "审核", "强制审核",
        "yes", "y", "true", "1", "on",
    }:
        return True
    if compact in {
        "否", "不需要", "不需要审核", "无需", "无需审核", "跳过审核",
        "no", "n", "false", "0", "off",
    }:
        return False
    return None


def normalize_subcategory_path(value):
    """Return a safe, relative slash-separated Google Drive folder path."""
    text = unicodedata.normalize(
        "NFKC",
        str(value if value is not None else ""),
    ).strip()
    result = []
    for raw_part in re.split(r"[\\/]+", text):
        part = raw_part.strip()
        if part in {"", ".", ".."}:
            continue
        part = re.sub(r'[\x00-\x1f<>:"|?*]', "_", part).strip().rstrip(". ")
        if part and part not in {".", ".."}:
            result.append(part[:100])
    return "/".join(result)


class TaskData:
    def __init__(self, task_info: dict):
        def value(canonical_name):
            return task_info.get(canonical_name)

        self.admin = self.safe_filename(value("admin"))
        self.creator = str(value("creator") or "").strip()
        full_task_name = str(value("task_name") or "").strip()
        self.task_name = self.safe_filename(full_task_name.replace("\n", "_"))[:100]
        self._full_task_name = full_task_name
        self.task_id = self.safe_filename(value("task_id"))
        self.task_type = self.safe_filename(value("task_type"))
        self.submission_task_type = str(
            value("submission_task_type") or ""
        ).strip()
        self.defaulted_fields = set(task_info.get("_defaulted_fields", ()))
        self.task_type_from_table = bool(self.task_type) and (
            "task_type" not in self.defaulted_fields
        )
        self.submission_task_type_from_table = bool(
            self.submission_task_type
        ) and ("submission_task_type" not in self.defaulted_fields)
        self.task_date = str(value("task_date") or "").strip()
        self.task_reference_link = str(
            value("task_reference_link") or ""
        ).strip()
        self.task_audio_text = str(value("task_audio_text") or "").strip()
        self.task_audio_type = str(value("task_audio_type") or "").strip()
        self.task_audio_voice_id = str(value("task_audio_voice_id") or "").strip()
        self.task_requirements = str(value("task_requirements") or "").strip()
        self.task_notes = str(value("task_notes") or "").strip()
        self.task_video_prompt = str(value("task_video_prompt") or "").strip()
        # Preserve the customer's wording; this is data, not a new business
        # rule that decides whether to run Resolve or changes upload routing.
        self.task_resolve_requirement = str(value("task_resolve_requirement") or "").strip()
        self.review_required_text = str(value("review_required") or "").strip()
        self.review_required = normalize_review_required(self.review_required_text)
        self.subcategory_text = str(value("subcategory") or "").strip()
        self.subcategory = normalize_subcategory_path(self.subcategory_text)
        # Independent of the routing and submission types; older task tables
        # simply leave both optional statistics fields empty.
        self.daily_stat_sheet = str(value("daily_stat_sheet") or "").strip()
        self.daily_stat_category = str(value("daily_stat_category") or "").strip()
        self.source_row = task_info.get("_source_row")
        self.raw = dict(task_info.get("_raw", {}))

    @staticmethod
    def safe_filename(name: str, replacement: str = "_") -> str:
        return re.sub(r'[\\/:*?"<>|]', replacement, str(name or "")).strip()

def ReadTaskOds2(doc_path, schema=None, return_report=False, *, source_bytes=None, cancelled=None,
                 preserve_copy_text=False, layout_rule=CURRENT_RULE):
    effective_schema = (
        load_task_table_schema() if schema is None else normalize_task_table_schema(schema)
    )
    if cancelled is not None and cancelled():
        raise InterruptedError('任务读取已取消')
    doc = _load_task_document(doc_path, source_bytes)
    sheet, sheet_name = _select_sheet(doc, effective_schema)
    rows = sheet.getElementsByType(TableRow)
    code = active_code("task_read") if layout_rule is CURRENT_RULE else layout_rule
    if code is None:
        header_index, headers, header_score = _find_header(rows, effective_schema)
        columns, matched_headers = _field_columns(headers, effective_schema)
    else:
        def check():
            if cancelled is not None and cancelled():
                raise InterruptedError("任务读取已取消")
        preview = []
        for row in rows[:max(ODS_HEADER_LIMIT, effective_schema["header_row"])]:
            check()
            preview.append(_trim_headers(_row_records(row)))
        header_row, mapping = task_layout(code, preview, effective_schema, "ods", check=check)
        header_index, headers, header_score = header_row - 1, preview[header_row - 1], len(mapping)
        columns = {key: [index - 1 for index in mapping.get(key, [])] for key in FIELD_ORDER}
        matched_headers = {key: [headers[i] for i in indices] for key, indices in columns.items()}

    tasks = []
    copy_text = {}
    invalid_required_rows = []
    defaulted_counts = {field_name: 0 for field_name in FIELD_ORDER}
    for physical_index in range(header_index + 1, len(rows)):
        if cancelled is not None and cancelled():
            raise InterruptedError('任务读取已取消')
        if (physical_index - header_index) % 50 == 0:
            time.sleep(0)
        records = _row_records(rows[physical_index], len(headers), link_columns=columns["task_reference_link"])
        if len(records) < len(headers):
            records.extend([("", "")] * (len(headers) - len(records)))
        raw = {
            headers[index]: records[index][0]
            for index in range(len(headers))
            if headers[index]
        }
        mapped = {}
        has_source_value = False
        for field_name in FIELD_ORDER:
            use_links = field_name == "task_reference_link"
            field_value = ""
            for column in columns[field_name]:
                visible, with_links = records[column]
                candidate = with_links if use_links else visible
                candidate = str(candidate or "").strip()
                if candidate:
                    field_value = candidate
                    # Descriptive columns must not turn a note-only row into
                    # a new task via default IDs/types (and inflate counts).
                    if field_name not in {'task_requirements', 'task_notes',
                                          'task_video_prompt', 'task_resolve_requirement'}:
                        has_source_value = True
                    break
            mapped[field_name] = field_value

        if not has_source_value:
            continue

        # Backward compatibility: an older registration sheet may have only
        # the submission type column.  It can still serve as the routing type
        # when no dedicated routing-type column exists.  When both columns are
        # present, they remain completely independent.
        if (
            not mapped["task_type"]
            and not columns["task_type"]
            and mapped["submission_task_type"]
        ):
            mapped["task_type"] = mapped["submission_task_type"]

        sheet_row_number = physical_index + 1
        data_row_number = physical_index - header_index
        defaulted_fields = set()
        for field_name in FIELD_ORDER:
            if mapped[field_name]:
                continue
            default_value = render_field_default(
                effective_schema["fields"][field_name]["default"],
                mapped,
                sheet_row_number,
                data_row_number,
            )
            if default_value:
                mapped[field_name] = default_value
                defaulted_counts[field_name] += 1
                defaulted_fields.add(field_name)
        missing_required = [
            field_label(effective_schema, field_name)
            for field_name in ("task_id", "task_type")
            if not mapped[field_name]
        ]
        if missing_required:
            invalid_required_rows.append(
                "第{}行缺少{}".format(sheet_row_number, "、".join(missing_required))
            )
            continue
        mapped["_source_row"] = sheet_row_number
        mapped["_raw"] = raw
        mapped["_defaulted_fields"] = defaulted_fields
        task = TaskData(mapped)
        tasks.append(task)
        if preserve_copy_text:
            copy_text[sheet_row_number] = _copy_text(rows[physical_index], columns)

    if invalid_required_rows:
        raise TaskTableSchemaError(
            "；".join(invalid_required_rows[:10])
            + ("；还有更多行" if len(invalid_required_rows) > 10 else "")
            + "。请在“程序设置 → 任务表格”中设置对应表头或默认值。"
        )

    report = {
        "sheet_name": sheet_name,
        "header_row": header_index + 1,
        "header_score": header_score,
        "headers": headers,
        "extra_headers": [header for header in headers if header
                          and header not in {name for names in matched_headers.values() for name in names}],
        "matched_headers": matched_headers,
        "unmatched_fields": [
            field_name for field_name in FIELD_ORDER if not matched_headers[field_name]
        ],
        "defaulted_counts": defaulted_counts,
        "labels": dict(effective_schema.get("labels", {})),
        "task_count": len(tasks),
    }
    if preserve_copy_text:
        report["copy_text"] = copy_text
    if return_report:
        return tasks, report
    return tasks


def ReadTaskOds(doc_path, schema=None):
    return ReadTaskOds2(doc_path, schema=schema)


def format_task_table_report(report):
    labels = report.get("labels", {})
    matched = []
    for field_name in FIELD_ORDER:
        headers = report["matched_headers"].get(field_name, [])
        if headers:
            matched.append("{}←{}".format(labels.get(field_name, field_name), "/".join(headers)))
    generated = []
    for field_name, count in report.get("defaulted_counts", {}).items():
        if count:
            generated.append("{} {}项".format(labels.get(field_name, field_name), count))
    text = "工作表“{}”第 {} 行作为表头，读取 {} 个任务".format(
        report["sheet_name"], report["header_row"], report["task_count"]
    )
    if matched:
        text += "；字段映射：" + "，".join(matched)
    if generated:
        text += "；使用默认值：" + "，".join(generated)
    if report.get('extra_headers'):
        text += '；其他列保留在原始表格字段：' + '、'.join(report['extra_headers'])
    return text
