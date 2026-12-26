"""Non-destructive speech edits and local multi-track timing, without Qt or I/O."""
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, replace
import math
import os
from pathlib import Path
from uuid import uuid4


PROJECT_KEY = "advanced_timeline"
TRACK_TYPES = {"video": "视频叠加", "image": "图片", "audio": "音频",
               "text": "文字", "subtitle": "叠加字幕"}
MEDIA_TYPES = {
    "video": {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"},
    "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp"},
    "audio": {".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"},
}
MIN_SOURCE_MS = 80
MIN_ITEM_MS = 50
MAX_TRACKS = 12
MAX_ITEMS = 600
MAX_MS = 24 * 60 * 60 * 1000


def new_id():
    return uuid4().hex


def milliseconds(value):
    try:
        value = float(value)
        return round(value * 1000) if math.isfinite(value) and abs(value) <= MAX_MS / 1000 else None
    except (TypeError, ValueError):
        return None


def source_key(path):
    return os.path.normcase(os.path.normpath(str(path)))


@dataclass(frozen=True)
class Span:
    source: str
    first: int
    last: int
    at: int
    clip_index: int = -1
    title: str = ""

    @property
    def end(self):
        return self.at + self.last - self.first


def main_spans(task):
    """Use final-export order and kept ranges, never the gray review timeline."""
    enumerated = enumerate(task.get("clips", ()))
    ordered = sorted((pair for pair in enumerated if pair[1].get("included", True)),
                     key=lambda pair: (int(pair[1].get("export_order", 10**9)),
                                       int(pair[1].get("source_index", 10**9)), pair[0]))
    result, cursor = [], 0
    for index, clip in ordered:
        path = str(clip.get("source") or "")
        for left, right in clip.get("kept_ranges", ()):
            first, last = milliseconds(left), milliseconds(right)
            if path and first is not None and last is not None and 0 <= first <= last - MIN_SOURCE_MS:
                result.append(Span(path, first, last, cursor, index, str(clip.get("file_name") or Path(path).name)))
                cursor += last - first
    return tuple(result)


def basis(spans):
    return tuple((source_key(s.source), s.first, s.last) for s in spans)


def duration(spans):
    return spans[-1].end if spans else 0


@dataclass(frozen=True)
class Item:
    uid: str
    at: int
    length: int
    source: str = ""
    text: str = ""
    source_in: int = 0
    source_length: int = 0
    gain: int = 60
    placement: str = "center"

    @property
    def end(self):
        return self.at + self.length

    @property
    def title(self):
        return Path(self.source).name if self.source else " ".join(self.text.split())


@dataclass(frozen=True)
class Track:
    uid: str
    kind: str
    name: str
    enabled: bool = True
    items: tuple = ()


def _validate_item(item, kind):
    if (not isinstance(item.uid, str) or not item.uid or len(item.uid) > 80
            or any(type(x) is not int for x in (item.at, item.length, item.source_in, item.source_length, item.gain))
            or not 0 <= item.at < item.end <= MAX_MS or item.length < MIN_ITEM_MS
            or item.source_in < 0 or not 0 <= item.gain <= 200
            or item.placement not in {"center", "corner", "bottom", "cover"}):
        raise ValueError("轨道片段的时间或参数无效。")
    if kind in MEDIA_TYPES:
        if (not isinstance(item.source, str) or "\0" in item.source or not Path(item.source).is_absolute()
                or Path(item.source).suffix.lower() not in MEDIA_TYPES[kind]):
            raise ValueError("请选择受支持的本地媒体文件。")
        if kind != "image" and not item.source_in + item.length <= item.source_length <= MAX_MS:
            raise ValueError("入点与时长超出了素材范围。")
    elif not isinstance(item.text, str) or not item.text.strip() or len(item.text) > 1200:
        raise ValueError("文字或字幕不能为空，单块最多 1200 字。")


def _pack(tracks, spans):
    # Keep original path spellings: the existing source rename code updates
    # string values throughout the saved review, including these anchors.
    return {"version": 1, "basis": [[span.source, span.first, span.last] for span in spans],
            "tracks": [dict(asdict(track), items=[asdict(item) for item in track.items]) for track in tracks]}


