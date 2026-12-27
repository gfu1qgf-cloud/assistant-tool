import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtWidgets
from davinci_legacy.smart_edit import MUSIC, VIDEO, VOICE, dispatch, select_destination, timeline_choices
from app_plugins.builtin.smart_video_editor import davinci_transfer
from app_plugins.builtin.davinci_remote.smart_edit_client import _run_logged
from davinci_legacy.edit_timing import TIMING_PREFIX, measure, timing_scope
from app_plugins.builtin.smart_video_editor.davinci_ui import ResolveTargetDialog
from app_plugins.builtin.smart_video_editor import engine
from app_plugins.builtin.smart_video_editor.plugin import SmartVideoEditorPlugin
from app_plugins.builtin.smart_video_editor.ui import SmartVideoReviewDialog
from model.BackgroundTasks import BackgroundTaskResultError


class Media:
    def __init__(self, path):
        self.path = str(path)

    def GetUniqueId(self):
        return self.path

    def GetClipProperty(self, key):
        return {"File Path": self.path, "FPS": "30", "Frames": "3000"}[key]


class Clip:
    def __init__(self, timeline, item_id, track, start, duration, media=None, source=0):
        self.timeline = timeline
        self.id = item_id
        self.track = track
        self.start = start
        self.end = start + duration
        self.media = media
        self.source = source
        self.enabled = True
        self.linked = []

    def GetUniqueId(self): return self.id
    def GetName(self): return self.id
    def GetStart(self, _subframe=False): return self.start
    def GetEnd(self, _subframe=False): return self.end
    def GetDuration(self): return self.end - self.start
    def GetMediaPoolItem(self): return self.media
    def GetTrackTypeAndIndex(self): return list(self.track)
    def GetSourceStartFrame(self): return self.source
    def GetSourceEndFrame(self): return self.source + self.GetDuration()
    def GetRightOffset(self): return max(0, 3000 - self.GetSourceEndFrame())
    def GetClipEnabled(self): return self.enabled
    def SetClipEnabled(self, enabled):
        self.enabled = enabled
        return True
    def GetLinkedItems(self): return self.linked
    def SetClipColor(self, _color): return True

    def SetEnd(self, frame, subframe, linked):
        self.end = frame
        return True


class Timeline:
    def __init__(self):
        self.clips = {}
        self.names = {VIDEO: "Video 1", VOICE: "Audio 1", MUSIC: "Audio 2"}
        self.enabled = dict.fromkeys(self.names, True)
        self.locked = set()
        self.deleted = []
        self.move_count = 0
        self.fail_move = None
        self.mixed_moves = False
        self.fail_link = False
        self.fail_restore = False
        self.reject_delete = False

    def add_clip(self, name, track, start, duration, media=None, source=0):
        clip = Clip(self, name, track, start, duration, media, source)
        self.clips[name] = clip
        return clip

    def GetUniqueId(self): return "isolation-timeline"
    def GetName(self): return "智能剪辑测试"
    def GetSetting(self, _key): return "30.0"
    def GetStartFrame(self): return 100
    def GetEndFrame(self): return max([self.GetStartFrame(), *(clip.end for clip in self.clips.values())])
    def GetTrackCount(self, kind): return sum(track[0] == kind for track in self.names)
    def GetMarkers(self): return {}
    def GetItemListInTrack(self, kind, index): return [clip for clip in self.clips.values() if clip.track == (kind, index)]
    def GetIsTrackLocked(self, kind, index): return (kind, index) in self.locked
    def GetTrackSubType(self, _kind, _index): return "stereo"
    def GetIsTrackEnabled(self, kind, index): return self.enabled[(kind, index)]
    def GetTrackName(self, kind, index): return self.names[(kind, index)]
    def GetItemsByUniqueIds(self, ids): return [self.clips.get(item_id) for item_id in ids]

    def AddTrack(self, kind, *_args):
        track = (kind, self.GetTrackCount(kind) + 1)
        self.names[track] = "New Track"
        self.enabled[track] = True
        return True

    def SetTrackName(self, kind, index, name):
        self.names[(kind, index)] = name
        return True

    def SetTrackEnable(self, kind, index, enabled):
        self.enabled[(kind, index)] = enabled
        return True

    def DeleteTrack(self, kind, index):
        assert index == self.GetTrackCount(kind)
        assert not self.GetItemListInTrack(kind, index)
        self.names.pop((kind, index))
        self.enabled.pop((kind, index))
        return True

    def MoveItems(self, clips, position, move_linked):
        assert move_linked is False
        if "trackIndex" not in position and not self.mixed_moves:
            return False
        self.move_count += 1
        offset = position["startFrame"] - min(clip.start for clip in clips)
        target = (clips[0].track[0], position["trackIndex"]) if "trackIndex" in position else None
        if self.fail_restore and any(clip.id == "placeholder" for clip in clips) and target == VIDEO:
            return False
        for clip in clips:
            destination = target or clip.track
            assert not any(other not in clips and other.start < clip.end + offset and clip.start + offset < other.end
                           for other in self.GetItemListInTrack(*destination))
            clip.track = destination
            clip.start += offset
            clip.end += offset
        return self.move_count != self.fail_move

    def SetClipsLinked(self, clips, linked):
        assert linked and len(clips) == 2
        if self.fail_link:
            return False
        for clip in clips:
            clip.linked = [peer for peer in clips if peer is not clip]
        return True

    def DeleteClips(self, clips, ripple):
        assert ripple is False
        for clip in clips:
            if clip.id == "placeholder" and self.reject_delete:
                return False
            self.deleted.append(clip.id)
            del self.clips[clip.id]
        return True


class Bin:
    def __init__(self, name):
        self.id = uuid4().hex
        self.name = name
        self.bins = []
        self.clips = []

    def GetUniqueId(self): return self.id
    def GetName(self): return self.name
    def GetSubFolderList(self): return self.bins
    def GetClipList(self): return self.clips


