"""Place reviewed source ranges using the current Resolve timeline only."""

from dataclasses import dataclass
from bisect import bisect_left
from fractions import Fraction
from pathlib import Path
import os
from uuid import uuid4

from .node_operations import find_timeline, require_sdk_version, uid
from .edit_timing import measure, timed, timing_task
from .batch_export import DEFAULTS as EXPORT_DEFAULTS, sort_timeline_items
from .subtitle_review import format_srt_time


VIDEO, VOICE, MUSIC = ("video", 1), ("audio", 1), ("audio", 2)
APPEND_GAP_SECONDS = 5
STILL_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
PLACEHOLDER_PREFIX = "智能剪辑占位-"
STANDARD_RATES = {
    "23.976": Fraction(24000, 1001), "23.98": Fraction(24000, 1001),
    "29.97": Fraction(30000, 1001), "47.952": Fraction(48000, 1001),
    "59.94": Fraction(60000, 1001), "119.88": Fraction(120000, 1001),
}


def _rate(value):
    text = str(value).strip().removesuffix(" DF")
    number = STANDARD_RATES.get(text) or Fraction(text)
    if not 0 < number <= 1000:
        raise ValueError("Resolve 返回了无效帧率。")
    return number


def _integer(value):
    frame = Fraction(str(value))
    if frame.denominator != 1:
        raise ValueError("轨道含子帧边界，无法确认与导出脚本的整数帧对齐。")
    return int(frame)


def _nearest(value):
    return int(value + Fraction(1, 2))


def _version(path):
    stat = Path(path).stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _verify_file(path, signature):
    target = Path(path)
    if not target.is_absolute() or not target.is_file() or _version(target) != signature:
        raise ValueError(f"素材不可用或已经变化：{target.name}")
    return target


def _path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _from_sibling_task(path, task_dir, task_id):
    """A borrowed still may come from another numbered task in this batch."""
    if task_dir.name != task_id or not path.is_relative_to(task_dir.parent):
        return False
    parts = path.relative_to(task_dir.parent).parts
    return (len(parts) >= 2 and parts[0] != task_id and
            parts[0].isascii() and parts[0].isdecimal() and path.is_file())



def _child_bin(folder, name):
    matches = [item for item in folder.GetSubFolderList() or [] if item.GetName() == name]
    if len(matches) > 1:
        raise ValueError(f"媒体池存在多个同名素材箱「{name}」，未导入。")
    return matches[0] if matches else None


def _clips_by_path(folder, keys):
    matches = {key: [] for key in keys}
    for item in folder.GetClipList() or []:
        source = item.GetClipProperty("File Path")
        if source:
            key = _path_key(source)
            if key in matches:
                matches[key].append(item)
    return matches


def _clips_at_path(folder, key):
    return _clips_by_path(folder, (key,))[key]


def _intersects(start, end, span):
    return start < span.end and span.start < end


def _target_is_occupied(moving, remaining, offset):
    stationary = iter(sorted(remaining, key=lambda span: span.start))
    other = next(stationary, None)
    for span in sorted(moving, key=lambda span: span.start):
        start, end = span.start + offset, span.end + offset
        while other is not None and other.end <= start:
            other = next(stationary, None)
        if other is not None and _intersects(start, end, other):
            return True
    return False


def timeline_choices(project, current):
    rows = []
    for index in range(1, project.GetTimelineCount() + 1):
        timeline = project.GetTimelineByIndex(index)
        if timeline:
            rows.append({"project_id": uid(project), "timeline_id": uid(timeline),
                         "timeline": timeline.GetName(),
                         "fps": str(_rate(timeline.GetSetting("timelineFrameRate")))})
    return {"project": project.GetName(), "current_id": uid(current) if current else "", "timelines": rows}


def select_destination(resolve, project, reference):
    require_sdk_version(resolve, "智能剪辑安全放置", (21, 2, 1))
    if uid(project) != reference["project_id"]:
        raise RuntimeError("当前工程已变化，请重新选择目标时间线。")
    timeline = find_timeline(project, reference)
    if str(_rate(timeline.GetSetting("timelineFrameRate"))) != reference["fps"]:
        raise RuntimeError("目标时间线帧率已变化，请重新选择。")
    current = project.GetCurrentTimeline()
    if not current or uid(current) != uid(timeline):
        if not project.SetCurrentTimeline(timeline):
            raise RuntimeError("无法切换到指定时间线。")
        active = project.GetCurrentTimeline()
        if not active or uid(active) != uid(timeline):
            raise RuntimeError("未能确认已切换到指定时间线。")
    return timeline


@dataclass(frozen=True)
class Span:
    id: str
    start: int
    end: int

    @classmethod
    def bounds(cls, item, end=None):
        start, end = _integer(item.GetStart()), _integer(item.GetEnd() if end is None else end)
        if start >= end:
            raise ValueError("Resolve 返回的片段起止帧无效。")
        return cls(uid(item), start, end)

    @classmethod
    def read(cls, item, end=None):
        span = cls.bounds(item, end)
        if _integer(item.GetDuration()) != span.end - span.start:
            raise ValueError("Resolve 返回的片段起止帧与时长不一致。")
        return span

    @classmethod
    def read_music(cls, item, end=None):
        try:
            return cls.read(item, end)
        except ValueError:
            # Some historical A2 clips are shorter than a frame. Preserve their
            # exact bounds and identity while reading the pre-existing tracks.
            start = Fraction(str(item.GetStart(True)))
            end = Fraction(str(item.GetEnd(True)))
            duration = Fraction(str(item.GetDuration(True)))
            if start >= end or abs(end - start - duration) > Fraction(1, 1_000_000):
                raise
            return cls(uid(item), start, end)


@dataclass(frozen=True)
class MusicExtension:
    original: Span
    end: int
    media_id: str
    source_start: int | float
    source_end: int | float
    enabled: bool


class MusicSourceTooShort(ValueError):
    def __init__(self, extension, remaining, extra, rate):
        self.extension = extension
        super().__init__(f"原 A2 音源还剩 {float(remaining / rate):.2f} 秒，需要再延长 "
                         f"{float(extra / rate):.2f} 秒。")


class TimelineContextChanged(RuntimeError):
    def __init__(self, message, *, timeline_switched=False):
        super().__init__(message)
        self.timeline_switched = timeline_switched


