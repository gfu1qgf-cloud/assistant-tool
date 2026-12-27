"""Read task-table copy without editing the registration workbook."""
import copy
from functools import lru_cache
import json
from pathlib import Path
import re
from model.AppDataStorage import data_file

from .matching import folder_entry, file_identity

_MARKED_HEADING = re.compile(
    r'^(?:#{1,6}\s+|(?:标题|title|título|titre|nadpis|názov|titolo)\s*[:：]\s*)(.+)$',
    re.IGNORECASE,
)
_END_SENTENCE = re.compile(r'[。！？…]+|[!?]+|\.+(?=[”’»」』）)"\]]*(?:\s|$))')
_CLOSING_QUOTES = frozenset('”’»」』）)"]')
_ABBREVIATIONS = frozenset(('mr', 'mrs', 'ms', 'dr', 'prof', 'st', 'sv', 'vs', 'etc', 'napr', 'např'))


def _first_sentence(body):
    paragraph = re.split(r'\n[ \t]*\n', body, maxsplit=1)[0]
    for stop in _END_SENTENCE.finditer(paragraph):
        if stop.group() == '.':
            before = paragraph[:stop.start()]
            word = re.search(r'[^\W_]+$', before)
            if word and (word[0].casefold() in _ABBREVIATIONS or
                         len(word[0]) == 1 and word[0].isalpha() or
                         before.strip().isdigit()):
                continue
        end = stop.end()
        while end < len(paragraph) and paragraph[end] in _CLOSING_QUOTES:
            end += 1
        return ' '.join(paragraph[:end].split())
    return paragraph.partition('\n')[0].strip()


def split_title_body(value, *, no_title=False, automatic=False):
    if type(no_title) is not bool or type(automatic) is not bool or no_title and automatic:
        raise ValueError('标题识别选项无效。')
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if no_title or automatic:
        body = text.strip().lstrip('\ufeff').strip()
        if not body:
            raise ValueError('正文为空，请填写需要导入的文字。')
        if no_title:
            return '', body
        head, _, rest = body.partition('\n')
        head, rest = head.strip(), rest.strip()
        marked = _MARKED_HEADING.fullmatch(head)
        if rest and marked:
            return marked[1], rest
        # An unlabelled short line is treated as a title only when it is
        # separated from the body by a blank line and is not a sentence.
        if rest and re.match(r'^.*\n[ \t]*\n', body) and len(head) <= 48 and len(head.split()) <= 8 and not _END_SENTENCE.search(head):
            return head, rest
        return _first_sentence(body), body
    head, _, rest = text.partition("\n")
    title = head.strip().lstrip("\ufeff")
    if not title:
        raise ValueError("第一行没有标题，请在表格中补上标题。")
    body = rest.strip()
    if not body:
        raise ValueError("只有一行文字，无法确认标题与正文，请按第一行标题、后续正文填写。")
    return title, body


def record_from_task(task, target_dir, source_sheet=""):
    return {"task_id":str(getattr(task,"task_id","") or ""),
            "task_type":str(getattr(task,"task_type","") or ""),
            "task_name":str(getattr(task,"_full_task_name","") or ""),
            "audio_name":str(getattr(task,"task_name","") or ""),
            "task_audio_text":str(getattr(task,"task_audio_text","") or ""),
            "target_dir":str(target_dir),"source_sheet":str(source_sheet),
            "task_date": getattr(task, "task_date", "") if isinstance(getattr(task, "task_date", ""), str) else "",
            "source_row":getattr(task,"source_row",None)}


@lru_cache(maxsize=1)
def _read_copy_snapshot(source_bytes, schema_json, layout_rule=None):
    from model.OdsHelper import ReadTaskOds2

    return ReadTaskOds2(None, schema=json.loads(schema_json), return_report=True,
                        source_bytes=source_bytes, preserve_copy_text=True, layout_rule=layout_rule)


