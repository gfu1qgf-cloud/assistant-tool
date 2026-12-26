import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from PIL import Image

from app_plugins.builtin.quick_workbench.images import IMAGE_EXTENSIONS, run_image_split, split_image
from app_plugins.builtin.quick_workbench.file_dedupe import EDGE_BYTES, run_file_dedupe
from app_plugins.builtin.quick_workbench.file_wrap import run_file_wrap, wrap_file
from app_plugins.builtin.quick_workbench.clipboard import CLIP_FILE, ClipboardHistory, clip_mime, make_clip, clip_from_mime
from app_plugins.builtin.quick_workbench.orbit import DEFAULT_BALL_SIZE, MAX_BALL_SIZE, layout_orbit
from app_plugins.builtin.quick_workbench.plugin import (
    CONFIG_KEY, HOTKEY_KEY, STATE_FILE, FileOperation,
    QuickWorkbenchPlugin, QuickWorkbenchQRSettings, QuickWorkbenchSettings, QuickWorkbenchTotpSettings,
)
from app_plugins.builtin.quick_workbench.clipboard_panel import panel_placement
from app_plugins.builtin.quick_workbench.satellite_ui import MAX_VISIBLE_TRACES, circuit_lines, satellite_layout
from app_plugins.builtin.quick_workbench.task_progress import TaskIndicator, task_indicator
from app_plugins.builtin.quick_workbench.route_history import HISTORY_FILE, RouteHistory, file_kind
from app_plugins.builtin.quick_workbench.video_frames import extract_first_frame, run_video_first_frames
from app_plugins.builtin.quick_workbench.video_mov import convert_webm_to_mov, run_webm_to_mov
from model.AppDataStorage import ApplicationStorage
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskManager, BackgroundTaskResultError, TaskRunContext
from model.GlobalHotkey import DEFAULT_QUICK_WORKBENCH_HOTKEY, QUICK_WORKBENCH_HOTKEY_ID, GlobalHotkeyManager
from model.MediaThumbnail import resolve_thumbnail_ffmpeg
from model.video_retrieval.frames import resolve_tools
from qt_compat import QtCore, QtGui, QtTest, QtWidgets


def _digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def _write_two_frame_video(ffmpeg, path):
    width, height = 48, 80
    first = bytes(width * height * 3)
    second = b"\xff\x20\x10" * (width * height)
    codec = ["-c:v", "ffv1"] if path.suffix == ".mkv" else ["-c:v", "mpeg4", "-pix_fmt", "yuv420p"]
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-video_size", f"{width}x{height}", "-framerate", "2", "-i", "pipe:0",
                    *codec, "-threads", "1", str(path)], input=first + second,
                   capture_output=True, check=True, timeout=15,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _media_output(args, data=None):
    result = subprocess.run(args, input=data, capture_output=True, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", "replace"))
    return result.stdout


def _write_alpha_webm(ffmpeg, path, audio=False):
    frame = (b"\x20\xcc\x44\x00" * 24 + b"\x74\x20\xff\xff" * 24) * 80
    _media_output([ffmpeg, "-nostdin", "-v", "error", "-f", "rawvideo", "-pixel_format", "rgba",
                   "-video_size", "48x80", "-framerate", "24", "-i", "pipe:0",
                   *(["-f", "lavfi", "-i", "sine=duration=0.25:sample_rate=48000", "-c:a", "libopus"] if audio else []),
                   "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-threads", "1",
                   "-f", "webm", str(path)], frame * 6)


class WebmMovTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_alpha_rgb_and_audio_match_and_existing_output_is_not_overwritten(self):
        try:
            ffmpeg, ffprobe = resolve_tools()
        except FileNotFoundError:
            self.skipTest("本机没有 FFmpeg/FFprobe")
        source = self.root / "竖屏 透明.WEBM"
        _write_alpha_webm(ffmpeg, source, audio=True)
        original = _digest(source)
        prior = source.with_suffix(".mov")
        prior.write_bytes(b"existing")
        target = convert_webm_to_mov(source, ffmpeg, ffprobe)
        self.assertEqual(target.name, "竖屏 透明 (2).mov")
        self.assertEqual(prior.read_bytes(), b"existing")
        self.assertEqual(_digest(source), original)

        def video_bytes(path, decoder=()):
            return _media_output([ffmpeg, "-v", "error", *decoder, "-i", str(path), "-map", "0:v:0",
                                  "-fps_mode", "passthrough", "-pix_fmt", "argb", "-f", "rawvideo", "-"])

        def audio_bytes(path):
            return _media_output([ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0",
                                  "-c:a", "pcm_f32le", "-f", "f32le", "-"])

        original_frames = video_bytes(source, ("-c:v", "libvpx-vp9"))
        self.assertEqual(len(original_frames), 6 * 48 * 80 * 4)
        self.assertEqual(set(original_frames[0::4]), {0, 255})
        self.assertEqual(video_bytes(target), original_frames)
        self.assertEqual(audio_bytes(target), audio_bytes(source))

        def times(path):
            info = json.loads(_media_output([ffprobe, "-v", "error", "-select_streams", "v:0",
                    "-show_packets", "-show_entries", "packet=pts_time", "-of", "json", str(path)]))
            result = [float(packet["pts_time"]) for packet in info["packets"]]
            return [round(value - result[0], 3) for value in result]

        self.assertEqual(times(target), times(source))

    def test_bad_input_does_not_block_the_other_file(self):
        try:
            ffmpeg, _ffprobe = resolve_tools()
        except FileNotFoundError:
            self.skipTest("本机没有 FFmpeg/FFprobe")
        bad, good = self.root / "坏片.webm", self.root / "好片.webm"
        bad.write_bytes(b"not a video")
        _write_alpha_webm(ffmpeg, good)
        context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        with self.assertRaises(BackgroundTaskResultError) as caught:
            run_webm_to_mov({"files": [str(bad), str(good)]}, context)
        self.assertEqual(caught.exception.result["paths"], [str(good.with_suffix(".mov"))])
        self.assertFalse(bad.with_suffix(".mov").exists())
        self.assertFalse(list(self.root.glob(".quick-mov-*")))

    def test_interrupted_encode_never_leaves_temporary_or_final_file(self):
        source = self.root / "网页视频.webm"
        source.write_bytes(b"original")
        track = {"codec_name": "vp9", "pix_fmt": "yuv420p", "width": 48, "height": 80,
                 "time_base": "1/1000", "index": 0}

        def interrupted(args, **_options):
            Path(args[-1]).write_bytes(b"incomplete")
            raise BackgroundTaskCanceled()

        module = "app_plugins.builtin.quick_workbench.video_mov."
        with patch(module + "_probe", return_value=(track, [], "1")), \
                patch(module + "run_process", side_effect=interrupted):
            with self.assertRaises(BackgroundTaskCanceled):
                convert_webm_to_mov(source, "ffmpeg", "ffprobe")
        self.assertEqual(list(self.root.iterdir()), [source])
        self.assertEqual(source.read_bytes(), b"original")


class VideoFirstFrameTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_saves_actual_first_frame_and_preserves_source_and_existing_png(self):
        ffmpeg = resolve_thumbnail_ffmpeg()
        if not ffmpeg:
            self.skipTest("本机没有 FFmpeg")
        source = self.root / "开场 短片 (100%).mkv"
        _write_two_frame_video(ffmpeg, source)
        original = _digest(source)
        prior = source.with_name(source.stem + "_首帧.png")
        prior.write_bytes(b"existing output")
        image = extract_first_frame(source, ffmpeg)
        self.assertEqual(image.name, source.stem + "_首帧 (2).png")
        with Image.open(image) as output:
            self.assertEqual(output.size, (48, 80))
            self.assertEqual(output.convert("RGB").getextrema(), ((0, 0), (0, 0), (0, 0)))
        self.assertEqual(prior.read_bytes(), b"existing output")
        self.assertEqual(_digest(source), original)

    def test_corrupt_video_does_not_block_next_video(self):
        ffmpeg = resolve_thumbnail_ffmpeg()
        if not ffmpeg:
            self.skipTest("本机没有 FFmpeg")
        bad, good = self.root / "损坏.mp4", self.root / "正常.mkv"
        bad.write_bytes(b"not a video")
        _write_two_frame_video(ffmpeg, good)
        context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        with self.assertRaises(BackgroundTaskResultError) as caught:
            run_video_first_frames({"files": [str(bad), str(good)]}, context)
        result = caught.exception.result
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["paths"], [str(self.root / "正常_首帧.png")])
        self.assertEqual(len(result["failures"]), 1)
        self.assertFalse((self.root / "损坏_首帧.png").exists())
        self.assertEqual(bad.read_bytes(), b"not a video")

    def test_timed_out_decoder_cannot_publish_a_partial_png(self):
        source = self.root / "原视频.mp4"
        source.write_bytes(b"original")

        def timeout(args, **_options):
            Path(args[-1]).write_bytes(b"incomplete")
            raise TimeoutError("synthetic timeout")

        with patch("app_plugins.builtin.quick_workbench.video_frames.run_process", side_effect=timeout):
            with self.assertRaisesRegex(TimeoutError, "读取首帧超时"):
                extract_first_frame(source, "ffmpeg")
        self.assertEqual(list(self.root.iterdir()), [source])
        self.assertEqual(source.read_bytes(), b"original")