class EditTimeline:
    def __init__(self, resolve, project, timeline):
        require_sdk_version(resolve, "智能剪辑安全放置", (21, 2, 1))
        self.resolve = resolve
        self.project = project
        self.timeline = timeline
        self.pool = project.GetMediaPool()
        self.rate = _rate(timeline.GetSetting("timelineFrameRate"))
        self.begin_index = EXPORT_DEFAULTS["begin_index"]
        self.has_a2 = timeline.GetTrackCount("audio") >= 2
        self.reference = {
            "project_id": uid(project), "timeline_id": uid(timeline),
            "project": project.GetName(), "timeline": timeline.GetName(),
            "fps": str(self.rate),
        }
        self._media = {}
        self._mixed_shift_supported = None

    def require_current(self, reference):
        if any(reference.get(key) != self.reference[key] for key in ("project_id", "timeline_id", "fps")):
            raise TimelineContextChanged("本次提交的目标工程、时间线或帧率与已核对的目标不同，请重新选择。")
        project = self.resolve.GetProjectManager().GetCurrentProject()
        if not project or uid(project) != self.reference["project_id"]:
            raise TimelineContextChanged(f"Resolve 当前工程已离开「{self.reference['project']}」。")
        timeline = project.GetCurrentTimeline()
        if not timeline:
            raise TimelineContextChanged("Resolve 没有返回当前时间线。")
        if uid(timeline) != self.reference["timeline_id"]:
            raise TimelineContextChanged(f"目标是「{self.reference['timeline']}」，Resolve 当前是「{timeline.GetName()}」。",
                                         timeline_switched=True)
        if _rate(timeline.GetSetting("timelineFrameRate")) != self.rate:
            raise TimelineContextChanged(f"目标时间线「{self.reference['timeline']}」的帧率已变化。")

    def items(self, track):
        kind, index = track
        if index > self.timeline.GetTrackCount(kind):
            return []
        return self.timeline.GetItemListInTrack(kind, index) or []

    def track_spans(self, track):
        read = Span.read_music if track == MUSIC else Span.read
        return [read(item) for item in self.items(track)]

    def inventory(self, track):
        read = Span.read_music if track == MUSIC else Span.bounds
        return {read(item) for item in self.items(track)}

    @timed("扫描 V1/A1/A2 边界")
    def production_spans(self, ignore=()):
        return {
            track: {span for span in self.inventory(track) if span.id not in ignore}
            for track in ((VIDEO, VOICE, MUSIC) if self.has_a2 else (VIDEO, VOICE))
        }

    def require_writable(self, track):
        kind, index = track
        if index > self.timeline.GetTrackCount(kind) or self.timeline.GetIsTrackLocked(kind, index) is not False:
            raise ValueError(f"{kind[0].upper()}{index} 不存在或已锁定。")
        if self.timeline.GetIsTrackEnabled(kind, index) is not True:
            raise ValueError(f"{kind[0].upper()}{index} 已禁用。")

    def find(self, identifier):
        result = self.timeline.GetItemsByUniqueIds([identifier]) or []
        if not result or not result[0]:
            return None
        item = result[0]
        if uid(item) != identifier:
            raise RuntimeError("按 ID 读回的片段不符。")
        return item

    def snapshot(self):
        self.require_current(self.reference)
        clips = []
        for item in self.items(VIDEO):
            span = Span.read(item)
            clips.append({"id": span.id, "start": span.start, "end": span.end,
                          "name": str(item.GetName() or ""), "track": 1})
        return {**self.reference, "v1": sorted(clips, key=lambda clip: clip["start"])}

    def task_bin(self, task_dir):
        root = Path(task_dir or ".")
        if not root.is_absolute() or len(root.parts) < 4 or not root.is_dir():
            raise ValueError("任务目录无效，无法确定 Resolve 媒体池中的归档位置。")
        date, category, task = root.parts[-3:]
        date_bin = _child_bin(self.pool.GetRootFolder(), date)
        category_bin = _child_bin(date_bin, category) if date_bin else None
        if not category_bin:
            raise ValueError(f"媒体池中找不到「{date} → {category}」，未导入素材。")
        return self.ensure_child_bin(category_bin, task)

    def ensure_child_bin(self, parent, name):
        existing = _child_bin(parent, name)
        if existing:
            return existing
        self.require_current(self.reference)
        pool = self.pool
        original = pool.GetCurrentFolder()
        created = None
        try:
            created = pool.AddSubFolder(parent, name)
            existing = _child_bin(parent, name)
            if not created or not existing or uid(created) != uid(existing):
                raise RuntimeError(f"未能确认素材箱「{name}」。")
            return existing
        finally:
            # Resolve can select the newly created bin or its parent.
            self.restore_browser_bin(original, (created, parent))

    def restore_browser_bin(self, original, owned):
        pool = self.pool
        current = pool.GetCurrentFolder()
        if not original or not current or uid(current) == uid(original):
            return
        if uid(current) in {uid(folder) for folder in owned if folder}:
            self.require_current(self.reference)
            if not pool.SetCurrentFolder(original) or uid(pool.GetCurrentFolder()) != uid(original):
                raise RuntimeError("原媒体池浏览位置恢复未确认，请核对媒体池。")

    def media(self, path, fingerprint, target):
        return self.media_many({path: fingerprint}, target)[path]

    @timed("查找或导入媒体池素材")
    def media_many(self, sources, target):
        target_id = uid(target)
        keys = {source: _path_key(_verify_file(source, version)) for source, version in sources.items()}
        missing = {key: source for source, key in keys.items() if (target_id, key) not in self._media}
        matches = _clips_by_path(target, missing) if missing else {}
        child_keys = {key for key in missing if not matches[key]}
        if child_keys:
            folders = list(target.GetSubFolderList() or [])
            while folders:
                folder = folders.pop()
                for key, items in _clips_by_path(folder, child_keys).items():
                    matches[key].extend(items)
                folders.extend(folder.GetSubFolderList() or [])
        to_import = {}
        for key, items in matches.items():
            if len(items) > 1:
                raise ValueError(f"任务素材箱中有多份相同路径的素材「{Path(missing[key]).name}」，未选择其一。")
            if items:
                self._media[target_id, key] = items[0]
            else:
                to_import[key] = missing[key]
        if to_import:
            for key, item in self.import_into_task_bin(to_import, target).items():
                self._media[target_id, key] = item
        return {source: self._media[target_id, key] for source, key in keys.items()}

    def import_into_task_bin(self, paths, target):
        import time
        self.require_current(self.reference)
        pool = self.pool
        original = pool.GetCurrentFolder()
        target_id = uid(target)
        try:
            if uid(original) != target_id and not pool.SetCurrentFolder(target):
                time.sleep(0.1)
                if not pool.SetCurrentFolder(target):
                    raise RuntimeError(f"无法进入任务素材箱「{target.GetName()}」。")
            self.require_current(self.reference)
            if uid(pool.GetCurrentFolder()) != target_id:
                pool.SetCurrentFolder(target)
                time.sleep(0.08)
            if uid(pool.GetCurrentFolder()) != target_id:
                raise RuntimeError("媒体池当前素材箱已变化，未导入。")
            imported = {uid(item) for item in pool.ImportMedia(list(map(str, paths.values()))) or []}
            matches = _clips_by_path(target, paths)
            # Resolve can finish indexing large media files a fraction of a second after ImportMedia returns.
            for _attempt in range(5):
                if all(len(items) == 1 and (not imported or uid(items[0]) in imported) for items in matches.values()):
                    break
                time.sleep(0.15)
                matches = _clips_by_path(target, paths)
            for key, items in matches.items():
                if len(items) != 1 or (imported and uid(items[0]) not in imported):
                    raise RuntimeError(f"无法在任务素材箱确认导入「{Path(paths[key]).name}」，未放入时间线。")
            return {key: items[0] for key, items in matches.items()}
        finally:
            self.restore_browser_bin(original, (target,))

    def verify_item(self, item_id, track, start, end, media_id=None, *, item=None):
        if item is None:
            item = self.find(item_id)
        if (item is None or tuple(item.GetTrackTypeAndIndex() or ()) != track
                or Span.read(item) != Span(item_id, start, end)):
            raise RuntimeError("Resolve 读回的片段 ID、轨道或帧范围与计划不符。")
        if media_id is not None and uid(item.GetMediaPoolItem()) != media_id:
            raise RuntimeError("Resolve 读回的媒体池素材与计划不符。")
        return item

    def verify_source(self, span, track, media_id, source_start, source_end, source_rate=None, *, item=None):
        item = self.verify_item(span.id, track, span.start, span.end, media_id, item=item)
        actual = (_integer(item.GetSourceStartFrame()), _integer(item.GetSourceEndFrame()))
        end_matches = actual[1] == source_end
        if not end_matches and source_rate is not None and source_rate != self.rate:
            # Mixed-rate clips can land between two source frames. Resolve can
            # report the adjacent integer when reading back the exclusive end.
            boundary = source_start + (span.end - span.start) * source_rate / self.rate
            end_matches = (abs(actual[1] - source_end) == 1
                           and min(actual[1], source_end) < boundary < max(actual[1], source_end))
        if item.GetClipEnabled() is not True or actual[0] != source_start or not end_matches:
            kind = "画面" if track[0] == "video" else "人声"
            raise RuntimeError(f"「{item.GetName()}」{kind}源帧应为 {source_start}–{source_end}，"
                               f"读回 {actual[0]}–{actual[1]}，或片段未启用。")
        return item

    def restore_landed_picture_end(self, item, picture, voice, audio, media_id, left):
        if item is None or (item.GetStart(True), item.GetEnd(True)) != (picture.start, picture.end - 1):
            return False
        self.require_current(self.reference)
        self.require_writable(VIDEO)
        self.verify_item(picture.id, VIDEO, picture.start, picture.end - 1, media_id, item=item)
        allowed = {picture.id, voice.id}
        if ((audio.GetStart(True), audio.GetEnd(True)) != (picture.start, picture.end)
                or item.GetClipEnabled() is not True or _integer(item.GetSourceStartFrame()) != left
                or any(uid(peer) not in allowed for peer in item.GetLinkedItems() or [])):
            return False
        if any(other.id != picture.id and _intersects(picture.end - 1, picture.end, other)
               for other in self.track_spans(VIDEO)):
            raise RuntimeError("缺少的画面帧已被另一片段占用，已停止补帧。")
        if not item.SetEnd(picture.end, False, False):
            raise RuntimeError("Resolve 无法恢复已核对的最后一帧。")
        if ((item.GetStart(True), item.GetEnd(True)) != (picture.start, picture.end)
                or (audio.GetStart(True), audio.GetEnd(True)) != (voice.start, voice.end)):
            raise RuntimeError("补帧后的画面或同期声位置读回不符。")
        return True

    @timed("链接画面和同期声并核对帧")
    def link_picture_voice(self, placements):
        self.require_current(self.reference)
        restored = set()
        for picture, voice, media_id, left, right, fps in placements:
            audio = self.verify_source(voice, VOICE, media_id, left, right, fps)
            video = self.find(picture.id)
            if self.restore_landed_picture_end(video, picture, voice, audio, media_id, left):
                restored.add(picture.id)
            video = self.verify_source(picture, VIDEO, media_id, left, right, fps, item=video)
            expected = {picture.id, voice.id}
            if not self.timeline.SetClipsLinked([video, audio], True):
                raise RuntimeError("Resolve 未确认本剪口的音画链接。")
            if self.restore_landed_picture_end(video, picture, voice, audio, media_id, left):
                self.verify_source(picture, VIDEO, media_id, left, right, fps, item=video)
                restored.add(picture.id)
            for item, span in ((video, picture), (audio, voice)):
                if ({span.id, *(uid(peer) for peer in item.GetLinkedItems() or [])} != expected
                        or (item.GetStart(True), item.GetEnd(True)) != (picture.start, picture.end)):
                    raise RuntimeError("音画链接或链接后的实际帧边界读回不符。")
        return restored

    def move(self, span, old_track, target, media_id=None, *, offset=0):
        self.require_current(self.reference)
        item = self.verify_item(span.id, old_track, span.start, span.end, media_id)
        if self.timeline.GetIsTrackLocked(*target) is not False:
            raise RuntimeError("移动目的轨道已锁定。")
        start, end = span.start + offset, span.end + offset
        if any(other.id != span.id and _intersects(start, end, other) for other in self.track_spans(target)):
            raise RuntimeError("移动目的轨道已被占用。")
        if not self.timeline.MoveItems([item], {"trackIndex": target[1], "startFrame": start}, False):
            raise RuntimeError("Resolve 未确认移动片段。")
        self.verify_item(span.id, target, start, end, media_id)

    @timed("试排片段转入正式轨")
    def move_trial_group(self, spans, source, target):
        self.require_current(self.reference)
        self.require_writable(target)
        ids = [span.id for span in spans]
        items = self.timeline.GetItemsByUniqueIds(ids) or []
        if (len(items) != len(spans) or any(
                item is None or tuple(item.GetTrackTypeAndIndex() or ()) != source or Span.read(item) != span
                for item, span in zip(items, spans))):
            raise RuntimeError("整组移动前，试排轨或帧位置已变化。")
        if not self.timeline.MoveItems(items, {"trackIndex": target[1], "startFrame": spans[0].start}, False):
            raise RuntimeError("Resolve 未确认移动整组片段。")

    def append_to_trial(self, trial, track, media, cursor, source_start, source_end,
                        expected_frames=None, source_rate=None):
        self.require_current(self.reference)
        before = {span.id for span in self.track_spans(track)}
        if not trial.owns(track):
            raise RuntimeError("临时轨身份已变化。")
        media_id = uid(media)
        try:
            items = self.pool.AppendToTimeline([{
                "mediaPoolItem": media, "startFrame": source_start, "endFrame": source_end,
                "mediaType": 1 if track[0] == "video" else 2,
                "trackIndex": track[1], "recordFrame": cursor,
            }]) or []
        finally:
            # Track the new item on the specific trial track even if the SDK
            # inserted it and then raised or returned an empty result.
            for item in self.items(track):
                item_id = uid(item)
                if (item_id not in before and _integer(item.GetStart()) == cursor
                        and uid(item.GetMediaPoolItem()) == media_id):
                    trial.created.add(item_id)
        if len(items) != 1 or uid(items[0]) not in trial.created or uid(items[0]) in before:
            raise RuntimeError("Resolve 未返回唯一的临时片段。")
        item = items[0]
        span = Span.read(item)
        self.verify_item(span.id, track, cursor, span.end, media_id)
        if item.GetClipEnabled() is not True or _integer(item.GetSourceStartFrame()) != source_start:
            raise RuntimeError("临时片段未启用或原素材起帧不符。")
        actual_end = _integer(item.GetSourceEndFrame())
        if source_rate is not None and expected_frames is None:
            duration = (source_end - source_start) * self.rate / source_rate
            actual_frames = span.end - cursor
            # Use Resolve's choice of either neighbouring frame for a
            # fractional record duration, then make A1 match that exact range.
            if duration // 1 <= actual_frames <= -(-duration // 1):
                expected_frames = actual_frames
            else:
                expected_frames = _nearest(duration)
        if expected_frames is not None and span.end != cursor + expected_frames:
            # Only the verified new trial item may be trimmed. Resolve builds
            # can interpret the append end point inclusively.
            if (actual_end not in (source_end, source_end + 1) or not expected_frames
                    or span.end < cursor + expected_frames):
                raise RuntimeError(f"「{item.GetName()}」试排时长应为 {expected_frames} 帧，"
                                   f"读回 {span.end - cursor} 帧，源终帧 {actual_end}，应为 {source_end}。")
            if span.end > cursor + expected_frames:
                item.SetEnd(cursor + expected_frames, False, False)
                span = Span.read(item)
        self.verify_source(span, track, media_id, source_start, source_end, source_rate)
        if expected_frames is not None and span.end != cursor + expected_frames:
            raise RuntimeError("临时片段的原素材终帧或时间线时长无法核对。")
        return span, media_id

    def numbered_slot(self, task):
        task_id = str(task.get("task_id") or "")
        if not task_id.isascii() or not task_id.isdecimal() or not self.has_a2:
            return None
        ordinal = int(task_id) - self.begin_index
        entries = self.items(MUSIC)
        if not 0 <= ordinal < len(entries):
            return None
        entries = sort_timeline_items(entries)
        item = entries[ordinal]
        from .number_slots import reservation_number
        reserved = reservation_number(item, Path(task.get("task_dir") or ".").parent)
        if reserved is not None and reserved != int(task_id):
            return None
        if reserved is not None and item.GetClipEnabled() is not False:
            raise ValueError(f"任务 {task_id} 的 A2 占位已启用。")
        slot = Span.read_music(item)
        if slot.start != int(slot.start) or slot.end != int(slot.end):
            raise ValueError(f"原版编号第 {task_id} 号的 A2 含子帧边界，已保留原区间。")
        if any(
            item.GetUniqueId() != slot.id and item.GetStart() < slot.end and slot.start < item.GetEnd()
            for item in entries
        ):
            raise ValueError(f"A2 的第 {task_id} 号区间与其他 A2 重叠，无法唯一定位。")
        return slot

    def placeholder(self, task, numbered=None):
        link = task.get("placeholder")
        if link is None and task.get("task_id"):
            task_id = str(task["task_id"])
            name = PLACEHOLDER_PREFIX + task_id
            video = self.items(VIDEO)
            if numbered:
                video = [item for item in video if item.GetStart() < numbered.end and numbered.start < item.GetEnd()]
                if len(video) > 1:
                    raise ValueError(f"原版脚本第 {task['task_id']} 号的 V1 已有多个剪口，已保留原剪辑。")
            matches = []
            for item in video:
                item_name = str(item.GetName() or "").strip()
                if item_name == name:
                    matches.append(item)
                elif numbered and task.get("task_dir") and not item_name.startswith(PLACEHOLDER_PREFIX):
                    media = item.GetMediaPoolItem()
                    source = media.GetClipProperty("File Path") if media else ""
                    if source:
                        path = Path(source).resolve()
                        if path.suffix.lower() not in STILL_SUFFIXES:
                            continue
                        task_dir = Path(task["task_dir"]).resolve()
                        if path.is_relative_to(task_dir):
                            matches.append(item)
                        elif _from_sibling_task(path, task_dir, task_id):
                            if (item.GetStart(), item.GetEnd()) != (numbered.start, numbered.end):
                                raise ValueError("借用的占位图与对应 A2 区间不完全相同，已保留原画面。")
                            if any(voice.GetStart() < numbered.end and numbered.start < voice.GetEnd()
                                   for voice in self.items(VOICE)):
                                raise ValueError("借用的占位图区间已有 A1 同期声，已保留原剪辑。")
                            matches.append(item)
            if len(matches) > 1:
                raise ValueError(f"V1 有多个「{name}」，无法唯一定位，已保留占位。")
            if matches:
                span = Span.read(matches[0])
                if numbered and (span.start, span.end) != (numbered.start, numbered.end):
                    short_at_same_start = numbered.start == span.start and numbered.end < span.end
                    if not short_at_same_start or self.verify_item(
                        numbered.id, MUSIC, numbered.start, numbered.end
                    ).GetClipEnabled() is not False:
                        raise ValueError("V1 占位与原版脚本对应的 A2 区间不一致，已保留占位。")
                return self.placeholder({**task, "placeholder": {
                    "task_key": task["key"], "track": 1, **vars(span),
                }})
            if numbered and video:
                raise ValueError(f"原版脚本第 {task['task_id']} 号的 V1 已有画面，无法确认它是本任务的占位。")
        if not link:
            return None
        if (link.get("task_key") != task["key"] or link.get("track") != 1
                or type(link.get("start")) is not int or type(link.get("end")) is not int
                or not isinstance(link.get("id"), str)):
            raise ValueError("占位关联任务或轨道不符。")
        span = Span(link["id"], link["start"], link["end"])
        item = self.verify_item(span.id, VIDEO, span.start, span.end)
        if any(uid(other) != span.id for other in (item.GetLinkedItems() or [])):
            raise ValueError("占位与其他时间线片段链接，已保留占位。")
        return span

    def check_picture_voice_slot(self, start, end, placeholder=None, moves=(), *, snapshots=None):
        self.require_current(self.reference)
        for track in (VIDEO, VOICE):
            self.require_writable(track)
        shifts = {span.id: offset for _track, span, offset in moves}

        def projected(track):
            for span in snapshots[track] if snapshots is not None else self.track_spans(track):
                offset = shifts.get(span.id, 0)
                yield Span(span.id, span.start + offset, span.end + offset)

        video = [span for span in projected(VIDEO) if not placeholder or span.id != placeholder.id]
        if any(start <= span.end and span.start <= end for span in video):
            raise ValueError("新画面会撞到相邻任务，或与相邻 V1 连成一块。")
        if any(_intersects(start, end, span) for span in projected(VOICE)):
            raise ValueError("新口播会覆盖现有 A1。")

    @timed("扫描插入点之后的轨道并检查链接")
    def following(self, boundary, end, trial, *, distance=None, snapshots=None, empty_range=None):
        # A crossing edit cannot be shifted in full without moving content
        # before the insertion. Timeline markers also cannot follow MoveItems.
        plan = []
        for kind in ("video", "audio", "subtitle"):
            for index in range(1, self.timeline.GetTrackCount(kind) + 1):
                track = (kind, index)
                if trial.owns(track):
                    continue
                if snapshots is not None:
                    # Use the post-trial inventory already checked by the caller.
                    # For other tracks collect bounds and item handles in one pass.
                    positions = snapshots.get(track)
                    items = {}
                    if positions is None:
                        read = Span.read_music if track == MUSIC else Span.bounds
                        items = {read(item): item for item in self.items(track)}
                        positions = set(items)
                        snapshots[track] = positions
                    if empty_range and any(_intersects(*empty_range, span) for span in positions):
                        raise ValueError("相邻任务之间已有片段，不能覆盖现有内容。")
                    if distance == 0:
                        continue
                    candidates = [span for span in positions if span.end > boundary]
                    if not candidates:
                        continue
                    if not items:
                        returned = self.timeline.GetItemsByUniqueIds([span.id for span in candidates]) or []
                        by_id = {uid(item): item for item in returned if item}
                        if by_id.keys() != {span.id for span in candidates}:
                            raise RuntimeError("Resolve 未返回全部后续片段。")
                        items = {span: by_id[span.id] for span in candidates}
                    for span in candidates:
                        if span.start < boundary:
                            raise ValueError("有片段跨过插入边界，无法保持前后内容对齐。")
                        plan.append((track, span, items[span]))
                    continue
                for item in self.items(track):
                    stop = item.GetEnd()
                    if stop < boundary or (track != MUSIC and stop == boundary):
                        continue
                    position = Span.read_music(item, stop) if track == MUSIC else Span.read(item, stop)
                    if position.end <= boundary:
                        continue
                    if position.start < boundary:
                        raise ValueError("有片段跨过扩展边界，无法保持前后内容对齐，已保留占位。")
                    plan.append((track, position, item))
        if not plan:
            return []
        if any(Fraction(str(frame)) + _integer(self.timeline.GetStartFrame()) >= boundary
               for frame in (self.timeline.GetMarkers() or {})):
            raise ValueError("插入点之后有时间线标记，无法确认同步后移，已保留占位。")
        for track in {track for track, _span, _item in plan}:
            if self.timeline.GetIsTrackLocked(*track) is not False:
                raise ValueError(f"{track[0]} {track[1]} 已锁定，无法整体后移，已保留占位。")
        offset = (distance if distance is not None else
                  end - boundary + int(any(track == VIDEO and span.start == boundary for track, span, _item in plan)))
        ids = {span.id for _track, span, _item in plan}
        for _track, span, item in plan:
            if span.start != int(span.start) or span.end != int(span.end):
                raise ValueError("后续 A2 含子帧边界，无法确认安全后移，已保留占位和配乐。")
            if any(uid(linked) not in ids for linked in item.GetLinkedItems() or []):
                raise ValueError("后续片段与插入点之前的片段相连，无法安全后移。")
        return [(track, span, offset)
                for track, span, _item in sorted(plan, key=lambda entry: entry[1].start, reverse=True)]

    @timed("单轨移动及前后核查")
    def shift_track(self, track, spans, offset):
        self.require_current(self.reference)
        if self.timeline.GetIsTrackLocked(*track) is not False:
            raise RuntimeError("后续片段所在轨道已锁定。")
        moving = set(spans)
        before = set(self.track_spans(track))
        if not moving <= before or _target_is_occupied(moving, before - moving, offset):
            raise RuntimeError("后移前轨道内容已变化。")
        items = self.timeline.GetItemsByUniqueIds([span.id for span in spans]) or []
        indexed = {uid(item): item for item in items if item}
        if indexed.keys() != {span.id for span in spans}:
            raise RuntimeError("Resolve 未返回全部后续片段。")
        ordered = sorted(spans, key=lambda span: span.start)
        items = [indexed[span.id] for span in ordered]
        for item, span in zip(items, ordered):
            self.verify_item(span.id, track, span.start, span.end, item=item)
        with measure(f"Resolve 单轨移动 {track[0]} {track[1]} · {len(items)} 个片段"):
            if not self.timeline.MoveItems(items, {"trackIndex": track[1], "startFrame": ordered[0].start + offset}, False):
                raise RuntimeError(f"Resolve 未确认 {track[0]} {track[1]} 的 {len(items)} 个片段整组移动。")
        expected = {Span(span.id, span.start + offset, span.end + offset) for span in spans}
        if set(self.track_spans(track)) != (before - moving) | expected:
            raise RuntimeError(f"{track[0]} {track[1]} 整组移动后的片段 ID 或帧范围无法核对。")

    @timed("后续片段移动及核查合计")
    def shift_following(self, moves, *, snapshots=None):
        if not moves:
            return
        tracks = {}
        offset = moves[0][2]
        for track, span, distance in moves:
            if distance != offset:
                raise ValueError("同步后移中的移动距离不一致。")
            tracks.setdefault(track, []).append(span)
        if len(tracks) > 1 and self._mixed_shift_supported is not False:
            if self.shift_tracks_together(tracks, offset, snapshots=snapshots):
                self._mixed_shift_supported = True
                return
            self._mixed_shift_supported = False
        for track, spans in tracks.items():
            self.shift_track(track, spans, offset)

    def shift_tracks_together(self, tracks, offset, *, snapshots=None):
        self.require_current(self.reference)
        with measure(f"多轨移动前复核 · {len(tracks)} 条轨 · {sum(map(len, tracks.values()))} 个片段"):
            before, after, requested = {}, {}, []
            for track, spans in tracks.items():
                if self.timeline.GetIsTrackLocked(*track) is not False:
                    raise RuntimeError(f"{track[0]} {track[1]} 已锁定，无法同步后移。")
                current = snapshots[track] if snapshots is not None else self.inventory(track)
                moving = set(spans)
                remaining = current - moving
                if not moving <= current or _target_is_occupied(moving, remaining, offset):
                    raise RuntimeError("多轨后移前，轨道范围已变化。")
                before[track] = current
                after[track] = remaining | {Span(span.id, span.start + offset, span.end + offset) for span in moving}
                requested.extend((span, track) for span in spans)
            requested.sort(key=lambda entry: entry[0].start)
            items = self.timeline.GetItemsByUniqueIds([span.id for span, _track in requested]) or []
            indexed = {uid(item): item for item in items if item}
            if indexed.keys() != {span.id for span, _track in requested}:
                raise RuntimeError("Resolve 未返回全部待同步后移的片段。")
            items = [self.verify_item(span.id, track, span.start, span.end, item=indexed[span.id])
                     for span, track in requested]
            self.require_current(self.reference)
        try:
            with measure(f"Resolve 多轨移动 · {len(tracks)} 条轨 · {len(items)} 个片段 · 位移 {offset:+d} 帧"):
                self.timeline.MoveItems(items, {"startFrame": requested[0][0].start + offset}, False)
        except Exception:
            pass
        with measure("多轨移动后读回验证"):
            self.require_current(self.reference)
            observed = {track: self.inventory(track) for track in tracks}
        if observed == after:
            return True
        if observed == before:
            # Some Resolve builds require a destination track. Reuse the
            # verified single-track operation only if the probe moved nothing.
            return False
        raise RuntimeError("Resolve 多轨移动的回执与计划不符，开始恢复原位置。")

    def music_status(self, start, end, *, protected_end=None, ordered_insert=False, retained_short=None):
        if not self.has_a2:
            return "pending", "当前时间线没有 A2，请在 Resolve 补配乐。"
        music = [(Span.read_music(item), item) for item in self.items(MUSIC)]
        touching = [(span, item) for span, item in music
                    if _intersects(start, end if protected_end is None else protected_end, span)]
        if retained_short is not None:
            original = retained_short.original
            if len(touching) != 1 or touching[0][0] != original or original.start != start or original.end >= end:
                raise RuntimeError("保留的 A2 或它所在的范围已变化，无法确认口播放置。")
            item = touching[0][1]
            if (uid(item.GetMediaPoolItem()) != retained_short.media_id
                    or item.GetSourceStartFrame() != retained_short.source_start
                    or item.GetSourceEndFrame() != retained_short.source_end
                    or item.GetClipEnabled() != retained_short.enabled):
                raise RuntimeError("保留的 A2 音源范围或启用状态已变化，无法确认口播放置。")
            return "pending", "已保留原 A2，请补齐并与 V1 起止帧对齐后再批量导出。"
        if touching:
            if len(touching) != 1 or (touching[0][0].start, touching[0][0].end) != (start, end):
                raise ValueError("已有 A2 与新画面的起止帧不同，已保留原位置和配乐。")
            if touching[0][1].GetClipEnabled() is True and self.timeline.GetIsTrackEnabled(*MUSIC) is True:
                return "existing", ""
            return "pending", "已有 A2 处于禁用状态，请核对后再批量导出。"
        if not ordered_insert and any(span.start > start for span, _ in music):
            return "pending", "新增此处 A2 会改变后续编号，已保留原编号。"
        if self.timeline.GetTrackCount("audio") < 2:
            raise RuntimeError("原来存在的 A2 已发生变化。")
        if self.timeline.GetIsTrackLocked(*MUSIC) is not False or self.timeline.GetIsTrackEnabled(*MUSIC) is not True:
            return "pending", "A2 已锁定或禁用，请在 Resolve 补配乐。"
        return "available", ""


    def plan_music_extension(self, placeholder, end):
        touching = [span for span in self.track_spans(MUSIC) if _intersects(placeholder.start, placeholder.end, span)]
        if not touching:
            return None
        if len(touching) != 1 or touching[0].start != placeholder.start or touching[0].end > placeholder.end:
            raise ValueError("原 A2 与这张占位的起止帧不同，无法自动扩展。")
        if self.timeline.GetIsTrackLocked(*MUSIC) is not False:
            raise ValueError("原 A2 已锁定，无法延长。")
        original = touching[0]
        item = self.verify_item(original.id, MUSIC, original.start, original.end)
        enabled = item.GetClipEnabled()
        if original.end != placeholder.end and enabled is not False:
            raise ValueError("原 A2 与这张占位的起止帧不同，无法自动扩展。")
        if any(uid(linked) != original.id for linked in item.GetLinkedItems() or []):
            raise ValueError("原 A2 与其他片段链接，无法安全延长。")
        media = item.GetMediaPoolItem()
        if not media:
            raise ValueError("无法确认原 A2 音源，已保留占位。")
        extra = end - original.end
        remaining = Fraction(str(item.GetRightOffset()))
        extension = MusicExtension(original, end, uid(media), item.GetSourceStartFrame(),
                                   item.GetSourceEndFrame(), enabled)
        if remaining < extra:
            raise MusicSourceTooShort(extension, remaining, extra, self.rate)
        return extension

    @timed("调整原 A2 配乐边界")
    def set_music_extension(self, extension, *, restore=False):
        self.require_current(self.reference)
        original = extension.original
        target = original.end if restore else extension.end
        item = self.find(original.id)
        span = Span.read(item) if item else None
        if (span is None or span.start != original.start or not original.end <= span.end <= extension.end
                or tuple(item.GetTrackTypeAndIndex() or ()) != MUSIC or self.timeline.GetIsTrackLocked(*MUSIC) is not False
                or uid(item.GetMediaPoolItem()) != extension.media_id or item.GetSourceStartFrame() != extension.source_start
                or item.GetClipEnabled() != extension.enabled
                or any(uid(peer) != original.id for peer in item.GetLinkedItems() or [])):
            raise RuntimeError("原 A2 的轨道、素材或入点已变化。")
        if not restore and (span != original or item.GetSourceEndFrame() != extension.source_end
                            or Fraction(str(item.GetRightOffset())) < target - span.end
                            or any(other.id != span.id and _intersects(span.end, target, other)
                                   for other in self.track_spans(MUSIC))):
            raise RuntimeError("原 A2 的可用音频或延长区间已变化。")
        if span.end != target and not item.SetEnd(target, False, False):
            raise RuntimeError("Resolve 未确认原 A2 的新终点。")
        updated = self.verify_item(original.id, MUSIC, original.start, target, extension.media_id)
        source_end = updated.GetSourceEndFrame()
        if ((updated.GetStart(True), updated.GetEnd(True)) != (original.start, target)
                or updated.GetSourceStartFrame() != extension.source_start or updated.GetClipEnabled() != extension.enabled
                or (source_end != extension.source_end if restore else source_end <= extension.source_end)):
            raise RuntimeError("原 A2 延长后的帧范围或源音频读回不符。")


