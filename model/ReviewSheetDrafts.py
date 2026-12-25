"""Durable offline paste queue for the three review-sheet input columns."""
import json
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from app_paths import DATA_ROOT
from model.AppDataStorage import data_file
from model.TaskIdentity import review_sheet_creator
from model.GoogleSheetsHelper import _remote_changed_after_submission, _review_revision, make_hyperlink_formula
from model.ReviewSubmissionHistory import canonical_review_link, read_review_history, record_review_submissions


STATE_FILE = DATA_ROOT / "PluginData" / "task_delivery" / "ReviewSheetDrafts.json"
RECENT_DAYS = 31
HEADERS = ("双击选-提交日期", "提交人员", "成品-单链接")
_LOCK = threading.RLock()


def review_sheet_auto_write(config):
    # Old settings enabled remote writes by default. They must not opt users
    # into the new mode without an explicit choice.
    return config.get("review_sheet_auto_write") is True


def review_submitter(config):
    return review_sheet_creator(config)


def _valid_day(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _load(path):
    try:
        state = json.loads(data_file(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ValueError("本地审核表无法读取，原记录未覆盖。") from error
    if (not isinstance(state, dict) or state.get("version") != 1
            or not isinstance(state.get("rows"), dict)):
        raise ValueError("本地审核表记录格式无效，原记录未覆盖。")
    for row_id, row in state["rows"].items():
        if (not isinstance(row, dict) or row.get("id") != row_id or not _valid_day(row.get("date"))
                or not all(isinstance(row.get(field), str) for field in ("key", "link", "name", "submitter"))
                or _link({"webViewLink": row["link"]}) != row["link"]):
            raise ValueError("本地审核表存在不完整记录，原记录未覆盖。")
    return state["rows"]


def _save(path, rows):
    data_file(path).write_json({"version": 1, "rows": rows}, indent=2)


def _link(record):
    value = str(record.get("webViewLink") or record.get("webContentLink") or "").strip()
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.netloc in {"drive.google.com", "docs.google.com"}
                and not any(char.isspace() or ord(char) < 32 for char in value)
                and canonical_review_link(value).startswith("google:")):
            return value
    except ValueError:
        pass
    file_id = str(record.get("id") or "")
    return f"https://drive.google.com/file/d/{file_id}/view" if re.fullmatch(r"[A-Za-z0-9_-]+", file_id) else ""


def stage_review_drafts(config, records, *, path=None, today=None):
    """Keep one row per actual version, never turn an ordinary upload into a review."""
    if not records:
        return 0
    path = Path(path or STATE_FILE)
    today = today or date.today()
    submitter = review_submitter(config)
    count = 0
    changed = False
    with _LOCK:
        rows = _load(path)
        history = read_review_history().get("items", {})
        latest = {}
        for row in rows.values():
            if not row.get("superseded"):
                latest[row["key"]] = row
        for record in records:
            if record.get("final_review_decision") in {"normal_upload", "skip"}:
                continue
            link = _link(record)
            if not link:
                continue
            key = canonical_review_link(link)
            previous = history.get(key, {})
            queued = latest.get(key)
            revision = _review_revision(record)
            is_drive_update = str(record.get("action") or "").startswith("updated")
            if not (record.get("review_routed") or record.get("final_review_decision") == "review"
                    or previous or queued):
                continue
            row_id = json.dumps([key, revision], ensure_ascii=False)
            if row_id in rows:
                existing = rows[row_id]
                if (is_drive_update or previous) and not existing.get("review_resubmitted"):
                    existing["review_resubmitted"] = True
                    changed = True
                continue
            if previous:
                last_revision = previous.get("review_revision")
                if (not revision or revision == last_revision
                        or (revision.startswith("time:") and str(last_revision).startswith("time:")
                            and revision <= last_revision)
                        or (not last_revision and not _remote_changed_after_submission(revision, previous.get("submitted_at")))):
                    continue
            if queued:
                last_revision = queued.get("review_revision") or ""
                if (not revision or (revision.startswith("time:") and last_revision.startswith("time:")
                                     and revision <= last_revision)
                        or (not last_revision and not is_drive_update)):
                    continue
                if not queued.get("pasted"):
                    queued["superseded"] = True
            name = str(record.get("name") or Path(str(record.get("local_file") or "")).name or "未命名视频")
            is_update = bool(previous or is_drive_update or (queued and queued.get("pasted")))
            draft_day = record.get("draft_date")
            row = {"id": row_id, "key": key, "date": draft_day if _valid_day(draft_day) else today.isoformat(),
                   "submitter": submitter, "link": link, "name": name, "review_revision": revision,
                   "review_resubmitted": is_update, "pasted": False,
                   **{field: str(record.get(field) or "") for field in ("local_admin", "local_task_name", "local_task_id")}}
            rows[row_id] = latest[key] = row
            count += 1
            changed = True
        if changed:
            _save(path, rows)
    return count


def recover_recent_review_drafts(config, *, path=None, today=None):
    """Recover current review uploads from the local ledger; never query Drive."""
    from model.VideoUploadHistory import load_video_upload_history
    today = today or date.today()
    since = today - timedelta(days=RECENT_DAYS - 1)
    review_folder = str(config.get("review_folder_name") or "review").strip().casefold()
    candidates = []
    for entry in load_video_upload_history(config).get("records", []):
        replacement = entry.get("replacement") or {}
        if entry.get("source") != "upload" or replacement.get("state") == "replaced" or replacement.get("replaced_by_file_id"):
            continue
        stamp = str(entry.get("recorded_at") or entry.get("batch_date") or "")
        try:
            day = date.fromisoformat(stamp[:10])
        except ValueError:
            continue
        if not since <= day <= today:
            continue
        routed = entry.get("review_routed")
        if routed is None:
            prefix = str(entry.get("remote_prefix") or entry.get("relative_path") or "")
            routed = re.split(r"[/\\]", prefix.strip("/\\"), maxsplit=1)[0].casefold() == review_folder
        task = entry.get("task") or {}
        candidates.append((stamp, {"id": entry.get("drive_file_id"), "name": entry.get("file_name"),
                           "webViewLink": entry.get("drive_link"), "modifiedTime": entry.get("drive_modified_at"),
                           "md5Checksum": entry.get("md5"), "action": entry.get("drive_action"),
                           "review_routed": routed, "final_review_decision": entry.get("final_review_decision"),
                           "draft_date": day.isoformat(), "local_admin": task.get("admin"),
                           "local_task_name": task.get("name"), "local_task_id": task.get("id")}))
    return stage_review_drafts(config, [item for _, item in sorted(candidates, key=lambda pair: pair[0])],
                               path=path, today=today)


def review_drafts(path=None):
    with _LOCK:
        # No time-based deletion, even after the default 31-day view.
        return [dict(row) for row in _load(Path(path or STATE_FILE)).values()]


def mark_review_drafts_pasted(ids, *, path=None):
    path = Path(path or STATE_FILE)
    with _LOCK:
        rows = _load(path)
        selected = [row for key, row in rows.items()
                    if key in ids and not row.get("pasted") and not row.get("superseded")]
        if selected:
            record_review_submissions([dict(row, webViewLink=row["link"]) for row in selected])
            for row in selected:
                row["pasted"] = True
            _save(path, rows)
        return len(selected)


def review_drafts_tsv(rows, fallback_submitter=""):
    """Three values per line, with the same named link as the online review writer."""
    def text(value):
        value = " ".join(str(value).split())
        return "'" + value if value.startswith(("=", "+", "-", "@")) else value

    def linked_filename(row):
        title = row["name"]
        revision = row.get("review_revision")
        if row.get("review_resubmitted"):
            title = f"【更新版:{revision}】{title}" if revision else f"【更新版】{title}"
        # A Google Drive filename can have tabs/line breaks. Keep each
        # submission on one clipboard row, then escape formula string quotes.
        title = re.sub(r"[\x00-\x1f\x7f]+", " ", title).strip() or "未命名视频"
        return make_hyperlink_formula(row["link"], title)

    return "\n".join("\t".join((row["date"], text(row["submitter"] or fallback_submitter),
                                linked_filename(row))) for row in rows)