class FileWrapTests(unittest.TestCase):
    def test_multiple_types_and_parents_move_into_separate_folders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            other = root / "别处"
            other.mkdir()
            first, second = root / "成品.mp4", other / "说明.txt"
            first.write_bytes(b"video")
            second.write_bytes(b"text")
            context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
            result = run_file_wrap({"files": list(map(str, (first, second, first)))}, context)
            expected = [root / "成品/成品.mp4", other / "说明/说明.txt"]
            self.assertEqual(result["paths"], list(map(str, expected)))
            self.assertEqual(result["completed"], 2)
            self.assertEqual([path.read_bytes() for path in expected], [b"video", b"text"])
            self.assertFalse(first.exists())
            self.assertFalse(second.exists())

    def test_collisions_and_extensionless_files_get_numbered_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "相册"
            existing.mkdir()
            (existing / "原文件.png").write_bytes(b"keep")
            first = root / "相册.jpg"
            second = root / "相册.png"
            plain = root / "README"
            for path in (first, second, plain):
                path.write_text(path.name, encoding="utf-8")
            self.assertEqual(wrap_file(first)[0], root / "相册 (2)/相册.jpg")
            self.assertEqual(wrap_file(second)[0], root / "相册 (3)/相册.png")
            self.assertEqual(wrap_file(plain)[0], root / "README (2)/README")
            self.assertEqual((existing / "原文件.png").read_bytes(), b"keep")

    def test_failed_move_keeps_source_and_removes_only_its_new_empty_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "busy.dat", root / "good.dat"
            rejected = root / "folder"
            rejected.mkdir()
            first.write_bytes(b"keep")
            second.write_bytes(b"move")
            with patch("app_plugins.builtin.quick_workbench.file_wrap.move_previewed_file",
                       side_effect=PermissionError("simulated locked file")):
                with self.assertRaises(PermissionError):
                    wrap_file(first)
            self.assertEqual(first.read_bytes(), b"keep")
            self.assertFalse((root / "busy").exists())
            context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
            with self.assertRaises(BackgroundTaskResultError) as caught:
                run_file_wrap({"files": list(map(str, (rejected, second)))}, context)
            self.assertEqual(caught.exception.result["completed"], 1)
            self.assertTrue(rejected.is_dir())
            self.assertEqual((root / "good/good.dat").read_bytes(), b"move")


class RouteHistoryTests(unittest.TestCase):
    def test_count_first_recency_second_and_only_eligible_operations(self):
        history = RouteHistory()
        face = ("image", "face_split", 0)
        center = ("image", "image_split", 1)
        for route in (face, center, face):
            history.record(route)
        eligible = {face[1:], center[1:]}
        self.assertEqual(history.preferred("image", eligible), face[1:])
        self.assertEqual(history.preferred("image", {center[1:]}), center[1:])
        self.assertIsNone(history.preferred(".mp4", eligible))
        history.record(center)
        self.assertEqual(RouteHistory(history.rows()).preferred("image", eligible), center[1:])
        self.assertEqual(file_kind(["a.JPG", "b.png"], IMAGE_EXTENSIONS), "image")
        self.assertIsNone(file_kind(["a.JPG", "b.mp4"], IMAGE_EXTENSIONS))