class Trial:
    """Own temporary tracks and keep the original item alive until commit."""

    def __init__(self, edit):
        self.edit = edit
        self.tracks = {}
        self.created = set()
        self.pending_group = None

    def add(self, kind, template=None):
        timeline = self.edit.timeline
        self.edit.require_current(self.edit.reference)
        index = timeline.GetTrackCount(kind) + 1
        subtype = timeline.GetTrackSubType(kind, template) if template else None
        added = timeline.AddTrack(kind, subtype) if subtype else timeline.AddTrack(kind)
        if not added or timeline.GetTrackCount(kind) != index:
            raise RuntimeError("创建临时轨未获确认。")
        track = (kind, index)
        name = "智能剪辑临时-" + uuid4().hex[:10]
        self.tracks[track] = timeline.GetTrackName(*track)
        if (not timeline.SetTrackName(*track, name)
                or timeline.GetTrackName(*track) != name):
            raise RuntimeError("临时轨命名未获确认。")
        self.tracks[track] = name
        if not timeline.SetTrackEnable(*track, False):
            raise RuntimeError("未能禁用临时轨。")
        return track

    def owns(self, track):
        return (track in self.tracks and track[1] <= self.edit.timeline.GetTrackCount(track[0])
                and self.edit.timeline.GetTrackName(*track) == self.tracks[track])

    def remove_created(self):
        edit = self.edit
        for item_id in self.created:
            item = edit.find(item_id)
            if item is not None:
                edit.timeline.DeleteClips([item], False)
                if edit.find(item_id) is not None:
                    raise RuntimeError("未能清除全部本次写入的片段。")

    @timed("清理临时轨")
    def cleanup(self, *, discard_trial_items=False):
        timeline = self.edit.timeline
        for track in reversed(self.tracks):
            self.edit.require_current(self.edit.reference)
            if not self.owns(track) or track[1] != timeline.GetTrackCount(track[0]):
                raise RuntimeError("临时轨身份变化，已保留待人工核对。")
            items = self.edit.items(track)
            if any(uid(item) not in self.created for item in items) or (items and not discard_trial_items):
                raise RuntimeError("临时轨仍有未确认片段，已保留待人工核对。")
            if items:
                timeline.DeleteClips(items, False)
            self.edit.require_current(self.edit.reference)
            if self.edit.items(track) or not timeline.DeleteTrack(*track):
                raise RuntimeError("临时轨清理未确认。")

    def recover_interrupted_group(self):
        """Clear only this in-memory trial before any edits were submitted to production tracks."""
        edit = self.edit
        if not self.tracks:
            return
        manager = edit.resolve.GetProjectManager()
        project = manager.GetCurrentProject()
        if not project or uid(project) != edit.reference["project_id"]:
            raise RuntimeError("清理前 Resolve 工程已切换，保留本次临时轨。")
        previous = project.GetCurrentTimeline()
        returning = previous is not None and uid(previous) != edit.reference["timeline_id"]
        try:
            select_destination(edit.resolve, project, edit.reference)
            edit.require_current(edit.reference)
            if self.pending_group is not None:
                plan, receipts = self.pending_group
                seen = set()
                for track in self.tracks:
                    if not self.owns(track) or edit.timeline.GetIsTrackEnabled(*track) is not False:
                        raise RuntimeError("试排轨身份或禁用状态已变化。")
                    for item in edit.items(track):
                        start = item.GetStart()
                        expected = plan.get((track, start))
                        if (expected is None or uid(item.GetMediaPoolItem()) != expected[1]
                                or item.GetSourceStartFrame() != expected[2]):
                            raise RuntimeError("试排轨内有无法关联到本批的片段。")
                        seen.add(uid(item))
                if not receipts or seen != receipts:
                    raise RuntimeError("无法在目标时间线核对本次试排的全部写入回执。")
                self.created.update(seen)
            self.cleanup(discard_trial_items=True)
        finally:
            current_project = manager.GetCurrentProject()
            if returning and current_project and uid(current_project) == edit.reference["project_id"]:
                current = current_project.GetCurrentTimeline()
                if current and uid(current) == edit.reference["timeline_id"]:
                    if not current_project.SetCurrentTimeline(previous):
                        raise RuntimeError("未能恢复清理前选中的时间线。")
                    restored = current_project.GetCurrentTimeline()
                    if not restored or uid(restored) != uid(previous):
                        raise RuntimeError("清理后未能核对原先选中的时间线。")