def _unpack(raw):
    if raw is None:
        return (), ()
    try:
        if raw["version"] != 1 or not isinstance(raw["tracks"], list) or len(raw["tracks"]) > MAX_TRACKS:
            raise ValueError
        tracks, seen, total = [], set(), 0
        for record in raw["tracks"]:
            items = tuple(Item(**i) for i in record["items"])
            total += len(items)
            track = Track(record["uid"], record["kind"], record["name"], record["enabled"], items)
            if (track.kind not in TRACK_TYPES or not isinstance(track.uid, str) or not track.uid
                    or not isinstance(track.name, str) or len(track.name) > 60
                    or type(track.enabled) is not bool or total > MAX_ITEMS):
                raise ValueError
            for key in (track.uid, *(item.uid for item in items)):
                if key in seen:
                    raise ValueError
                seen.add(key)
            for item in items:
                _validate_item(item, track.kind)
            tracks.append(track)
        spans, cursor = [], 0
        for path, first, last in raw["basis"]:
            if (not isinstance(path, str) or not path or type(first) is not int or type(last) is not int
                    or not 0 <= first < last <= MAX_MS or len(spans) >= 10000):
                raise ValueError
            spans.append(Span(path, first, last, cursor))
            cursor += last - first
        return tuple(tracks), tuple(spans)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("高级时间线的存档不完整；未覆盖原记录。") from error


def active_tracks(task, spans=None):
    """Never silently omit layers after the primary cut was edited elsewhere."""
    raw = task.get(PROJECT_KEY)
    if raw is None:
        return ()
    tracks, old = _unpack(raw)
    tracks = tuple(track for track in tracks if track.enabled and track.items)
    if tracks and basis(main_spans(task) if spans is None else spans) != basis(old):
        raise ValueError("主轨已在高级时间线之外改动。请打开「口播精剪／多轨」，核对重排后的轨道并点击应用。")
    return tracks


def speech_edited(task):
    return any(clip.get("speech_edit_ranges") and clip.get("manual_delete_ranges")
               for clip in task.get("clips", ()))


def dedicated_overlay_videos(task):
    """A newly referenced B-roll file is not a new candidate spoken take."""
    tracks, _ = _unpack(task.get(PROJECT_KEY))
    originals = {source_key(clip.get("source", "")) for clip in task.get("clips", ())}
    return {source_key(item.source) for track in tracks if track.kind == "video"
            for item in track.items} - originals


def require_layer_export(tasks, mode):
    layers = False
    for task in tasks:
        if active_tracks(task):
            layers = True
    if layers and mode not in {"joined", "video_only"}:
        raise ValueError("此任务有启用的叠加轨／混音轨，请选「合并视频 + SRT」或「仅导出合并视频」。"
                         "达芬奇、分段和仅 SRT 不会静默丢弃这些轨道。")
    return layers


def _mapping(old, new):
    by_source = defaultdict(list)
    for span in new:
        by_source[source_key(span.source)].append(span)
    parts = []
    for prev in old:
        for current in by_source.get(source_key(prev.source), ()):
            low, high = max(prev.first, current.first), min(prev.last, current.last)
            if high > low:
                parts.append((prev.at + low - prev.first, prev.at + high - prev.first,
                              current.at + low - current.first))
    parts.sort()
    joined = []
    for first, last, at in parts:
        if joined and joined[-1][1] == first and joined[-1][2] + first - joined[-1][0] == at:
            joined[-1] = (joined[-1][0], last, joined[-1][2])
        else:
            joined.append((first, last, at))
    return joined


def remap_tracks(tracks, mapping):
    """Cut/shift overlaps and preserve source offsets; don't replay removed audio."""
    last_points = [last for _, last, _ in mapping]
    result, total = [], 0
    for track in tracks:
        moved = []
        for item in track.items:
            first_piece = True
            for index in range(bisect_right(last_points, item.at), len(mapping)):
                first, last, at = mapping[index]
                if first >= item.end:
                    break
                low, high = max(first, item.at), min(last, item.end)
                if high - low < MIN_ITEM_MS:
                    continue
                moved.append(replace(item, uid=item.uid if first_piece else new_id(), at=at + low - first,
                                     length=high - low, source_in=(item.source_in + low - item.at
                                                                 if track.kind in {"audio", "video"} else 0)))
                first_piece = False
                total += 1
                if total > MAX_ITEMS:
                    raise ValueError("合拢后的轨道片段过多；未应用本次操作。")
        result.append(replace(track, items=tuple(sorted(moved, key=lambda item: item.at))))
    return tuple(result)