class ImageSplitTests(unittest.TestCase):
    def test_detected_off_center_largest_face_controls_both_split_axes(self):
        from model import LocalFaceDetection
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "person.png"
            Image.new("RGBA", (200, 160), "#447755").save(source)
            original = _digest(source)
            # A person on the right and a smaller face on the left. Run
            # actual preprocessing and ranking, stubbing only the boxes.
            frontal = Mock()
            frontal.detectMultiScale.return_value = [(20, 20, 28, 28), (100, 30, 70, 40)]
            with patch.object(LocalFaceDetection._MODELS, "models", (frontal, None), create=True):
                left, right = split_image(source, "horizontal", at_face=True)
                top, bottom = split_image(source, "vertical", at_face=True)
            self.assertEqual((left.name, right.name), ("person_人脸左.png", "person_人脸右.png"))
            with Image.open(left) as a, Image.open(right) as b:
                self.assertEqual((a.size, b.size), ((135, 160), (65, 160)))
            with Image.open(top) as a, Image.open(bottom) as b:
                self.assertEqual((a.size, b.size), ((200, 50), (200, 110)))
            self.assertEqual(_digest(source), original)
            self.assertEqual(frontal.detectMultiScale.call_count, 2)

    def test_real_offline_models_do_not_invent_face_or_create_files(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "空白图.png"
            Image.new("RGBA", (180, 160), (0, 0, 0, 0)).save(source)
            digest = _digest(source)
            with self.assertRaisesRegex(ValueError, "没检测到人脸"):
                split_image(source, "horizontal", at_face=True)
            self.assertEqual(list(source.parent.iterdir()), [source])
            self.assertEqual(_digest(source), digest)

    def test_exact_odd_width_and_alpha_original_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "原图.png"
            with Image.new("RGBA", (5, 3)) as image:
                for y in range(3):
                    for x in range(5):
                        image.putpixel((x, y), (x * 30, y * 80, 40, x * 40))
                image.save(source)
            original = _digest(source)
            left, right = split_image(source, "horizontal")
            self.assertEqual((left.name, right.name), ("原图_左.png", "原图_右.png"))
            with Image.open(left) as a, Image.open(right) as b, Image.open(source) as whole:
                self.assertEqual(a.size, (2, 3))
                self.assertEqual(b.size, (3, 3))
                self.assertEqual(b.getpixel((0, 2)), whole.getpixel((2, 2)))
                self.assertEqual(a.getpixel((1, 0)), whole.getpixel((1, 0)))
            self.assertEqual(_digest(source), original)

    def test_vertical_rotated_image_and_existing_outputs_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.jpg"
            with Image.new("RGB", (5, 3), "#AD6823") as image:
                exif = image.getexif()
                exif[274] = 6
                image.save(source, exif=exif)
            occupied = root / "original_上.png"
            occupied.write_bytes(b"keep")
            a, b = split_image(source, "vertical")
            self.assertEqual(a.name, "original_上 (2).png")
            self.assertEqual(b.name, "original_下 (2).png")
            with Image.open(a) as top, Image.open(b) as bottom:
                self.assertEqual(top.size, (3, 2))
                self.assertEqual(bottom.size, (3, 3))
                self.assertIsNone(top.getexif().get(274))
            self.assertEqual(occupied.read_bytes(), b"keep")
            self.assertFalse((root / "original_下.png").exists())

    def test_invalid_or_animated_image_does_not_block_valid_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad, animated = [root / name for name in ("good.png", "bad.png", "frames.gif")]
            Image.new("RGB", (3, 4)).save(good)
            bad.write_bytes(b"this is not a photo")
            with Image.new("RGB", (3, 4), "red") as first, Image.new("RGB", (3, 4), "blue") as second:
                first.save(animated, save_all=True, append_images=[second])
            snapshots = {file: _digest(file) for file in (good, bad, animated)}
            context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
            with self.assertRaises(BackgroundTaskResultError) as caught:
                run_image_split({"files": [str(bad), str(good), str(animated)], "axis": "horizontal"}, context)
            result = caught.exception.result
            self.assertEqual(len(result["failures"]), 2)
            self.assertEqual(result["completed"], 1)
            self.assertEqual(len(result["paths"]), 2)
            self.assertTrue(all(_digest(file) == digest for file, digest in snapshots.items()))
            self.assertFalse((root / "frames_左.png").exists())

    def test_failure_publishing_second_image_does_not_leave_half_a_pair(self):
        from app_plugins.builtin.quick_workbench.images import _publish_file
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "original.png"
            Image.new("RGB", (3, 4)).save(source)
            original = _digest(source)
            def fail_second(staged, target):
                if target.name == "original_右.png":
                    raise PermissionError("test: second image blocked")
                return _publish_file(staged, target)
            with patch("app_plugins.builtin.quick_workbench.images._publish_file", side_effect=fail_second):
                with self.assertRaises(PermissionError):
                    split_image(source, "horizontal")
            self.assertEqual(list(root.iterdir()), [source])
            self.assertEqual(_digest(source), original)


class ClipboardHistoryTests(unittest.TestCase):
    def test_limit_duplicates_lock_and_eviction(self):
        history = ClipboardHistory()
        self.assertEqual(history.limit, 10)
        history.limit = 2
        one, two, three, four = [make_clip("text", text) for text in ("one", "two", "three", "four")]
        self.assertTrue(history.add(one))
        self.assertFalse(history.add(one))
        self.assertTrue(history.toggle_lock(one.key))
        self.assertFalse(history.delete(one.key))
        self.assertTrue(history.add(two))
        self.assertTrue(history.add(three))
        self.assertEqual([item.value for item in history.items], ["three", "one"])
        history.toggle_lock(three.key)
        self.assertFalse(history.add(four))
        history.toggle_lock(one.key)
        self.assertTrue(history.delete(one.key))
        self.assertTrue(history.add(four))

    def test_private_and_known_secrets_are_not_collected(self):
        mime = QtCore.QMimeData()
        mime.setText("password: test-secret")
        self.assertIsNone(clip_from_mime(mime))
        mime.setText("not intended for history")
        mime.setData('application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"', b"1")
        self.assertIsNone(clip_from_mime(mime))

    def test_satellites_stay_on_screen_near_a_corner_without_overlapping(self):
        area = QtCore.QRect(-1000, -140, 800, 560)
        items = [make_clip("text", str(i)) for i in range(24)]
        anchor = area.bottomRight() - QtCore.QPoint(54, 50)
        orbit, routes, _ = satellite_layout(anchor, area, 72, items)
        self.assertGreaterEqual(len(orbit), 10)
        self.assertLessEqual(len(orbit), MAX_VISIBLE_TRACES)
        rects = list(orbit.values())
        for index, rect in enumerate(rects):
            self.assertTrue(area.contains(rect.toAlignedRect()))
            for other in rects[:index]:
                distance = rect.center() - other.center()
                self.assertGreaterEqual(distance.x()**2 + distance.y()**2, (rect.width() + 5)**2)
        self.assert_no_circuit_crossing(routes)

    def assert_no_circuit_crossing(self, routes):
        paths = [circuit_lines((route,)) for route in routes.values()]
        for i, group in enumerate(paths):
            for other in paths[:i]:
                for a in group:
                    for b in other:
                        crossing, _ = a.intersects(b)
                        self.assertNotEqual(crossing, QtCore.QLineF.IntersectionType.BoundedIntersection)

    def test_asymmetrical_routes_use_separate_rim_ports_and_keep_existing_slots(self):
        area = QtCore.QRect(0, 0, 1280, 810)
        anchor = area.center()
        items = [make_clip("text", f"item {n}") for n in range(10)]
        rects, routes, slots = satellite_layout(anchor, area, 72, items)
        self.assertEqual(len(rects), 10)
        spans = {round((rect.center() - QtCore.QPointF(anchor)).manhattanLength()) for rect in rects.values()}
        self.assertGreaterEqual(len(spans), 7)
        ports = [route.points[0] for route in routes.values()]
        self.assertEqual(len({(p.x(), p.y()) for p in ports}), 10)
        self.assert_no_circuit_crossing(routes)
        for route in routes.values():
            port = route.points[0] - QtCore.QPointF(anchor)
            self.assertAlmostEqual(port.x()**2 + port.y()**2, 36**2)
            if len(route.points) == 3:
                first, second = route.points[1:]
                self.assertLess(min(abs(first.x() - second.x()), abs(first.y() - second.y())), 1e-6)
        new = make_clip("text", "new")
        ordered = [new, *items[2:], items[0]]
        next_rects, _, updated = satellite_layout(anchor, area, 72, ordered, slots)
        self.assertEqual(updated[new.key], 0)
        ys = [next_rects[item.key].center().y() for item in ordered]
        self.assertEqual(ys, sorted(ys))

    def test_satellite_fan_mirrors_inward_on_multi_monitor_and_small_work_areas(self):
        items = [make_clip("text", str(i)) for i in range(18)]
        for area in (QtCore.QRect(-1280, -60, 1280, 760), QtCore.QRect(24, 35, 330, 224)):
            for diameter in (44, 72, 112):
                inset = diameter // 2 + 11
                for direction in (1, -1):
                    x = area.left() + inset if direction == 1 else area.right() - inset
                    for y in (area.top() + inset, area.center().y(), area.bottom() - inset):
                        with self.subTest(area=area, diameter=diameter, direction=direction, y=y):
                            anchor = QtCore.QPoint(x, y)
                            rects, routes, slots = satellite_layout(anchor, area, diameter, items)
                            self.assertGreaterEqual(len(rects), 5 if area.height() < 300 else 12)
                            self.assertEqual(len(rects), len(slots))
                            self.assert_no_circuit_crossing(routes)
                            for rect, route in zip(rects.values(), routes.values()):
                                self.assertTrue(area.contains(rect.adjusted(-6, -6, 6, 6).toAlignedRect()))
                                self.assertGreater(direction * (rect.center().x() - x), diameter / 2)
                                self.assertTrue(all(direction * (point.x() - x) > 0 for point in route.points))
                                self.assertEqual(route.points[-2].y(), route.points[-1].y())

    def test_fan_keeps_newest_first_top_to_bottom_order_when_items_change(self):
        area = QtCore.QRect(0, 0, 1280, 790)
        anchor = area.center()
        items = [make_clip("text", str(i)) for i in range(12)]
        first_rects, _, assigned = satellite_layout(anchor, area, 72, items[:4])
        self.assertEqual([assigned[item.key] for item in items[:4]], [0, 1, 2, 3])
        reversed_items = items[::-1]
        more_rects, _, more_assigned = satellite_layout(anchor, area, 72, reversed_items, assigned)
        self.assertEqual(len(more_rects), len(items))
        self.assertEqual([more_assigned[item.key] for item in reversed_items], list(range(len(items))))
        ys = [more_rects[item.key].center().y() for item in reversed_items]
        self.assertEqual(ys, sorted(ys))

    def test_dashboard_opens_to_right_when_possible_and_stays_within_screen(self):
        area = QtCore.QRect(-1920, 0, 1920, 1000)
        for x, want_right in ((-1450, True), (-85, False)):
            ball = QtCore.QRectF(x, 880, 72, 72)
            rect, bridge = panel_placement(ball, area, 24)
            self.assertTrue(area.contains(rect))
            self.assertEqual(rect.center().x() > ball.center().x(), want_right)
            self.assertTrue(bridge.contains(QtCore.QPointF(bridge.center().x(), ball.center().y())))


class _FakeClipboard(QtCore.QObject):
    dataChanged = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.mime = None

    def mimeData(self):
        return self.mime

    def setMimeData(self, mime):
        self.mime = mime
        self.dataChanged.emit()


class TaskIndicatorTests(unittest.TestCase):
    def test_reports_a_real_worker_percentage_not_a_queue_average(self):
        rows = [
            {"status": "running", "title": "加载素材", "stage": "检查", "percent": None},
            {"status": "running", "title": "合成片段", "stage": "编码", "percent": 42},
            {"status": "queued", "title": "上传成品", "stage": "排队中", "percent": 0},
        ]
        self.assertEqual(task_indicator(rows), TaskIndicator(2, 1, "合成片段", "编码", 42))
        queued = task_indicator(rows[2:])
        self.assertEqual(queued.badge, "排队")
        self.assertFalse(queued.spinning)
        self.assertIsNone(queued.percent)
        self.assertFalse(task_indicator([]).active)
        rows[1]["status"] = "canceling"
        self.assertTrue(task_indicator(rows).spinning)
        self.assertIsNone(task_indicator(rows[1:]).percent)


class WorkbenchQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "pictures" / "image.png"
        self.source.parent.mkdir()
        Image.new("RGB", (6, 3)).save(self.source)
        self.manager = BackgroundTaskManager()
        hotkey = patch.object(GlobalHotkeyManager, "_register_native", return_value=(True, ""))
        hotkey.start()
        self.addCleanup(hotkey.stop)
        # These Qt tests drive activated directly. Do not install native
        # Windows message hooks on the offscreen application's dispatcher.
        if self.app.platformName() == "offscreen":
            for hook in ("installNativeEventFilter", "removeNativeEventFilter"):
                native = patch.object(self.app, hook)
                native.start()
                self.addCleanup(native.stop)
        self.plugin = QuickWorkbenchPlugin()
        self.plugin.register_operation(FileOperation("future", "测试视频动作", "第二种动作", frozenset({".mp4"}),
                                                    lambda *_: None, "运行"))
        self.config = {}
        self.context = SimpleNamespace(
            load_config=lambda: self.config, register_command=Mock(), register_settings_page=Mock(),
            update_command=Mock(), submit_background_task=lambda **kwargs: self.manager.submit(owner="quick_workbench", **kwargs),
            notify=Mock(), log=Mock(), storage=ApplicationStorage(self.temp.name).for_plugin("quick_workbench"),
            background_tasks=self.manager, parent_widget=None,
        )
        self.plugin.register(self.context)
        self.plugin.start()
        self.fake_clipboard = _FakeClipboard()
        self._use_fake_clipboard()
        self.addCleanup(self._close)

    def _use_fake_clipboard(self):
        listening = self.plugin.clips.listening
        self.plugin.clips.listen(False)
        self.plugin.clips.clipboard = self.fake_clipboard
        self.plugin.clips.listen(listening)

    def _close(self):
        if not self.manager.is_settled():
            self.manager.cancel_all()
            self._settle()
        self.plugin.stop()
        self.manager.shutdown()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def _settle(self):
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.manager.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(self.manager.is_settled())

    def _wait_until(self, condition):
        deadline = QtCore.QDeadlineTimer(2000)
        while not condition() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(condition())

    def test_host_background_task_drives_orb_and_hover_status(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self._clipboard_text("临时小球不进入侧面板")
        window._open_dashboard()
        idle_height = window._dashboard.height()
        advance, finish = threading.Event(), threading.Event()

        def render(_payload, ctx):
            ctx.report("检查媒体")
            advance.wait(8)
            ctx.report("正在编码", 42)
            finish.wait(8)
            return {}

        try:
            self.manager.submit(owner="unrelated_plugin", title="后台合成 <示例>", runner=render)
            self._wait_until(lambda: window._task_progress.stage == "检查媒体")
            self.assertTrue(window._progress_motion.isActive())
            initial_phase = window._progress_phase
            self._wait_until(lambda: window._progress_phase != initial_phase)
            self.assertGreater(window._dashboard.height(), idle_height)
            self.assertIn("后台", window._dashboard.task_caption.text())
            self.assertFalse(window._dashboard.rows)
            self.plugin.set_visible(False)
            self.assertFalse(window._progress_motion.isActive())
            self.assertFalse(window._progress_refresh.isActive())
            self.plugin.set_visible(True)
            self.assertTrue(window._progress_motion.isActive())
            window._open_dashboard()
            advance.set()
            self._wait_until(lambda: window._task_progress.percent == 42)
            self.assertFalse(window._progress_motion.isActive())
            self.assertIn("42%", window._dashboard.task_caption.text())
            self.assertIn("正在编码", window._dashboard.task_detail.text())
            self.assertIn("&lt;示例&gt;", window._dashboard.task_detail.toolTip())
            self.assertFalse(window.grab().isNull())
            finish.set()
            self._settle()
            self._wait_until(lambda: not window._task_progress.active)
            self.assertEqual(window._dashboard.height(), idle_height)
            self.assertTrue(window._dashboard.task_caption.isHidden())
        finally:
            advance.set()
            finish.set()
    def _begin(self, *urls):
        window = self.plugin.window
        self.mime = QtCore.QMimeData()
        self.mime.setUrls(urls)
        return self._send(QtGui.QDragEnterEvent, QtCore.QPointF(window.anchor))

    def _send(self, event_type, global_point):
        window = self.plugin.window
        actions = QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction
        point = global_point - QtCore.QPointF(window.pos())
        mouse, keys = QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier
        if event_type is not QtGui.QDropEvent:
            point = point.toPoint()
        event = event_type(point, actions, self.mime, mouse, keys)
        self.app.sendEvent(window, event)
        return event

    def test_registry_filters_dropped_files_and_cut_animation_plays(self):
        self.assertIsNone(self.plugin.window)
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertFalse(window.dragging)
        self.assertTrue(window.isWindow())
        self.assertTrue(window.windowFlags() & QtCore.Qt.WindowType.WindowStaysOnTopHint)
        self.assertFalse(self._begin(QtCore.QUrl("ftp://example.invalid/image.png")).isAccepted())
        self.assertTrue(self._begin(QtCore.QUrl("https://example.invalid/image.png")).isAccepted())
        self.assertEqual(window.visible_actions, ("galaxy_favorite",))
        window._end_drag()
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(self.source))).isAccepted())
        self.assertTrue(window.dragging)
        self.assertEqual(window.visible_actions, ("image_split", "face_split", "qr_scan", "wrap_files", "galaxy_favorite"))
        self.assertIsNone(window.active_action)
        anchor, native_geometry = QtCore.QPoint(window.anchor), window.geometry()
        self.assertIsNone(self.plugin.handle)
        chip = window.orbit.actions["image_split"]
        self.assertTrue(self._send(QtGui.QDragMoveEvent, chip.center()).isAccepted())
        self.assertEqual(window.active_action, "image_split")
        self.assertEqual(window.geometry(), native_geometry)
        self.assertEqual(window.orbit.ball.center().toPoint(), anchor)
        direction = window.orbit.choices["image_split"][0]
        self.assertTrue(self._send(QtGui.QDragMoveEvent, direction.center()).isAccepted())
        self.assertEqual(window.hover_choice, 0)
        self.assertEqual(window.geometry(), native_geometry)
        self.assertIsNone(self.plugin.handle)
        self.assertFalse(window.grab().isNull())
        event = self._send(QtGui.QDropEvent, direction.center())
        self.assertTrue(event.isAccepted())
        self.assertEqual(event.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self.assertFalse(window.dragging)
        self.assertEqual(window._axis, "horizontal")
        self.assertEqual(window._cut.state(), QtCore.QAbstractAnimation.State.Running)
        self._settle()
        self.assertTrue((self.source.parent / "image_左.png").is_file())
        self.assertEqual(len(window.paths), 2)
        video = self.source.with_suffix(".mp4")
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(video))).isAccepted())
        self.assertEqual(window.visible_actions, ("video_first_frame", "wrap_files", "galaxy_favorite", "future"))

    def test_video_drop_runs_first_frame_without_a_second_menu(self):
        ffmpeg = resolve_thumbnail_ffmpeg()
        if not ffmpeg:
            self.skipTest("本机没有 FFmpeg")
        source = self.source.with_name("竖屏视频.mp4")
        _write_two_frame_video(ffmpeg, source)
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(source))).isAccepted())
        self.assertEqual(window.visible_actions, ("video_first_frame", "wrap_files", "galaxy_favorite", "future"))
        self.assertFalse(window.orbit.choices["video_first_frame"])
        chip = window.orbit.actions["video_first_frame"].center()
        self.assertTrue(self._send(QtGui.QDragMoveEvent, chip).isAccepted())
        self.assertIsNone(self.plugin.handle)
        self.assertTrue(self._send(QtGui.QDropEvent, chip).isAccepted())
        self._settle()
        self.assertEqual(window.paths, [str(source.with_name("竖屏视频_首帧.png"))])
        self.assertTrue(Path(window.paths[0]).is_file())
        self.assertEqual(window._brief, "首帧已保存")

    def test_webm_drag_adds_mov_action_and_drop_saves_result(self):
        try:
            ffmpeg, _ffprobe = resolve_tools()
        except FileNotFoundError:
            self.skipTest("本机没有 FFmpeg/FFprobe")
        source = self.source.with_name("透明视频.webm")
        _write_alpha_webm(ffmpeg, source)
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(source))).isAccepted())
        self.assertEqual(window.visible_actions, ("video_first_frame", "webm_to_mov", "wrap_files", "galaxy_favorite"))
        chip = window.orbit.actions["webm_to_mov"].center()
        self.assertTrue(self._send(QtGui.QDragMoveEvent, chip).isAccepted())
        self.assertIsNone(self.plugin.handle)
        self.assertTrue(self._send(QtGui.QDropEvent, chip).isAccepted())
        self._settle()
        self.assertEqual(window.paths, [str(source.with_suffix(".mov"))])
        self.assertTrue(Path(window.paths[0]).is_file())

    def test_wrap_drop_moves_mixed_types_without_extra_clicks(self):
        other = self.source.with_name("记录.dat")
        other.write_bytes(b"reference")
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(self.source)),
                                    QtCore.QUrl.fromLocalFile(str(other))).isAccepted())
        self.assertIn("wrap_files", window.visible_actions)
        self.assertFalse(window.orbit.choices["wrap_files"])
        chip = window.orbit.actions["wrap_files"].center()
        self.assertTrue(self._send(QtGui.QDragMoveEvent, chip).isAccepted())
        self.assertTrue(self.source.exists())
        event = self._send(QtGui.QDropEvent, chip)
        self.assertTrue(event.isAccepted())
        self.assertEqual(event.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self._settle()
        self.assertFalse(self.source.exists())
        self.assertFalse(other.exists())
        self.assertEqual(window._brief, "封装完成")
        self.assertEqual(set(map(Path, window.paths)), {
            self.source.parent / "image/image.png", other.parent / "记录/记录.dat"})

    def test_first_drag_enters_glow_then_opens_on_moving_to_main_ball(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        ball = window.orbit.ball
        edge = QtCore.QPointF(ball.right() + 6, ball.center().y())
        self.assertTrue(window.geometry().contains(edge.toPoint()))
        self.mime = QtCore.QMimeData()
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source))])
        self.assertTrue(self._send(QtGui.QDragEnterEvent, edge).isAccepted())
        self.assertFalse(window.dragging)
        self.assertTrue(self._send(QtGui.QDragMoveEvent, ball.center()).isAccepted())
        self.assertTrue(window.dragging)
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["image_split"].center())
        self.assertTrue(self._send(QtGui.QDropEvent, window.orbit.choices["image_split"][0].center()).isAccepted())
        self._settle()
        self.assertTrue((self.source.parent / "image_左.png").is_file())

    def test_drag_from_open_side_panel_waits_for_ball_and_safe_off_ball_drop(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        window._open_dashboard()
        self.mime = QtCore.QMimeData()
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source))])
        panel = QtCore.QPointF(window._dashboard_rect.center())
        self.assertTrue(self._send(QtGui.QDragEnterEvent, panel).isAccepted())
        self.assertTrue(self._send(QtGui.QDragMoveEvent, panel).isAccepted())
        self.assertFalse(window.dragging)
        self.assertFalse(self._send(QtGui.QDropEvent, panel).isAccepted())
        self.assertIsNone(self.plugin.handle)
        self.assertTrue(self._send(QtGui.QDragEnterEvent, panel).isAccepted())
        self.assertTrue(self._send(QtGui.QDragMoveEvent, QtCore.QPointF(window.anchor)).isAccepted())
        self.assertTrue(window.dragging)
        self.assertFalse(window._dashboard_open)

    def test_new_drag_payload_cannot_inherit_an_open_direction(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self._begin(QtCore.QUrl.fromLocalFile(str(self.source)))
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["image_split"].center())
        old_choice = window.orbit.choices["image_split"][1].center()
        self.app.sendEvent(window, QtGui.QDragLeaveEvent())
        self.mime = QtCore.QMimeData()
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source.with_name("other.png")))])
        self.assertTrue(self._send(QtGui.QDragEnterEvent, old_choice).isAccepted())
        self.assertFalse(window.dragging)
        self.assertFalse(self._send(QtGui.QDropEvent, old_choice).isAccepted())
        self.assertIsNone(self.plugin.handle)

    def _enter_glow(self):
        window = self.plugin.window
        ball = window.orbit.ball
        edge = QtCore.QPointF(ball.right() + 6, ball.center().y())
        self.mime = QtCore.QMimeData()
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source))])
        return self._send(QtGui.QDragEnterEvent, edge)

    def test_glow_opens_a_single_saved_route_without_extending_idle_window(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertEqual(window.geometry(), window.orbit.bounds)
        idle_geometry, native = window.geometry(), window.winId()
        self.plugin.history.record(("image", "face_split", 0))
        self.assertEqual(window.geometry(), idle_geometry)
        self.assertTrue(self._enter_glow().isAccepted())
        self.assertEqual(tuple(window._action_keys()), ("face_split",))
        self.assertEqual(tuple(window._choice_indexes("face_split")), (0,))
        self.assertIsNone(self.plugin.handle)
        self.assertEqual(window.winId(), native)
        self.assertFalse(window.grab().isNull())
        self.assertFalse(self._send(QtGui.QDropEvent, window.orbit.choices["face_split"][1].center()).isAccepted())
        self.assertIsNone(self.plugin.handle)
        self.assertEqual(window.geometry(), idle_geometry)
        self.assertTrue(self._enter_glow().isAccepted())
        with patch("app_plugins.builtin.quick_workbench.images._face_position", return_value=(.5, .5)):
            self.assertTrue(self._send(QtGui.QDropEvent, window.orbit.choices["face_split"][0].center()).isAccepted())
            self._settle()
        self.assertTrue((self.source.parent / "image_人脸左.png").is_file())

    def test_dragging_from_glow_into_ball_switches_to_full_menu_without_moving_it(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.plugin.history.record(("image", "face_split", 0))
        self._enter_glow()
        geometry = window.geometry()
        self.assertTrue(self._send(QtGui.QDragMoveEvent, QtCore.QPointF(window.anchor)).isAccepted())
        self.assertIsNone(window._shortcut)
        self.assertEqual(tuple(window._action_keys()), ("image_split", "face_split", "qr_scan", "wrap_files", "galaxy_favorite"))
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["image_split"].center())
        self.assertEqual(window.geometry(), geometry)
        self.assertTrue(self._send(QtGui.QDropEvent, window.orbit.choices["image_split"][1].center()).isAccepted())
        self._settle()
        self.assertTrue((self.source.parent / "image_上.png").is_file())

    def test_successful_batch_learns_once_keeps_history_after_restart_and_can_be_disabled(self):
        self.plugin.set_visible(True)
        another = self.source.with_name("another.png")
        Image.new("RGB", (6, 3)).save(another)
        with patch("app_plugins.builtin.quick_workbench.images._face_position", return_value=(.5, .5)):
            self.assertTrue(self.plugin.start_operation("face_split", [str(self.source), str(another)], 1))
            self._settle()
        with patch("app_plugins.builtin.quick_workbench.images._face_position", return_value=None):
            self.assertTrue(self.plugin.start_operation("face_split", [str(self.source)], 0))
            self._settle()
        saved = self.context.storage.file(HISTORY_FILE).read_json()
        self.assertEqual(saved, [["image", "face_split", 1, 1]])
        self._restart()
        self.assertTrue(self._enter_glow().isAccepted())
        self.assertEqual(self.plugin.window._shortcut, ("face_split", 1))
        self.plugin.window._end_drag()
        self.plugin.apply_settings({CONFIG_KEY: {"learn_routes": False}})
        self.assertTrue(self._enter_glow().isAccepted())
        self.assertFalse(self.plugin.window.dragging)
        self.assertEqual(self.context.storage.file(HISTORY_FILE).read_json(), saved)

    def test_hiding_float_does_not_cancel_and_animation_can_be_disabled(self):
        self.config[CONFIG_KEY] = {"show_at_start": False, "animate": False}
        self.plugin.apply_settings(self.config)
        self.plugin.set_visible(True)
        window = self.plugin.window
        self._begin(QtCore.QUrl.fromLocalFile(str(self.source)))
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["image_split"].center())
        self.assertTrue(self._send(QtGui.QDropEvent, window.orbit.choices["image_split"][1].center()).isAccepted())
        self.assertEqual(window._cut.state(), QtCore.QAbstractAnimation.State.Stopped)
        self.plugin.set_visible(False)
        self._settle()
        self.assertFalse(window.isVisible())
        self.assertTrue((self.source.parent / "image_上.png").is_file())
        self.context.notify.assert_called_once()

    def test_drop_at_first_level_or_away_never_executes_and_leave_collapses(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        url = QtCore.QUrl.fromLocalFile(str(self.source))
        self.assertTrue(self._begin(url).isAccepted())
        self.assertFalse(self._send(QtGui.QDropEvent, QtCore.QPointF(window.anchor)).isAccepted())
        self.assertFalse(window.dragging)
        self.assertTrue(self._begin(url).isAccepted())
        self.assertFalse(self._send(QtGui.QDropEvent, window.orbit.actions["image_split"].center()).isAccepted())
        self.assertIsNone(self.plugin.handle)
        self.assertTrue(self._begin(url).isAccepted())
        self.app.sendEvent(window, QtGui.QDragLeaveEvent())
        QtTest.QTest.qWait(230)
        self.assertFalse(window.dragging)
        self.assertEqual(window.orbit.actions, {})
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])

    def test_reenter_keeps_open_branch_and_uses_one_surface(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self._begin(QtCore.QUrl.fromLocalFile(str(self.source)))
        initial_handle = window.winId()
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["image_split"].center())
        choice = window.orbit.choices["image_split"][1]
        self.app.sendEvent(window, QtGui.QDragLeaveEvent())
        self.assertTrue(self._send(QtGui.QDragEnterEvent, choice.center()).isAccepted())
        self.assertEqual(window.hover_choice, 1)
        self.assertEqual(window.winId(), initial_handle)
        self.assertTrue(self._send(QtGui.QDropEvent, choice.center()).isAccepted())
        self._settle()
        self.assertTrue((self.source.parent / "image_下.png").is_file())

    def test_plugin_settings_restore_visibility_and_animation_preferences(self):
        settings = QuickWorkbenchSettings()
        self.assertEqual(settings.startup.currentData(), "remember")
        self.assertTrue(settings.animation.isChecked())
        self.assertEqual(settings.ball_size.value(), DEFAULT_BALL_SIZE)
        settings.startup.setCurrentIndex(settings.startup.findData("show"))
        settings.animation.setChecked(False)
        settings.ball_size.setValue(90)
        settings.update_config(self.config)
        self.plugin.start()
        self.assertTrue(self.plugin.window.isVisible())
        self.assertFalse(self.plugin.settings["animate"])
        self.assertEqual(self.plugin.window.orbit.ball.width(), 90)
        settings.load_config(self.config)
        self.assertEqual(settings.ball_size_label.text(), "90 px")
        settings.widget.close()

    def _restart(self):
        self.plugin.stop()
        self.plugin = QuickWorkbenchPlugin()
        self.plugin.register(self.context)
        self.plugin.start()
        self._use_fake_clipboard()

    def _clipboard_text(self, text):
        mime = QtCore.QMimeData()
        mime.setText(text)
        self.fake_clipboard.setMimeData(mime)

    def test_uuid_command_copies_a_new_v4_even_when_ball_is_hidden(self):
        commands = {call.args[0].command_id: call.args[0] for call in self.context.register_command.call_args_list}
        command = commands["copy_uuid"]
        self.assertEqual(command.submenu, "快捷工作台")
        command.callback([])
        first = self.fake_clipboard.mimeData().text()
        command.callback([])
        second = self.fake_clipboard.mimeData().text()
        self.assertNotEqual(first, second)
        for value in (first, second):
            parsed = UUID(value)
            self.assertEqual(parsed.version, 4)
            self.assertEqual(str(parsed), value)
        self.assertIsNone(self.plugin.window)
        self.assertIsNone(self.plugin.handle)

    def test_ball_context_menu_uuid_action_copies_without_a_background_task(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        menu = window._ball_menu()
        action = next(action for action in menu.actions() if action.text() == "生成 UUID 并复制")
        action.trigger()
        self.assertEqual(UUID(self.fake_clipboard.mimeData().text()).version, 4)
        self.assertEqual(window._brief, "UUID 已复制")
        self.assertIsNone(self.plugin.handle)

    def _hover_clip(self, item):
        window = self.plugin.window
        point = window.satellites[item.key].center()
        event = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseMove, point - QtCore.QPointF(window.pos()), point,
                                 QtCore.Qt.MouseButton.NoButton, QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier)
        self.app.sendEvent(window, event)
        QtTest.QTest.qWait(260)
        self.assertTrue(window._clip_preview.isVisible())
        return window._clip_preview

    def test_clipboard_text_hover_click_and_right_menu_with_lock(self):
        self.plugin.set_visible(True)
        self._clipboard_text("你好<这是文字，不是 HTML>")
        item = self.plugin.clipboard_items()[0]
        self.assertEqual(item.kind, "text")
        preview = self._hover_clip(item)
        self.assertEqual(preview.body.text(), item.value)
        self.assertEqual(preview.body.textFormat(), QtCore.Qt.TextFormat.PlainText)
        window = self.plugin.window
        menu = window._clip_menu(item)
        self.assertEqual([action.text() for action in menu.actions()], ["放入剪贴板", "生成二维码", "锁定", "删除"])
        menu.actions()[2].trigger()
        self.assertTrue(self.plugin.clipboard_items()[0].locked)
        self.assertFalse(self.plugin.clipboard_action("delete", item.key))
        self._clipboard_text("second")
        menu.actions()[0].trigger()
        self.assertEqual(self.fake_clipboard.mimeData().text(), item.value)
        self.assertEqual(len(self.plugin.clipboard_items()), 2)
        self.assertEqual(self.context.storage.file(CLIP_FILE).exists(), os.name == "nt")

    def test_satellite_drag_transfers_file_urls_without_moving_the_ball_or_copying_to_clipboard(self):
        self.plugin.set_visible(True)
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source))])
        self.fake_clipboard.setMimeData(mime)
        item = self.plugin.clipboard_items()[0]
        self.assertEqual(clip_mime(item).urls()[0].toLocalFile(), self.source.as_posix())
        window = self.plugin.window
        start = window.satellites[item.key].center()
        anchor = QtCore.QPoint(window.anchor)
        stop = start - QtCore.QPointF(30, 30)
        mouse = QtCore.Qt.MouseButton
        keys = QtCore.Qt.KeyboardModifier.NoModifier
        copy = Mock()
        with patch.object(window, "_drag_clip") as drag, patch.object(window, "_copy_clip", copy):
            for kind, point, button, buttons in (
                (QtCore.QEvent.Type.MouseButtonPress, start, mouse.LeftButton, mouse.LeftButton),
                (QtCore.QEvent.Type.MouseMove, stop, mouse.NoButton, mouse.LeftButton),
                (QtCore.QEvent.Type.MouseButtonRelease, stop, mouse.LeftButton, mouse.NoButton),
            ):
                self.app.sendEvent(window, QtGui.QMouseEvent(kind, point - QtCore.QPointF(window.pos()), point, button, buttons, keys))
            drag.assert_called_once_with(item.key)
            copy.assert_not_called()
        self.assertEqual(window.anchor, anchor)
        self.assertIs(self.fake_clipboard.mimeData(), mime)

    def test_files_preview_without_opening_them_and_bitmap_thumbnail(self):
        self.plugin.set_visible(True)
        mime = QtCore.QMimeData()
        missing = self.source.with_name("并不存在.mp4")
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(missing)), QtCore.QUrl.fromLocalFile(str(self.source))])
        self.fake_clipboard.setMimeData(mime)
        item = self.plugin.clipboard_items()[0]
        self.assertEqual(item.kind, "files")
        preview = self._hover_clip(item)
        self.assertIn("并不存在.mp4", preview.body.text())
        self.assertIn("2 项", preview.title.text())
        self.assertFalse(missing.exists())
        mime = QtCore.QMimeData()
        image = QtGui.QImage(80, 70, QtGui.QImage.Format.Format_RGBA8888)
        image.fill(QtGui.QColor("#34B9D0"))
        mime.setImageData(image)
        self.fake_clipboard.setMimeData(mime)
        newest = self.plugin.clipboard_items()[0]
        self.assertEqual(newest.kind, "image")
        preview = self._hover_clip(newest)
        self.assertIn("80 × 70", preview.body.text())
        self.assertFalse(preview.bitmap.pixmap().isNull())

    def test_hover_dashboard_shows_only_locked_items_and_left_delete_confirms(self):
        self.config[CONFIG_KEY] = {"clipboard_limit": 24}
        self.plugin.apply_settings(self.config)
        self.plugin.set_visible(True)
        for i in range(24):
            self._clipboard_text(f"clip #{i}")
        window = self.plugin.window
        item = self.plugin.clipboard_items()[0]
        self.plugin.clipboard_action("lock", item.key)
        self.assertGreater(window._overflow, 0)
        menu = QtWidgets.QMenu(window)
        window._add_clip_overflow(menu)
        covered = menu.actions()[0].menu()
        self.assertTrue(covered.actions())
        self.assertNotIn(item.value, [action.text() for action in covered.actions()])
        window._dashboard_move(window.anchor)
        QtTest.QTest.qWait(270)
        self.assertTrue(window._dashboard_open)
        self.assertTrue(window._dashboard.isVisible())
        self.assertEqual(set(window._dashboard.rows), {item.key})
        self.assertTrue(window._dashboard_contains(window._dashboard_rect.center()))
        delete = window._dashboard.rows[item.key][0]
        copy = window._dashboard.rows[item.key][1]
        self.assertLess(delete.geometry().left(), copy.geometry().left())
        delete.click()
        self.assertEqual(delete.text(), "确定")
        self.assertEqual(len(self.plugin.clipboard_items()), 24)
        delete.click()
        self.assertEqual(len(self.plugin.clipboard_items()), 23)
        self.assertNotIn(item.key, window._dashboard.rows)
        self.assertIn("锁定小球后", window._dashboard.detail.text())
        another = self.plugin.clipboard_items()[0]
        self.plugin.clipboard_action("lock", another.key)
        self.assertEqual(set(window._dashboard.rows), {another.key})
        window._dashboard.rows[another.key][2].click()
        self.assertFalse(window._dashboard.rows)
        self.assertTrue(any(clip.key == another.key and not clip.locked for clip in self.plugin.clipboard_items()))
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(self.source))).isAccepted())
        self.assertFalse(window._dashboard_open)

    @unittest.skipUnless(os.name == "nt", "DPAPI needs Windows")
    def test_save_only_locked_records_and_remove_them_across_restart(self):
        self.plugin.set_visible(True)
        self._clipboard_text("remember this")
        item = self.plugin.clipboard_items()[0]
        file = self.context.storage.file(CLIP_FILE)
        self.assertFalse(file.exists())
        self.plugin.clipboard_action("lock", item.key)
        encrypted = file.read_bytes()
        self.assertNotIn(item.value.encode(), encrypted)
        self._clipboard_text("discard this after restart")
        self.assertEqual(len(self.plugin.clipboard_items()), 2)
        self.assertFalse(self.plugin.clips.save_timer.isActive())
        self.assertEqual(file.read_bytes(), encrypted)
        self._restart()
        self.assertEqual([value.value for value in self.plugin.clipboard_items()], [item.value])
        self.plugin.window._open_dashboard()
        button = self.plugin.window._dashboard.rows[item.key][0]
        button.click()
        button.click()
        self.assertFalse(file.exists())
        self._restart()
        self.assertFalse(self.plugin.clipboard_items())

    @unittest.skipUnless(os.name == "nt", "DPAPI needs Windows")
    def test_legacy_opt_in_restores_unlocked_and_disabling_preserves_pins(self):
        self.config[CONFIG_KEY] = {"clipboard_persist": True}
        self.plugin.apply_settings(self.config)
        self.plugin.set_visible(True)
        self._clipboard_text("保存到加密记录")
        item = self.plugin.clipboard_items()[0]
        self.plugin.clipboard_action("lock", item.key)
        self._clipboard_text("仅在额外保留开启时恢复")
        self.plugin.clips.flush()
        file = self.context.storage.file(CLIP_FILE)
        data = file.read_bytes()
        self.assertNotIn(item.value.encode(), data)
        self._restart()
        self.assertEqual({(item.value, item.locked) for item in self.plugin.clipboard_items()},
                         {("保存到加密记录", True), ("仅在额外保留开启时恢复", False)})
        self.config[CONFIG_KEY]["clipboard_persist_unlocked"] = False
        self.plugin.apply_settings(self.config)
        self.plugin.set_visible(False)
        self._clipboard_text("hidden does not capture")
        self.assertEqual(len(self.plugin.clipboard_items()), 2)
        self._restart()
        self.assertEqual([(item.value, item.locked) for item in self.plugin.clipboard_items()], [("保存到加密记录", True)])
        self.plugin.clipboard_action("lock", item.key)
        self.assertFalse(file.exists())
        self._restart()
        self.assertFalse(self.plugin.clipboard_items())
        self.assertFalse(file.exists())

    def test_manual_show_drag_and_hide_survive_plugin_restarts(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        before = QtCore.QPoint(window.anchor)
        end = before - QtCore.QPoint(70, 55)
        mouse = QtCore.Qt.MouseButton
        keys = QtCore.Qt.KeyboardModifier.NoModifier
        start_local = QtCore.QPointF(before - window.pos())
        press = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseButtonPress, start_local, QtCore.QPointF(before),
                                  mouse.LeftButton, mouse.LeftButton, keys)
        self.app.sendEvent(window, press)
        move = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseMove, QtCore.QPointF(end - window.pos()), QtCore.QPointF(end),
                                 mouse.NoButton, mouse.LeftButton, keys)
        self.app.sendEvent(window, move)
        state = self.context.storage.file(STATE_FILE)
        self.assertEqual(state.read_json(), {"visible": True})
        release = QtGui.QMouseEvent(QtCore.QEvent.Type.MouseButtonRelease, QtCore.QPointF(end - window.pos()),
                                    QtCore.QPointF(end), mouse.LeftButton, mouse.NoButton, keys)
        self.app.sendEvent(window, release)
        self.assertEqual(state.read_json(), {"visible": True, "anchor": [end.x(), end.y()]})
        self._restart()
        self.assertTrue(self.plugin.window.isVisible())
        self.assertEqual(self.plugin.window.anchor, end)
        self.plugin.set_visible(False)
        self._restart()
        self.assertIsNone(self.plugin.window)
        self.plugin.set_visible(True)
        self.assertEqual(self.plugin.window.anchor, end)

    def test_missing_display_restores_to_available_screen_without_overwriting_old_anchor(self):
        state = self.context.storage.file(STATE_FILE)
        state.write_json({"visible": True, "anchor": [-900000, -900000]})
        self._restart()
        window = self.plugin.window
        self.assertTrue(QtGui.QGuiApplication.primaryScreen().availableGeometry().contains(window.geometry()))
        self.assertEqual(state.read_json()["anchor"], [-900000, -900000])

    def test_global_hotkey_reveals_a_hidden_ball_and_raises_it_when_already_visible(self):
        screen = QtGui.QGuiApplication.primaryScreen()
        hotkey = self.plugin.hotkey_manager
        self.assertTrue(hotkey.is_registered)
        self.assertEqual(hotkey.hotkey_id, QUICK_WORKBENCH_HOTKEY_ID)
        self.assertEqual(hotkey.sequence, DEFAULT_QUICK_WORKBENCH_HOTKEY)
        self.assertIsNone(self.plugin.window)
        with patch.object(QtGui.QCursor, "pos", return_value=screen.geometry().center()):
            hotkey.activated.emit()
            window = self.plugin.window
            self.assertTrue(window.isVisible())
            self.assertTrue(window.windowFlags() & QtCore.Qt.WindowType.WindowStaysOnTopHint)
            self.assertTrue(window.testAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating))
            self.assertEqual(window._locate_pulse.state(), QtCore.QAbstractAnimation.State.Running)
            original = QtCore.QPoint(window.anchor)
            with patch.object(window, "raise_") as raised:
                hotkey.activated.emit()
            raised.assert_called_once()
            self.assertEqual(window.anchor, original)
            window.grab()
            self.assertIn("locate_ball", {call.args[0].command_id for call in self.context.register_command.call_args_list})
        self.plugin.set_visible(False)
        self.assertEqual(window._locate_pulse.state(), QtCore.QAbstractAnimation.State.Stopped)
        self.plugin.stop()
        self.assertFalse(hotkey.is_registered)
        hotkey.activated.emit()
        self.assertIsNone(self.plugin.window)

    def test_global_hotkey_recovers_on_cursor_screen_without_moving_during_drag(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        original = QtCore.QPoint(window.anchor)
        self.plugin.remember_anchor(original)
        other_area = QtCore.QRect(-1400, 0, 1400, 1000)
        other = SimpleNamespace(availableGeometry=lambda: other_area)
        original_screen = QtGui.QGuiApplication.primaryScreen()
        to_screen = lambda point: other if other_area.contains(point) else original_screen
        with patch.object(QtGui.QCursor, "pos", return_value=other_area.center()), \
             patch.object(QtGui.QGuiApplication, "screenAt", side_effect=to_screen), \
             patch.object(window, "_relayout"):
            window.dragging = True
            self.plugin.locate_ball()
            self.assertEqual(window.anchor, original)
            window.dragging = False
            self.plugin.locate_ball()
            self.assertTrue(other_area.contains(window.anchor))
        self.assertEqual(self.context.storage.file(STATE_FILE).read_json()["anchor"], [original.x(), original.y()])

    def test_custom_hotkey_is_saved_and_occupied_replacement_keeps_previous_key(self):
        settings = QuickWorkbenchSettings()
        label, editor, page = settings.hotkey_fields()[0]
        self.assertEqual(label, "找回悬浮球")
        self.assertEqual(page, settings.widget)
        editor.setKeySequence(QtGui.QKeySequence("Ctrl+Shift+F10"))
        settings.validate()
        settings.update_config(self.config)
        self.assertTrue(self.plugin.apply_settings(self.config))
        self.assertEqual(self.plugin.hotkey_manager.sequence, "Ctrl+Shift+F10")
        self.config[CONFIG_KEY][HOTKEY_KEY] = "Ctrl+Alt+I"
        with patch.object(self.plugin.hotkey_manager, "_register_native", side_effect=[(False, "占用"), (True, "")]):
            self.assertFalse(self.plugin.apply_settings(self.config))
        self.plugin.update_config(self.config)
        self.assertEqual(self.plugin.hotkey_manager.sequence, "Ctrl+Shift+F10")
        self.assertEqual(self.config[CONFIG_KEY][HOTKEY_KEY], "Ctrl+Shift+F10")
        self.assertIn("仍可从工具菜单找回", self.context.log.call_args.args[0])
        settings.widget.close()

    def test_forced_hide_and_legacy_startup_do_not_overwrite_actual_visibility(self):
        self.config[CONFIG_KEY] = {"show_at_start": True}
        self._restart()
        self.assertTrue(self.plugin.window.isVisible())
        self.plugin.set_visible(False)
        self._restart()
        self.assertIsNone(self.plugin.window)
        self.config[CONFIG_KEY]["startup_mode"] = "show"
        self._restart()
        self.assertTrue(self.plugin.window.isVisible())
        self.config[CONFIG_KEY]["startup_mode"] = "hide"
        self._restart()
        self.assertIsNone(self.plugin.window)
        self.assertFalse(self.context.storage.file(STATE_FILE).read_json()["visible"])

    def test_face_action_drop_and_size_change_wait_for_the_current_drag(self):
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertEqual(window.orbit.ball.width(), DEFAULT_BALL_SIZE)
        self._begin(QtCore.QUrl.fromLocalFile(str(self.source)))
        geometry = window.geometry()
        self.plugin.apply_settings({CONFIG_KEY: {"ball_size": 500}})
        self.assertEqual(window.geometry(), geometry)
        self.assertEqual(window.orbit.ball.width(), DEFAULT_BALL_SIZE)
        self._send(QtGui.QDragMoveEvent, window.orbit.actions["face_split"].center())
        self.assertEqual(window.active_action, "face_split")
        with patch("app_plugins.builtin.quick_workbench.images._face_position", return_value=(1/3, .4)):
            self.assertTrue(self._send(QtGui.QDropEvent, window.orbit.choices["face_split"][0].center()).isAccepted())
            self._settle()
        self.assertEqual(window.orbit.ball.width(), MAX_BALL_SIZE)
        output = self.source.with_name("image_人脸左.png")
        with Image.open(output) as segment:
            self.assertEqual(segment.size, (2, 3))

    def test_layout_expands_toward_the_available_side_and_stays_on_screen(self):
        area = QtCore.QRect(-1000, -140, 750, 470)
        operations = [("image_split", (0, 1)), ("video", ())]
        for xy, direction in (((-952, -92), 1), ((-299, 281), -1)):
            with self.subTest(xy=xy):
                point = QtCore.QPoint(*xy)
                orbit = layout_orbit(point, area, operations)
                self.assertEqual(orbit.direction, direction)
                self.assertEqual(orbit.ball.center().toPoint(), point)
                self.assertTrue(area.contains(orbit.bounds))
                for rect in orbit.choices["image_split"]:
                    self.assertFalse(rect.intersects(orbit.actions["image_split"]))

    def test_dedupe_drop_only_appears_for_multiple_files_and_deletes_duplicates_in_order(self):
        self.plugin.settings["dedupe_permanent_delete"] = True
        first = self.source.with_name("01_first.bin")
        dup_a = self.source.with_name("02_dup_a.bin")
        unique = self.source.with_name("03_unique.bin")
        dup_b = self.source.with_name("04_dup_b.bin")
        first.write_bytes(b"same-payload-123456")
        dup_a.write_bytes(b"same-payload-123456")
        unique.write_bytes(b"different-payload")
        dup_b.write_bytes(b"same-payload-123456")
        self.plugin.set_visible(True)
        window = self.plugin.window
        self.assertTrue(self._begin(QtCore.QUrl.fromLocalFile(str(first))).isAccepted())
        self.assertNotIn("dedupe_files", window.visible_actions)
        window._end_drag()
        self.assertTrue(self._begin(
            QtCore.QUrl.fromLocalFile(str(first)),
            QtCore.QUrl.fromLocalFile(str(dup_a)),
            QtCore.QUrl.fromLocalFile(str(unique)),
            QtCore.QUrl.fromLocalFile(str(dup_b)),
        ).isAccepted())
        self.assertIn("dedupe_files", window.visible_actions)
        self.assertFalse(window.orbit.choices["dedupe_files"])
        chip = window.orbit.actions["dedupe_files"].center()
        self.assertTrue(self._send(QtGui.QDragMoveEvent, chip).isAccepted())
        self.assertTrue(dup_a.exists() and dup_b.exists())
        event = self._send(QtGui.QDropEvent, chip)
        self.assertTrue(event.isAccepted())
        self._settle()
        self.assertTrue(first.exists())
        self.assertTrue(unique.exists())
        self.assertFalse(dup_a.exists())
        self.assertFalse(dup_b.exists())
        self.assertEqual(window._brief, "已永久删除 2 个重复")
        self.assertEqual(window.paths, [str(first), str(unique)])

    def test_dedupe_reports_recycle_bin_failure_without_claiming_no_duplicates(self):
        from model.BackgroundTasks import BackgroundTaskResultError
        first = self.source.with_name("rb_01.bin")
        dup_a = self.source.with_name("rb_02.bin")
        dup_b = self.source.with_name("rb_03.bin")
        for f in (first, dup_a, dup_b):
            f.write_bytes(b"identical-recycle-payload")
        ctx = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        with patch("app_plugins.builtin.quick_workbench.file_dedupe._delete_duplicate", side_effect=OSError("回收站不可用")):
            with self.assertRaises(BackgroundTaskResultError) as err:
                run_file_dedupe({"files": [str(first), str(dup_a), str(dup_b)], "permanent_delete": False}, ctx)
        self.assertIn("发现 2 个重复文件，移入回收站失败，原件已保留", str(err.exception))
        self.assertTrue(first.exists() and dup_a.exists() and dup_b.exists())

    def test_dedupe_checks_size_and_head_tail_hash_for_large_files(self):
        head = b"H" * EDGE_BYTES
        tail = b"T" * EDGE_BYTES
        middle_a = b"A" * 1024
        middle_b = b"B" * 1024
        base = self.source.with_name("large_base.dat")
        exact_dup = self.source.with_name("large_exact_dup.dat")
        same_edges = self.source.with_name("large_same_edges.dat")
        diff_tail = self.source.with_name("large_diff_tail.dat")
        diff_head = self.source.with_name("large_diff_head.dat")
        base.write_bytes(head + middle_a + tail)
        exact_dup.write_bytes(head + middle_a + tail)
        same_edges.write_bytes(head + middle_b + tail)
        diff_tail.write_bytes(head + middle_a + (b"T" * (EDGE_BYTES - 1) + b"X"))
        diff_head.write_bytes((b"X" + b"H" * (EDGE_BYTES - 1)) + middle_a + tail)
        ctx = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        result = run_file_dedupe(
            {"files": [str(base), str(exact_dup), str(same_edges), str(diff_tail), str(diff_head)], "permanent_delete": True},
            ctx,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["deleted"], [str(exact_dup)])
        self.assertTrue(base.exists())
        self.assertFalse(exact_dup.exists())
        self.assertTrue(same_edges.exists())
        self.assertTrue(diff_tail.exists())
        self.assertTrue(diff_head.exists())

    def test_dedupe_ignores_same_path_twice_and_reports_no_duplicates(self):
        first = self.source.with_name("only_one.dat")
        second = self.source.with_name("other_one.dat")
        first.write_bytes(b"alpha")
        second.write_bytes(b"beta!")
        ctx = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        same_result = run_file_dedupe({"files": [str(first), str(first).upper()]}, ctx)
        self.assertTrue(first.exists())
        self.assertEqual(same_result["completed"], 0)
        diff_result = run_file_dedupe({"files": [str(first), str(second)]}, ctx)
        self.assertTrue(first.exists() and second.exists())
        self.assertEqual(diff_result["completed"], 0)
        self.assertEqual(diff_result["brief"], "无重复文件")

    def test_otpauth_totp_text_is_excluded_from_clipboard_satellites(self):
        self.assertIsNone(make_clip("text", "otpauth://totp/Demo:alice?secret=JBSWY3DPEHPK3PXP"))
        self.assertIsNotNone(make_clip("text", "https://example.com/normal"))

    def test_quick_workbench_registers_three_separate_settings_subpages(self):
        pages = [call.args[0] for call in self.context.register_settings_page.call_args_list]
        self.assertEqual([(p.page_id, p.title) for p in pages], [
            ("settings", "常规与悬浮球"),
            ("qr", "二维码生成"),
            ("totp", "临时 TOTP 验证码"),
            ("mouse_gestures", "鼠标手势"),
        ])

    def test_qr_and_totp_settings_pages_merge_cleanly_without_overwriting_each_other(self):
        general = QuickWorkbenchSettings()
        qr_page = QuickWorkbenchQRSettings()
        totp_page = QuickWorkbenchTotpSettings()
        self.addCleanup(general.widget.close)
        self.addCleanup(qr_page.widget.close)
        self.addCleanup(totp_page.widget.close)
        initial = {
            CONFIG_KEY: {
                "ball_size": 88,
                "qr": {"ecc": "H", "mode": "byte", "version": 4, "scale": 12, "border": 2, "foreground": "#112233", "background": "#FFFFFF"},
                "totp": {"algorithm": "SHA256", "digits": 8, "period": 60},
            }
        }
        general.load_config(initial)
        qr_page.load_config(initial)
        totp_page.load_config(initial)
        self.assertEqual(qr_page.qr_ecc.currentData(), "H")
        self.assertEqual(qr_page.qr_scale.value(), 12)
        self.assertEqual(qr_page.qr_border.value(), 2)
        self.assertEqual(totp_page.totp_algorithm.currentData(), "SHA256")
        self.assertEqual(totp_page.totp_digits.currentData(), 8)
        self.assertEqual(totp_page.totp_period.value(), 60)
        qr_page.validate()
        qr_page.qr_foreground.setText("#FFFFFF")
        with self.assertRaises(ValueError):
            qr_page.validate()
        qr_page.qr_foreground.setText("#112233")
        out = {}
        qr_page.update_config(out)
        totp_page.update_config(out)
        general.update_config(out)
        self.assertEqual(out[CONFIG_KEY]["ball_size"], 88)
        self.assertEqual(out[CONFIG_KEY]["qr"]["ecc"], "H")
        self.assertEqual(out[CONFIG_KEY]["qr"]["foreground"], "#112233")
        self.assertEqual(out[CONFIG_KEY]["totp"], {"algorithm": "SHA256", "digits": 8, "period": 60})

    def test_qr_and_totp_dialogs_use_unified_workbench_theme(self):
        qr_dialog = self.plugin.open_qr_panel(tab=1)
        totp_dialog = self.plugin.open_totp_dialog()
        self.addCleanup(qr_dialog.close)
        self.addCleanup(totp_dialog.close)
        self.assertEqual(qr_dialog.objectName(), "quickWorkbenchDialog")
        self.assertEqual(totp_dialog.objectName(), "quickWorkbenchDialog")
        self.assertIn("#111D30", qr_dialog.styleSheet())
        self.assertIn("#69F7D7", totp_dialog.styleSheet())
        self.assertEqual(qr_dialog.tabs.tabText(1), "生成二维码")

    def test_totp_popover_generates_code_and_hiding_ball_clears_secret(self):
        self.plugin.set_visible(True)
        self.plugin.show_totp_popover(secret_text="JBSWY3DPEHPK3PXP", auto_paste=False)
        pop = self.plugin._totp_popover
        self.assertIsNotNone(pop)
        self.assertTrue(pop.isVisible())
        self.assertIsNotNone(pop.session.settings)
        self.assertTrue(pop.code_btn.isEnabled())
        self.assertTrue(any(ch.isdigit() for ch in pop.code_btn.text()))
        self.plugin.set_visible(False)
        self.assertFalse(pop.isVisible())
        self.assertIsNone(pop.session.settings)
