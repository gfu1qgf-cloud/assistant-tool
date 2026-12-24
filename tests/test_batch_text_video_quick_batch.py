import tempfile
import unittest
from pathlib import Path

from app_plugins.builtin.batch_text_video.quick_batch_panel import inspect_job_readiness


class QuickBatchReadinessTests(unittest.TestCase):
    def test_inspect_job_readiness_classifies_done_error_warn_and_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg = Path(tmp) / "bg.mp4"
            voice = Path(tmp) / "voice.wav"
            bg.write_bytes(b"video")
            voice.write_bytes(b"audio")
            settings = {"background_pool_id": ""}

            self.assertEqual(
                inspect_job_readiness({"status": "已完成"}, settings)[0],
                "done",
            )
            self.assertEqual(
                inspect_job_readiness({"status": "失败", "error": "编码失败"}, settings)[0],
                "error",
            )
            self.assertEqual(
                inspect_job_readiness({"status": "待生成", "path": str(Path(tmp) / "missing.mp4"), "title": "T"}, settings)[0],
                "error",
            )
            self.assertEqual(
                inspect_job_readiness({"status": "待生成", "path": str(bg), "title": "T"}, settings, active_voice=str(Path(tmp) / "missing.wav"))[0],
                "error",
            )
            self.assertEqual(
                inspect_job_readiness({"status": "待生成", "path": str(bg), "title": "", "body": ""}, settings)[0],
                "warn",
            )
            self.assertEqual(
                inspect_job_readiness({"status": "待生成", "path": str(bg), "title": "正常标题", "body": "正常正文"}, settings, active_voice=str(voice)),
                ("ready", "就绪"),
            )


class LoadoutProjectionTests(unittest.TestCase):
    def test_summarize_loadout_projects_core_slots_caption_enchant_and_accessories(self):
        from app_plugins.builtin.batch_text_video.loadout_ui import summarize_loadout

        state = {
            "backgrounds": ["a.mp4", "b.mp4"],
            "copy_pool": [{"id": "c1", "title": "T"}],
            "music": [{"id": "m1", "path": "bgm.mp3"}],
            "settings": {
                "background_pool_id": "builtin:background",
                "use_voice": True,
                "voice_pool_mode": "task",
                "music_enabled": True,
                "music_pool_id": "",
                "layers": [
                    {"id": "title", "kind": "title", "enabled": True},
                    {"id": "body", "kind": "body", "enabled": True},
                    {"id": "cap1", "kind": "caption", "name": "高亮字幕", "enabled": True},
                    {"id": "img1", "kind": "image", "name": "角标Logo", "source": "file", "enabled": True},
                    {"id": "wm1", "kind": "watermark", "name": "四角水印", "enabled": False},
                ],
            },
        }
        snap = summarize_loadout(state)
        self.assertEqual(snap["background"]["state"], "equipped")
        self.assertIn("2 项", snap["background"]["title"])
        self.assertEqual(snap["copy"]["state"], "equipped")
        self.assertEqual(snap["voice"]["state"], "equipped")
        self.assertEqual(snap["voice"]["enchant_state"], "active")
        self.assertIn("高亮字幕", snap["voice"]["enchant_text"])
        self.assertEqual(snap["music"]["state"], "equipped")
        self.assertEqual([layer["id"] for layer in snap["accessories"]], ["img1", "wm1"])