@dataclass(frozen=True)
class SpokenWord:
    clip_index: int
    ordinal: int
    text: str
    first: int
    last: int
    at: int
    issue: str = ""


def spoken_words(task, spans):
    """Only recognizer-provided word times; no estimated script/cue times."""
    by_clip = defaultdict(list)
    for span in spans:
        by_clip[span.clip_index].append(span)
    result = []
    for clip_index, spans_for_clip in by_clip.items():
        clip = task["clips"][clip_index]
        starts = [span.first for span in spans_for_clip]
        suspect = [issue for issue in clip.get("issues", ()) if issue.get("severity") in {"pink", "orange"}]
        for ordinal, word in enumerate(clip.get("words", ())):
            first, last = milliseconds(word.get("start")), milliseconds(word.get("end"))
            text = str(word.get("text") or "").strip()
            if not text or first is None or last is None or not 0 <= first < last:
                continue
            candidate = bisect_right(starts, first) - 1
            if candidate < 0 or last > spans_for_clip[candidate].last:
                continue  # a partly deleted word has no safe editable anchor
            span = spans_for_clip[candidate]
            flagged = next((str(issue.get("type") or issue.get("kind") or "核对")
                            for issue in suspect if
                            (left := milliseconds(issue.get("start", issue.get("source_start")))) is not None
                            and (right := milliseconds(issue.get("end", issue.get("source_end")))) is not None
                            and max(first, left) < min(last, right)), "")
            result.append(SpokenWord(clip_index, ordinal, text, first, last, span.at + first - span.first, flagged))
    return tuple(sorted(result, key=lambda word: word.at))


def _apply_source_cut(clip, first, last):
    from .engine import apply_manual_breath_overrides, subtract_time_ranges
    left, right = first / 1000, last / 1000
    length = float(clip["original_duration"])
    deletes = list(clip.get("manual_delete_ranges", ())) + [[left, right]]
    keeps = list(clip.get("manual_keep_ranges", ()))
    if clip.get("manual_keep_head"):
        keeps.append([0, clip.get("automatic_trim_start", clip.get("trim_start", 0))])
    if clip.get("manual_keep_tail"):
        keeps.append([clip.get("automatic_trim_end", clip.get("trim_end", length)), length])
    result = dict(clip, manual_delete_ranges=deletes, manual_keep_head=False, manual_keep_tail=False,
                  manual_keep_ranges=subtract_time_ranges(keeps, [[left, right]], length),
                  speech_edit_ranges=list(clip.get("speech_edit_ranges", ())) + [[left, right]])
    remaining = subtract_time_ranges(clip.get("kept_ranges", ()), [[left, right]], length)
    if any(round((b - a) * 1000) >= MIN_SOURCE_MS for a, b in remaining):
        apply_manual_breath_overrides(result)
    else:
        result.update(included=False, manual_excluded=True)
    if result.get("duplicate_group_id") and result.get("duplicate_selected") and not result["included"]:
        # Duplicate take decisions still belong to the existing review dialog.
        raise ValueError("请先在原核对界面选择重复段的保留版本，再剪掉整段。")
    result.pop("review_acknowledged", None)
    result.pop("extra_clip_approved", None)
    return result


def preserve_advanced_edit(previous, current):
    """Refresh only reapplies speech cuts to provably matching recognition."""
    if not (previous.get(PROJECT_KEY) or speech_edited(previous)):
        return current
    updated = dict(current)
    if PROJECT_KEY in previous:
        updated[PROJECT_KEY] = previous[PROJECT_KEY]
    old = {source_key(clip.get("source", "")): clip for clip in previous.get("clips", ())}
    clips = []
    for fresh in current.get("clips", ()):
        retained = old.get(source_key(fresh.get("source", "")), {})
        previous_manual = retained.get("manual_delete_ranges", ())
        cuts = [(max(left, a), min(right, b)) for left, right in retained.get("speech_edit_ranges", ())
                for a, b in previous_manual if min(right, b) - max(left, a) >= MIN_SOURCE_MS / 1000]
        if (retained.get("words") == fresh.get("words")
                and retained.get("original_duration") == fresh.get("original_duration")):
            for left, right in cuts:
                first, last = milliseconds(left), milliseconds(right)
                if (first is not None and last is not None and last - first >= MIN_SOURCE_MS
                        and [first / 1000, last / 1000] not in fresh.get("speech_edit_ranges", ())):
                    try:
                        fresh = _apply_source_cut(fresh, first, last)
                    except ValueError:
                        break  # a new duplicate decision stays authoritative
        clips.append(fresh)
    if main_spans({"clips": clips}):
        updated["clips"] = clips
    return updated


