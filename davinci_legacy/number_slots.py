"""Reserve verified missing export numbers with disabled A2 clips."""

from io import BytesIO
from pathlib import Path
import re
import wave

from .smart_edit import (
    MUSIC, VIDEO, VOICE, PLACEHOLDER_PREFIX, Span, Trial, _child_bin, _intersects,
    _path_key, _rollback, _version, sort_timeline_items, uid,
)


CACHE = Path(".辅助工具媒体缓存/达芬奇任务占位")


def _source(item):
    media = item.GetMediaPoolItem()
    path = media.GetClipProperty("File Path") if media else ""
    return Path(_path_key(path)) if path else None


def _number(text):
    text = str(text or "")
    return int(text) if text.isascii() and text.isdecimal() else None


def reservation_number(item, root):
    source = _source(item)
    if source is None or source.parent != Path(_path_key(root / CACHE)):
        return None
    match = re.fullmatch(r"([0-9]+)任务占位\.wav", source.name, re.IGNORECASE)
    return int(match[1]) if match else None


def _voice_anchors(edit, root, video, voice):
    by_range = {(span.start, span.end): item for span, item in video}
    anchors = []
    for span, item in voice:
        picture = by_range.get((span.start, span.end))
        source = _source(item)
        if not (picture and source and source.is_relative_to(root) and _source(picture) == source
                and picture.GetClipEnabled() is True and item.GetClipEnabled() is True):
            continue
        parts = source.relative_to(root).parts
        owner = _number(parts[0]) if len(parts) > 1 else None
        if owner is None:
            continue
        if anchors and anchors[-1][0] == owner and anchors[-1][2] == span.start:
            anchors[-1] = (owner, anchors[-1][1], span.end)
        else:
            anchors.append((owner, span.start, span.end))
    return anchors


def _plan(edit, root, begin, skipped, incoming, before, timeline_end):
    video = [(Span.read(item), item) for item in sort_timeline_items(edit.items(VIDEO))]
    voice = [(Span.read(item), item) for item in sort_timeline_items(edit.items(VOICE))]
    music = [(Span.read_music(item), item) for item in sort_timeline_items(edit.items(MUSIC))]
    anchors = _voice_anchors(edit, root, video, voice)
    ranges = {(left, right): number for number, left, right in anchors}
    named_pictures = {(span.start, span.end): _number(str(item.GetName() or "").removeprefix(PLACEHOLDER_PREFIX))
                      for span, item in video if str(item.GetName() or "").startswith(PLACEHOLDER_PREFIX)}
    accounted = set()
    for span, item in music:
        owner = reservation_number(item, root)
        if owner is not None:
            if item.GetClipEnabled() is not False:
                raise ValueError(f"任务 {owner} 的编号占位已启用，请在 A2 核对。")
            if any(number == owner and left == span.start and span.end <= right
                   for number, left, right in anchors):
                continue
            anchors.append((owner, span.start, span.end))
        else:
            owner = ranges.get((span.start, span.end))
            if owner is None and item.GetClipEnabled() is False:
                owner = named_pictures.get((span.start, span.end))
                if owner is not None:
                    anchors.append((owner, span.start, span.end))
            if owner is None:
                raise ValueError("有 A2 无法与本批口播的素材目录或明确占位对应，未推断缺号。")
        accounted.add(owner)
    anchors.sort(key=lambda entry: entry[1])
    if (any(number < begin for number, _, _ in anchors) or
            any(prev[0] >= next_[0] or prev[2] > next_[1] for prev, next_ in zip(anchors, anchors[1:]))):
        raise ValueError("已核对的任务编号或时间区间有重复、重叠或乱序。")

    start = int(edit.timeline.GetStartFrame())
    end = timeline_end
    planned = []
    occupied = [span for span, _ in video + voice + music]

    def add_hole(numbers, left, right):
        if not numbers or any(number in numbers for number in incoming):
            return
        if len(numbers) > 500:
            raise ValueError("同一个空档超过 500 个编号，请核对时间线和脚本起始编号。")
        if len(numbers) > right - left:
            raise ValueError(f"编号 {numbers[0]} 至 {numbers[-1]} 的空档帧数不足。")
        for offset, number in enumerate(numbers):
            frame = left + (offset + 1) * (right - left) // (len(numbers) + 1)
            if any(_intersects(frame, frame + 1, span) for span in occupied):
                raise ValueError(f"编号 {number} 拟占用的帧已有 V1、A1 或 A2。")
            planned.append((number, frame))

    if not anchors:
        if before and not occupied and end == start and incoming:
            prefix = range(begin, min(incoming))
            if prefix and skipped.issuperset(prefix):
                add_hole(prefix, start, start + len(prefix))
        return planned, 0

    first, first_frame, _ = anchors[0]
    prefix = range(begin, first)
    if prefix:
        if skipped.issuperset(prefix):
            if any(_intersects(start, first_frame, span) for span in occupied):
                raise ValueError("第一条已核对任务前已有片段，无法确认前置缺号位置。")
            add_hole(prefix, start, int(first_frame))
        elif not any(number in prefix for number in incoming):
            raise ValueError(f"第一条能核对的任务是 {first}。请核对原版脚本的起始编号。")
    for (left_number, _, left_end), (right_number, right_start, _) in zip(anchors, anchors[1:]):
        missing = range(left_number + 1, right_number)
        if not missing or any(number in missing for number in incoming):
            continue
        if (int(left_end) != left_end or int(right_start) != right_start
                or any(_intersects(left_end, right_start, span) for span in occupied)):
            raise ValueError(f"编号 {missing[0]} 至 {missing[-1]} 之间已有素材或子帧，未认作空档。")
        add_hole(missing, int(left_end), int(right_start))
    if not before:
        number = anchors[-1][0] + 1
        while number in skipped and number not in incoming:
            planned.append((number, end + number - anchors[-1][0] - 1))
            number += 1
    return planned, len({number for number, *_ in anchors} - accounted)