def read_sheet_records(path, *, selection_keys=None):
    from model.OdsHelper import MAX_TASK_ODS_BYTES
    from model.TaskReferenceDownloader import task_directory_for
    from model.TaskTableSchema import load_task_table_schema
    from model.TableRuleLex import active_code

    path = Path(path).resolve()
    before = path.stat()
    with data_file(path).open('rb') as workbook:
        source_bytes = workbook.read(MAX_TASK_ODS_BYTES + 1)
    schema = json.dumps(load_task_table_schema(), sort_keys=True, ensure_ascii=False)
    # Keep one recent parse in memory. Read and compare the file contents and
    # schema on every import, including when the UI is reopened on the same file.
    reader = _read_copy_snapshot if len(source_bytes) <= 8 * 1024**2 else _read_copy_snapshot.__wrapped__
    rule = active_code("task_read")
    tasks, parsed_report = reader(source_bytes, schema, rule)
    text_by_row = parsed_report['copy_text']
    records = []
    for task in tasks:
        if selection_keys and (task.task_type, task.task_id) not in selection_keys:
            continue
        record = record_from_task(task, task_directory_for(path.parent, task.task_type, task.task_id), path)
        record.update(text_by_row.get(record['source_row'], {}))
        records.append(record)
    after = path.stat()
    if ((before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
            or rule != active_code("task_read")):
        raise ValueError("读取时表格发生了变化，请保存表格后重新导入。")
    return records, copy.deepcopy({key: value for key, value in parsed_report.items() if key != 'copy_text'})


def entry_from_record(record, source="task_audio_text", *, no_title=False, automatic=False):
    title,body = split_title_body(record.get(source,""), no_title=no_title, automatic=automatic)
    entry = folder_entry(record["target_dir"],{"text_only":True,"title":title,"body":body,
        "label":record["task_id"],"task_name":record.get("task_name",""),"audio_name":record.get("audio_name","")})
    entry.update(task_id=record["task_id"],task_type=record["task_type"],
                 source_sheet=record.get("source_sheet",""),source_row=record.get("source_row"),
                 text_source=source,requires_title=not no_title,task_voice_optional=True,name=record["task_id"]+"_文字版")
    entry["task_date"] = record.get("task_date", "")
    if record.get("task_year"): entry["task_year"] = record["task_year"]
    from .task_naming import output_stem
    name = output_stem(entry)
    if name != entry["name"]:
        entry.update(name=name, task_filename_auto=True)
    return entry


def merge_sheet_entries(state, entries):
    """Refresh matching tasks, never duplicate a row or disturb sequence cursors."""
    keys = [file_identity(entry["task_dir"]) for entry in entries]
    if len(set(keys)) != len(keys):
        raise ValueError("选择中有重复的任务类型/编号，请先核对表格，未导入任何任务。")
    by_directory = {}
    for job in state["jobs"]:
        if job.get("task_dir"):
            by_directory.setdefault(file_identity(job["task_dir"]), job)
    added = updated = 0
    for entry,key in zip(entries,keys):
        existing = by_directory.get(key)
        if existing:
            fields = {field: entry.get(field, "") for field in (
                "title","body","task_id","task_type","source_sheet","source_row","text_source","requires_title",
                "task_voice_path","task_subtitle_path","task_voice_optional","task_audio_name","task_audio_auto","task_background_path","match_error")}
            for field in ("task_date", "task_year", "task_filename_auto"):
                if field in entry and not (field == "task_filename_auto" and existing.get(field) is False):
                    fields[field] = entry[field]
            # Keep an explicit user-selected narration; refresh the task source
            # separately so switching back to it uses the newly generated audio.
            if not existing.get("voice_override"):
                fields["voice_path"] = entry.get("voice_path", "")
            changed = any(existing.get(field, "") != value for field, value in fields.items())
            existing.update(fields)
            if changed:
                existing.update(status="待生成" if not existing.get("match_error") else "需配置",
                                error=existing.get("match_error", ""))
                updated += 1
        else:
            job = dict(entry)
            pool = state.get("backgrounds",[])
            if not job["path"] and pool:
                job["path"] = pool[(len(state["jobs"])) % len(pool)]
            job.update(status="待生成" if not job.get("match_error") else "需配置",
                       error=job.get("match_error", ""))
            state["jobs"].append(job)
            added += 1
    return added,updated