def _restore_shifted_tracks(edit, shifted):
    errors = []
    groups = {}
    for track, span, offset in reversed(shifted):
        groups.setdefault((track, offset), []).append(span)
    pending = {}
    for (track, offset), spans in groups.items():
        try:
            edit.require_current(edit.reference)
            current = {span.id: span for span in edit.track_spans(track)}
            moving = []
            for original in spans:
                moved = Span(original.id, original.start + offset, original.end + offset)
                if current.get(original.id) == moved:
                    moving.append(moved)
                elif current.get(original.id) != original:
                    raise RuntimeError(f"片段 {original.id} 已改变轨道或范围。")
            if moving:
                pending.setdefault(offset, []).extend((track, span, -offset) for span in moving)
        except Exception as error:
            errors.append(f"后续 {track[0]} {track[1]} 恢复未确认：{error}")
    for moves in pending.values():
        try:
            edit.shift_following(moves)
        except Exception as error:
            errors.append(f"后续多轨片段恢复未确认：{error}")
    return errors


@timed("失败回滚及读回核对")
def _rollback(trial, placeholder=None, holding=None, shifted=(), music_extension=None):
    edit = trial.edit
    errors = []
    if music_extension is not None:
        try:
            edit.set_music_extension(music_extension, restore=True)
        except Exception as error:
            errors.append(f"原配乐恢复未确认：{error}")
    if placeholder:
        try:
            if edit.find(placeholder.id) is None:
                return [f"占位恢复未确认（原 ID {placeholder.id} 已无法读回）；保留本次已写片段供核对。"]
        except Exception as error:
            return [f"占位恢复未确认（原 ID {placeholder.id}）：{error}"]
    try:
        trial.remove_created()
    except Exception as error:
        errors.append(str(error))
    if placeholder:
        try:
            item = edit.find(placeholder.id)
            if item is not None and tuple(item.GetTrackTypeAndIndex() or ()) == holding:
                edit.move(placeholder, holding, VIDEO)
            edit.verify_item(placeholder.id, VIDEO, placeholder.start, placeholder.end)
        except Exception as error:
            errors.append(f"占位恢复未确认（原 ID {placeholder.id}）：{error}")
    errors.extend(_restore_shifted_tracks(edit, shifted))
    try:
        trial.cleanup(discard_trial_items=True)
    except Exception as error:
        errors.append(str(error))
    return errors


