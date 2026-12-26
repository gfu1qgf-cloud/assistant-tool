import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, call, patch

from app_plugins.builtin.smart_video_editor import engine as smart_editor
from app_plugins.builtin.video_stitch import engine as stitch
from model import MediaEncoding
from model.BackgroundTasks import TaskRunContext
from model.node_workflow.contracts import RenderPlan, ResourceRef
from model.node_workflow.encoding import EncodingSettings, nvenc_codec, video_encoder_args
from model.node_workflow.render import render_plan


class NvencPolicyTests(unittest.TestCase):
    def test_hardware_failure_restarts_one_complete_cpu_attempt(self):
        encode = Mock(side_effect=[RuntimeError("h264_nvenc: out of memory"), "complete"])
        progress = Mock()
        with patch.object(MediaEncoding, "probe_nvenc", return_value=(True, "")):
            self.assertEqual(MediaEncoding.run_nvenc_encode("ffmpeg", encode, report=progress), "complete")
        self.assertEqual(encode.call_args_list, [call(True), call(False)])
        self.assertIn("切换 CPU", progress.call_args.args[0])

    def test_non_encoder_error_does_not_retry(self):
        encode = Mock(side_effect=RuntimeError("invalid source stream"))
        with patch.object(MediaEncoding, "probe_nvenc", return_value=(True, "")):
            with self.assertRaisesRegex(RuntimeError, "invalid source stream"):
                MediaEncoding.run_nvenc_encode("ffmpeg", encode)
        encode.assert_called_once_with(True)

    def test_node_preserves_codec_bitrate_and_uses_cpu_for_special_tuning(self):
        settings = EncodingSettings(codec="libx265", rate_control="bitrate", video_kbps=3500, cfr=True)
        args = video_encoder_args(settings, nvenc=True)
        self.assertEqual(args[args.index("-c:v") + 1], "hevc_nvenc")
        self.assertEqual(args[args.index("-b:v") + 1], "3500k")
        self.assertEqual(args[args.index("-fps_mode") + 1], "cfr")
        for special in (EncodingSettings(tune="film"), EncodingSettings(crf=0)):
            self.assertIsNone(nvenc_codec(special))
            self.assertIn("libx264", video_encoder_args(special, nvenc=True))


@unittest.skipUnless(os.environ.get("NVENC_RENDER_SMOKE") == "1", "Requires a real NVIDIA encoder")
class NvencOutputTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ffmpeg = os.environ["NODE_FFMPEG"]
        self.ffprobe = str(Path(self.ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
        self.source = self.root / "source.mp4"
        self.right = self.root / "right.mp4"
        for color, path in (("red", self.source), ("blue", self.right)):
            subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            f"color={color}:size=320x240:rate=30:duration=3", "-f", "lavfi", "-i",
                            "sine=frequency=440:sample_rate=48000:duration=3", "-c:v", "libx264",
                            "-threads", "2", "-c:a", "aac", "-shortest", str(path)],
                           capture_output=True, check=True, timeout=30)

    def streams(self, path):
        result = subprocess.run([self.ffprobe, "-v", "error", "-show_streams", "-of", "json", str(path)],
                                capture_output=True, check=True, timeout=20)
        return json.loads(result.stdout)["streams"]

    def test_stitch_is_nvenc_with_original_size_and_audio(self):
        with patch.object(stitch, "resolve_tools", return_value=(self.ffmpeg, self.ffprobe)):
            output = stitch.export_pair(self.source, self.right, self.root / "stitch.mp4")
        self.assertEqual(output["video_encoder"], "nvenc")
        video, audio = self.streams(output["output"])
        self.assertEqual((video["codec_name"], video["width"], video["height"], video["nb_frames"]),
                         ("h264", 640, 240, "90"))
        self.assertEqual(audio["codec_name"], "aac")

    def test_node_final_mp4_is_hevc_nvenc_with_audio(self):
        messages = []
        context = TaskRunContext(threading.Event(), lambda *_: None, messages.append)
        output = self.root / "node.mp4"
        source = ResourceRef.capture(self.source, "video")
        render_plan(RenderPlan(source, (), str(output), encoding=EncodingSettings(codec="libx265", audio="aac")),
                    context, self.ffmpeg)
        video, audio = self.streams(output)
        self.assertEqual((video["codec_name"], video["nb_frames"], audio["codec_name"]), ("hevc", "90", "aac"))
        self.assertIn("hevc_nvenc", video.get("tags", {}).get("encoder", ""))
        self.assertTrue(any("NVIDIA NVENC" in message for message in messages))

    def run_smart(self, force_second_segment_failure):
        source = str(self.source)
        common = {"source": source, "file_name": self.source.name, "included": True, "original_duration": 3.0,
                  "status": "green"}
        clips = [dict(common, kept_ranges=[[.2, 1.2]], script_word_start=0, script_word_end=0, export_order=1),
                 dict(common, source=str(self.right), file_name=self.right.name, kept_ranges=[[1.6, 2.6]],
                      script_word_start=1, script_word_end=1, export_order=2)]
        settings = smart_editor.normalize_smart_video_editor_settings({"export_mode": "video_only", "ffmpeg_path": self.ffmpeg})
        output = self.root / ("sw" if force_second_segment_failure else "hw")
        bundle = {"settings": settings, "tasks": [{"task_id": "1", "output_dir": str(output), "clips": clips}]}
        commands = []
        actual = smart_editor._run_process

        def run(args, progress, canceled):
            commands.append(list(args))
            if force_second_segment_failure and "h264_nvenc" in args and args[-1].endswith("segment_00002.mkv"):
                raise RuntimeError("h264_nvenc: test failure after the first segment")
            return actual(args, progress, canceled)

        with patch.object(smart_editor, "_run_process", side_effect=run):
            report = smart_editor.export_smart_video_bundle(bundle)
        self.assertEqual(report["failed"], [])
        output_path = report["completed"][0]["video"]
        video, audio = self.streams(output_path)
        self.assertEqual((video["codec_name"], video["nb_frames"], audio["codec_name"]), ("h264", "60", "aac"))
        self.assertLessEqual(abs(float(video["duration"]) - float(audio["duration"])), 1 / 30)
        subprocess.run([self.ffmpeg, "-v", "error", "-xerror", "-i", output_path, "-f", "null", "-"],
                       capture_output=True, check=True, timeout=20)
        self.assertEqual(commands[-1][commands[-1].index("-c:v") + 1], "copy")
        return commands

    def test_smart_segments_use_one_nvenc_group_and_copy_at_join(self):
        commands = self.run_smart(False)
        self.assertEqual([args[args.index("-c:v") + 1] for args in commands], ["h264_nvenc", "h264_nvenc", "copy"])

    def test_smart_mid_group_failure_rebuilds_all_segments_with_cpu(self):
        commands = self.run_smart(True)
        self.assertEqual([args[args.index("-c:v") + 1] for args in commands],
                         ["h264_nvenc", "h264_nvenc", "libx264", "libx264", "copy"])
