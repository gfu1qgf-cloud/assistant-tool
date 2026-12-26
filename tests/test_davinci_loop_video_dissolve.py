"""Offline contract tests. Load the standalone script without connecting to Resolve."""
import importlib.util
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest


try:
    from davinci_legacy import loop_video_dissolve as loop
except ModuleNotFoundError:
    spec = importlib.util.spec_from_file_location("loop_video_dissolve", Path(__file__).with_name("loop_video_dissolve.py"))
    loop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loop)


class Clip:
    def __init__(self, name, start, end, media=None):
        self.name, self.start, self.end, self.media = name, start, end, media

    def GetName(self): return self.name
    def GetStart(self): return self.start
    def GetEnd(self): return self.end
    def GetMediaPoolItem(self): return self.media


class Timeline:
    def __init__(self, uid, name, xml=""):
        self.uid, self.name, self.xml = uid, name, xml
        self.tracks = {1: []}
        self.audio = []
        self.deleted = []

    def GetUniqueId(self): return self.uid
    def GetName(self): return self.name
    def GetSetting(self, *_): return "30"
    def GetStartFrame(self): return 1000
    def GetTrackCount(self, kind):
        return len(self.tracks) if kind == "video" else int(kind == "audio" and bool(self.audio))

    def GetItemListInTrack(self, kind, track):
        return list(self.audio if kind == "audio" else self.tracks[track])

    def AddTrack(self, _kind):
        self.tracks[len(self.tracks) + 1] = []
        return True

    def DeleteTrack(self, _kind, track):
        assert not self.tracks[track]
        del self.tracks[track]
        return True

    def DeleteClips(self, items, ripple):
        assert not ripple
        for item in items:
            self.deleted.append(item)
            for items_on_track in self.tracks.values():
                if item in items_on_track:
                    items_on_track.remove(item)
        return True

    def Export(self, path, *_):
        Path(path).write_text(self.xml, encoding="utf-8")
        return True


def media(uid, frames, fps):
    return SimpleNamespace(GetMediaId=lambda: uid, GetClipProperty=lambda: {"Frames": str(frames), "FPS": fps})


