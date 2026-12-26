"""Repair verified one-frame picture gaps without moving an existing edit."""

from pathlib import Path

from .smart_edit import VOICE, Span, _integer, _intersects, _path_key, uid


def _source(item):
    media = item.GetMediaPoolItem()
    path = media.GetClipProperty("File Path") if media else None
    return _path_key(path) if path else ""


def gap_plan(edit, task_dirs):
    edit.require_current(edit.reference)
    directories = {Path(_path_key(path)) for path in task_dirs}
    voices = {}
    for item in edit.items(VOICE):
        path = _source(item)
        if not path:
            continue
        directory = next((parent for parent in Path(path).parents if parent in directories), None)
        if directory is not None:
            span = Span.read(item)
            voices.setdefault(span.start, []).append((directory, path, span, item))
    if not voices:
        return {"reference": edit.reference, "repairs": [], "summary": "所选任务在当前时间线没有可确认的 A1 同期声。"}

    first, last = min(voices), max(span.end for pairs in voices.values() for _, _, span, _ in pairs)
    candidates, occupied = {}, {}
    for number in range(1, edit.timeline.GetTrackCount("video") + 1):
        track = "video", number
        if (edit.timeline.GetIsTrackLocked(*track) is not False
                or edit.timeline.GetIsTrackEnabled(*track) is not True):
            continue
        occupied[number] = []
        for item in edit.items(track):
            start, end = _integer(item.GetStart()), _integer(item.GetEnd())
            if end <= first or start >= last:
                continue
            span = Span.read(item)
            occupied[number].append(span)
            if start in voices:
                path = _source(item)
                candidates.setdefault((start, path), []).append((number, span, item))

    repairs = []
    for start, matches in sorted(voices.items()):
        if len(matches) != 1:
            continue
        directory, path, audio, voice = matches[0]
        pictures = candidates.get((start, path), [])
        if len(pictures) != 1:
            continue
        track, video, picture = pictures[0]
        if (video.end + 1 != audio.end
                or (voice.GetStart(True), voice.GetEnd(True)) != (start, audio.end)
                or (picture.GetStart(True), picture.GetEnd(True)) != (start, video.end)
                or picture.GetSourceStartFrame() != voice.GetSourceStartFrame()
                or picture.GetClipEnabled() is not True or voice.GetClipEnabled() is not True):
            continue
        allowed = {video.id, audio.id}
        if any(uid(peer) not in allowed for item in (voice, picture) for peer in item.GetLinkedItems() or []):
            continue
        if any(other.id != video.id and _intersects(start, audio.end, other) for other in occupied[track]):
            continue
        repairs.append({"track": track, "start": start, "end": video.end, "target_end": audio.end,
                        "picture": video.id, "voice": audio.id, "task": directory.name})
    return {"reference": edit.reference, "repairs": repairs, "summary": f"确认 {len(repairs)} 个画面单帧断口。"}


def repair_gaps(edit, task_dirs, approved):
    checked = gap_plan(edit, task_dirs)["repairs"]
    if not checked or checked != approved:
        raise ValueError("预览后时间线已变化，请重新检查单帧断口。")
    changed = []
    try:
        for row in checked:
            edit.require_current(edit.reference)
            track = "video", row["track"]
            edit.require_writable(track)
            picture = edit.verify_item(row["picture"], track, row["start"], row["end"])
            edit.verify_item(row["voice"], VOICE, row["start"], row["target_end"])
            changed.append(row)
            if not picture.SetEnd(row["target_end"], False, False):
                raise RuntimeError(f"任务 {row['task']} 的画面没有可延长的一帧。")
            placed = edit.verify_item(row["picture"], track, row["start"], row["target_end"])
            if placed.GetEnd(True) != row["target_end"]:
                raise RuntimeError("Resolve 未确认补帧后的精确画面范围。")
            edit.verify_item(row["voice"], VOICE, row["start"], row["target_end"])
    except Exception as error:
        unconfirmed = []
        for row in reversed(changed):
            try:
                edit.require_current(edit.reference)
                item = edit.find(row["picture"])
                if item is None:
                    raise RuntimeError("片段无法读回。")
                if item.GetEnd(True) != row["end"] and not item.SetEnd(row["end"], False, False):
                    raise RuntimeError("无法恢复原终点。")
                edit.verify_item(row["picture"], ("video", row["track"]), row["start"], row["end"])
                edit.verify_item(row["voice"], VOICE, row["start"], row["target_end"])
            except Exception:
                unconfirmed.append(f"{row['task']}（帧 {row['end']}）")
        suffix = f"。以下片段恢复未确认：{'、'.join(unconfirmed)}" if unconfirmed else "。已恢复原画面边界。"
        raise RuntimeError(f"{error}{suffix}") from error
    return {"summary": f"已补齐 {len(changed)} 个画面单帧断口。", "repaired": len(changed)}
