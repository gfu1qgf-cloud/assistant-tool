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
