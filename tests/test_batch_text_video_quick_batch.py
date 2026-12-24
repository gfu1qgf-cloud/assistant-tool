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

    def test_list_inventory_pools_projects_builtin_shared_and_custom_pools_with_items(self):
        from app_plugins.builtin.batch_text_video.inventory_ui import list_inventory_pools

        state = {
            "backgrounds": ["bg1.mp4", "bg2.mp4"],
            "image_pool": [{"id": "i1", "path": "logo.png"}],
            "copy_pool": [{"id": "c1", "title": "开头文案", "body": "正文内容"}],
            "music": [{"id": "m1", "path": "bgm.mp3"}],
            "shared_music_pools": [{"id": "shared:1", "name": "共享电音", "items": [{"id": "sm1", "path": "edm.mp3"}]}],
            "resource_pools": [
                {"id": "rp_img", "name": "角标贴纸池", "kind": "image", "items": [{"id": "a1", "path": "sticker.png"}]},
                {"id": "rp_v", "name": "解说人声池", "kind": "voice", "items": [{"id": "v1", "path": "voice1.wav"}]},
            ],
            "settings": {
                "background_pool_id": "builtin:background",
                "music_enabled": True,
                "music_pool_id": "shared:1",
                "use_voice": True,
                "voice_pool_mode": "pool",
                "voice_pool_id": "rp_v",
                "layers": [
                    {"id": "l1", "kind": "image", "source": "pool", "pool_id": "rp_img", "enabled": True},
                ],
            },
        }
        pools = {p["pool_key"]: p for p in list_inventory_pools(state)}
        self.assertTrue(pools["builtin:background"]["equipped"])
        self.assertEqual(len(pools["builtin:background"]["items"]), 2)
        self.assertTrue(pools["shared_music:shared:1"]["equipped"])
        self.assertFalse(pools["builtin:music"]["equipped"])
        self.assertTrue(pools["custom:rp_img"]["equipped"])
        self.assertEqual(pools["custom:rp_img"]["items"][0]["path"], "sticker.png")
        self.assertTrue(pools["custom:rp_v"]["equipped"])