class EditSession:
    """Copy on write: undo stores only changed clip records, not whole ASR buffers."""

    def __init__(self, task):
        self.task = task
        self.clips = tuple(task.get("clips", ()))
        self.spans = main_spans(task)
        tracks, saved = _unpack(task.get(PROJECT_KEY))
        self.rebased = bool(tracks and basis(saved) != basis(self.spans))
        self.tracks = remap_tracks(tracks, _mapping(saved, self.spans)) if self.rebased else tracks
        retained = {item.uid for track in self.tracks for item in track.items}
        self.rebase_lost = sum(item.uid not in retained for track in tracks for item in track.items)
        self.undo_stack = deque(maxlen=48)
        self.redo_stack = deque(maxlen=48)
        self.revision = 0

    @property
    def duration(self):
        return duration(self.spans)

    def snapshot(self):
        updated = dict(self.task, clips=list(self.clips))
        if self.tracks or self.task.get(PROJECT_KEY):
            updated[PROJECT_KEY] = _pack(self.tracks, self.spans)
        return updated

    def _state(self):
        return self.clips, self.spans, self.tracks

    def _update(self, *, clips=None, spans=None, tracks=None):
        before = self._state()
        self.clips = self.clips if clips is None else tuple(clips)
        self.spans = self.spans if spans is None else spans
        self.tracks = self.tracks if tracks is None else tuple(tracks)
        if self._state() != before:
            self.undo_stack.append(before)
            self.redo_stack.clear()
            self.revision += 1

    def undo(self):
        if self.undo_stack:
            self.redo_stack.append(self._state())
            self.clips, self.spans, self.tracks = self.undo_stack.pop()
            self.revision += 1

    def redo(self):
        if self.redo_stack:
            self.undo_stack.append(self._state())
            self.clips, self.spans, self.tracks = self.redo_stack.pop()
            self.revision += 1

    def cut_words(self, selection):
        words = sorted(selection, key=lambda word: word.ordinal)
        if not words:
            raise ValueError("请先选择带时间戳的识别词。")
        index = words[0].clip_index
        if any(word.clip_index != index for word in words) or (
                [word.ordinal for word in words] != list(range(words[0].ordinal, words[-1].ordinal + 1))):
            raise ValueError("一次请选择同一原片段中连续的词。")
        current = {w.ordinal: w for w in spoken_words({"clips": self.clips}, self.spans) if w.clip_index == index}
        if any(current.get(word.ordinal) != word for word in words):
            raise ValueError("词的位置已改变，请重新选择。")
        first, last = min(w.first for w in words), max(w.last for w in words)
        if last - first < MIN_SOURCE_MS:
            raise ValueError("所选不足 0.08 秒，需连同相邻词一起选。")
        if not any(s.clip_index == index and s.first <= first and last <= s.last for s in self.spans):
            raise ValueError("所选词跨越已有切口，请拆开操作。")
        if any(w.ordinal not in range(words[0].ordinal, words[-1].ordinal + 1)
               and min(w.last, last) - max(w.first, first) > 20 for w in current.values()):
            raise ValueError("识别时间与相邻词重叠，不能安全按词切。请试听后用入点／出点手工精调。")
        self._cut_ranges([(index, first, last)])
        return min(word.at for word in words)

    def cut_interval(self, first, last):
        left, right = sorted((first, last))
        if not 0 <= left <= right - MIN_SOURCE_MS <= self.duration - MIN_SOURCE_MS:
            raise ValueError("请选择至少 0.08 秒的有效主轨范围。")
        ranges = []
        for span in self.spans:
            low, high = max(left, span.at), min(right, span.end)
            if high <= low:
                continue
            if high - low < MIN_SOURCE_MS:
                raise ValueError("剪点太靠近已有切口；请吸附到切口或留出至少 0.08 秒。")
            ranges.append((span.clip_index, span.first + low - span.at, span.first + high - span.at))
        self._cut_ranges(ranges)
        return left

    def _cut_ranges(self, ranges):
        clips = list(self.clips)
        for index, first, last in ranges:
            clips[index] = _apply_source_cut(clips[index], first, last)
        spans = main_spans({"clips": clips})
        if not spans:
            raise ValueError("剪完将没有可播放的主画面；请至少保留一段。")
        if duration(spans) >= self.duration:
            raise ValueError("此区间没有形成有效剪口；原剪辑未修改。")
        tracks = remap_tracks(self.tracks, _mapping(self.spans, spans))
        self._update(clips=clips, spans=spans, tracks=tracks)

    def track(self, key):
        track = next((track for track in self.tracks if track.uid == key), None)
        if track is None:
            raise ValueError("该轨道已不存在。")
        return track

    def add_track(self, kind, items=(), target=None):
        if kind not in TRACK_TYPES or len(self.tracks) >= MAX_TRACKS and target is None:
            raise ValueError("轨道类型无效，或已达到 12 条附加轨上限。")
        if sum(len(track.items) for track in self.tracks) + len(items) > MAX_ITEMS:
            raise ValueError("附加轨片段超出上限，请先拆分工程。")
        for item in items:
            _validate_item(item, kind)
            if item.end > self.duration:
                raise ValueError("素材超出主轨时长，请先调整入点或长度。")
        if target is None:
            track = Track(new_id(), kind, TRACK_TYPES[kind] + " " +
                          str(1 + sum(track.kind == kind for track in self.tracks)), items=tuple(items))
            self._update(tracks=self.tracks + (track,))
        else:
            track = self.track(target)
            if kind != track.kind:
                raise ValueError("媒体类型与目标轨道不匹配。")
            self.change_track(target, items=track.items + tuple(items))
        return track.uid

    def change_track(self, key, **changes):
        self._update(tracks=[replace(track, **changes) if track.uid == key else track for track in self.tracks])

    def remove_track(self, key):
        self._update(tracks=[track for track in self.tracks if track.uid != key])

    def move_track(self, key, step):
        tracks = list(self.tracks)
        i = tracks.index(self.track(key))
        j = i + step
        if 0 <= j < len(tracks):
            tracks[i], tracks[j] = tracks[j], tracks[i]
            self._update(tracks=tracks)

    def item(self, uid):
        for track in self.tracks:
            for item in track.items:
                if item.uid == uid:
                    return track, item
        raise ValueError("片段已不存在。")

    def edit_item(self, uid, target=None, **changes):
        track, item = self.item(uid)
        destination = self.track(target) if target is not None else track
        if destination.kind != track.kind:
            raise ValueError("请拖到同类型轨道。")
        updated = replace(item, **changes)
        _validate_item(updated, track.kind)
        if updated.end > self.duration:
            raise ValueError("片段不能拖到主轨时长之外。")
        if track.uid == destination.uid:
            self.change_track(track.uid, items=tuple(updated if part.uid == uid else part for part in track.items))
        else:
            self._update(tracks=[replace(t, items=tuple(p for p in t.items if p.uid != uid))
                                 if t.uid == track.uid else replace(t, items=t.items + (updated,))
                                 if t.uid == destination.uid else t for t in self.tracks])

    def remove_item(self, uid):
        track, _ = self.item(uid)
        self.change_track(track.uid, items=tuple(item for item in track.items if item.uid != uid))

    def split_item(self, uid, at):
        track, item = self.item(uid)
        if not item.at + MIN_ITEM_MS <= at <= item.end - MIN_ITEM_MS:
            raise ValueError("播放头需位于片段内部（两侧至少 0.05 秒）。")
        if sum(len(track.items) for track in self.tracks) >= MAX_ITEMS:
            raise ValueError("附加轨片段超出上限。")
        right = replace(item, uid=new_id(), at=at, length=item.end - at,
                        source_in=item.source_in + at - item.at if track.kind in {"audio", "video"} else 0)
        left = replace(item, length=at - item.at)
        self.change_track(track.uid, items=tuple(p for p in track.items if p.uid != uid) + (left, right))