def _silence(root, number):
    from model.AppDataStorage import data_directory, data_file
    from model.MediaStorage import require_media_output

    path = root / CACHE / f"{number}任务占位.wav"
    if not path.is_file():
        require_media_output(path)
        data_directory(path.parent).ensure()
        stream = BytesIO()
        with wave.open(stream, "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            wav.writeframes(bytes(2 * 48000))
        data_file(path).write_bytes(stream.getvalue())
    return path


def reserve_numbers(edit, task_dirs, begin, skipped, pending, before=False):
    edit.require_current(edit.reference)
    for kind in ("video", "audio"):
        for index in range(1, edit.timeline.GetTrackCount(kind) + 1):
            if (str(edit.timeline.GetTrackName(kind, index) or "").startswith("智能剪辑临时-")
                    and edit.items((kind, index))):
                return {"numbers": [], "summary": "时间线还有上次未清理的试排片段，请核对后再补缺号。"}
    roots = {Path(_path_key(path)).parent for path in task_dirs if path}
    if len(roots) != 1:
        return {"numbers": [], "summary": "补缺号需要同一个口播任务目录。"}
    root, = roots
    skipped = {_number(value) for value in skipped} - {None}
    incoming = {_number(value) for value in pending} - {None}
    if type(begin) is not int or begin < 1:
        raise ValueError("原版脚本的起始编号应为正整数。")
    try:
        timeline_end = int(edit.timeline.GetEndFrame())
        plan, missing_music = _plan(edit, root, begin, skipped, incoming, before, timeline_end)
        if plan:
            edit.require_writable(MUSIC)
    except ValueError as error:
        return {"numbers": [], "summary": str(error)}
    if not plan:
        return {"numbers": [], "summary": ""}
    if missing_music:
        return {"numbers": [], "summary": f"另有 {missing_music} 个已有口播缺少与画面对齐的 A2。补齐后可再执行补缺号。"}
    if len(plan) > 500:
        return {"numbers": [], "summary": "已识别的空档超过 500 个编号，请核对起始编号和时间线。"}
    trial = Trial(edit)
    try:
        date = _child_bin(edit.pool.GetRootFolder(), root.parent.name)
        category = _child_bin(date, root.name) if date else None
        if category is None:
            raise ValueError(f"媒体池找不到「{root.parent.name} → {root.name}」。")
        folder = edit.ensure_child_bin(category, "任务占位")
        before_spans = edit.production_spans()
        track = trial.add("audio", 2)
        staged = []
        for number, start in plan:
            source = _silence(root, number)
            media = edit.media(str(source), _version(source), folder)
            span, media_id = edit.append_to_trial(trial, track, media, start, 0, 1, 1)
            item = edit.verify_item(span.id, track, start, start + 1, media_id)
            if not item.SetClipEnabled(False) or item.GetClipEnabled() is not False:
                raise RuntimeError(f"任务 {number} 的静音占位禁用未确认。")
            staged.append((span, media_id))
        checked, _ = _plan(edit, root, begin, skipped, incoming, before, timeline_end)
        if checked != plan or edit.production_spans() != before_spans:
            raise RuntimeError("试排期间已有任务或编号发生变化。")
        for span, media_id in staged:
            edit.move(span, track, MUSIC, media_id)
            item = edit.verify_item(span.id, MUSIC, span.start, span.end, media_id)
            if item.GetClipEnabled() is not False:
                raise RuntimeError("A2 占位读回为启用。")
        if edit.production_spans(trial.created) != before_spans:
            raise RuntimeError("提交后发现已有片段变化。")
        trial.cleanup()
    except Exception as error:
        recovery = _rollback(trial)
        if recovery:
            raise RuntimeError("补缺号失败，恢复未确认：" + "；".join([str(error), *recovery])) from error
        return {"numbers": [], "summary": f"补缺号未完成：{error}"}
    numbers = [number for number, _ in plan]
    return {"numbers": numbers, "summary": f"已在 A2 加入 {len(numbers)} 项禁用占位。"}
