import hashlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app_plugins.builtin.facebook_contact_sheet import batch, download, task_cache, ui


IG = "https://www.instagram.com/reel/AbC_12-3/?igsh=synthetic"
FB = "https://www.facebook.com/reel/123456/?fbclid=synthetic"


class InstagramReferenceTests(unittest.TestCase):
    def test_link_validation_dedup_and_existing_facebook_keys(self):
        self.assertEqual(download.reference_platform(IG), "Instagram")
        self.assertEqual(download.reference_platform(FB), "Facebook")
        same = "https://m.instagram.com/creator/reels/AbC_12-3/#ignored"
        self.assertEqual(download.instagram_post(same), ("reel", "AbC_12-3"))
        self.assertEqual(task_cache.reference_key(IG), task_cache.reference_key(same))
        self.assertEqual(task_cache.reference_key(IG),
                         task_cache.reference_key("https://instagram.com/p/AbC_12-3/"))
        self.assertNotEqual(task_cache.reference_key(IG),
                            task_cache.reference_key("https://instagram.com/reel/abc_12-3/"))
        key = hashlib.sha256(b"facebook-video:123456").hexdigest()[:16]
        self.assertEqual(task_cache.reference_file_prefix(FB), "FB_" + key)
        self.assertTrue(task_cache.reference_file_prefix(IG).startswith("IG_"))
        self.assertEqual(task_cache.extract_reference_links(f"IG：{IG}，重复 {same}；FB：{FB}。"), [IG, FB])
        for unsupported in (
            "https://instagram.com.evil.example/reel/Test/",
            "https://evil.example/https://instagram.com/reel/Test/",
            "https://name:x@www.instagram.com/reel/Test/",
            "https://www.instagram.com:21/reel/Test/",
            "https://www.instagram.com/share/reel/Test/",
            "https://www.instagram.com/reels/audio/12345/",
            "https://www.instagram.com/creator/",
            "https://www.instagram.com/accounts/login/",
        ):
            self.assertIsNone(download.reference_platform(unsupported), unsupported)

    def test_downloader_calls_the_installed_instagram_extractor_without_login_by_default(self):
        from yt_dlp.extractor.instagram import InstagramIE

        def extract(url, *, download):
            self.assertTrue(download)
            self.assertEqual(url, "https://www.instagram.com/reel/AbC_12-3/")
            self.assertTrue(InstagramIE.suitable(url))
            Path(options_seen["outtmpl"].replace("%(ext)s", "mp4")).write_bytes(b"video")
            return {"title": "测试 Reels"}

        options_seen = {}
        fake = Mock()
        fake.__enter__ = Mock(return_value=SimpleNamespace(extract_info=extract))
        fake.__exit__ = Mock(return_value=False)

        def bind(options):
            options_seen.update(options)
            return fake

        with (tempfile.TemporaryDirectory() as root,
              patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=bind)})):
            output, title = download.download_facebook_video(IG, root)
            self.assertEqual(output.name, "source.mp4")
            self.assertEqual(title, "测试 Reels")
            self.assertNotIn("cookiesfrombrowser", options_seen)
            self.assertNotIn("cookiefile", options_seen)
            self.assertTrue(options_seen["noplaylist"])
            self.assertEqual(options_seen["playlistend"], 1)

    def test_batch_mixes_platforms_and_does_not_replace_facebook_cache(self):
        with tempfile.TemporaryDirectory() as root:
            source = SimpleNamespace(task_reference_link=f"{FB} {IG} https://instagram.com/p/AbC_12-3/")
            jobs = batch.unique_jobs([dict(task=source, label="synthetic task", target_dir=root)])
            self.assertEqual([job.url for job in jobs], [FB, IG])
            self.assertEqual(jobs[0].folder, jobs[1].folder)
            folder = jobs[0].folder

            def render(*_args, filename_prefix, separate, **_kwargs):
                path = folder / (filename_prefix + ("-frame.jpg" if separate else "-sheet.jpg"))
                path.write_bytes(b"fixture")
                return [path]

            context = SimpleNamespace(report=Mock(), is_canceled=lambda: False, check_canceled=Mock())
            with (patch.object(batch, "download_facebook_video", return_value=(Path(root) / "v.mp4", "video")) as fetch,
                  patch.object(batch, "detect_cuts", return_value=(1.0, [])),
                  patch.object(batch, "render_contact_sheets", side_effect=render)):
                for job in jobs:
                    for separate in (False, True):
                        payload = dict(job=job, settings=dict(browser="", profile="", sensitivity=5,
                            min_scene_seconds=0.8, max_interval=0, separate=separate))
                        first = batch.run_reference_job(payload, context)
                        again = batch.run_reference_job(payload, context)
                        self.assertFalse(first["cached"])
                        self.assertTrue(again["cached"])
                        self.assertEqual(first["paths"], again["paths"])
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(len(list(folder.glob("FB_*.jpg"))), 2)
            self.assertEqual(len(list(folder.glob("IG_*.jpg"))), 2)

    def test_single_ig_link_uses_shared_download_and_render_path(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            context = SimpleNamespace(report=Mock(), log=Mock(), is_canceled=lambda: False, check_canceled=Mock())
            payload = dict(source=IG, cache_dir=root, output_dir=root, browser="", profile="",
                           sensitivity=5, min_scene_seconds=0.8, max_interval=0, previous=None)
            image = root / "preview.jpg"
            with (patch.object(ui, "download_facebook_video", return_value=(root / "v.mp4", "video")) as fetch,
                  patch.object(ui, "detect_cuts", return_value=(1.0, [])),
                  patch.object(ui, "render_contact_sheets", return_value=[image]) as render):
                result = ui._run_job(payload, context)
            self.assertEqual(result["paths"], [str(image)])
            self.assertEqual(fetch.call_args.args[0], IG)
            self.assertEqual(render.call_args.kwargs["filename_prefix"], task_cache.reference_file_prefix(IG))