class Pool:
    def __init__(self, timeline):
        self.timeline = timeline
        self.counter = 0
        self.inclusive = False
        self.root = Bin("Master")
        self.select_new_folders = False
        self.current = self.AddSubFolder(self.root, "无关的当前目录")
        self.category = self.AddSubFolder(self.AddSubFolder(self.root, "1102"), "口播")
        self.imports = []
        self.clip_append_sizes = []
        self.subtitle_modes = []

    def GetRootFolder(self): return self.root
    def GetCurrentFolder(self): return self.current

    def AddSubFolder(self, parent, name):
        folder = Bin(name)
        parent.bins.append(folder)
        if self.select_new_folders:
            self.current = folder
        return folder

    def SetCurrentFolder(self, folder):
        self.current = folder
        return True

    def ImportMedia(self, paths):
        self.imports.append((self.current.GetName(), paths))
        items = [Media(path) for path in paths]
        self.current.clips.extend(items)
        return items

    def DeleteClips(self, items):
        folders = [self.root]
        while folders:
            folder = folders.pop()
            folder.clips = [item for item in folder.clips if item not in items]
            folders.extend(folder.bins)
        return True

    def AppendToTimeline(self, clips):
        clip = clips[0]
        direct = isinstance(clip, Media)
        media = clip if direct else clip["mediaPoolItem"]
        if Path(media.path).suffix == ".srt":
            track = ("subtitle", 1)
            if direct:
                tail = max((item.end for item in self.timeline.GetItemListInTrack(*track)),
                           default=self.timeline.GetStartFrame())
            else:
                tail = self.timeline.GetEndFrame()
                assert clip["recordFrame"] == tail
            self.subtitle_modes.append("direct" if direct else "staged")
            items = []
            for block in Path(media.path).read_text(encoding="utf-8-sig").strip().split("\n\n"):
                _index, interval, text = block.split("\n", 2)
                frames = []
                for timestamp in interval.split(" --> "):
                    h, m, s, ms = map(int, re.split("[:,]", timestamp))
                    frames.append(((h * 3600 + m * 60 + s) * 1000 + ms) * 30 + 500)
                start, end = (frame // 1000 for frame in frames)
                self.counter += 1
                caption = self.timeline.add_clip(f"caption-{self.counter}", track, tail + start, end - start)
                caption.GetName = lambda text=text: text
                items.append(caption)
            return items[:1]
        self.clip_append_sizes.append(len(clips))
        items = []
        for clip in clips:
            assert clip["trackIndex"] > 1
            assert clip["mediaType"] in (1, 2)
            self.counter += 1
            items.append(self.timeline.add_clip(
                f"item-{self.counter}",
                ("video" if clip["mediaType"] == 1 else "audio", clip["trackIndex"]),
                clip["recordFrame"], clip["endFrame"] - clip["startFrame"] + int(self.inclusive),
                clip["mediaPoolItem"], clip["startFrame"],
            ))
        return items


class ResolveTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.task_dir = self.root / "1102" / "口播" / "42"
        self.task_dir.mkdir(parents=True)
        self.video = self.task_dir / "real-source-name.mp4"
        self.music = self.root / "music.wav"
        for path in (self.video, self.music):
            path.write_bytes(b"source fixture")
        # The production transfer now uses a persistent session. Never let an
        # old one-shot request mock accidentally start a real Resolve worker.
        def session_request(action, **payload):
            if not isinstance(davinci_transfer.request, Mock):
                raise AssertionError("Resolve request must be mocked in this fixture")
            return davinci_transfer.request(action, **payload)
        self.enterContext(patch.object(davinci_transfer, "SmartEditSession",
            side_effect=lambda **kw: contextlib.nullcontext(SimpleNamespace(request=session_request))))
        self.timeline = Timeline()
        self.pool = Pool(self.timeline)
        self.project = SimpleNamespace(
            GetUniqueId=lambda: "isolation-project", GetName=lambda: "智能剪辑隔离工程",
            GetMediaPool=lambda: self.pool, GetCurrentTimeline=lambda: self.timeline,
        )
        self.resolve = SimpleNamespace(
            GetVersionString=lambda: "21.2.1.7",
            GetProjectManager=lambda: SimpleNamespace(GetCurrentProject=lambda: self.project),
        )
        self.timeline.add_clip("placeholder", VIDEO, 100, 90)
        self.reference = self.request("snapshot")
        self.context = SimpleNamespace(check_canceled=lambda: None, is_canceled=lambda: False,
                                       report=lambda *_args: None)

    def request(self, action, **payload):
        return dispatch(self.resolve, self.project, self.timeline, action, payload)

    def prepare_number_gap(self):
        self.timeline.clips.pop("placeholder")
        for number, start in ((41, 100), (44, 350)):
            directory = self.task_dir.parent / str(number)
            directory.mkdir()
            source = directory / "anchor.mp4"
            source.touch()
            for track in (VIDEO, VOICE, MUSIC):
                self.timeline.add_clip(f"{number}-{track[0]}-{track[1]}", track, start, 90, Media(source))
        directory = self.task_dir.parent / "43"
        directory.mkdir()
        source = directory / self.video.name
        source.write_bytes(b"second source")
        first, second = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43)]
        second["task_dir"] = str(directory)
        for cut in second["cuts"]:
            cut.update(source=str(source), fingerprint=self.fingerprint(source))
        return [first, second]

    def test_disabled_number_slots_keep_original_script_numbers_and_marks(self):
        self.prepare_number_gap()
        original = {clip.id: (clip.start, clip.end, clip.enabled) for clip in self.timeline.clips.values()}
        payload = dict(reference=self.reference, task_dirs=[str(self.task_dir)], begin=41, skipped=[], pending=[])
        result = self.request("number_slots", **payload)
        self.assertEqual(result["numbers"], [42, 43], result["summary"])
        self.assertEqual(self.request("number_slots", **payload)["numbers"], [])
        self.assertEqual({key: (self.timeline.clips[key].start, self.timeline.clips[key].end,
                                self.timeline.clips[key].enabled) for key in original}, original)
        slots = [clip for clip in self.timeline.GetItemListInTrack(*MUSIC) if not clip.enabled]
        self.assertEqual([Path(clip.media.path).name for clip in slots], ["42任务占位.wav", "43任务占位.wav"])
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

        path = Path(r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility\DaVinciHelper.py")
        if not path.is_file():
            self.skipTest("本机缺少原版脚本")
        spec = importlib.util.spec_from_file_location("original_number_slot_export", path)
        helper = importlib.util.module_from_spec(spec)
        with patch("sys.dont_write_bytecode", True):
            spec.loader.exec_module(helper)
        jobs = []
        project = SimpleNamespace(LoadRenderPreset=lambda _: True,
                                  SetRenderSettings=lambda settings: jobs.append(settings) or True,
                                  AddRenderJob=lambda: f"job-{len(jobs)}")
        settings = dict(helper.DEFAULTS, begin_index=41, output_root=str(self.root),
                        auto_start_render=False, preflight_alignment=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(helper.execute_export(project, self.timeline, settings), ["job-1", "job-2"])
        self.assertEqual([(Path(job["TargetDir"]).name, job["MarkIn"], job["MarkOut"]) for job in jobs],
                         [("41", 100, 190), ("44", 350, 440)])

    def test_number_slots_leave_incoming_task_or_unowned_material_untouched(self):
        self.prepare_number_gap()
        payload = dict(reference=self.reference, task_dirs=[str(self.task_dir)], begin=41, skipped=[], pending=["42"])
        self.assertEqual(self.request("number_slots", **payload)["numbers"], [])
        self.timeline.add_clip("unowned-clip", VIDEO, 205, 15)
        payload["pending"] = []
        result = self.request("number_slots", **payload)
        self.assertEqual(result["numbers"], [])
        self.assertIn("已有素材", result["summary"])

    def test_number_slots_rollback_when_disabling_audio_is_not_verified(self):
        self.prepare_number_gap()
        before = set(self.timeline.clips)
        with patch.object(Clip, "SetClipEnabled", return_value=True):
            result = self.request("number_slots", reference=self.reference, task_dirs=[str(self.task_dir)],
                                  begin=41, skipped=[], pending=[])
        self.assertEqual(result["numbers"], [])
        self.assertIn("禁用未确认", result["summary"])
        self.assertEqual(set(self.timeline.clips), before)
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

    def test_number_slots_do_not_fill_a_real_tasks_missing_music(self):
        self.prepare_number_gap()
        self.timeline.clips.pop("41-audio-2")
        result = self.request("number_slots", reference=self.reference, task_dirs=[str(self.task_dir)],
                              begin=41, skipped=[], pending=[])
        self.assertEqual(result["numbers"], [])
        self.assertIn("已有口播", result["summary"])
        self.assertEqual(len(self.timeline.GetItemListInTrack(*MUSIC)), 1)

    def test_explicitly_skipped_first_number_can_be_reserved_on_an_empty_timeline(self):
        self.timeline.clips.pop("placeholder")
        payload = dict(reference=self.reference, task_dirs=[str(self.task_dir)], begin=41, skipped=["41"],
                       pending=["42"], before=True)
        result = self.request("number_slots", **payload)
        self.assertEqual(result["numbers"], [41], result["summary"])
        slot, = self.timeline.GetItemListInTrack(*MUSIC)
        self.assertIs(slot.GetClipEnabled(), False)
        task = dict(self.job("42", placeholder=False), task_id="42")
        row, = self.request("apply", reference=self.reference, begin=41, tasks=[task])["rows"]
        self.assertEqual(row["state"], "placed", row["message"])
        self.assertGreaterEqual(row["start"] - slot.GetEnd(), 5 * 30)

    def test_transfer_with_number_slots_repairs_existing_gap_before_placing_next_task(self):
        self.prepare_number_gap()
        directory = self.task_dir.parent / "45"
        directory.mkdir()
        source = directory / "append.mp4"
        source.touch()
        task = dict(self.job("45", placeholder=False), task_id="45", task_dir=str(directory))
        for cut in task["cuts"]:
            cut.update(source=str(source), fingerprint=self.fingerprint(source))
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            result = davinci_transfer.run_transfer({
                "reference": self.reference, "tasks": [task],
                "number_slots": {"task_dirs": [str(directory)], "begin": 41, "skipped": []},
            }, self.context)
        self.assertIn("已占号 42、43", result["summary"])
        self.assertEqual(result["rows"][0]["start"], 590)
        self.assertEqual(result["rows"][0]["music"], "pending")

    def test_insert_missing_tasks_without_placeholder_by_actual_source_identity(self):
        tasks = self.prepare_number_gap()
        self.timeline.mixed_moves = True
        self.timeline.AddTrack("subtitle")
        earlier = self.timeline.add_clip("前方已核对字幕", ("subtitle", 1), 103, 20)
        later = self.timeline.add_clip("后方已核对字幕", ("subtitle", 1), 365, 20)
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        with patch.dict(EXPORT_DEFAULTS, begin_index=41):
            rows = self.request("apply", reference=self.reference, tasks=list(reversed(tasks)))["rows"]
        self.assertEqual([(row["key"], row["state"], row["start"], row["end"]) for row in rows],
                         [("43", "placed", 580, 670), ("42", "placed", 340, 430)], rows)
        self.assertEqual([row["music"] for row in rows], ["available", "available"])
        self.assertEqual(self.timeline.move_count, 3)
        self.assertEqual([(self.timeline.clips[key].start, self.timeline.clips[key].end)
                          for key in ("44-video-1", "44-audio-1", "44-audio-2")], [(820, 910)] * 3)
        self.assertEqual(self.timeline.clips["41-video-1"].start, 100)
        self.assertEqual((earlier.start, earlier.end, later.start, later.end), (103, 123, 835, 855))

    def test_mid_gap_with_room_does_not_move_later_tracks(self):
        tasks = self.prepare_number_gap()
        for key in ("44-video-1", "44-audio-1", "44-audio-2"):
            self.timeline.clips[key].start += 600
            self.timeline.clips[key].end += 600
        self.timeline.mixed_moves = True
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        with patch.dict(EXPORT_DEFAULTS, begin_index=41):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertTrue(all(row["state"] == "placed" and row["shifted_count"] == 0 for row in rows), rows)
        self.assertEqual(self.timeline.move_count, 2)
        self.assertEqual(self.timeline.clips["44-video-1"].start, 950)

    def test_mid_gap_music_uses_numbered_order_only_when_enabled(self):
        tasks = self.prepare_number_gap()
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        def select(pool_id, duration, *, avoid_item_ids):
            return {"pool_id": pool_id, "item_id": str(len(avoid_item_ids)), "source_path": str(self.music),
                    "source_in_seconds": 1.0, "available_seconds": 30.0,
                    "source_fingerprint": self.fingerprint(self.music)}
        with patch.dict(EXPORT_DEFAULTS, begin_index=41), patch.object(
            davinci_transfer, "request", side_effect=self.request
        ), patch.object(davinci_transfer, "music_api", return_value=SimpleNamespace(select_music_segment=select)):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": tasks, "music_pool_id": "library"},
                                                   self.context)
        self.assertEqual([row["music"] for row in result["rows"]], ["added", "added"], result)
        self.assertEqual([(item.start, item.end) for item in sorted(self.timeline.GetItemListInTrack(*MUSIC), key=lambda x: x.start)],
                         [(100, 190), (340, 430), (580, 670), (820, 910)])

    def test_middle_insert_does_not_duplicate_existing_task_at_tail(self):
        tasks = self.prepare_number_gap()
        self.timeline.add_clip("already-there", VOICE, 700, 90, Media(self.video))
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        with patch.dict(EXPORT_DEFAULTS, begin_index=41):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertTrue(all(row["state"] == "failed" and "未重复插入" in row["message"] for row in rows))
        self.assertEqual(self.timeline.move_count, 0)

    def test_middle_insert_rolls_back_existing_bands_after_failure(self):
        tasks = self.prepare_number_gap()
        self.timeline.mixed_moves = True
        self.timeline.fail_link = True
        before = {key: (item.track, item.start, item.end) for key, item in self.timeline.clips.items()}
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        with patch.dict(EXPORT_DEFAULTS, begin_index=41):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertTrue(all(row["state"] == "failed" and not row["recovery_unconfirmed"] for row in rows), rows)
        self.assertEqual({key: (item.track, item.start, item.end) for key, item in self.timeline.clips.items()}, before)

    def test_timing_log_reports_before_worker_receipt_and_survives_worker_exit(self):
        marker = self.root / "timing_received"
        logs = []

        def on_timing(message):
            logs.append(message)
            marker.touch()

        script = """
import os, sys, time
from pathlib import Path
sys.stdin.read()
print(sys.argv[1] + 'phase start', flush=True)
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    if Path(sys.argv[2]).exists():
        os._exit(7)
    time.sleep(0.02)
os._exit(8)
"""
        result = _run_logged([sys.executable, "-B", "-c", script, TIMING_PREFIX, str(marker)], b"{}", {}, on_timing)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(logs, ["phase start"])

    def test_timing_callback_failure_does_not_mask_operation_error(self):
        calls = []

        def on_timing(message):
            calls.append(message)
            raise OSError("test log failure")

        with timing_scope(on_timing), self.assertRaisesRegex(ValueError, "original problem"):
            with measure("test phase"):
                raise ValueError("original problem")
        self.assertIn("开始", calls[0])
        self.assertIn("异常", calls[1])

    def test_transfer_logs_task_timings_without_private_label_text(self):
        messages = []
        self.context.log = messages.append
        task = dict(self.job(), task_id="42", label="private script text")
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            [result] = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task]},
                                                     self.context)["rows"]
        self.assertEqual(result["state"], "placed")
        self.assertTrue(any("任务 42 · 任务原片试排" in line for line in messages))
        self.assertTrue(any("导出整批" in line and "秒" in line for line in messages))
        self.assertFalse(any(task["label"] in line for line in messages))

    def fingerprint(self, path):
        info = path.stat()
        return {"size": info.st_size, "mtime_ns": info.st_mtime_ns}

    def job(self, key="first", *, placeholder=True, end=4.0):
        return {"key": key, "label": key, "task_dir": str(self.task_dir), "cuts": [
            {"source": str(self.video), "fingerprint": self.fingerprint(self.video), "start": start, "end": stop}
            for start, stop in ((0, 1), (2, end))
        ], "placeholder": ({**self.reference["v1"][0], "task_key": key} if placeholder else None)}

    def test_disabled_music_keeps_existing_a2_and_later_task_in_place(self):
        self.timeline.add_clip("later-v-1", VIDEO, 220, 25)
        self.timeline.add_clip("later-v-2", VIDEO, 245, 35)
        self.timeline.add_clip("later-a-1", VOICE, 220, 25)
        self.timeline.add_clip("later-a-2", VOICE, 245, 35)
        self.timeline.add_clip("existing-first-music", MUSIC, 100, 90)
        self.timeline.add_clip("existing-second-music", MUSIC, 220, 60)
        before = {key: (clip.track, clip.start, clip.end) for key, clip in self.timeline.clips.items()
                  if key != "placeholder"}
        with patch.object(davinci_transfer, "music_api") as music, patch.object(
            davinci_transfer, "request", side_effect=self.request
        ):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [self.job()]}, self.context)
        music.assert_not_called()
        self.assertEqual(result["rows"][0]["music"], "existing")
        self.assertNotIn("placeholder", self.timeline.clips)
        self.assertEqual({key: (self.timeline.clips[key].track, self.timeline.clips[key].start,
                                self.timeline.clips[key].end) for key in before}, before)
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

    def test_import_creates_task_bin_under_existing_category_and_restores_original_bin(self):
        selected = self.pool.GetCurrentFolder()
        extra = self.task_dir / "result" / "second.mp4"
        extra.parent.mkdir()
        extra.write_bytes(b"second track")
        task = self.job()
        task["cuts"][1].update(source=str(extra), fingerprint=self.fingerprint(extra))
        row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual(row["state"], "placed")
        self.assertEqual(self.pool.GetCurrentFolder(), selected)
        self.assertEqual(self.pool.imports, [("42", [str(self.video), str(extra)])])
        [task_bin] = self.pool.category.GetSubFolderList()
        self.assertEqual(task_bin.GetSubFolderList(), [])
        self.assertEqual(selected.GetClipList(), [])

    def test_existing_clip_in_task_child_is_reused_without_import(self):
        task_bin = self.pool.AddSubFolder(self.pool.category, "42")
        child = self.pool.AddSubFolder(task_bin, "result")
        original = Media(self.video)
        child.clips.append(original)
        row = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertEqual(row["state"], "placed")
        self.assertEqual(self.pool.imports, [])
        self.assertIs(self.timeline.GetItemListInTrack(*VIDEO)[0].GetMediaPoolItem(), original)

    def test_missing_category_never_falls_back_to_current_bin(self):
        self.pool.category.name = "reels"
        result = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertEqual(result["state"], "failed")
        self.assertIn("找不到", result["message"])
        self.assertEqual(self.pool.imports, [])
        self.assertEqual(set(self.timeline.clips), {"placeholder"})

    def test_duplicate_task_bins_and_outside_sources_are_refused(self):
        self.pool.AddSubFolder(self.pool.category, "42")
        self.pool.AddSubFolder(self.pool.category, "42")
        result = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertIn("多个同名", result["message"])
        task = self.job()
        task["cuts"][0].update(source=str(self.music), fingerprint=self.fingerprint(self.music))
        result = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertIn("不在该任务目录", result["message"])
        self.assertEqual(self.pool.imports, [])

    def test_old_subframe_a2_does_not_block_append_or_change_numbering(self):
        old = self.timeline.add_clip("旧碎片", MUSIC, 120, 0)
        old.GetStart = lambda subframe=False: 120.187 if subframe else old.start
        old.GetEnd = lambda subframe=False: 120.7390000001 if subframe else old.end
        old.GetDuration = lambda subframe=False: 0.5520000000014988 if subframe else 0
        task = dict(self.job(placeholder=False), task_id="1192")
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task]}, self.context)
        self.assertEqual(result["rows"][0]["state"], "placed")
        self.assertEqual(result["rows"][0]["start"], 340)
        self.assertEqual(self.timeline.GetItemListInTrack(*MUSIC), [old])
        self.assertEqual((old.GetStart(True), old.GetEnd(True)), (120.187, 120.7390000001))
        blocked, = self.request("apply", reference=self.reference, tasks=[dict(task, task_id="1")])["rows"]
        self.assertEqual(blocked["state"], "failed")
        self.assertIn("第 1 号的 A2 含子帧边界", blocked["message"])

    def test_failure_summary_includes_task_numbers_and_reason(self):
        self.pool.category.name = "reels"
        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (1192, 1193)]
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            with self.assertRaises(BackgroundTaskResultError) as captured:
                davinci_transfer.run_transfer({"reference": self.reference, "tasks": tasks}, self.context)
        self.assertIn("任务 1192、1193", str(captured.exception))
        self.assertIn("媒体池中找不到", str(captured.exception))
        self.assertEqual(len(captured.exception.result["failures"]), 1)

    def test_reviewed_audio_tail_is_capped_at_last_available_picture_frame(self):
        original_get = Media.GetClipProperty

        def properties(media, key):
            return "119" if key == "Frames" else original_get(media, key)

        with patch.object(Media, "GetClipProperty", properties):
            placed, = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.assertEqual(placed["state"], "placed", placed)
        self.assertEqual(placed["cut_frames"], [30, 59])
        for track in (VIDEO, VOICE):
            items = sorted(self.timeline.GetItemListInTrack(*track), key=lambda clip: clip.start)
            self.assertEqual(items[-1].GetSourceEndFrame(), 119)

    def test_tail_without_picture_is_skipped_without_losing_the_next_cut_or_subtitle(self):
        original_get = Media.GetClipProperty
        task = self.job()
        next_video = self.task_dir / "next.mp4"
        next_video.write_bytes(b"second source")
        task["cuts"].insert(1, dict(task["cuts"][0], start=4, end=4.027))
        task["cuts"][2].update(source=str(next_video), fingerprint=self.fingerprint(next_video))
        task.update(task_id="1511", output_folder_name="智能剪辑结果", subtitle_cues=[
            {"start": 1.0, "end": 1.027, "text": "空尾"},
            {"start": 1.027, "end": 1.527, "text": "下一段"},
        ])
        with (patch.object(Media, "GetClipProperty",
                           lambda media, key: "120" if key == "Frames" else original_get(media, key)),
              patch.object(davinci_transfer, "request", side_effect=self.request)):
            [placed] = davinci_transfer.run_transfer(
                {"reference": self.reference, "tasks": [task]}, self.context)["rows"]
        self.assertEqual(placed["state"], "placed")
        self.assertEqual(placed["cut_frames"], [30, 60])
        self.assertEqual(placed["skipped_cuts"], [1])
        self.assertIn("已忽略 1 段", placed["message"])
        self.assertEqual(placed["subtitle"], "placed", placed)
        text = Path(placed["srt"]).read_text(encoding="utf-8-sig")
        self.assertIn("00:00:01,000 --> 00:00:01,500", text)
        self.assertIn("下一段", text)
        self.assertNotIn("空尾", text)

    def test_subframe_inside_the_picture_and_large_source_overrun_are_not_silently_dropped(self):
        original_get = Media.GetClipProperty
        with patch.object(Media, "GetClipProperty",
                          lambda media, key: "120" if key == "Frames" else original_get(media, key)):
            for start, end, expected in ((2.0, 2.01, "不足一帧"),
                                          (4.0, 5.0, "终点超出"),
                                          (4.0, 4.027, "没有可放置的画面")):
                with self.subTest(start=start, end=end, expected=expected):
                    task = self.job()
                    task["cuts"] = [dict(task["cuts"][0], start=start, end=end)]
                    [row] = self.request("apply", reference=self.reference, tasks=[task])["rows"]
                    self.assertEqual(row["state"], "failed")
                    self.assertIn(expected, row["message"])
                    self.assertTrue(self.timeline.clips.get("placeholder"))

    def test_mixed_rate_uses_resolve_rounding_and_keeps_voice_aligned(self):
        properties = Media.GetClipProperty

        def clip_properties(media, key):
            return "24" if key == "FPS" else properties(media, key)

        def append_mixed_rate(request):
            [clip] = request
            native_start, native_end = clip["startFrame"], clip["endFrame"]
            frames = (native_end - native_start) * 30 // 24
            track = ("video" if clip["mediaType"] == 1 else "audio", clip["trackIndex"])
            item = self.timeline.add_clip(uuid4().hex, track, clip["recordFrame"], frames,
                                          clip["mediaPoolItem"], native_start)
            item.GetSourceEndFrame = lambda: native_start + item.GetDuration() * 24 // 30
            return [item]

        with patch.object(Media, "GetClipProperty", clip_properties), patch.object(
            self.pool, "AppendToTimeline", side_effect=append_mixed_rate
        ):
            placed, = self.request("apply", reference=self.reference, tasks=[self.job(end=4.125)])["rows"]
        self.assertEqual(placed["state"], "placed", placed)
        self.assertEqual(placed["cut_frames"], [30, 63])
        for track in (VIDEO, VOICE):
            self.assertEqual([(clip.start, clip.end) for clip in self.timeline.GetItemListInTrack(*track)],
                             [(100, 130), (130, 193)])

    def test_place_exports_timing_corrected_srt_into_task_result_bin(self):
        task = self.job()
        self.pool.select_new_folders = True
        task.update(task_id="42", output_folder_name="智能剪辑结果", subtitle_cues=[
            {"start": 0.1, "end": 0.9, "text": "第一句"},
            {"start": 1.2, "end": 2.6, "text": "第二句"},
        ])
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task]}, self.context)
        [row] = result["rows"]
        self.assertEqual(row["subtitle"], "placed")
        srt = Path(row["srt"])
        self.assertEqual(srt, self.task_dir / "智能剪辑结果" / "42_达芬奇字幕.srt")
        self.assertIn("00:00:01,200 --> 00:00:02,600\n第二句", srt.read_text(encoding="utf-8-sig"))
        self.assertEqual([name for name, _paths in self.pool.imports], ["42", "智能剪辑结果"])
        self.assertEqual(self.pool.current.GetName(), "无关的当前目录")
        self.assertEqual([(item.start, item.end, item.GetName())
                          for item in self.timeline.GetItemListInTrack("subtitle", 1)],
                         [(103, 127, "第一句"), (136, 178, "第二句")])

    def test_subtitles_follow_verified_frame_lengths_at_the_cut(self):
        task = self.job()
        task.update(task_id="42", output_folder_name="智能剪辑结果",
                    subtitle_cues=[{"start": 1.0, "end": 1.9, "text": "接续"}])
        path, cues = davinci_transfer._write_placed_subtitles(task, [33, 60], "30")
        self.assertIn("00:00:01,100 --> 00:00:02,000", path.read_text(encoding="utf-8-sig"))
        self.assertEqual(cues, [(33, 60, "接续")])

    def test_resolve_srt_uses_unambiguous_timestamps_for_half_frame_edges(self):
        task = dict(self.job(), task_id="42", output_folder_name="智能剪辑结果",
                    subtitle_cues=[{"start": 0.05, "end": 0.15, "text": "边界"}])
        path, cues = davinci_transfer._write_placed_subtitles(task, [30, 60], "30")
        self.assertEqual(cues, [(2, 5, "边界")])
        self.assertIn("00:00:00,067 --> 00:00:00,167", path.read_text(encoding="utf-8-sig"))

    def test_aligned_export_uses_reviewed_text_and_keeps_subtitle_format(self):
        task = dict(self.job(), task_id="42", output_folder_name="智能剪辑结果", language="sk",
                    subtitle_text="Nastavená veta", subtitle_cues=[],
                    subtitle_settings={"whisper_model_size": "base", "srt_max_words_per_block": 3,
                                       "srt_max_chars_per_block": 24, "srt_include_line_breaks": True,
                                       "srt_block_gap_ms": 100})
        writes = []
        audio = object()

        def align(_video, destination, job, settings, _progress, **kwargs):
            self.assertIs(kwargs["audio_samples"], audio)
            self.assertEqual(job["subtitle_text"], "Nastavená veta")
            self.assertEqual((settings["srt_max_words_per_block"], settings["srt_block_gap_ms"]), (3, 100))
            destination.write_text("1\n00:00:00,200 --> 00:00:00,800\nNastavená\nveta\n", encoding="utf-8")
            writes.append(destination)

        with patch.object(davinci_transfer, "request", side_effect=self.request), patch.object(
            davinci_transfer, "_decode_placed_audio", return_value=audio
        ) as decode, patch.object(davinci_transfer, "_generate_final_aligned_srt", side_effect=align):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task],
                                                     "align_subtitles": True}, self.context)
            [row] = result["rows"]
            self.assertEqual(row["subtitle"], "placed")
            self.assertEqual(row["source_ranges"], [(0, 30, "30"), (60, 120, "30")])
            repeat, cues = davinci_transfer._write_placed_subtitles(
                task, row["cut_frames"], "30", aligned_row=row, context=self.context)
            self.assertEqual(cues, [(6, 24, "Nastavená\nveta")])
            self.assertIn("Nastavená\nveta", repeat.read_text(encoding="utf-8-sig"))
        self.assertEqual(len(writes), 1)
        decode.assert_called_once()

    def test_subtitle_alignment_retries_same_audio_on_cpu_and_keeps_cpu_for_the_batch(self):
        from app_plugins.builtin.smart_video_editor import recognition

        model_gpu, model_cpu, audio = object(), object(), object()
        context = SimpleNamespace(check_canceled=Mock(), is_canceled=lambda: False, log=Mock(), report=Mock())
        settings = engine.normalize_smart_video_editor_settings({"whisper_model_size": "base"})
        task = {"task_id": "42", "language": "sk", "subtitle_text": "Nastavená veta."}

        class Result:
            def merge_all_segments(self):
                pass

            def split_by_length(self, **_options):
                pass

            def to_srt_vtt(self, path, **_options):
                Path(path).write_text("1\n00:00:00,200 --> 00:00:00,800\nNastavená veta.\n", encoding="utf-8")

        def align(model, samples, **options):
            self.assertIs(samples, audio)
            self.assertEqual(options["language"], "sk")
            self.assertIn("Nastavená veta.", options["text"])
            if model is model_gpu:
                raise RuntimeError("CUDA out of memory during alignment")
            self.assertIs(model, model_cpu)
            return Result()

        with TemporaryDirectory() as work, \
             patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model", side_effect=[model_gpu, model_cpu, model_cpu]) as load, \
             patch.object(recognition.globalValue, "release_cuda_whisper_model") as release, \
             patch("stable_whisper.alignment.align", side_effect=align) as inference:
            runner = davinci_transfer._subtitle_alignment_runner(context)
            for name in ("first.srt", "second.srt"):
                path = Path(work) / name
                engine._generate_final_aligned_srt(None, path, task, settings, Mock(), audio_samples=audio,
                    alignment_model_runner=lambda operation: runner("base", operation))
                self.assertEqual(list(davinci_transfer._read_aligned_srt(path)),
                                 [{"start": .2, "end": .8, "text": "Nastavená veta."}])
        self.assertEqual(load.call_args_list, [call("base", device="cuda"), call("base"), call("base")])
        self.assertEqual(inference.call_args_list[0].kwargs, inference.call_args_list[1].kwargs)
        self.assertIn("本批切换 CPU", context.log.call_args.args[0])
        release.assert_called_once()

    def test_gpu_subtitle_alignment_cancellation_does_not_retry_on_cpu(self):
        from app_plugins.builtin.smart_video_editor import recognition

        context = SimpleNamespace(check_canceled=Mock(), log=Mock(), report=Mock())
        runner = davinci_transfer._subtitle_alignment_runner(context)
        with patch.object(recognition.ctranslate2, "get_cuda_device_count", return_value=1), \
             patch.object(recognition.globalValue, "get_whisper_model", return_value=object()) as load:
            operation = Mock(side_effect=InterruptedError("已取消"))
            with self.assertRaises(InterruptedError):
                runner("base", operation)
        load.assert_called_once_with("base", device="cuda")
        context.log.assert_not_called()

    def send_subtitles(self, placed):
        task = dict(self.job(), task_id="42", output_folder_name="智能剪辑结果",
                    subtitle_cues=[{"start": 0.0, "end": 0.75, "text": "第一句\n续行"},
                                   {"start": 1.3, "end": 2.6, "text": "第二句"}])
        path, cues = davinci_transfer._write_placed_subtitles(task, placed["cut_frames"], "30")
        return self.request("subtitle", reference=self.reference, source=str(path),
                            task_dir=str(self.task_dir), fingerprint=self.fingerprint(path),
                            placed=placed, cues=cues)

    def test_subtitle_uses_current_v1_after_shift_and_enabled_track(self):
        placed, = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        for clip in self.timeline.clips.values():
            clip.start += 48
            clip.end += 48
        self.timeline.AddTrack("subtitle")
        self.timeline.AddTrack("subtitle")
        self.timeline.SetTrackEnable("subtitle", 1, False)
        old = self.timeline.add_clip("别的语言", ("subtitle", 1), 150, 40)
        with patch.object(old, "GetName", wraps=old.GetName) as read_old_text:
            result = self.send_subtitles(placed)
        read_old_text.assert_not_called()
        self.assertEqual(result["subtitle"], "placed", result)
        self.assertEqual(result["subtitle_track"], 2)
        self.assertEqual(self.timeline.GetItemListInTrack("subtitle", 1), [old])
        self.assertEqual([(item.start, item.end) for item in self.timeline.GetItemListInTrack("subtitle", 2)],
                         [(148, 171), (187, 226)])
        ids = set(self.timeline.clips)
        self.assertEqual(self.send_subtitles(placed)["subtitle"], "placed")
        self.assertEqual(set(self.timeline.clips), ids)

    def test_subtitle_collision_keeps_existing_caption_and_preserves_srt(self):
        placed, = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.timeline.AddTrack("subtitle")
        old = self.timeline.add_clip("手工字幕", ("subtitle", 1), 120, 20)
        result = self.send_subtitles(placed)
        self.assertEqual(result["subtitle"], "media_pool")
        self.assertIn("已有字幕", result["subtitle_note"])
        self.assertEqual(self.timeline.GetItemListInTrack("subtitle", 1), [old])
        self.assertEqual((old.start, old.end), (120, 140))

    def test_subtitle_partial_move_is_rolled_back_without_touching_edit(self):
        placed, = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.timeline.fail_move = self.timeline.move_count + 1
        state = set(self.timeline.clips)
        result = self.send_subtitles(placed)
        self.assertEqual(result["subtitle"], "media_pool")
        self.assertFalse(result["recovery_unconfirmed"])
        self.assertEqual(set(self.timeline.clips), state)
        self.assertEqual(self.timeline.GetTrackCount("subtitle"), 0)

    def test_batch_moves_all_subtitles_once_and_leaves_five_seconds_between_tasks(self):
        tasks = [
            dict(self.job("first"), task_id="42", output_folder_name="智能剪辑结果",
                 subtitle_cues=[{"start": 0.0, "end": 0.8, "text": "第一项"}]),
            dict(self.job("second", placeholder=False), task_id="43", output_folder_name="智能剪辑结果",
                 subtitle_cues=[{"start": 0.2, "end": 0.9, "text": "第二项"}]),
        ]
        with patch.object(davinci_transfer, "request", side_effect=self.request) as request:
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": tasks}, self.context)
        first, second = result["rows"]
        self.assertEqual((first["subtitle"], second["subtitle"]), ("placed", "placed"))
        self.assertEqual(second["start"] - first["end"], 150)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["apply", "subtitles"])
        self.assertEqual(self.timeline.move_count, 5)
        self.assertEqual(self.pool.clip_append_sizes, [4, 4])
        self.assertEqual(self.pool.subtitle_modes, ["direct"])
        self.assertEqual([(item.start, item.end, item.GetName())
                          for item in self.timeline.GetItemListInTrack("subtitle", 1)],
                         [(100, 124, "第一项"), (346, 367, "第二项")])
        task_bin = self.pool.category.GetSubFolderList()[0]
        results = task_bin.GetSubFolderList()[0]
        self.assertEqual(len(results.GetClipList()), 2)
        self.assertTrue(all(Path(row["srt"]).is_file() for row in (first, second)))

    def test_batch_subtitle_collision_preserves_manual_cues_and_places_other_tasks(self):
        self.timeline.AddTrack("subtitle")
        old = self.timeline.add_clip("手工字幕", ("subtitle", 1), 112, 10)
        tasks = [
            dict(self.job(key, placeholder=index == 0), task_id=str(42 + index),
                 output_folder_name="智能剪辑结果",
                 subtitle_cues=[{"start": 0.0, "end": 0.8, "text": key}])
            for index, key in enumerate(("first", "second"))
        ]
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            first, second = davinci_transfer.run_transfer({"reference": self.reference, "tasks": tasks},
                                                         self.context)["rows"]
        self.assertEqual((first["subtitle"], second["subtitle"]), ("media_pool", "placed"))
        self.assertEqual([(item.start, item.end, item.GetName())
                          for item in self.timeline.GetItemListInTrack("subtitle", 1)],
                         [(112, 122, "手工字幕"), (340, 364, "second")])
        self.assertIs(self.timeline.clips["手工字幕"], old)
        self.assertNotIn("direct", self.pool.subtitle_modes)

    def test_direct_subtitle_readback_falls_back_only_after_removing_new_cues(self):
        self.timeline.AddTrack("subtitle")
        original = self.timeline.add_clip("旧字幕", ("subtitle", 1), 112, 21)
        append = self.pool.AppendToTimeline

        def shifted(items):
            before = set(self.timeline.clips)
            result = append(items)
            if isinstance(items[0], Media):
                for key in self.timeline.clips.keys() - before:
                    self.timeline.clips[key].start += 12
                    self.timeline.clips[key].end += 12
            return result

        tasks = [
            dict(self.job(key, placeholder=False), task_id=str(42 + index),
                 output_folder_name="智能剪辑结果",
                 subtitle_cues=[{"start": 0.0, "end": 0.8, "text": key}])
            for index, key in enumerate(("first", "second"))
        ]
        with patch.object(self.pool, "AppendToTimeline", side_effect=shifted), patch.object(
            davinci_transfer, "request", side_effect=self.request
        ):
            first, second = davinci_transfer.run_transfer({"reference": self.reference, "tasks": tasks},
                                                         self.context)["rows"]
        self.assertEqual(self.pool.subtitle_modes, ["direct", "staged"])
        self.assertEqual((first["subtitle"], second["subtitle"]), ("placed", "placed"))
        self.assertIs(self.timeline.clips["旧字幕"], original)
        self.assertEqual([(item.start, item.end, item.GetName())
                          for item in self.timeline.GetItemListInTrack("subtitle", 1)],
                         [(112, 133, "旧字幕"), (340, 364, "first"), (580, 604, "second")])

    def test_partial_bulk_append_is_removed_before_the_verified_serial_retry(self):
        append = self.pool.AppendToTimeline

        def partial(items):
            if len(items) == 4:
                append(items[:1])
                return []
            return append(items)

        with patch.object(self.pool, "AppendToTimeline", side_effect=partial):
            [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.assertEqual(row["state"], "placed", row)
        self.assertEqual(self.pool.clip_append_sizes, [1, 1, 1, 1, 1])
        self.assertIn("item-1", self.timeline.deleted)
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VIDEO)), 2)
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VOICE)), 2)

    def test_tail_batch_uses_one_trial_for_three_tasks_and_retains_existing_a2(self):
        old_a2 = self.timeline.add_clip("旧音乐", MUSIC, 100, 90)
        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43, 44)]
        rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertEqual([row["state"] for row in rows], ["placed"] * 3)
        self.assertEqual([(row["start"], row["end"]) for row in rows], [(340, 430), (580, 670), (820, 910)])
        self.assertEqual(self.pool.clip_append_sizes, [12])
        self.assertEqual(self.timeline.move_count, 2)
        self.assertEqual(self.timeline.GetItemListInTrack(*MUSIC), [old_a2])
        self.assertEqual(self.timeline.clips["placeholder"].start, 100)
        for row in rows:
            for video, audio in zip(row["video_ids"], row["audio_ids"]):
                picture, voice = self.timeline.clips[video], self.timeline.clips[audio]
                self.assertEqual(picture.GetLinkedItems(), [voice])
                self.assertEqual(voice.GetLinkedItems(), [picture])
                self.assertEqual((picture.GetStart(), picture.GetEnd()), (voice.GetStart(), voice.GetEnd()))

    def test_switch_during_batch_trial_cleans_verified_receipts_and_restores_selection(self):
        other = Timeline()
        other.GetUniqueId = lambda: "other-timeline"
        other.GetName = lambda: "Reels"
        untouched = other.add_clip("keep", VIDEO, 100, 60)
        current = [self.timeline]
        self.project.GetCurrentTimeline = lambda: current[0]
        self.project.GetTimelineCount = lambda: 2
        self.project.GetTimelineByIndex = lambda index: (self.timeline, other)[index - 1]
        self.project.SetCurrentTimeline = lambda timeline: current.__setitem__(0, timeline) is None
        append = self.pool.AppendToTimeline

        def switch_after_append(entries):
            clips = append(entries)
            current[0] = other
            return clips

        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43, 44)]
        with patch.object(self.pool, "AppendToTimeline", side_effect=switch_after_append):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertTrue(all(row["state"] == "failed" and not row["recovery_unconfirmed"] for row in rows), rows)
        self.assertTrue(all("Reels" in row["message"] and "本次临时轨已清理" in row["message"] for row in rows))
        self.assertEqual(len(rows), 3)
        self.assertIs(current[0], other)
        self.assertEqual(other.clips, {"keep": untouched})
        self.assertEqual(set(self.timeline.clips), {"placeholder"})
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})
        self.assertEqual(self.timeline.move_count, 0)
        self.assertEqual(self.pool.clip_append_sizes, [12])

    def test_existing_nonempty_trial_stops_retry_before_any_append(self):
        self.timeline.AddTrack("video")
        self.timeline.SetTrackName("video", 2, "智能剪辑临时-0123456789")
        self.timeline.SetTrackEnable("video", 2, False)
        self.timeline.add_clip("old-trial-item", ("video", 2), 340, 30)
        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43, 44)]
        rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertEqual([row["state"] for row in rows], ["failed"] * 3)
        self.assertTrue(all("临时轨 V2" in row["message"] for row in rows))
        self.assertEqual(self.pool.clip_append_sizes, [])
        self.assertEqual(set(self.timeline.clips), {"placeholder", "old-trial-item"})

    def test_failed_sync_link_restores_placeholder_without_leaving_unlinked_clips(self):
        self.timeline.fail_link = True
        [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False))
        self.assertIn("音画链接", row["message"])
        self.assertEqual(set(self.timeline.clips), {"placeholder"})
        self.assertEqual(self.timeline.clips["placeholder"].track, VIDEO)

    def test_import_restores_one_frame_lost_when_moving_to_v1(self):
        move = self.timeline.MoveItems

        def short_move(items, position, move_linked):
            result = move(items, position, move_linked)
            if items[0].track == VIDEO and items[0].id != "placeholder":
                items[0].end -= 1
            return result

        with patch.object(self.timeline, "MoveItems", side_effect=short_move):
            [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.assertEqual(row["state"], "placed", row)
        self.assertIn("已自动补齐 1 个", row["message"])
        video = [self.timeline.clips[key] for key in row["video_ids"]]
        voice = [self.timeline.clips[key] for key in row["audio_ids"]]
        self.assertEqual([(item.start, item.end) for item in video], [(100, 130), (130, 190)])
        self.assertEqual([(item.start, item.end) for item in voice], [(100, 130), (130, 190)])
        self.assertEqual(video[0].GetLinkedItems(), [voice[0]])

    def test_tail_import_restores_one_frame_lost_during_linking(self):
        link = self.timeline.SetClipsLinked

        def short_after_link(items, linked):
            result = link(items, linked)
            if items[0].start == 340:
                items[0].end -= 1
            return result

        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43, 44)]
        with patch.object(self.timeline, "SetClipsLinked", side_effect=short_after_link):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertEqual([row["state"] for row in rows], ["placed"] * 3)
        self.assertIn("已自动补齐 1 个", rows[0]["message"])
        self.assertNotIn("补齐", rows[1]["message"])
        self.assertEqual(self.timeline.clips[rows[0]["video_ids"][0]].end, 370)
        self.assertEqual(rows[1]["start"] - rows[0]["end"], 150)

    def test_two_frame_loss_does_not_expand_the_existing_placeholder(self):
        move = self.timeline.MoveItems

        def short_move(items, position, move_linked):
            result = move(items, position, move_linked)
            if items[0].track == VIDEO and items[0].id != "placeholder":
                items[0].end -= 2
            return result

        with patch.object(self.timeline, "MoveItems", side_effect=short_move):
            [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False))
        self.assertEqual(set(self.timeline.clips), {"placeholder"})
        self.assertEqual(self.timeline.clips["placeholder"].end, 190)

    def test_one_frame_repair_on_video_two_preserves_audio_subtitles_and_gaps(self):
        [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        self.timeline.AddTrack("video")
        pictures = [self.timeline.clips[key] for key in row["video_ids"]]
        self.timeline.MoveItems(pictures, {"trackIndex": 2, "startFrame": 100}, False)
        pictures[0].end -= 1
        self.timeline.AddTrack("subtitle")
        subtitle = self.timeline.add_clip("旧字幕", ("subtitle", 1), 100, 80)
        music = self.timeline.add_clip("旧音乐", MUSIC, 100, 90)
        later = self.timeline.add_clip("下一任务", ("video", 2), 340, 30)
        before = {item.id: (item.track, item.start, item.end) for item in
                  [subtitle, music, later, *(self.timeline.clips[key] for key in row["audio_ids"])]}
        plan = self.request("gap_plan", task_dirs=[str(self.task_dir)])
        self.assertEqual([(r["track"], r["end"], r["target_end"]) for r in plan["repairs"]], [(2, 129, 130)])
        self.assertEqual(self.request("gap_repair", **plan, task_dirs=[str(self.task_dir)])["repaired"], 1)
        self.assertEqual(pictures[0].end, pictures[1].start)
        self.assertEqual(before, {key: (self.timeline.clips[key].track, self.timeline.clips[key].start,
                                        self.timeline.clips[key].end) for key in before})
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.request("gap_repair", **plan, task_dirs=[str(self.task_dir)])

    def test_repair_does_not_extend_into_existing_picture(self):
        [row] = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"]
        picture = self.timeline.clips[row["video_ids"][0]]
        picture.end -= 1
        self.timeline.add_clip("其他画面", VIDEO, picture.end, 1)
        self.assertEqual(self.request("gap_plan", task_dirs=[str(self.task_dir)])["repairs"], [])

    def test_local_render_ends_on_last_included_frame(self):
        from davinci_legacy import batch_export
        self.timeline.add_clip("配乐", MUSIC, 100, 90)
        written = []
        project = SimpleNamespace(LoadRenderPreset=lambda _name: True,
                                  SetRenderSettings=lambda settings: written.append(settings) or True,
                                  AddRenderJob=lambda: "render-1")
        settings = dict(batch_export.DEFAULTS, output_root=str(self.root), auto_start_render=False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(batch_export.execute_export(project, self.timeline, settings), ["render-1"])
        self.assertEqual((written[0]["MarkIn"], written[0]["MarkOut"]), (100, 189))

    def test_tail_batch_partial_write_is_rolled_back_before_per_task_fallback(self):
        tasks = [dict(self.job(str(number), placeholder=False), task_id=str(number)) for number in (42, 43, 44)]
        self.timeline.fail_move = 2
        rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertEqual([row["state"] for row in rows], ["placed"] * 3)
        self.assertEqual(self.pool.clip_append_sizes, [12, 4, 4, 4])
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VIDEO)), 7)
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VOICE)), 6)
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

    def test_two_tasks_pass_unchanged_export_helper_mark_ranges_and_numbering(self):
        self.pool.inclusive = True
        used = []

        def select(pool_id, duration, *, avoid_item_ids):
            used.append((pool_id, duration, avoid_item_ids))
            return {"pool_id": pool_id, "item_id": "track-" + str(len(used)), "source_path": str(self.music),
                    "source_in_seconds": 1.0, "available_seconds": 10.0,
                    "source_fingerprint": self.fingerprint(self.music)}

        with patch.object(davinci_transfer, "request", side_effect=self.request), patch.object(
            davinci_transfer, "music_api", return_value=SimpleNamespace(select_music_segment=select)
        ):
            result = davinci_transfer.run_transfer({
                "reference": self.reference, "tasks": [self.job(), self.job("second", placeholder=False)],
                "music_pool_id": "library",
            }, self.context)
        self.assertEqual(used, [("library", 3.0, ()), ("library", 3.0, ("track-1",))])
        self.assertEqual([row["music"] for row in result["rows"]], ["added", "added"])
        self.assertEqual([(row["start"], row["end"]) for row in result["rows"]], [(100, 190), (340, 430)])
        self.assertEqual([clip.GetSourceStartFrame() for clip in self.timeline.GetItemListInTrack(*MUSIC)], [30, 30])
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VIDEO)), 4)
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VOICE)), 4)
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

        helper_path = Path(r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility\DaVinciHelper.py")
        if not helper_path.is_file():
            self.skipTest("本机未安装用于验收的原版脚本")
        spec = importlib.util.spec_from_file_location("original_resolve_export_test", helper_path)
        helper = importlib.util.module_from_spec(spec)
        with patch("sys.dont_write_bytecode", True):
            spec.loader.exec_module(helper)
        self.assertEqual(Path(helper.__file__), helper_path)
        render_settings = []
        project = SimpleNamespace(
            LoadRenderPreset=lambda _name: True,
            SetRenderSettings=lambda settings: render_settings.append(settings) or True,
            AddRenderJob=lambda: f"job-{len(render_settings)}",
        )
        settings = dict(helper.DEFAULTS, begin_index=17, video_track=1, audio_track=2,
                        output_root=str(self.root), auto_start_render=False, preflight_alignment=True)
        # The installed helper owns output naming and numbering. New builds
        # require explicit approval if fixture source folders (42) differ from
        # export folders (17/18). Exercise both branches on the fake project.
        with contextlib.redirect_stdout(io.StringIO()):
            if hasattr(helper, "check_render_directory_numbers"):
                self.assertEqual(helper.execute_export(project, self.timeline, settings), [])
                self.assertEqual(render_settings, [])
                with patch.object(helper, "show_message_dialog", return_value=True) as confirm:
                    jobs = helper.execute_export(project, self.timeline, settings, ui=object())
                confirm.assert_called_once()
            else:
                jobs = helper.execute_export(project, self.timeline, settings)
        self.assertEqual(jobs, ["job-1", "job-2"])
        self.assertEqual([(row["MarkIn"], row["MarkOut"]) for row in render_settings], [(100, 190), (340, 430)])
        self.assertEqual([Path(row["TargetDir"]).name for row in render_settings], ["17", "18"])

    def test_a2_mismatch_or_insufficient_capacity_keeps_original(self):
        self.timeline.add_clip("original-music", MUSIC, 100, 70)
        for task in (self.job(), self.job(end=5)):
            with self.subTest(task=task):
                row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
                self.assertEqual(row["state"], "failed")
                self.assertFalse(row["recovery_unconfirmed"])
                self.assertEqual(self.timeline.clips["placeholder"].track, VIDEO)
                self.assertEqual(set(self.timeline.clips), {"placeholder", "original-music"})

    def test_mid_move_failure_restores_same_id_and_never_ripples(self):
        self.timeline.fail_move = 3
        row = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False))
        self.assertEqual(self.timeline.clips["placeholder"].track, VIDEO)
        self.assertEqual(set(self.timeline.clips), {"placeholder"})
        self.assertNotIn("placeholder", self.timeline.deleted)
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE, MUSIC})

    def test_unconfirmed_restore_keeps_parked_placeholder_and_stops_batch(self):
        self.timeline.fail_move = 3
        self.timeline.fail_restore = True
        rows = self.request("apply", reference=self.reference, tasks=[self.job(), self.job("next", placeholder=False)])["rows"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["recovery_unconfirmed"])
        self.assertIn("占位恢复未确认", rows[0]["message"])
        self.assertIn("placeholder", self.timeline.clips)

    def test_delete_rejected_rolls_back_the_same_placeholder(self):
        self.timeline.reject_delete = True
        row = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False))
        self.assertEqual(self.timeline.clips["placeholder"].track, VIDEO)
        self.assertEqual(set(self.timeline.clips), {"placeholder"})

    def test_absent_music_track_returns_pending_and_leaves_no_track(self):
        self.timeline.names.pop(MUSIC)
        self.timeline.enabled.pop(MUSIC)
        row = self.request("apply", reference=self.reference, tasks=[self.job()])["rows"][0]
        self.assertEqual((row["state"], row["music"]), ("placed", "pending"))
        self.assertEqual(set(self.timeline.names), {VIDEO, VOICE})

    def test_mismatched_identity_never_deletes_a_v1_item(self):
        for changes in ({"task_key": "other"}, {"track": 2}, {"start": 101}, {"id": "other"}):
            task = self.job()
            task["placeholder"].update(changes)
            row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
            self.assertEqual(row["state"], "failed")
            self.assertEqual(set(self.timeline.clips), {"placeholder"})
            self.assertEqual(self.timeline.deleted, [])

    def test_no_a2_is_pending_and_old_later_number_is_preserved(self):
        self.timeline.add_clip("existing-later-music", MUSIC, 240, 60)
        with patch.object(davinci_transfer, "request", side_effect=self.request), patch.object(
            davinci_transfer, "music_api"
        ) as music:
            result = davinci_transfer.run_transfer(
                {"reference": self.reference, "tasks": [self.job()], "music_pool_id": "library"}, self.context
            )
        music.assert_not_called()
        self.assertEqual(result["rows"][0]["music"], "pending")
        self.assertIn("编号", result["rows"][0]["message"])
        self.assertEqual([clip.id for clip in self.timeline.GetItemListInTrack(*MUSIC)], ["existing-later-music"])

    def test_stale_music_file_leaves_voice_and_picture_committed(self):
        version = self.fingerprint(self.music)
        self.music.write_bytes(b"modified")
        with patch.object(davinci_transfer, "request", side_effect=self.request), patch.object(
            davinci_transfer, "music_api", return_value=SimpleNamespace(select_music_segment=lambda *_a, **_kw: {
                "pool_id": "library", "item_id": "music", "source_path": str(self.music), "source_in_seconds": 0,
                "available_seconds": 10, "source_fingerprint": version,
            })
        ):
            result = davinci_transfer.run_transfer(
                {"reference": self.reference, "tasks": [self.job()], "music_pool_id": "library"}, self.context
            )
        self.assertEqual(result["rows"][0]["state"], "placed")
        self.assertEqual(result["rows"][0]["music"], "pending")
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VIDEO)), 2)
        self.assertEqual(len(self.timeline.GetItemListInTrack(*VOICE)), 2)
        self.assertEqual(self.timeline.GetItemListInTrack(*MUSIC), [])

    def test_destination_combobox_selects_other_timeline_without_manual_clip_selection(self):
        context = SimpleNamespace(_host=SimpleNamespace(is_enabled=lambda _plugin_id: True))
        jobs = [{"key": "first", "label": "任务一", "cuts": self.job()["cuts"]}]
        dialog = ResolveTargetDialog(context, jobs, None)
        self.addCleanup(dialog.deleteLater)
        with patch("app_plugins.builtin.smart_video_editor.davinci_ui.list_libraries", return_value=[("id", "库")]) as music:
            other = {**self.reference, "timeline_id": "other", "timeline": "另一个时间线"}
            dialog._loaded({"project": "Test", "current_id": self.reference["timeline_id"],
                            "timelines": [self.reference, other]})
            self.assertFalse(dialog.enable_music.isChecked())
            self.assertFalse(dialog.keep_short_music.isChecked())
            music.assert_not_called()
            dialog.enable_music.setChecked(True)
            music.assert_called_once_with(True)
            self.assertTrue(dialog.library.isHidden())
            self.assertEqual(dialog.library.currentData(), "id")
        dialog.timeline_combo.setCurrentIndex(1)
        dialog.keep_short_music.setChecked(True)
        dialog.accept()
        self.assertEqual(dialog.payload["reference"]["timeline_id"], "other")
        self.assertEqual(dialog.payload["tasks"], jobs)
        self.assertEqual(dialog.payload["music_pool_id"], "id")
        self.assertIs(dialog.payload["keep_short_music"], True)

    def test_automatic_placeholder_expands_and_moves_later_tracks_together(self):
        placeholder = self.timeline.clips["placeholder"]
        placeholder.GetName = lambda: "智能剪辑占位-42"
        self.timeline.add_clip("later-video", VIDEO, 220, 60)
        self.timeline.add_clip("later-voice", VOICE, 220, 60)
        self.timeline.add_clip("later-music", MUSIC, 220, 60)
        subtitle = ("subtitle", 1)
        self.timeline.names[subtitle] = "Subtitles"
        self.timeline.add_clip("later-subtitle", subtitle, 228, 40)
        self.timeline.add_clip("unnamed-image", VIDEO, 300, 50)
        task = {**self.job(placeholder=False, end=5), "task_id": "42"}
        row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual((row["state"], row["start"], row["end"], row["shifted_count"]), ("placed", 100, 220, 5))
        self.assertNotIn("placeholder", self.timeline.clips)
        self.assertEqual([self.timeline.clips[name].start for name in
                          ("later-video", "later-voice", "later-music", "later-subtitle", "unnamed-image")],
                         [250, 250, 250, 258, 330])
        self.assertEqual(row["music"], "pending")

    def test_failed_shift_restores_original_positions_and_placeholder(self):
        self.timeline.clips["placeholder"].GetName = lambda: "智能剪辑占位-42"
        self.timeline.add_clip("later-video", VIDEO, 220, 60)
        self.timeline.add_clip("later-audio", VOICE, 220, 60)
        self.timeline.fail_move = 2
        task = {**self.job(placeholder=False, end=5), "task_id": "42"}
        row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False))
        self.assertEqual(self.timeline.clips["later-video"].start, 220)
        self.assertEqual(self.timeline.clips["later-audio"].start, 220)
        self.assertEqual(self.timeline.clips["placeholder"].track, VIDEO)

    def test_rollback_shifts_each_track_as_one_group(self):
        self.timeline.clips["placeholder"].GetName = lambda: "智能剪辑占位-42"
        snapshots = {}
        for i in range(3):
            for track in (VIDEO, VOICE, MUSIC):
                start = 250 + i * 100
                item = self.timeline.add_clip(f"{track[0]}-{track[1]}-{i}", track, start, 60)
                snapshots[item.id] = (item.start, item.end)
        self.timeline.reject_delete = True
        original_move = self.timeline.MoveItems
        calls = []

        def moved(items, position, linked):
            selected = [item.id for item in items if item.id in snapshots]
            if selected and "trackIndex" in position:
                calls.append((items[0].track, len(selected), position["startFrame"]))
            return original_move(items, position, linked)

        with patch.object(self.timeline, "MoveItems", side_effect=moved):
            [row] = self.request("apply", reference=self.reference,
                                 tasks=[dict(self.job(placeholder=False, end=5), task_id="42")])["rows"]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False), row)
        self.assertEqual(sorted(calls), sorted((track, 3, frame) for track in (VIDEO, VOICE, MUSIC) for frame in (250, 280)))
        self.assertEqual({key: (self.timeline.clips[key].start, self.timeline.clips[key].end)
                          for key in snapshots}, snapshots)

    def test_all_following_tracks_move_in_one_request_if_resolve_supports_it(self):
        self.timeline.mixed_moves = True
        self.timeline.clips["placeholder"].GetName = lambda: "智能剪辑占位-42"
        self.timeline.AddTrack("subtitle")
        tracks = (VIDEO, VOICE, MUSIC, ("subtitle", 1))
        source = {self.timeline.add_clip(f"following-{index}", track, 250 + index * 2, 60)
                  for index, track in enumerate(tracks)}
        original = self.timeline.MoveItems
        requests = []

        def moved(items, pos, linked):
            if any(item in source for item in items):
                requests.append((set(items), pos))
            return original(items, pos, linked)

        with patch.object(self.timeline, "MoveItems", side_effect=moved):
            [row] = self.request("apply", reference=self.reference,
                                 tasks=[dict(self.job(placeholder=False, end=5), task_id="42")])["rows"]
        self.assertEqual(row["state"], "placed", row)
        self.assertEqual(requests, [(source, {"startFrame": 280})])
        self.assertEqual({item.track for item in source}, set(tracks))
        self.assertEqual(sorted(item.start for item in source), [280, 282, 284, 286])

    def test_short_a2_retains_original_even_when_later_tracks_can_move(self):
        self.timeline.clips["placeholder"].GetName = lambda: "智能剪辑占位-42"
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 2900)
        task = {**self.job(placeholder=False, end=5), "task_id": "42"}
        result = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual(result["state"], "failed")
        self.assertIn("原 A2 音源还剩", result["message"])
        self.assertEqual(set(self.timeline.clips), {"placeholder", "original-music"})
        self.assertEqual((original.start, original.end), (100, 190))

    def test_disabled_short_a2_allows_picture_voice_and_subtitles_with_no_new_music(self):
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 2900)
        original.enabled = False
        self.timeline.AddTrack("subtitle")
        following = [self.timeline.add_clip(key, track, start, length)
                     for key, track, start, length in (("next-video", VIDEO, 340, 90), ("next-voice", VOICE, 340, 90),
                                                       ("next-music", MUSIC, 340, 90),
                                                       ("后方字幕", ("subtitle", 1), 350, 30))]
        self.timeline.mixed_moves = True
        task = dict(self.job(end=5), task_id="1", output_folder_name="智能剪辑结果",
                    subtitle_cues=[{"start": 0.1, "end": 0.8, "text": "新任务字幕"}])
        with patch.object(davinci_transfer, "request", side_effect=self.request), patch.object(davinci_transfer, "music_api") as music:
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task],
                                                     "music_pool_id": "library"}, self.context)
            music.assert_not_called()
        row, = result["rows"]
        self.assertEqual((row["state"], row["music"], row["subtitle"], row["start"], row["end"]),
                         ("placed", "pending", "placed", 100, 220), row)
        self.assertIn("待补配乐 1 项", result["summary"])
        self.assertIn("再批量导出", row["message"])
        self.assertIs(self.timeline.clips[original.id], original)
        self.assertEqual((original.start, original.end, original.GetSourceStartFrame(), original.GetSourceEndFrame(),
                          original.enabled), (100, 190, 2900, 2990, False))
        self.assertEqual([item.start for item in following], [370, 370, 370, 380])
        self.assertEqual(len(self.timeline.GetItemListInTrack(*MUSIC)), 2)

    def test_enabled_short_a2_allows_pending_only_when_requested(self):
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 2900)
        task = dict(self.job(end=5), task_id="1")
        with patch.object(davinci_transfer, "request", side_effect=self.request):
            result = davinci_transfer.run_transfer({"reference": self.reference, "tasks": [task],
                                                     "keep_short_music": True}, self.context)
        row, = result["rows"]
        self.assertEqual((row["state"], row["music"], row["end"]), ("placed", "pending", 220), row)
        self.assertEqual((original.start, original.end, original.enabled), (100, 190, True))

    def test_short_a2_commit_failure_restores_placeholder_and_following(self):
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 2900)
        original.enabled = False
        later = self.timeline.add_clip("next-music", MUSIC, 340, 90)
        self.timeline.reject_delete = True
        row, = self.request("apply", reference=self.reference, tasks=[dict(self.job(end=5), task_id="1")])["rows"]
        self.assertEqual((row["state"], row["recovery_unconfirmed"]), ("failed", False), row)
        self.assertEqual(set(self.timeline.clips), {"placeholder", "original-music", "next-music"})
        self.assertEqual((original.start, original.end, original.enabled, later.start, later.end),
                         (100, 190, False, 340, 430))

    def test_original_a2_extends_without_changing_music_id_number_or_gap(self):
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 20)
        later_audio = self.timeline.add_clip("next-music", MUSIC, 340, 90, Media(self.music), 220)
        later_video = self.timeline.add_clip("next-video", VIDEO, 340, 90)
        result, = self.request("apply", reference=self.reference, tasks=[dict(self.job(end=5), task_id="1")])["rows"]
        self.assertEqual((result["state"], result["music"]), ("placed", "existing"))
        self.assertIn("延长原 A2", result["message"])
        self.assertIs(self.timeline.clips[original.id], original)
        self.assertEqual((original.start, original.end, original.GetSourceStartFrame()), (100, 220, 20))
        self.assertEqual((later_video.start, later_audio.start), (370, 370))
        self.assertEqual(later_audio.start - original.end, 150)
        self.assertEqual(later_audio.GetSourceStartFrame(), 220)

    def test_same_start_disabled_short_slot_extends_and_keeps_number(self):
        picture = self.task_dir / "cover.png"
        picture.touch()
        self.timeline.clips["placeholder"].media = Media(picture)
        original = self.timeline.add_clip("original-music", MUSIC, 100, 84, Media(self.music), 20)
        original.enabled = False
        later = self.timeline.add_clip("next-music", MUSIC, 340, 90)
        task = dict(self.job(placeholder=False), task_id="1")
        row, = self.request("apply", reference=self.reference, tasks=[task])["rows"]
        self.assertEqual((row["state"], row["music"], row["start"], row["end"]), ("placed", "pending", 100, 190), row)
        self.assertEqual((original.start, original.end, original.GetSourceStartFrame(), original.enabled),
                         (100, 190, 20, False))
        self.assertEqual((later.start, later.end), (340, 430))

    def test_mismatched_placeholder_does_not_accept_enabled_or_different_start_a2(self):
        self.timeline.clips["placeholder"].GetName = lambda: "智能剪辑占位-1"
        original = self.timeline.add_clip("original-music", MUSIC, 100, 84, Media(self.music), 20)
        task = dict(self.job(placeholder=False), task_id="1")
        for start, enabled in ((100, True), (101, False)):
            with self.subTest(start=start, enabled=enabled):
                original.start, original.enabled = start, enabled
                row, = self.request("apply", reference=self.reference, tasks=[task])["rows"]
                self.assertEqual(row["state"], "failed", row)
                self.assertIn("区间不一致", row["message"])
                self.assertEqual(set(self.timeline.clips), {"placeholder", "original-music"})

    def test_commit_failure_restores_music_before_returning_later_tracks(self):
        original = self.timeline.add_clip("original-music", MUSIC, 100, 90, Media(self.music), 20)
        later = self.timeline.add_clip("next-music", MUSIC, 195, 90, Media(self.music), 220)
        self.timeline.reject_delete = True
        result, = self.request("apply", reference=self.reference, tasks=[dict(self.job(end=5), task_id="1")])["rows"]
        self.assertEqual((result["state"], result["recovery_unconfirmed"]), ("failed", False), result)
        self.assertEqual((original.start, original.end, original.GetSourceEndFrame()), (100, 190, 110))
        self.assertEqual((later.start, later.end), (195, 285))
        self.assertEqual(set(self.timeline.clips), {"placeholder", "original-music", "next-music"})

    def test_original_a2_order_counts_disabled_and_binds_task_owned_still(self):
        earlier = self.timeline.add_clip("disabled-a2", MUSIC, 100, 90)
        earlier.enabled = False
        picture = self.task_dir / "cover.png"
        picture.write_bytes(b"still")
        replacement = self.timeline.add_clip("same-task-picture", VIDEO, 250, 90, Media(picture))
        self.timeline.add_clip("matching-a2", MUSIC, 250, 90)
        task = {**self.job(placeholder=False), "task_id": "2"}
        row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual((row["state"], row["start"], row["end"], row["music"]), ("placed", 250, 340, "existing"))
        self.assertNotIn(replacement.id, self.timeline.clips)
        self.assertEqual(self.timeline.deleted, [replacement.id])
        self.assertFalse(earlier.enabled)
        self.assertEqual(self.timeline.clips["matching-a2"].start, 250)

    def test_numbered_task_keeps_unowned_still_or_existing_edit(self):
        self.timeline.add_clip("music-slot", MUSIC, 100, 90)
        case_dir = self.root / "selected-task"
        case_dir.mkdir()
        for file in ("unowned.png", "unowned.mp4"):
            with self.subTest(file=file):
                self.timeline.clips["placeholder"].media = Media(self.root / file)
                task = {**self.job(placeholder=False), "task_id": "1", "task_dir": str(case_dir)}
                row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
                self.assertEqual(row["state"], "failed")
                self.assertEqual(set(self.timeline.clips), {"placeholder", "music-slot"})
                self.assertEqual(self.timeline.deleted, [])

    def test_two_numbered_tasks_replace_copies_of_the_same_borrowed_still(self):
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        self.timeline.clips.pop("placeholder")
        parent = self.task_dir.parent
        borrowed = parent / "1244" / "still.png"
        borrowed.parent.mkdir()
        borrowed.write_bytes(b"borrowed still")
        tasks = []
        for number, start in ((1245, 100), (1246, 340)):
            directory = parent / str(number)
            directory.mkdir()
            source = directory / "input.mp4"
            source.write_bytes(b"new source")
            self.timeline.add_clip(f"borrowed-{number}", VIDEO, start, 90, Media(borrowed))
            self.timeline.add_clip(f"music-{number}", MUSIC, start, 90)
            task = dict(self.job(str(number), placeholder=False), task_id=str(number), task_dir=str(directory))
            for cut in task["cuts"]:
                cut.update(source=str(source), fingerprint=self.fingerprint(source))
            tasks.append(task)
        with patch.dict(EXPORT_DEFAULTS, begin_index=1245):
            rows = self.request("apply", reference=self.reference, tasks=tasks)["rows"]
        self.assertEqual([(row["state"], row.get("start"), row.get("music")) for row in rows],
                         [("placed", 100, "existing"), ("placed", 340, "existing")], rows)
        self.assertCountEqual(self.timeline.deleted, ["borrowed-1245", "borrowed-1246"])
        self.assertTrue(borrowed.is_file())
        self.assertEqual([self.timeline.clips[f"music-{n}"].start for n in (1245, 1246)], [100, 340])

    def test_borrowed_still_does_not_replace_an_existing_edit_or_wrong_slot(self):
        from davinci_legacy.smart_edit import EXPORT_DEFAULTS
        original = self.timeline.clips["placeholder"]
        borrowed = self.task_dir.parent / "41" / "cover.png"
        borrowed.parent.mkdir()
        borrowed.write_bytes(b"borrowed still")
        original.media = Media(borrowed)
        self.timeline.add_clip("music-slot", MUSIC, 100, 90)
        task = dict(self.job(placeholder=False), task_id="42")
        with patch.dict(EXPORT_DEFAULTS, begin_index=42):
            original.end = 189
            row, = self.request("apply", reference=self.reference, tasks=[task])["rows"]
            self.assertIn("不完全相同", row["message"])
            original.end = 190
            voice = self.timeline.add_clip("existing-voice", VOICE, 184, 6, Media(self.video))
            row, = self.request("apply", reference=self.reference, tasks=[task])["rows"]
            self.assertIn("已有 A1", row["message"])
            self.assertIs(self.timeline.clips[voice.id], voice)
            self.timeline.clips.pop(voice.id)
            original.GetName = lambda: "智能剪辑占位-41"
            row, = self.request("apply", reference=self.reference, tasks=[task])["rows"]
            self.assertIn("无法确认", row["message"])
        self.assertIs(self.timeline.clips[original.id], original)
        self.assertEqual(self.timeline.deleted, [])

    def test_unrelated_clip_is_not_a_placeholder_and_appends(self):
        task = {**self.job(placeholder=False), "task_id": "42"}
        row = self.request("apply", reference=self.reference, tasks=[task])["rows"][0]
        self.assertEqual((row["state"], row["start"], row["shifted_count"]), ("placed", 340, 0))
        self.assertIn("placeholder", self.timeline.clips)

    def test_destination_resolves_live_timeline_id_instead_of_using_current_name(self):
        other = Timeline()
        other.GetUniqueId = lambda: "other-id"
        current = [self.timeline]
        self.project.GetCurrentTimeline = lambda: current[0]
        self.project.GetTimelineCount = lambda: 2
        self.project.GetTimelineByIndex = lambda index: [self.timeline, other][index - 1]
        self.project.SetCurrentTimeline = lambda timeline: current.__setitem__(0, timeline) is None
        choices = timeline_choices(self.project, self.timeline)
        self.assertEqual(choices["current_id"], self.timeline.GetUniqueId())
        self.assertIs(select_destination(self.resolve, self.project, choices["timelines"][1]), other)
        self.assertIs(current[0], other)

    def test_resolve_default_always_enters_review_and_never_starts_file_export(self):
        plugin = SmartVideoEditorPlugin()
        plugin.context = SimpleNamespace(
            parent_widget=None, log=lambda *_args, **_kw: None,
            background_tasks=SimpleNamespace(is_accepting=lambda: True),
            load_config=lambda: {engine.SMART_VIDEO_EDITOR_CONFIG_KEY: {
                "export_mode": "joined", "use_main_subtitle_settings": False,
            }},
        )
        bundle = {"settings": plugin._effective_settings(), "tasks": [{}], "summary": {}}
        self.assertEqual(bundle["settings"]["export_mode"], "resolve")
        with (
            patch.object(SmartVideoReviewDialog, "get_reviewed_bundle", return_value=bundle) as review,
            patch.object(plugin, "_remember_pending_reviews"),
            patch.object(plugin, "_send_review_to_resolve") as send,
            patch.object(plugin, "_start_worker") as export,
        ):
            plugin._handle_analysis(bundle)
        review.assert_called_once()
        send.assert_called_once_with(bundle)
        export.assert_not_called()

    def test_saved_review_reuses_user_ranges_without_loading_a_model(self):
        settings = engine.normalize_smart_video_editor_settings({})
        task = {"task_id": "42", "task_dir": str(self.task_dir), "script": "a line", "language": "en",
                "clips": [{"source": str(self.video), "source_index": 0, "export_order": 1,
                           "script_word_start": 0, "script_word_end": 1, "status": "green",
                           "kept_ranges": [[0.25, 1.0], [1.5, 2.5]]}]}
        task["analysis_signature"] = engine._task_analysis_signature(task, [self.video], settings)
        report_path = engine._task_report_path(task, settings)
        report_path.parent.mkdir()
        report_path.write_text(json.dumps({"settings": settings, "task": task}), encoding="utf-8")
        target = {"target_dir": self.task_dir, "task": SimpleNamespace(task_id=42, task_audio_text="a line")}
        with patch.object(engine, "transcribe_source", side_effect=AssertionError("must not transcribe")):
            bundle = davinci_transfer.saved_reviews([target], settings)
            cuts = davinci_transfer.reviewed_tasks(bundle)[0]["cuts"]
        self.assertEqual([(cut["start"], cut["end"]) for cut in cuts], [(0.25, 1.0), (1.5, 2.5)])
        self.video.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "无法确认原素材版本"):
            davinci_transfer.saved_reviews([target], settings)