def _source_ranges(edit, task, media_bin, *, skipped_cuts):
    source_media = edit.media_many({cut["source"]: cut["fingerprint"] for cut in task["cuts"]}, media_bin)
    for index, cut in enumerate(task["cuts"]):
        media = source_media[cut["source"]]
        fps = _rate(media.GetClipProperty("FPS"))
        start, end = Fraction(str(cut["start"])) * fps, Fraction(str(cut["end"])) * fps
        left, right = _nearest(start), _nearest(end)
        total = str(media.GetClipProperty("Frames") or "").strip()
        if total.isascii() and total.isdecimal():
            available = int(total)
            # AAC can extend past the last picture frame by a small amount.
            if right - available > 1:
                raise ValueError(f"「{Path(cut['source']).name}」保留区间终点超出视频实际帧数。")
            if 0 < available <= start < end <= available + 1:
                skipped_cuts.append(index)
                continue
            right = min(right, available)
        if not 0 <= left < right:
            raise ValueError(f"「{Path(cut['source']).name}」的第 {index + 1} 个保留区间不足一帧。")
        yield media, left, right, fps
    if len(skipped_cuts) == len(task["cuts"]):
        raise ValueError("没有可放置的画面：保留区间全部落在实际画面之后。")


def _empty_tail_note(skipped_cuts):
    return f"已忽略 {len(skipped_cuts)} 段超出画面的空尾。" if skipped_cuts else ""


@timed("临时轨批量试排及读回")
def _stage_groups(edit, trial, ranges, start, video_track, voice_track, *, group_starts=None):
    tracks = (video_track, voice_track)
    edit.require_current(edit.reference)
    if any(not trial.owns(track) or edit.items(track) for track in tracks):
        raise RuntimeError("无法确认空的临时轨。")
    cursor = start
    entries, plan = [], {}
    for index, (media, left, right, fps) in enumerate(ranges):
        if group_starts and index in group_starts:
            cursor = group_starts[index]
        duration = (right - left) * edit.rate // fps
        if duration < 1:
            return None
        media_id = uid(media)
        for media_type, track in enumerate(tracks, 1):
            entries.append({"mediaPoolItem": media, "startFrame": left, "endFrame": right,
                            "mediaType": media_type, "trackIndex": track[1], "recordFrame": cursor})
            plan[track, cursor] = (cursor + duration, media_id, left, right, fps)
        cursor += duration

    returned = []
    staged = {}
    owned = {}
    edit.require_current(edit.reference)
    try:
        returned = edit.pool.AppendToTimeline(entries) or []
    except Exception:
        # Older SDKs or media types can reject a compound append.
        pass
    finally:
        receipts = {uid(item) for item in returned if item}
        trial.pending_group = (plan, receipts)
        edit.require_current(edit.reference)
        for track in tracks:
            if not trial.owns(track):
                raise RuntimeError("批量试排后临时轨身份已变化。")
            for item in edit.items(track):
                span = Span.read(item)
                key = track, span.start
                expected = plan.get(key)
                media = item.GetMediaPoolItem()
                if span.id in receipts or (expected and media and uid(media) == expected[1]):
                    trial.created.add(span.id)
                    owned[span.id] = item
                staged[key] = span
        trial.pending_group = None
    valid = receipts == owned.keys() and len(receipts) == len(plan) and staged.keys() == plan.keys()
    if valid:
        try:
            pairs = []
            for key, expected in plan.items():
                end, media_id, left, right, fps = expected
                span = staged[key]
                if span.end != end:
                    raise ValueError("批量试排的帧数有差异。")
                edit.verify_source(span, key[0], media_id, left, right, fps)
                if key[0] == voice_track:
                    pairs.append((staged[video_track, span.start], span, media_id, left, right, fps))
            return cursor, pairs
        except (ValueError, RuntimeError):
            pass

    edit.require_current(edit.reference)
    if (owned and not edit.timeline.DeleteClips(list(owned.values()), False)
            or any(not trial.owns(track) or edit.items(track) for track in tracks)):
        raise RuntimeError("无法确认批量试排已清理，已停止写入。")
    trial.created.difference_update(owned)
    return None


@timed("任务原片试排")
def _stage_task(edit, trial, task, start, video_track, voice_track, media_bin, *, skipped_cuts):
    ranges = list(_source_ranges(edit, task, media_bin, skipped_cuts=skipped_cuts))
    if len(ranges) > 1:
        groups = _stage_groups(edit, trial, ranges, start, video_track, voice_track)
        if groups is not None:
            return groups
    return _stage_ranges_serial(edit, trial, ranges, start, video_track, voice_track)


def _stage_ranges_serial(edit, trial, ranges, start, video_track, voice_track):
    cursor = start
    placements = []
    for media, left, right, fps in ranges:
        picture, media_id = edit.append_to_trial(
            trial, video_track, media, cursor, left, right, source_rate=fps
        )
        voice, _ = edit.append_to_trial(trial, voice_track, media, cursor, left, right,
                                       expected_frames=picture.end - cursor, source_rate=fps)
        placements.append((picture, voice, media_id, left, right, fps))
        cursor = picture.end
    return cursor, placements


def _is_tail_batch(edit, tasks):
    if len(tasks) < 3 or any(task.get("placeholder") for task in tasks):
        return False
    count = len(edit.items(MUSIC))
    for task in tasks:
        number = str(task.get("task_id") or "")
        if not number.isascii() or not number.isdecimal() or int(number) < edit.begin_index + count:
            return False
    reserved = {PLACEHOLDER_PREFIX + str(task["task_id"]) for task in tasks}
    return not any(str(item.GetName() or "").strip() in reserved for item in edit.items(VIDEO))


@timed("通过同期声素材目录定位中间空档")
def _middle_gap(edit, tasks):
    if not tasks or any(task.get("placeholder") for task in tasks):
        return None
    directories = [Path(task.get("task_dir") or ".") for task in tasks]
    ids = [str(task.get("task_id") or "") for task in tasks]
    if (any(not number.isascii() or not number.isdecimal() for number in ids)
            or any(not path.is_absolute() or path.name != number for path, number in zip(directories, ids))
            or len({path.parent for path in directories}) != 1):
        return None
    music = sorted(edit.items(MUSIC), key=lambda item: item.GetStart())
    lower, upper = min(map(int, ids)), max(map(int, ids))
    if len(music) < 2 or lower <= edit.begin_index:
        return None
    # Existing A2 determines the outer bounds, but source identity comes from
    # the full A1 range. Counting music clips alone loses skipped task numbers.
    voice = sorted(((item.GetStart(), item) for item in edit.items(VOICE)), key=lambda entry: entry[0])
    starts = [position[0] for position in voice]
    anchor_numbers = {}
    source_numbers = {}
    parent = directories[0].parent.resolve()

    def task_number(item):
        media = item.GetMediaPoolItem()
        source = media.GetClipProperty("File Path") if media else ""
        if not source:
            return None
        if source not in source_numbers:
            path = Path(_path_key(source))
            number = None
            if path.is_relative_to(parent):
                parts = path.relative_to(parent).parts
                if len(parts) > 1 and parts[0].isascii() and parts[0].isdecimal():
                    number = int(parts[0])
            source_numbers[source] = number
        return source_numbers[source]

    def read_anchor(index):
        if index in anchor_numbers:
            return anchor_numbers[index]
        left, right = music[index].GetStart(), music[index].GetEnd()
        pos = bisect_left(starts, left)
        if pos and voice[pos - 1][1].GetEnd() > left:
            return None
        current = left
        owners = set()
        while pos < len(voice) and voice[pos][0] < right:
            start, item = voice[pos]
            end = item.GetEnd()
            if start != current or end <= start or end > right:
                return None
            owners.add(task_number(item))
            current = end
            pos += 1
        if current != right or len(owners) != 1:
            return None
        number = next(iter(owners))
        anchor_numbers[index] = number
        return number

    index = min(lower - edit.begin_index, len(music) - 1)
    while 0 <= index < len(music):
        number = read_anchor(index)
        if number is None or lower <= number <= upper:
            return None
        if number < lower:
            index += 1
            continue
        if not index:
            return None
        previous = read_anchor(index - 1)
        if previous is None:
            return None
        if previous > upper:
            index -= 1
            continue
        if previous >= lower:
            return None
        left = Span.read_music(music[index - 1])
        right = Span.read_music(music[index])
        if left.end > right.start or left.end != int(left.end) or right.start != int(right.start):
            raise ValueError("相邻任务的 A2 边界重叠或包含子帧，无法确认插入位置。")
        reserved = {PLACEHOLDER_PREFIX + number for number in ids}
        if any(str(item.GetName() or "").strip() in reserved for item in edit.items(VIDEO)):
            return None
        wanted = set(map(int, ids))
        duplicates = {owner for _start, item in voice if (owner := task_number(item)) in wanted}
        if duplicates:
            numbers = "、".join(map(str, sorted(duplicates)))
            raise ValueError(f"任务 {numbers} 已有同期声在时间线上，未重复插入。")
        return (previous, number, left, right)
    return None


