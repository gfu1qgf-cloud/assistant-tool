"""Resolve scripting adapter is tested against fakes; never edits a live project."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app_plugins.builtin.davinci_remote import workflow_nodes as nodes
from davinci_legacy.node_operations import READS, WRITES, dispatch, plain
import davinci_remote_worker as worker
from model.node_workflow.graph import NodeRegistry, empty_graph, new_node, register_core
from model.node_workflow.preview import run_data_workflow
from model.node_workflow.tasks import prepare_job
from model.node_workflow.python_values import PythonValue


def obj(identifier, label, **methods):
    return SimpleNamespace(GetUniqueId=lambda: identifier, GetName=lambda: label, **methods)


def check():
    return SimpleNamespace(check_canceled=Mock(), report=Mock())


class ResolveFixtures(unittest.TestCase):
    def setUp(self):
        self.p = {"project_id": "p", "name": "工程"}
        self.t = {**self.p, "timeline_id": "t"}
        self.folder = {**self.p, "folder_ids": ["root", "a"]}
        self.other = obj("another", "同名时间线")
        self.clip = obj("clip-1", "片段", GetStart=lambda: 70, GetEnd=lambda: 90, GetDuration=lambda: 20)
        self.timeline = obj(
            "t", "同名时间线", GetStartFrame=lambda: 50, GetEndFrame=lambda: 1000, GetTrackCount=lambda _kind: 1,
            GetItemListInTrack=Mock(return_value=[self.clip]), GetMarkers=lambda: {20.0: {"name": "旧标记"}},
            AddMarker=Mock(return_value=True), AddTrack=Mock(return_value=True), SetTrackEnable=Mock(return_value=True),
        )
        self.a = obj("a", "素材箱", GetSubFolderList=lambda: [], GetClipList=lambda: [self.clip])
        self.root = obj("root", "根目录", GetSubFolderList=lambda: [self.a], GetClipList=lambda: [])
        self.pool = SimpleNamespace(GetRootFolder=lambda: self.root, GetCurrentFolder=lambda: self.a,
                                    ImportMedia=Mock(return_value=[self.clip]), AppendToTimeline=Mock(return_value=[self.clip]))
        self.project = obj("p", "工程", GetCurrentTimeline=Mock(return_value=self.timeline),
                           GetTimelineCount=lambda: 2,
                           GetTimelineByIndex=lambda i: (self.other, self.timeline)[i - 1],
                           GetMediaPool=lambda: self.pool, IsRenderingInProgress=Mock(return_value=False),
                           GetRenderJobList=lambda: [{"JobId": "old"}, {"JobId": "new"}],
                           GetRenderPresetList=lambda: ["日常预设"], LoadRenderPreset=Mock(return_value=True),
                           SetRenderSettings=Mock(return_value=True), AddRenderJob=Mock(return_value="new"),
                           GetRenderJobStatus=lambda jid: {"JobStatus": "Ready" if jid == "new" else "Complete"},
                           StartRendering=Mock(return_value=True))
        self.manager = SimpleNamespace(GetCurrentProject=lambda: self.project)
        self.resolve = SimpleNamespace(GetProjectManager=lambda: self.manager,
                                       GetVersionString=lambda: "21.2", GetProductName=lambda: "DaVinci Resolve Studio")

    def call(self, op, ref=None, args=None, *, write=False):
        return dispatch(self.resolve, op, ref or {}, args or {}, allow_write=write)

    def test_graph_connects_project_timeline_and_track_to_data_output(self):
        registry = NodeRegistry()
        register_core(registry)
        nodes.register_workflow_nodes(SimpleNamespace(register_node=lambda definition: registry.register(nodes.OWNER, definition)))
        by_owner = {kind for kind in registry.definitions if kind.startswith(nodes.OWNER + ".")}
        self.assertEqual(by_owner, {nodes.OWNER + "." + op for op in READS | WRITES})
        project, timeline, track, output = [new_node(registry.definitions[kind]) for kind in (
            "davinci_remote.current_project", "davinci_remote.current_timeline",
            "davinci_remote.track_items", "core.py_output")]
        graph = empty_graph()
        graph.update(nodes=[project, timeline, track, output], output_node=output["id"],
                     connections=[[project["id"],"data",timeline["id"],"ref"],
                                  [timeline["id"],"data",track["id"],"ref"],
                                  [track["id"],"data",output["id"],"value"]])
        payload, resources = prepare_job(graph, registry, None, None)
        self.assertEqual(resources, (nodes.RESOURCE,))
        with patch.object(nodes, "invoke", side_effect=lambda op, ref, args, _ctx, *, allow_write:
                          self.call(op, ref, args, write=allow_write)):
            result = run_data_workflow(payload, check(), registry=registry)
        self.assertEqual(json.loads(result["data_json"])["rows"][0],
                         {"index": 1, "id": "clip-1", "name": "片段", "start": 70, "end": 90, "duration": 20})

    def test_project_switch_and_rendering_block_writes(self):
        with self.assertRaisesRegex(ValueError, "工程已切换"):
            self.call("add_track", {**self.t, "project_id": "old"}, {"track_type":"video"}, write=True)
        self.project.IsRenderingInProgress.return_value = True
        with self.assertRaisesRegex(ValueError, "正在渲染"):
            self.call("add_track", self.t, {"track_type":"video"}, write=True)
        self.timeline.AddTrack.assert_not_called()

    def test_preview_or_without_confirmation_never_launches_resolve(self):
        context = check()
        context.workflow_globals = SimpleNamespace(is_preview=True)
        with patch.object(nodes, "invoke") as invoke:
            with self.assertRaisesRegex(ValueError, "预览"):
                nodes.build("add_track", (), {}, {"confirm": "yes"}, context)
            context.workflow_globals.is_preview = False
            with self.assertRaisesRegex(ValueError, "明确允许"):
                nodes.build("add_track", (), {}, {"confirm": "no"}, context)
            invoke.assert_not_called()
        with self.assertRaisesRegex(ValueError, "不得写入"):
            self.call("add_track", self.t, {"track_type":"video"})

    def test_same_name_does_not_replace_exact_timeline_id(self):
        self.project.GetCurrentTimeline.return_value = self.other
        self.call("add_track", self.t, {"track_type":"subtitle"}, write=True)
        self.timeline.AddTrack.assert_called_once_with("subtitle")
        with self.assertRaisesRegex(ValueError, "时间线已不存在"):
            self.call("tracks", {**self.t, "timeline_id": "removed"})

    def test_timeline_markers_paginate_and_never_overwrite(self):
        result = self.call("timeline_markers", self.t)["rows"]
        self.assertEqual(result, [{"frame": 20.0, "name": "旧标记"}])
        data = {"name": "复核", "frame": 20, "duration": 2, "color": "Pink"}
        with self.assertRaisesRegex(ValueError, "已有|已经"):
            self.call("add_marker", self.t, data, write=True)
        self.call("add_marker", self.t, {**data, "frame": 22}, write=True)
        self.timeline.AddMarker.assert_called_once_with(22,"Pink","复核","",2)

    def test_bin_reference_carries_full_identity_and_import_is_explicit(self):
        self.assertEqual(self.call("current_bin", self.p)["folder_ids"], ["root", "a"])
        self.assertEqual(self.call("sub_bin", {**self.p, "folder_ids": ["root"]}, {"name": "素材箱"})["folder_ids"],
                         ["root", "a"])
        record = self.call("bin_contents", self.folder, {"first": 2, "limit": 1})
        self.assertEqual(record["clips"]["rows"], [])
        self.assertEqual(record["clips"]["total"], 1)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "图.mp4"
            source.touch()
            self.assertEqual(self.call("import_media", self.folder, {"paths":[str(source)]}, write=True)["imported"], 1)
            self.pool.ImportMedia.assert_called_once_with([{"FilePath": str(source)}])
        self.call("append_clip", self.t, {"folder": self.folder, "media_id":"clip-1"}, write=True)
        self.pool.AppendToTimeline.assert_called_once_with([{"mediaPoolItem": self.clip}])

    def test_queue_and_start_are_separate_and_check_id_and_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {"directory": directory, "preset":"日常预设", "name":"本批成片"}
            result = self.call("queue_render", self.t, settings, write=True)
            self.assertEqual(result["job_id"], "new")
            self.assertTrue(Path(result["directory"]).is_dir())
            self.project.StartRendering.assert_not_called()
            with self.assertRaises(FileExistsError):
                self.call("queue_render", self.t, settings, write=True)
            with self.assertRaisesRegex(ValueError, "待渲染"):
                self.call("start_render", self.p, {"job_id":"old"}, write=True)
            self.call("start_render", self.p, {"job_id":result["job_id"]}, write=True)
            self.project.StartRendering.assert_called_once_with(["new"], False)

    def test_worker_json_protocol_and_no_opaque_objects(self):
        req = {"operation": "connection"}
        out = io.StringIO()
        with patch.object(worker, "_resolve_module", return_value=SimpleNamespace(scriptapp=lambda _name:self.resolve)), \
             patch("sys.stdin", io.StringIO(json.dumps(req))), patch("sys.stdout", out):
            self.assertEqual(worker.main(["workflow_node"]), 0)
        self.assertEqual(json.loads(out.getvalue().removeprefix(worker.RESULT_PREFIX))["data"]["version"], "21.2")
        with self.assertRaisesRegex(ValueError, "不能直接输出"):
            plain(self.project)
        with self.assertRaisesRegex(ValueError, "未注册"):
            self.call("DeleteAllRenderJobs", self.p, write=True)

    def test_node_subprocess_timeout_waits_cooperatively_and_kills_only_worker(self):
        proc = Mock()
        proc.__enter__ = Mock(return_value=proc)
        proc.__exit__ = Mock(return_value=False)
        proc.poll.return_value = None
        proc.communicate.side_effect = subprocess.TimeoutExpired("worker", .15)
        with patch.object(nodes.subprocess, "Popen", return_value=proc), patch.object(nodes.time, "monotonic", side_effect=[0, 0, 31]):
            with self.assertRaisesRegex(TimeoutError, "先核对"):
                nodes.invoke("start_render", self.p, {}, check(), allow_write=True)
        proc.kill.assert_called_once()

    def test_bound_values_override_editor_values(self):
        context = check()
        spec = next(row for row in nodes.SPECS if row[0] == "track_items")
        with patch.object(nodes, "invoke", return_value={"rows": []}) as api:
            result = nodes.build(spec[0], spec[5], {"ref": PythonValue.capture(self.t), "track": 7}, {"track": 1}, context)
        self.assertEqual(result["data"].value, {"rows": []})
        self.assertEqual(api.call_args.args[2]["track"], 7)

    def test_new_library_api_is_read_only_and_version_gated(self):
        library = {"ProjectLibraryType": "Disk", "ProjectLibraryName": "test"}
        self.manager.GetCurrentProjectLibrary = Mock(return_value=library)
        self.manager.GetProjectLibraryList = Mock(return_value=[library])
        self.manager.GetCurrentProject = Mock(side_effect=AssertionError("not needed"))
        with self.assertRaisesRegex(ValueError, "21.2.1"):
            self.call("project_libraries")
        self.manager.GetCurrentProjectLibrary.assert_not_called()
        self.resolve.GetVersionString = lambda: "21.2.1.0007"
        self.assertEqual(self.call("project_libraries")["rows"], [library])
        self.manager.GetCurrentProject.assert_not_called()

    def test_import_timeline_preserves_project_settings_and_rejects_bad_files(self):
        self.resolve.GetVersionString = lambda: "21.2.1"
        self.pool.ImportTimelineFromFile = Mock(return_value=obj("imported", "剪辑单"))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "剪辑单.OTIO"
            source.touch()
            settings = {"paths": [str(source)], "name": "剪辑单", "source_clips": "reuse"}
            for bad in ({"paths": [str(source)] * 2},
                        {"paths": [str(source.with_suffix(".drt"))]},
                        {"name": "同名时间线"}):
                with self.assertRaises(ValueError):
                    self.call("import_timeline", self.p, {**settings, **bad}, write=True)
            self.pool.ImportTimelineFromFile.assert_not_called()
            result = self.call("import_timeline", self.p, settings, write=True)
        self.assertEqual(result["timeline_id"], "imported")
        self.pool.ImportTimelineFromFile.assert_called_once_with(str(source), {
            "timelineName": "剪辑单", "setProjectSettings": False, "importSourceClips": False,
        })

    def test_rename_bin_preserves_id_and_refuses_same_name_and_root(self):
        self.resolve.GetVersionString = lambda: "21.2.1"
        sibling = obj("other", "已存在")
        self.root.GetSubFolderList = lambda: [self.a, sibling]
        self.a.SetName = Mock(side_effect=lambda name: setattr(self.a, "GetName", lambda: name) or True)
        with self.assertRaisesRegex(ValueError, "已有同名"):
            self.call("rename_bin", self.folder, {"name": "已存在"}, write=True)
        with self.assertRaisesRegex(ValueError, "根目录"):
            self.call("rename_bin", {**self.p, "folder_ids": ["root"]}, {"name": "新名称"}, write=True)
        self.a.SetName.assert_not_called()
        self.assertEqual(self.call("rename_bin", self.folder, {"name": "新名称"}, write=True),
                         {"project_id": "p", "folder_ids": ["root", "a"], "name": "新名称"})

    def test_trim_only_inside_current_unlocked_item_and_leaves_links_alone(self):
        self.resolve.GetVersionString = lambda: "21.2.1"
        self.timeline.GetIsTrackLocked = Mock(return_value=False)
        self.clip.SetStart = Mock(side_effect=lambda frame, *_: setattr(self.clip, "GetStart", lambda: frame) or True)
        self.clip.SetEnd = Mock(side_effect=lambda frame, *_: setattr(self.clip, "GetEnd", lambda: frame) or True)
        args = {"track_type": "video", "track": 1, "item_id": "clip-1", "frame": 75}
        for frame in (69, 70, 90, 91, True):
            with self.assertRaises(ValueError):
                self.call("trim_item_edge", self.t, {**args, "frame": frame}, write=True)
        self.timeline.GetIsTrackLocked.return_value = True
        with self.assertRaisesRegex(ValueError, "已锁定"):
            self.call("trim_item_edge", self.t, args, write=True)
        self.timeline.GetIsTrackLocked.return_value = False
        self.clip.SetStart.assert_not_called()
        self.assertEqual(self.call("trim_item_edge", self.t, args, write=True)["start"], 75)
        self.assertEqual(self.call("trim_item_edge", self.t, {**args, "edge": "end", "frame": 85}, write=True)["end"], 85)
        self.clip.SetStart.assert_called_once_with(75, False, False)
        self.clip.SetEnd.assert_called_once_with(85, False, False)

    def test_remote_render_routes_only_a_ready_job_to_an_exact_host_without_starting(self):
        self.resolve.GetVersionString = lambda: "21.2.1"
        self.project.GetRemoteRenderingWorkstations = Mock(return_value=["render-a"])
        self.project.SetRenderJobRemoteWorkstation = Mock(return_value=True)
        self.project.GetRenderJobRemoteWorkstation = Mock(return_value="render-a")
        self.assertEqual(self.call("remote_workstations", self.p)["rows"], [{"hostname": "render-a"}])
        args = {"hostname": "render-a", "job_id": "new"}
        for changes in ({"hostname": "*"}, {"hostname": "missing"}, {"job_id": "old"}):
            with self.assertRaises(ValueError):
                self.call("assign_render_workstation", self.p, {**args, **changes}, write=True)
        self.project.SetRenderJobRemoteWorkstation.assert_not_called()
        self.assertFalse(self.call("assign_render_workstation", self.p, args, write=True)["started"])
        self.project.SetRenderJobRemoteWorkstation.assert_called_once_with("new", "render-a")
        self.project.StartRendering.assert_not_called()
        self.project.GetRenderJobRemoteWorkstation.return_value = "?"
        with self.assertRaisesRegex(RuntimeError, "未读回"):
            self.call("assign_render_workstation", self.p, args, write=True)

    def test_transcription_submit_is_not_completion_and_read_preserves_word_timing(self):
        self.clip.GetTranscription = Mock(return_value={})
        self.clip.TranscribeAudio = Mock(return_value=True)
        self.project.GetTranscribeAudioStatus = Mock(return_value={"JobStatus": "Analyzing"})
        args = {"media_id": "clip-1", "speakers": "on"}
        self.assertFalse(self.call("clip_transcription", self.folder, args)["available"])
        with self.assertRaisesRegex(ValueError, "进行中"):
            self.call("transcribe_clip", self.folder, args, write=True)
        self.clip.TranscribeAudio.assert_not_called()
        self.project.GetTranscribeAudioStatus.return_value = {"JobStatus": "Inactive"}
        self.assertTrue(self.call("transcribe_clip", self.folder, args, write=True)["submitted"])
        self.clip.TranscribeAudio.assert_called_once_with(True, False)
        words = [{"start": "01:00:01:05", "end": "01:00:02:00", "text": "你好"}]
        segments = [{"text": "你好", "words": words}, {"text": "没有词级时间"}]
        self.clip.GetTranscription.return_value = {"language": "zh", "segments": segments}
        self.assertEqual(self.call("clip_transcription", self.folder, {**args, "limit": 1})["rows"][0]["words"], words)
        self.assertEqual(self.call("clip_transcription", self.folder, {**args, "first": 2})["rows"], segments[1:])
        self.assertFalse(self.call("transcribe_clip", self.folder, args, write=True)["submitted"])
        self.clip.TranscribeAudio.assert_called_once()

    def still_fixture(self, *, honors_end=True):
        self.resolve.GetVersionString = lambda: "21.2.1.7"
        self.timeline.GetSetting = Mock(return_value="30")
        self.timeline.GetIsTrackLocked = Mock(return_value=False)
        placed = [self.clip]
        self.clip.GetMediaPoolItem = lambda: None
        self.timeline.GetItemListInTrack = lambda *args: list(placed)
        def import_media(files):
            return [obj(str(i), Path(path).name,
                        GetClipProperty=lambda _name, path=path: path) for i, path in enumerate(files)]
        def append(info):
            spec, = info
            initial = 150  # Real 21.2.1 ignored endFrame for PNG/JPEG during the smoke test.
            state = {"duration": initial}
            position = spec["recordFrame"]
            clip = obj(f"still-{position}", "still", GetStart=lambda: position,
                       GetDuration=lambda: state["duration"], GetEnd=lambda: position + state["duration"],
                       GetMediaPoolItem=lambda: spec["mediaPoolItem"], GetTrackTypeAndIndex=lambda: ["video", 1],
                       SetEnd=Mock(side_effect=lambda end, *_:
                                   (state.update(duration=end-position) if honors_end else None) or True))
            placed.append(clip)
            return [clip]
        def delete(clips, ripple):
            self.assertFalse(ripple)
            self.assertNotIn(self.clip, clips)
            for clip in clips:
                placed.remove(clip)
            return True
        self.pool.ImportMedia = Mock(side_effect=import_media)
        self.pool.AppendToTimeline = Mock(side_effect=append)
        self.timeline.DeleteClips = Mock(side_effect=delete)
        return placed

    def test_still_batch_ignores_default_duration_and_appends_without_gaps(self):
        placed = self.still_fixture()
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("one.PNG", "two.jpg")]
            for path in paths:
                path.touch()
            result = self.call("append_stills", self.t, {"paths": list(map(str, paths)), "seconds": 2.5}, write=True)
        self.assertEqual([(row["start"], row["duration_frames"]) for row in result["clips"]], [(90, 75), (165, 75)])
        placed[1].SetEnd.assert_called_once_with(165, False, False)
        placed[2].SetEnd.assert_called_once_with(240, False, False)
        self.timeline.DeleteClips.assert_not_called()

    def test_still_set_end_success_but_no_change_is_rolled_back(self):
        placed = self.still_fixture(honors_end=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "one.jpg"
            path.touch()
            with self.assertRaisesRegex(RuntimeError, "0/1.*期望 240 帧.*150 帧"):
                self.call("append_stills", self.t, {"paths": [str(path)], "seconds": 8}, write=True)
        self.assertEqual(placed, [self.clip])
        self.timeline.DeleteClips.assert_called_once()

    def test_stills_reject_locked_track_invalid_inputs_and_old_resolve_before_import(self):
        self.still_fixture()
        with self.assertRaisesRegex(ValueError, "不足一帧"):
            self.call("append_stills", self.t, {"seconds": 0.01}, write=True)
        with self.assertRaisesRegex(ValueError, "PNG"):
            self.call("append_stills", self.t, {"paths": ["unsupported.mov"]}, write=True)
        self.timeline.GetIsTrackLocked.return_value = True
        with self.assertRaisesRegex(ValueError, "已锁定"):
            self.call("append_stills", self.t, {}, write=True)
        self.resolve.GetVersionString = lambda: "21.2.0"
        with self.assertRaisesRegex(ValueError, "21.2.1"):
            self.call("append_stills", self.t, {}, write=True)
        self.pool.ImportMedia.assert_not_called()

    def test_still_number_port_overrides_saved_seconds(self):
        spec = next(row for row in nodes.SPECS if row[0] == "append_stills")
        context = check()
        context.workflow_globals = SimpleNamespace(is_preview=False)
        files = SimpleNamespace(verify=lambda _: SimpleNamespace(files=[SimpleNamespace(path="one.png")]))
        with patch.object(nodes, "invoke", return_value={"clips": []}) as api:
            nodes.build("append_stills", spec[5], {"seconds": 2.75, "files": files}, {"seconds": 5, "confirm": "yes"}, context)
        self.assertEqual(api.call_args.args[2], {"track": 1, "seconds": 2.75, "paths": ["one.png"]})