INPUT_XML = """<xmeml><sequence><name>source</name><duration>1200</duration>
<rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
<media><video><track>
<clipitem id="first"><start>0</start><end>300</end><file id="file1"/></clipitem>
<clipitem id="second"><start>700</start><end>1000</end><file id="file2"/></clipitem>
</track></video></media></sequence></xmeml>"""


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.original = Timeline("original", "fixture", INPUT_XML)
        self.original.tracks[1] = [
            Clip("first", 1000, 1300, media("a", 240, "24")),
            Clip("second", 1700, 2000, media("b", 300, "30")),
        ]
        self.original.audio = [Clip("voice 1", 1000, 1500), Clip("voice 2", 1700, 2200)]
        self.catalog = [self.original]
        self.current = self.original
        self.resolve = SimpleNamespace(EXPORT_FCP_7_XML=1, EXPORT_NONE=0)
        self.pool = SimpleNamespace(DeleteTimelines=self.delete_timelines)
        self.project = SimpleNamespace(
            GetSetting=lambda *_: "30", GetCurrentTimeline=lambda: self.current,
            SetCurrentTimeline=self.select, GetMediaPool=lambda: self.pool,
            GetTimelineCount=lambda: len(self.catalog), GetTimelineByIndex=lambda n: self.catalog[n - 1],
        )

    def select(self, item):
        self.current = item
        return True

    def delete_timelines(self, timelines):
        assert self.original not in timelines
        for item in timelines:
            self.catalog.remove(item)
        return True

    def test_mixed_rate_keeps_native_bounds_and_reference_gap(self):
        plans = loop.plan_grouped_loops(self.original)
        self.assertEqual([(p["source_name"], p["start"], p["end"]) for p in plans],
                         [("first", 1000, 1500), ("second", 1700, 2200)])
        self.assertEqual(plans[0]["segments"][0]["rec_end"], 1288)
        self.assertEqual(plans[0]["segments"][0]["src_end"], 230)
        self.assertEqual(plans[0]["segments"][1]["src_start"], 10)
        for plan, limit in zip(plans, (240, 300)):
            for s in plan["segments"]:
                self.assertTrue(plan["start"] <= s["rec_start"] < s["rec_end"] <= plan["end"])
                self.assertTrue(0 <= s["src_start"] < s["src_end"] <= limit)

    def test_missing_native_rate_is_not_guessed(self):
        self.original.tracks[1][0].media = media("a", 240, "")
        with self.assertRaisesRegex(RuntimeError, "帧率"):
            loop.plan_grouped_loops(self.original)

    def test_existing_multi_clip_coverage_and_ambiguity_are_left_alone(self):
        first, second = self.original.tracks[1]
        self.original.tracks[1] = [
            first, Clip("joined", 1300, 1500, first.media),
            second, Clip("gap", 2030, 2120, second.media),
        ]
        self.assertEqual([p["status"] for p in loop.plan_grouped_loops(self.original)],
                         ["already_covered", "skipped_ambiguous"])

    def import_fixture(self, transform=lambda root: None, *, unknown=False, keep_audio=True):
        def importer(path, options):
            root = loop.ET.parse(path).getroot()
            transform(root)
            item = Timeline("new", options["timelineName"], loop.ET.tostring(root, encoding="unicode"))
            item.audio = list(self.original.audio) if keep_audio else []
            self.catalog.append(item)
            self.current = item
            return None if unknown else item
        self.pool.ImportTimelineFromFile = importer

    def run_xml(self):
        with tempfile.TemporaryDirectory() as folder:
            return loop.execute_loop_fill(self.project, self.original, resolve=self.resolve,
                                          xml_output_path=str(Path(folder) / "plan.xml"))

    def test_real_readback_contract_verified_by_a_fresh_export(self):
        self.import_fixture()
        self.assertIn("已读回核对", self.run_xml())
        _, spans, transitions = loop._xml_track_signature(self.catalog[-1].xml, 1)
        self.assertEqual(transitions, {(276, 300, "crossdissolve"): 1, (976, 1000, "crossdissolve"): 1})
        self.assertTrue(all(end <= 500 or start >= 700 for start, end in spans))

    def test_same_count_but_shifted_clip_rolls_back_only_the_copy(self):
        self.import_fixture(lambda root: setattr(root.find(".//clipitem/start"), "text", "1"))
        with self.assertRaisesRegex(RuntimeError, "落点"):
            self.run_xml()
        self.assertEqual(self.catalog, [self.original])
        self.assertIs(self.current, self.original)

    def test_wrong_transition_duration_or_kind_rolls_back(self):
        for field, value in (("end", "299"), ("start", "277"), ("effect/name", "Dip to Color")):
            with self.subTest(field=field):
                self.import_fixture(lambda root: setattr(root.find(".//transitionitem").find(field), "text", value))
                with self.assertRaisesRegex(RuntimeError, "验收失败"):
                    self.run_xml()
                self.assertEqual(self.catalog, [self.original])

    def test_import_can_create_copy_even_with_empty_receipt(self):
        self.import_fixture(unknown=True)
        with self.assertRaisesRegex(RuntimeError, "失败副本已清理"):
            self.run_xml()
        self.assertEqual(self.catalog, [self.original])

    def test_import_dropping_untouched_audio_is_rejected(self):
        self.import_fixture(keep_audio=False)
        with self.assertRaisesRegex(RuntimeError, "未编辑轨道"):
            self.run_xml()
        self.assertEqual(self.catalog, [self.original])

    def test_partial_track_write_with_no_receipt_or_exception_is_removed(self):
        for error in (False, True):
            with self.subTest(error=error):
                def append(requests):
                    first = requests[0]
                    self.original.tracks[2].append(Clip("partial", first["recordFrame"], 1200, first["mediaPoolItem"]))
                    if error:
                        raise OSError("fake bridge error")
                    return []
                self.pool.AppendToTimeline = append
                with self.assertRaisesRegex(RuntimeError, "已读回确认半成品已清理"):
                    loop.execute_loop_fill(self.project, self.original, mode="track")
                self.assertEqual(set(self.original.tracks), {1})
                self.assertEqual(len(self.original.tracks[1]), 2)

    def test_track_rollback_does_not_delete_unrelated_items(self):
        existing = Clip("other", 1000, 1080, media("other-file", 300, "30"))
        def append(requests):
            first = requests[0]
            self.original.tracks[2].extend([
                Clip("partial", first["recordFrame"], 1200, first["mediaPoolItem"]), existing])
            return []
        self.pool.AppendToTimeline = append
        with self.assertRaisesRegex(RuntimeError, "不能确认已回滚"):
            loop.execute_loop_fill(self.project, self.original, mode="track")
        self.assertEqual(self.original.tracks[2], [existing])


if __name__ == "__main__":
    unittest.main()