@timed("整批插入或尾部追加")
def _tail_batch(edit, tasks, *, middle=None):
    """Try one verified batch placement on two isolated tracks."""
    if middle is None and not _is_tail_batch(edit, tasks):
        return None
    trial = Trial(edit)
    shifted = []
    before = None
    commit_started = False
    try:
        edit.require_current(edit.reference)
        for track in (VIDEO, VOICE):
            edit.require_writable(track)
        head, tail = _integer(edit.timeline.GetStartFrame()), _integer(edit.timeline.GetEndFrame())
        before = edit.production_spans()
        if any(span.end > tail for spans in before.values() for span in spans):
            if middle:
                raise RuntimeError("Resolve 返回的末帧早于轨道内容，无法核对中间插入位置。")
            return None
        gap = max(1, _nearest(edit.rate * APPEND_GAP_SECONDS))
        cursor = (int(middle[2].end) + gap if middle else
                  tail + gap if tail > head else head)
        ranges, group_starts, prepared, skipped_by_task = [], {}, [], {}
        for task in tasks:
            task_dir = Path(task.get("task_dir") or ".").resolve()
            for cut in task["cuts"]:
                path = _verify_file(cut["source"], cut["fingerprint"])
                if not path.resolve().is_relative_to(task_dir):
                    raise ValueError(f"原素材「{path.name}」不在对应的任务目录。")
            skipped = skipped_by_task[task["key"]] = []
            source_ranges = list(_source_ranges(edit, task, edit.task_bin(str(task_dir)), skipped_cuts=skipped))
            durations = [(right - left) * edit.rate // fps for _media, left, right, fps in source_ranges]
            if not durations or min(durations) < 1:
                raise ValueError("至少有一个保留区间不足一帧。")
            group_starts[len(ranges)] = cursor
            ranges.extend(source_ranges)
            end = cursor + sum(durations)
            prepared.append((task, task_dir, cursor, end, durations))
            cursor = end + gap
        if _integer(edit.timeline.GetEndFrame()) != tail:
            raise RuntimeError("试排期间时间线末尾已变化。")
        video_track, voice_track = trial.add("video"), trial.add("audio", 1)
        staged = _stage_groups(edit, trial, ranges, min(group_starts.values()), video_track, voice_track,
                               group_starts=group_starts)
        if not staged:
            if middle is None:
                trial.cleanup()
                return None
            clips, retried = [], []
            index, cursor = 0, prepared[0][2]
            for task, directory, _start, _end, durations in prepared:
                end, pieces = _stage_ranges_serial(edit, trial, ranges[index:index + len(durations)],
                                                   cursor, video_track, voice_track)
                index += len(durations)
                retried.append((task, directory, cursor, end,
                                [picture.end - picture.start for picture, *_rest in pieces]))
                clips.extend(pieces)
                cursor = end + gap
            prepared = retried
        else:
            _, clips = staged
        for task in tasks:
            for cut in task["cuts"]:
                _verify_file(cut["source"], cut["fingerprint"])
        if edit.production_spans() != before:
            raise RuntimeError("试排时正式轨道发生变化。")
        expected = {track: spans.copy() for track, spans in before.items()}
        if middle:
            left_number, right_number, left, right = middle
            edit.verify_item(left.id, MUSIC, left.start, left.end)
            edit.verify_item(right.id, MUSIC, right.start, right.end)
            start, end = prepared[0][2], prepared[-1][3]
            gap_end = min(end, right.start)
            distance = max(0, end + gap - int(right.start))
            snapshots = before.copy()
            plan = edit.following(right.start, right.start + distance, trial, distance=distance, snapshots=snapshots,
                                  empty_range=(start, gap_end) if start < gap_end else None)
            edit.check_picture_voice_slot(start, end, moves=plan, snapshots=snapshots)
            shifted.extend(plan)
            commit_started = bool(shifted)
            edit.shift_following(plan, snapshots=snapshots)
            for track, span, offset in shifted:
                if track in expected:
                    expected[track].remove(span)
                    expected[track].add(Span(span.id, span.start + offset, span.end + offset))
        edit.require_current(edit.reference)
        commit_started = True
        edit.move_trial_group([clip[0] for clip in clips], video_track, VIDEO)
        edit.move_trial_group([clip[1] for clip in clips], voice_track, VOICE)
        restored = edit.link_picture_voice(clips)
        if edit.production_spans(trial.created) != expected:
            raise RuntimeError("提交后读回的原有轨道内容已变化。")
    except Exception as error:
        if isinstance(error, TimelineContextChanged) and not commit_started:
            message = f"整批在试排阶段中止，尚未写入正式 V1／A1。{error}"
            recovery_unconfirmed = False
            if trial.tracks:
                try:
                    if not error.timeline_switched:
                        raise RuntimeError("本次临时轨需要在目标时间线核对。")
                    trial.recover_interrupted_group()
                except Exception as cleanup_error:
                    recovery_unconfirmed = True
                    message += f" 临时轨清理未确认。{cleanup_error}"
                else:
                    message += " 本次临时轨已清理，可以重新提交。"
            return [{"key": task["key"], "label": task["label"], "state": "failed", "message": message,
                     "recovery_unconfirmed": recovery_unconfirmed} for task in tasks]
        try:
            edit.require_current(edit.reference)
            recovery = _rollback(trial, shifted=shifted)
            if before is not None and (trial.created or shifted) and edit.production_spans() != before:
                recovery.append("原有轨道状态与开工前不一致。")
        except Exception as cleanup_error:
            recovery = [str(cleanup_error)]
        if not recovery and middle is None:
            return None
        if not recovery:
            return [{"key": task["key"], "label": task["label"], "state": "failed",
                     "message": str(error), "recovery_unconfirmed": False} for task in tasks]
        task = tasks[0]
        return [{"key": task["key"], "label": task["label"], "state": "failed",
                 "message": "；".join([str(error), *recovery]), "recovery_unconfirmed": True}]

    status = "available" if (edit.has_a2 and edit.timeline.GetIsTrackEnabled(*MUSIC) is True
                             and edit.timeline.GetIsTrackLocked(*MUSIC) is False) else "pending"
    notes = [] if status == "available" else ["A2 关闭、锁定或不存在，请补配乐后再批量导出。"]
    placement_note = "已追加到末尾。"
    if middle:
        placement_note = f"已插入任务 {left_number} 和 {right_number} 之间。"
        notes = ["请按任务顺序补齐各自的 A2 后再批量导出。"]
    recovery = False
    try:
        trial.cleanup()
    except Exception as error:
        notes.append(str(error))
        recovery = True
    rows = []
    offset = 0
    for task_index, (task, directory, start, end, duration) in enumerate(prepared):
        items = clips[offset:offset + len(duration)]
        offset += len(duration)
        repaired = sum(item[0].id in restored for item in items)
        task_notes = [*notes, f"已自动补齐 {repaired} 个单帧画面断口。"] if repaired else notes
        skipped = skipped_by_task[task["key"]]
        if skipped:
            task_notes = [*task_notes, _empty_tail_note(skipped)]
        rows.append({"key": task["key"], "label": task["label"], "state": "placed",
                     "start": start, "end": end, "duration_seconds": float((end - start) / edit.rate),
                     "video_ids": [item[0].id for item in items], "audio_ids": [item[1].id for item in items],
                     "music": status, "message": "；".join([placement_note, *task_notes]),
                     "task_dir": str(directory), "cut_frames": duration, "shifted_count": len(shifted) if task_index == 0 else 0,
                     "skipped_cuts": skipped,
                     "source_ranges": [(item[3], item[4], str(item[5])) for item in items],
                     "recovery_unconfirmed": recovery})
        if middle:
            rows[-1]["middle_music"] = {"task_id": int(task["task_id"]), "right_id": right.id, "begin": edit.begin_index}
    return rows


@timed("单任务放置")
def apply_task(edit, task, *, keep_short_music=False):
    trial = Trial(edit)
    placeholder = holding = None
    extended_music = None
    music_extension = None
    retained_short = None
    shortage_note = ""
    shifted = []
    skipped_cuts = []
    try:
        edit.require_current(edit.reference)
        numbered = edit.numbered_slot(task) if not task.get("placeholder") else None
        placeholder = edit.placeholder(task, numbered)
        from .number_slots import reservation_number
        root = Path(task.get("task_dir") or ".").parent
        reserved = edit.find(numbered.id) if numbered else None
        if reserved is not None and reservation_number(reserved, root) is None:
            reserved = None
        timeline_start = _integer(edit.timeline.GetStartFrame())
        timeline_end = _integer(edit.timeline.GetEndFrame())
        start = (placeholder or numbered).start if (placeholder or numbered) else (
            timeline_end + max(1, _nearest(edit.rate * APPEND_GAP_SECONDS))
            if timeline_end > timeline_start else timeline_start
        )
        for track in (VIDEO, VOICE):
            edit.require_writable(track)
        task_dir = Path(task.get("task_dir") or ".").resolve()
        for cut in task["cuts"]:
            source = _verify_file(cut["source"], cut["fingerprint"])
            if not source.resolve().is_relative_to(task_dir):
                raise ValueError(f"原素材「{source.name}」不在该任务目录下，无法安全归档。")
        media_bin = edit.task_bin(task.get("task_dir"))
        ignored = {placeholder.id} if placeholder else set()
        before = edit.production_spans(ignored)
        video_track, voice_track = trial.add("video"), trial.add("audio", 1)
        if placeholder:
            holding = trial.add("video")
        end, placements = _stage_task(edit, trial, task, start, video_track, voice_track, media_bin,
                                      skipped_cuts=skipped_cuts)
        if numbered and edit.numbered_slot(task) != numbered:
            raise RuntimeError("试排后原版脚本对应的 A2 编号或边界已变化。")
        if placeholder and edit.placeholder(task, numbered) != placeholder:
            raise RuntimeError("试排后占位关联已变化，未替换占位。")
        versions = {cut["source"]: cut["fingerprint"] for cut in task["cuts"]}
        for source, signature in versions.items():
            _verify_file(source, signature)
        if placeholder and end > (numbered.end if numbered else placeholder.end):
            try:
                music_extension = edit.plan_music_extension(placeholder, end)
            except MusicSourceTooShort as error:
                if error.extension.enabled is not False and not keep_short_music:
                    raise ValueError(f"{error}已保留占位与配乐。可勾选「已启用的配乐不足时也先放置口播」再提交。") from error
                retained_short = error.extension
                shortage_note = str(error)
        if reserved and not placeholder and end > numbered.end:
            retained_short = MusicExtension(
                numbered, end, uid(reserved.GetMediaPoolItem()),
                reserved.GetSourceStartFrame(), reserved.GetSourceEndFrame(), False,
            )
        if placeholder and end > placeholder.end:
            plan = edit.following(placeholder.end, end, trial)
            edit.check_picture_voice_slot(start, end, placeholder, plan)
            shifted.extend(plan)
            edit.shift_following(plan)
            for track, span, offset in plan:
                if track in before:
                    before[track].remove(span)
                    before[track].add(Span(span.id, span.start + offset, span.end + offset))
        if music_extension:
            extended_music = music_extension
            edit.set_music_extension(extended_music)
            old = extended_music.original
            before[MUSIC].remove(old)
            before[MUSIC].add(Span(old.id, old.start, end))
        edit.check_picture_voice_slot(start, end, placeholder)
        music_check = {"protected_end": max(end, placeholder.end) if placeholder else end,
                       "retained_short": retained_short}
        edit.music_status(start, end, **music_check)
        if placeholder:
            edit.move(placeholder, VIDEO, holding)
        edit.move_trial_group([placement[0] for placement in placements], video_track, VIDEO)
        edit.move_trial_group([placement[1] for placement in placements], voice_track, VOICE)
        restored = edit.link_picture_voice(placements)
        if edit.production_spans(ignored | trial.created) != before:
            raise RuntimeError("读回发现已有片段或 A2 在提交期间变化。")
        music, message = edit.music_status(start, end, **music_check)
        if placeholder:
            old = edit.verify_item(placeholder.id, holding, placeholder.start, placeholder.end)
            if not edit.timeline.DeleteClips([old], False) or edit.find(placeholder.id) is not None:
                raise RuntimeError("Resolve 未确认非波纹移除占位。")
    except Exception as error:
        recovery = _rollback(trial, placeholder, holding, shifted, music_extension=extended_music)
        return {"state": "failed", "message": "；".join([str(error), *recovery]),
                "recovery_unconfirmed": bool(recovery)}

    cleanup = ""
    try:
        trial.cleanup()
    except Exception as error:
        cleanup = str(error)
    placement_note = "没有对应的 A2 编号或明确占位，已追加到末尾。" if not (placeholder or numbered) and task.get("task_id") else ""
    restored_note = f"已自动补齐 {len(restored)} 个单帧画面断口。" if restored else ""
    music_note = "已延长原 A2，与新画面逐帧对齐。" if extended_music else ""
    return {
        "state": "placed", "start": start, "end": end,
        "duration_seconds": float((end - start) / edit.rate),
        "video_ids": [placement[0].id for placement in placements],
        "audio_ids": [placement[1].id for placement in placements],
        "music": music, "message": "；".join(filter(None, (placement_note, restored_note, music_note,
                                                         shortage_note, _empty_tail_note(skipped_cuts),
                                                         message, cleanup))),
        "shifted_count": len(shifted),
        "task_dir": str(task_dir),
        "cut_frames": [picture.end - picture.start for picture, *_rest in placements],
        "skipped_cuts": skipped_cuts,
        "source_ranges": [(left, right, str(rate)) for _picture, _voice, _media, left, right, rate in placements],
        "recovery_unconfirmed": bool(cleanup),
    }


@timed("新增 A2 配乐")
def place_music(edit, placed, music):
    trial = Trial(edit)
    start, end = placed["start"], placed["end"]
    try:
        edit.require_current(edit.reference)
        for track, ids in ((VIDEO, placed["video_ids"]), (VOICE, placed["audio_ids"])):
            spans = sorted((span for span in edit.track_spans(track) if _intersects(start, end, span)),
                           key=lambda span: span.start)
            if (not spans or [span.id for span in spans] != ids
                    or spans[0].start != start or spans[-1].end != end
                    or any(left.end != right.start for left, right in zip(spans, spans[1:]))):
                raise RuntimeError("配乐前发现 V1 或 A1 已变化。")
        ordered_insert = False
        if proof := placed.get("middle_music"):
            timeline_music = sort_timeline_items(edit.items(MUSIC))
            earlier = [item for item in timeline_music if item.GetEnd() <= start]
            following = [item for item in timeline_music if item.GetStart() >= end]
            ordered_insert = (len(earlier) + proof.get("begin", EXPORT_DEFAULTS["begin_index"]) == proof["task_id"]
                              and bool(following) and uid(following[0]) == proof["right_id"])
        status, reason = edit.music_status(start, end, ordered_insert=ordered_insert)
        if status != "available":
            return {"music": status, "message": reason}
        edit.require_writable(MUSIC)
        existing = set(edit.track_spans(MUSIC))
        music_start = Fraction(str(music["source_in_seconds"]))
        available = Fraction(str(music["available_seconds"]))
        if music_start < 0 or available <= 0:
            raise ValueError("共享音乐返回了无效的可用区间。")
        left = -(-music_start * edit.rate // 1)
        right = left + end - start
        if Fraction(right, 1) / edit.rate > music_start + available:
            raise ValueError("共享音乐在帧对齐后长度不足。")
        _verify_file(music["source_path"], music["source_fingerprint"])
        media = edit.media(music["source_path"], music["source_fingerprint"], edit.task_bin(placed.get("task_dir")))
        track = trial.add("audio", 2)
        span, media_id = edit.append_to_trial(trial, track, media, start, left, right, end - start)
        _verify_file(music["source_path"], music["source_fingerprint"])
        if ordered_insert:
            earlier_now = [span for span in edit.track_spans(MUSIC) if span.end <= start]
            if {span.id for span in earlier_now} != {uid(item) for item in earlier}:
                raise RuntimeError("插入配乐前，已有 A2 编号已变化。")
        if edit.music_status(start, end, ordered_insert=ordered_insert)[0] != "available":
            raise RuntimeError("音乐写入前 A2 已变化。")
        edit.move(span, track, MUSIC, media_id)
        edit.verify_source(span, MUSIC, media_id, left, right)
        if (set(edit.track_spans(MUSIC)) != existing | {span}
                or edit.music_status(start, end)[0] != "existing"):
            raise RuntimeError("A2 读回没有完全覆盖 V1。")
    except Exception as error:
        recovery = _rollback(trial)
        return {"music": "pending", "message": "；".join([str(error), *recovery]),
                "recovery_unconfirmed": bool(recovery)}
    try:
        trial.cleanup()
    except Exception as error:
        return {"music": "added", "message": str(error), "recovery_unconfirmed": True}
    return {"music": "added", "message": ""}


@timed("批量新增 A2 配乐")
def place_music_batch(edit, entries):
    results = {}
    uncertainty = False
    for entry in entries:
        placed = entry["placed"]
        key = placed["key"]
        if uncertainty:
            results[key] = {"music": "pending", "message": "前一任务配乐恢复未确认，已停止后续配乐。"}
            continue
        result = place_music(edit, placed, entry["music"])
        results[key] = result
        uncertainty = bool(result.get("recovery_unconfirmed"))
    return results


def _caption_text(text):
    return " ".join(str(text or "").split())


@timed("读取字幕轨")
def _read_captions(edit, previous=None, *, include_text=True):
    positions, items = {}, {}
    for index in range(1, edit.timeline.GetTrackCount("subtitle") + 1):
        for item in edit.items(("subtitle", index)):
            span = Span.bounds(item)
            # During a native append, only new captions need their text read
            # back. For every prior caption we still check its ID and bounds.
            prior = previous.get(span.id) if previous is not None else None
            if prior is None and include_text and _integer(item.GetDuration()) != span.end - span.start:
                raise ValueError("Resolve 返回的字幕起止帧与时长不一致。")
            text = prior[3] if prior is not None else (_caption_text(item.GetName()) if include_text else None)
            positions[span.id] = (index, span.start, span.end, text)
            items[span.id] = item
    return positions, items


def _current_picture_range(edit, placed):
    video, voice = [], []
    for track, ids, spans in ((VIDEO, placed["video_ids"], video), (VOICE, placed["audio_ids"], voice)):
        for identifier in ids:
            item = edit.find(identifier)
            if item is None or tuple(item.GetTrackTypeAndIndex() or ()) != track:
                raise RuntimeError("V1 或 A1 片段已变化，无法定位字幕。")
            spans.append(Span.read(item))
    ranges = [(span.start, span.end) for span in video]
    if (not ranges or ranges != [(span.start, span.end) for span in voice]
            or [end - start for start, end in ranges] != placed["cut_frames"]
            or any(left[1] != right[0] for left, right in zip(ranges, ranges[1:]))):
        raise RuntimeError("V1 和 A1 已变化或剪口不连续，无法定位字幕。")
    return ranges[0][0], ranges[-1][1]


@timed("字幕落轨及验证")
def _place_captions(edit, placed, media, cues, *, direct=False, before=None):
    """Stage SRT cues at the timeline end, then move the verified group as one edit."""
    timeline = edit.timeline
    edit.require_current(edit.reference)
    if before is None:
        before, _ = _read_captions(edit, include_text=False)
    initial_tracks = timeline.GetTrackCount("subtitle")
    created = set()
    append_started = new_track = False
    placements = placed if isinstance(placed, list) else [placed]

    def picture_ranges():
        return [_current_picture_range(edit, row) for row in placements]

    try:
        ranges = picture_ranges()
        if len(placements) > 1 and ranges != [(row["start"], row["end"]) for row in placements]:
            raise ValueError("批量字幕生成后任务位置已变化。")
        start, end = ranges[0][0], ranges[-1][1]
        relative = [(left, right, _caption_text(text)) for left, right, text in cues]
        if (not relative or any(not 0 <= left < right <= end - start or not text
                                for left, right, text in relative)
                or any(previous[1] > following[0] for previous, following in zip(relative, relative[1:]))
                or (len(ranges) > 1 and any(not any(a <= start + left < start + right <= b for a, b in ranges)
                                            for left, right, _text in relative))):
            raise ValueError("字幕时间超出 V1 或存在重叠。")
        if initial_tracks == 0:
            try:
                added = timeline.AddTrack("subtitle")
            finally:
                new_track = timeline.GetTrackCount("subtitle") == 1
            if not added or not new_track:
                raise RuntimeError("Resolve 未确认新建字幕轨。")
        enabled = [i for i in range(1, timeline.GetTrackCount("subtitle") + 1)
                   if timeline.GetIsTrackEnabled("subtitle", i) is True]
        if len(enabled) != 1:
            raise ValueError("需要一条已启用的字幕轨。")
        target = enabled[0]
        edit.require_writable(("subtitle", target))
        if timeline.GetIsTrackLocked("subtitle", 1) is not False:
            raise ValueError("第一条字幕轨已锁定，无法安全暂放字幕。")
        expected = [(target, start + left, start + right, text) for left, right, text in relative]
        overlapping = []
        for identifier, (track, left, right, _text) in before.items():
            if track == target and any(a < right and left < b for a, b in ranges):
                item = edit.find(identifier)
                if item is None:
                    raise RuntimeError("字幕核对期间原有片段已变化。")
                overlapping.append((track, left, right, _caption_text(item.GetName())))
        overlapping.sort()
        if overlapping == expected:
            return {"subtitle": "placed", "subtitle_note": "已有相同字幕，保留原字幕。",
                    "subtitle_track": target}
        if overlapping:
            raise ValueError("该任务区间已有字幕，已保留原字幕。")

        edit.require_current(edit.reference)
        if direct:
            tail = max((pos[2] for pos in before.values() if pos[0] == 1),
                       default=_integer(timeline.GetStartFrame()))
            if target != 1 or start < tail:
                raise ValueError("现有字幕轨不适合直接追加。")
            anchor = start
            request = [media]
        else:
            tail = _integer(timeline.GetEndFrame())
            if tail < end or any(pos[2] > tail for pos in before.values()):
                raise RuntimeError("Resolve 未确认时间线末尾，无法安全暂放字幕。")
            anchor = tail
            request = [{"mediaPoolItem": media, "trackIndex": 1, "recordFrame": tail}]
        staged_positions = {(anchor + left, anchor + right, text) for left, right, text in relative}
        returned = []
        append_started = True
        try:
            with measure(f"Resolve 写入字幕 · {len(relative)} 条"):
                returned = edit.pool.AppendToTimeline(request) or []
        finally:
            edit.require_current(edit.reference)
            staged, staged_items = _read_captions(edit, previous=before)
            new_positions = {identifier: pos for identifier, pos in staged.items() if identifier not in before}
            returned_ids = {uid(item) for item in returned}
            source_tracks = {pos[0] for pos in new_positions.values()}
            created.update(identifier for identifier, pos in new_positions.items()
                           if identifier in returned_ids or pos[1:] in staged_positions)
            if returned_ids & new_positions.keys() and len(source_tracks) == 1:
                observed = sorted(pos[1:] for pos in new_positions.values())
                actual_anchor = observed[0][0] - relative[0][0]
                same_group = [(left - actual_anchor, right - actual_anchor, text)
                              for left, right, text in observed] == relative
                rounded_group = len(observed) == len(relative) and all(
                    text == expected_text and abs(left - (anchor + expected_left)) <= 1
                    and abs(right - (anchor + expected_right)) <= 1 and left >= tail
                    for (left, right, text), (expected_left, expected_right, expected_text) in zip(observed, relative)
                )
                if same_group or rounded_group:
                    created.update(new_positions)
        if (staged != before | new_positions or not returned_ids or not returned_ids <= created
                or len(new_positions) != len(expected) or new_positions.keys() != created
                or {pos[1:] for pos in new_positions.values()} != staged_positions
                or len(source_tracks) != 1):
            raise RuntimeError("Resolve 暂放的字幕文字或帧范围与 SRT 不符。")
        if direct:
            if source_tracks != {target} or picture_ranges() != ranges:
                raise RuntimeError("直接追加的字幕轨或任务位置未获确认。")
            return {"subtitle": "placed", "subtitle_note": f"字幕已对齐本任务 V1 起点（字幕轨 {target}）。",
                    "subtitle_track": target}
        items = [staged_items[identifier] for identifier in sorted(created, key=new_positions.__getitem__)]
        edit.require_current(edit.reference)
        if picture_ranges() != ranges:
            raise RuntimeError("暂放字幕时 V1 或 A1 位置已变化。")
        with measure(f"Resolve 移动字幕 · {len(items)} 条"):
            if not timeline.MoveItems(items, {"trackIndex": target, "startFrame": expected[0][1]}, False):
                raise RuntimeError("Resolve 未确认字幕移动。")
        edit.require_current(edit.reference)
        after, _ = _read_captions(edit, previous=before)
        if (after != before | dict(zip((uid(item) for item in items), expected))
                or picture_ranges() != ranges):
            raise RuntimeError("移动后读回的字幕轨、文字或帧范围与任务不符。")
        return {"subtitle": "placed", "subtitle_note": f"字幕已对齐本任务 V1 起点（字幕轨 {target}）。",
                "subtitle_track": target}
    except Exception as error:
        recovery = ""
        if append_started or new_track:
            try:
                edit.require_current(edit.reference)
                positions, items = _read_captions(edit, include_text=False)
                cleanup = [items[identifier] for identifier in created if identifier in positions]
                if cleanup and not timeline.DeleteClips(cleanup, False):
                    raise RuntimeError("Resolve 未确认清理本次新增字幕")
                if _read_captions(edit, previous=before, include_text=False)[0] != before:
                    raise RuntimeError("读回字幕与写入前不一致")
                if new_track and (timeline.GetTrackCount("subtitle") != 1
                                  or not timeline.DeleteTrack("subtitle", 1)):
                    raise RuntimeError("未能清理本次创建的空字幕轨")
                if timeline.GetTrackCount("subtitle") != initial_tracks:
                    raise RuntimeError("字幕轨数量与写入前不一致")
            except Exception as cleanup_error:
                recovery = f" 字幕恢复未确认，请在 Resolve 核对：{cleanup_error}"
        return {"subtitle": "media_pool", "subtitle_note": f"字幕未自动落轨，SRT 已入素材箱。{error}{recovery}",
                "recovery_unconfirmed": bool(recovery)}


def _import_task_subtitle(edit, entry):
    task_dir = Path(entry["task_dir"]).resolve(strict=True)
    if Path(entry["placed"]["task_dir"]).resolve(strict=True) != task_dir:
        raise ValueError("SRT 与时间线任务目录不一致。")
    path = _verify_file(entry["source"], entry["fingerprint"]).resolve()
    if path.suffix.casefold() != ".srt" or path.parent.parent != task_dir:
        raise ValueError("SRT 不在当前任务的结果目录中，未导入媒体池。")
    target = edit.ensure_child_bin(edit.task_bin(str(task_dir)), path.parent.name)
    return target, edit.media(path, entry["fingerprint"], target)


def _apply_batch_srt(edit, target, path, placed, cues, *, direct=False, before=None):
    media = None
    report = {"subtitle": "media_pool", "subtitle_note": "批量字幕暂放失败。"}
    try:
        media = edit.media(path, _version(path), target)
        report = _place_captions(edit, placed, media, cues, direct=direct, before=before)
    except (OSError, ValueError, RuntimeError) as error:
        report["subtitle_note"] = f"批量字幕暂放失败：{error}"
    finally:
        if media is not None:
            try:
                edit.require_current(edit.reference)
                if not edit.pool.DeleteClips([media]) or _clips_at_path(target, _path_key(path)):
                    raise RuntimeError("合并字幕临时素材未能移除。")
            except Exception as error:
                report.update(recovery_unconfirmed=True,
                              subtitle_note=f"{report['subtitle_note']} {error}")
    return report


def _direct_batch_srt(edit, target, path, placed, cues, before):
    timeline = edit.timeline
    active = [index for index in range(1, timeline.GetTrackCount("subtitle") + 1)
              if timeline.GetIsTrackEnabled("subtitle", index) is True]
    if active and active != [1]:
        return None
    tail = max((pos[2] for pos in before.values() if pos[0] == 1),
               default=_integer(timeline.GetStartFrame()))
    offset = placed[0]["start"] - tail
    if offset < 0:
        return None
    # With plain AppendToTimeline, Resolve interprets cue times from the
    # current subtitle tail. The regular staged route handles other tracks.
    direct_path = path.with_name("直接落轨字幕.srt")
    with direct_path.open("x", encoding="utf-8-sig") as stream:
        for index, (left, right, text) in enumerate(cues, 1):
            start = format_srt_time(float((left + offset) / edit.rate))
            end = format_srt_time(float((right + offset) / edit.rate))
            stream.write(f"{index}\n{start} --> {end}\n{text}\n\n")
    return _apply_batch_srt(edit, target, direct_path, placed, cues, direct=True, before=before)


def _subtitle_batch(edit, entries, combined):
    results = {}
    prepared = []
    for entry in entries:
        key = entry["placed"]["key"]
        try:
            target, item = _import_task_subtitle(edit, entry)
            prepared.append((key, entry, target, item))
        except (OSError, ValueError, RuntimeError) as error:
            results[key] = {"subtitle": "saved", "subtitle_note": str(error)}
    if combined and len(prepared) == len(entries) and len(entries) > 1:
        _, first, target, _ = prepared[0]
        path = _verify_file(combined["source"], combined["fingerprint"]).resolve()
        if (path.suffix.casefold() != ".srt" or path.parent.parent != Path(first["source"]).resolve().parent
                or not path.parent.name.startswith(".resolve_subtitle_batch_")):
            raise ValueError("合并字幕不在本批的临时目录中。")
        placed = [entry["placed"] for entry in entries]
        origin = placed[0]["start"]
        cues = [(row["start"] - origin + left, row["start"] - origin + right, text)
                for entry, row in zip(entries, placed) for left, right, text in entry["cues"]]
        before, _ = _read_captions(edit, include_text=False)
        try:
            report = _direct_batch_srt(edit, target, path, placed, cues, before)
        except OSError:
            report = None
        if report is None or (report["subtitle"] != "placed" and not report.get("recovery_unconfirmed")):
            report = _apply_batch_srt(edit, target, path, placed, cues, before=before)
        if report["subtitle"] == "placed" or report.get("recovery_unconfirmed"):
            results.update((key, {"subtitle_media_id": uid(item), **report})
                           for key, _entry, _target, item in prepared)
            return results
    uncertainty = False
    for key, entry, _target, item in prepared:
        if uncertainty:
            results[key] = {"subtitle": "media_pool", "subtitle_note": "前一任务字幕恢复未确认。"}
            continue
        result = _place_captions(edit, entry["placed"], item, entry["cues"])
        results[key] = {"subtitle_media_id": uid(item), **result}
        uncertainty = bool(result.get("recovery_unconfirmed"))
    return results


def dispatch(resolve, project, timeline, action, payload):
    edit = EditTimeline(resolve, project, timeline)
    if action == "snapshot":
        return edit.snapshot()
    if action == "gap_plan":
        from .frame_gap import gap_plan
        return gap_plan(edit, payload["task_dirs"])
    edit.require_current(payload["reference"])
    if action == "number_slots":
        from .number_slots import reserve_numbers
        return reserve_numbers(edit, payload["task_dirs"], payload["begin"],
                               payload["skipped"], payload["pending"], payload.get("before", False))
    if action == "gap_repair":
        from .frame_gap import repair_gaps
        return repair_gaps(edit, payload["task_dirs"], payload["repairs"])
    if action == "music":
        return place_music(edit, payload["placed"], payload["music"])
    if action == "music_batch":
        return place_music_batch(edit, payload["entries"])
    if action == "subtitle":
        _, item = _import_task_subtitle(edit, payload)
        return {"subtitle_media_id": uid(item), **_place_captions(edit, payload["placed"], item, payload["cues"])}
    if action == "subtitles":
        return _subtitle_batch(edit, payload["entries"], payload.get("combined"))
    begin = payload.get("begin", edit.begin_index)
    if type(begin) is not int or begin < 1:
        raise ValueError("原版脚本起始编号应为正整数。")
    edit.begin_index = begin
    tasks = payload["tasks"]
    keys = [task["key"] for task in tasks]
    ids = [task["task_id"] for task in tasks if task.get("task_id")]
    links = [task["placeholder"]["id"] for task in tasks if task.get("placeholder")]
    if (len(keys) != len(set(keys)) or len(ids) != len(set(ids)) or len(links) != len(set(links))
            or any(not task["cuts"] for task in tasks)):
        raise ValueError("每个任务必须有有效保留区间，且不能共用同一占位。")
    residual = []
    for kind, label in (("video", "V"), ("audio", "A")):
        for index in range(1, edit.timeline.GetTrackCount(kind) + 1):
            name = str(edit.timeline.GetTrackName(kind, index) or "")
            if name.startswith("智能剪辑临时-") and edit.items((kind, index)):
                residual.append(f"{label}{index}")
    if residual:
        tracks = "、".join(residual)
        message = f"「{edit.reference['timeline']}」的临时轨 {tracks} 仍有上一次的试排片段。核对并清理后可重新提交。"
        return {"rows": [{"key": task["key"], "label": task["label"], "state": "failed", "message": message}
                         for task in tasks], "reference": edit.reference}
    try:
        middle = _middle_gap(edit, tasks)
    except ValueError as error:
        return {"rows": [{"key": task["key"], "label": task["label"], "state": "failed", "message": str(error)}
                         for task in tasks], "reference": edit.reference}
    ordered = sorted(tasks, key=lambda task: int(task["task_id"])) if middle else tasks
    grouped = _tail_batch(edit, ordered, middle=middle)
    if grouped is not None:
        if middle:
            rows_by_key = {row["key"]: row for row in grouped}
            grouped = [rows_by_key.get(task["key"]) or {
                "key": task["key"], "label": task["label"], "state": "not_started",
                "message": "本批写入或恢复未确认，未继续提交。",
            } for task in tasks]
        return {"rows": grouped, "reference": edit.reference}
    rows = []
    keep_short_music = payload.get("keep_short_music") is True
    for task in tasks:
        with timing_task(task.get("task_id")):
            row = {"key": task["key"], "label": task["label"],
                   **apply_task(edit, task, keep_short_music=keep_short_music)}
        rows.append(row)
        if row.get("recovery_unconfirmed"):
            break
    if any(row.get("shifted_count") for row in rows) and not any(row.get("recovery_unconfirmed") for row in rows):
        for row in rows:
            if row["state"] == "placed":
                row["start"], row["end"] = _current_picture_range(edit, row)
    return {"rows": rows, "reference": edit.reference}
