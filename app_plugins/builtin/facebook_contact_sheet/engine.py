"""Shot-change analysis and contact-sheet rendering for short/medium videos."""
from model.AppDataStorage import data_directory, data_file

from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
import math
import re
import statistics


ANALYSIS_VERSION = 3


class AnalysisCanceled(Exception):
    pass


@dataclass(frozen=True)
class Cut:
    seconds: float
    kind: str
    strength: float = 0.0
    transition: tuple[float, float] | None = None


def format_timestamp(seconds):
    tenths = max(0, int(round(seconds * 10)))
    whole, fraction = divmod(tenths, 10)
    return f"{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}.{fraction}"


def _descriptor(frame):
    import cv2
    import numpy as np

    small = cv2.resize(frame, (48, 27), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [8, 8], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=1.0, norm_type=cv2.NORM_L1)
    return small, hist, float(np.mean(hsv[:, :, 2])) / 255.0


def _difference(a, b):
    import cv2
    import numpy as np

    pixel = float(np.mean(cv2.absdiff(a[0], b[0]))) / 255.0
    color = float(cv2.compareHist(a[1], b[1], cv2.HISTCMP_BHATTACHARYYA))
    # Coarse histogram bins jump even during a smooth dissolve; keep the
    # spatial pixel difference dominant so a gradual blend is not a hard cut.
    return 0.85 * pixel + 0.15 * min(1.0, color)


def _coherent_pan(samples, left, right):
    """Reject a blend candidate if aligned consecutive images explain it as a pan."""
    import cv2

    shifts = []
    for at in {left + (right - left) * part // 4 for part in (1, 2, 3)}:
        a, b = samples[at][1][0], samples[at + 1][1][0]
        height, width = b.shape[:2]
        x, y = width // 8, height // 6
        central = b[y:height - y, x:width - x]
        _, _, (hit_x, hit_y), _ = cv2.minMaxLoc(cv2.matchTemplate(a, central, cv2.TM_SQDIFF))
        dx, dy = hit_x - x, hit_y - y
        if not (dx or dy):
            continue
        norm = 255.0 * central.size
        original = cv2.norm(a[y:height - y, x:width - x], central, cv2.NORM_L1) / norm
        aligned = cv2.norm(a[hit_y:hit_y + central.shape[0], hit_x:hit_x + central.shape[1]],
                           central, cv2.NORM_L1) / norm
        if original >= 0.018 and aligned <= min(0.025, original * 0.50):
            shifts.append((dx, dy))
    return any(ax * bx + ay * by >= 0.8 * math.hypot(ax, ay) * math.hypot(bx, by)
               for i, (ax, ay) in enumerate(shifts) for bx, by in shifts[i + 1:])


def _slow_dissolves(samples, existing, sensitivity, canceled):
    """Find local A→blend→B ramps missed by the adjacent-frame detector."""
    import cv2
    import numpy as np

    times = [sample[0] for sample in samples]
    if len(times) < 8:
        return []
    step = statistics.median(b - a for a, b in zip(times, times[1:]))
    if not math.isfinite(step) or not 0 < step <= 0.5:
        return []
    guard = max(2, round(0.4 / step))
    spans = sorted({max(4, round(span / step)) for span in (0.8, 1.2, 1.6, 2, 2.4, 2.8, 3.2, 3.6, 4.0)})
    # Reuse the existing downscaled images. Do not run the video decoder again.
    thumbnails = [sample[1][0][::2, ::2] for sample in samples]
    scale = 255.0 * thumbnails[0].size
    motion = [0.0]
    for index, (a, b) in enumerate(zip(thumbnails, thumbnails[1:])):
        if index % 64 == 0 and canceled and canceled():
            raise AnalysisCanceled("已取消镜头检测。")
        motion.append(cv2.norm(a, b, cv2.NORM_L1) / scale)
    summed = list(accumulate(motion))
    known = sorted(cut.seconds for cut in existing)
    candidates = []
    for left in range(guard, len(times) - guard - spans[0]):
        if left % 32 == 0 and canceled and canceled():
            raise AnalysisCanceled("已取消镜头检测。")
        before = (summed[left] - summed[left - guard]) / guard
        if before > 0.035:
            continue
        next_known = bisect_left(known, times[left])
        for length in spans:
            right = left + length
            if right + guard >= len(times) or (next_known < len(known) and known[next_known] <= times[right]):
                break
            inside = (summed[right] - summed[left]) / length
            after = (summed[right + guard] - summed[right]) / guard
            if inside < 0.005 or max(before, after) > min(0.035, inside * 0.62):
                continue
            endpoint_distance = cv2.norm(thumbnails[left], thumbnails[right], cv2.NORM_L1) / scale
            if endpoint_distance < 0.117 - 0.004 * (sensitivity - 1):
                continue
            origin = thumbnails[left].astype(np.float32)
            change = thumbnails[right].astype(np.float32) - origin
            # Discount frame-wide changes in exposure/tint. A new shot must
            # have some changed spatial structure, not only a color grade.
            centered = origin - origin.mean(axis=(0, 1))
            variation = change - change.mean(axis=(0, 1))
            scale_change = (centered * variation).sum(axis=(0, 1)) / np.maximum(
                (centered * centered).sum(axis=(0, 1)), 1.0)
            structure = float(np.abs(variation - centered * scale_change).mean()) / 255.0
            if structure < 0.052 - 0.0025 * (sensitivity - 1):
                continue
            energy = float(np.sum(change * change))
            if not energy:
                continue
            points = []
            residuals = []
            for fraction in (0.25, 0.5, 0.75):
                at = left + round(length * fraction)
                observed = thumbnails[at].astype(np.float32) - origin
                opacity = float(np.sum(observed * change)) / energy
                residual = observed - opacity * change
                residuals.append(math.sqrt(float(np.sum(residual * residual)) / energy))
                points.append((times[at], opacity))
            amounts = [value for _, value in points]
            # Translation/zoom shifts detail through the frame; it should not
            # look like a steady mix of fixed endpoints followed by a new shot.
            if not (0.025 < amounts[0] < amounts[1] < amounts[2] < 0.975
                    and amounts[2] - amounts[0] >= 0.28
                    and max(residuals) < 0.32 and statistics.mean(residuals) < 0.24):
                continue
            anchors = [(times[left], 0.0), *points, (times[right], 1.0)]
            for (t0, a0), (t1, a1) in zip(anchors, anchors[1:]):
                if a0 <= 0.5 <= a1:
                    midpoint = t0 + (t1 - t0) * (0.5 - a0) / (a1 - a0)
                    break
            score = endpoint_distance * (1 - statistics.mean(residuals)) - (before + after)
            candidates.append((score, left, right, midpoint))

    accepted = []
    occupied = bytearray(len(times))
    for score, left, right, midpoint in sorted(candidates, key=lambda c: (-c[0], c[2] - c[1])):
        if any(occupied[left:right + 1]):
            continue
        occupied[left:right + 1] = b"\x01" * (right - left + 1)
        if not _coherent_pan(samples, left, right):
            accepted.append(Cut(midpoint, "慢叠化/渐变", score, (times[left], times[right])))
    return accepted


def classify_cuts(samples, *, sensitivity=5, min_scene_seconds=0.8, canceled=None):
    """Find abrupt cuts and bounded changes against surrounding shot motion."""
    if len(samples) < 2:
        return []
    sensitivity = max(1, min(10, int(sensitivity)))
    hard_limit = 0.32 - 0.014 * (sensitivity - 1)
    soft_limit = 0.068 - 0.0035 * (sensitivity - 1)
    # A dissolve's blended endpoints are less different than a hard cut.
    # Do not derive its threshold from hard_limit: that discarded real shots
    # whose endpoint differences were 0.21 at the default sensitivity.
    transition_limit = 0.215 - 0.00625 * (sensitivity - 1)
    scores = [_difference(samples[i - 1][1], samples[i][1]) for i in range(1, len(samples))]
    candidates = []
    hard_indexes = set()
    for index, score in enumerate(scores):
        baseline = statistics.median(scores[max(0, index - 12):max(0, index - 2)] or [0.025])
        if score >= hard_limit and score >= max(0.08, baseline * 2.35):
            hard_indexes.add(index)
            candidates.append(Cut(samples[index + 1][0], "硬切", score))

    index = 0
    while index < len(scores):
        if index in hard_indexes:
            index += 1
            continue
        baseline = statistics.median(scores[max(0, index - 12):max(0, index - 2)] or [0.02])
        if scores[index] < max(soft_limit, baseline * 1.65):
            index += 1
            continue
        start = index
        while index < len(scores) and index not in hard_indexes and scores[index] >= soft_limit:
            index += 1
        end = index
        if not 1 <= end - start <= 10:
            continue
        run_mean = statistics.mean(scores[start:end])
        before = scores[max(0, start - 4):start]
        after = scores[end:min(len(scores), end + 4)]
        surrounding = statistics.mean((before or [0.0]) + (after or [0.0]))
        if surrounding > run_mean * 0.72:
            continue
        accumulated = _difference(samples[start][1], samples[end][1])
        if accumulated < max(transition_limit, surrounding * 2.6):
            continue
        if end - start >= 3 and _coherent_pan(samples, start, end):
            continue
        # A brief flash/subtitle must not become another shot if the picture
        # immediately returns to its pre-transition appearance.
        settled = min(len(samples) - 1, end + 2)
        if _difference(samples[start][1], samples[settled][1]) < accumulated * 0.7:
            continue
        # scores[start:end] spans samples[start] through samples[end], not
        # samples[end + 1]. The old +1 shifted every boundary into the next shot.
        midpoint = (samples[start][0] + samples[end][0]) / 2
        kind = "硬切" if end - start == 1 else "叠化/渐变"
        transition = (samples[start][0], samples[end][0]) if end - start > 1 else None
        candidates.append(Cut(midpoint, kind, accumulated, transition))

    # A fade through black may span longer than the short dissolve window.
    for index in range(1, len(samples) - 1):
        if samples[index - 1][1][2] < 0.07 and samples[index][1][2] >= 0.18:
            candidates.append(Cut(samples[index][0], "黑场切换", 0.5))

    # The added pass only uses intervals not already explained by existing cuts.
    existing_times = sorted(cut.seconds for cut in candidates)
    for cut in _slow_dissolves(samples, candidates, sensitivity, canceled):
        at = bisect_left(existing_times, cut.seconds)
        if not any(abs(t - cut.seconds) < min_scene_seconds
                   for t in existing_times[max(0, at - 1):at + 1]):
            candidates.append(cut)
    candidates.sort(key=lambda cut: cut.seconds)
    merged = []
    for cut in candidates:
        if cut.seconds < min_scene_seconds:
            continue
        if merged and cut.seconds - merged[-1].seconds < min_scene_seconds:
            if cut.strength > merged[-1].strength:
                merged[-1] = cut
        else:
            merged.append(cut)
    return merged


def detect_cuts(video_path, *, sensitivity=5, min_scene_seconds=0.8, progress=None, canceled=None):
    import cv2

    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise ValueError("无法解码视频；请确认视频格式可由 OpenCV 读取。")
    try:
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if not math.isfinite(fps) or fps <= 0 or frames <= 0:
            raise ValueError("无法读取视频帧率或时长。")
        duration = frames / fps
        stride = max(1, int(round(fps / 5)))
        samples = []
        frame_index = 0
        while capture.grab():
            if canceled and canceled():
                raise AnalysisCanceled("已取消镜头检测。")
            if frame_index % stride == 0:
                ok, frame = capture.retrieve()
                if ok:
                    samples.append((frame_index / fps, _descriptor(frame)))
            frame_index += 1
            if progress and frame_index % max(stride * 20, 1) == 0:
                progress(min(100, int(frame_index / max(frames, 1) * 100)))
        if not samples:
            raise ValueError("视频没有可读取的画面。")
        cuts = classify_cuts(
            samples, sensitivity=sensitivity, min_scene_seconds=min_scene_seconds, canceled=canceled
        )
        return duration, cuts
    finally:
        capture.release()


def add_overview_frames(cuts, duration, max_interval=15):
    """Give long single shots a few extra frames without mislabeling them as cuts."""
    if max_interval <= 0:
        return sorted(cuts, key=lambda cut: cut.seconds)
    additions = []
    for _, _, start, end in _shot_windows(cuts, duration):
        if end <= start:
            continue  # No stable part to place a periodic reference shot.
        segments = math.ceil((end - start) / max_interval)
        for number in range(1, segments):
            additions.append(Cut(start + (end - start) * number / segments, "定时补帧", 0.0))
    return sorted([*cuts, *additions], key=lambda cut: cut.seconds)


def _shot_windows(cuts, duration):
    by_time = {cut.seconds: cut for cut in cuts if 0 < cut.seconds < duration}
    boundaries = [0.0, *sorted(by_time), duration]
    for start, end in zip(boundaries, boundaries[1:]):
        enter = by_time.get(start)
        leave = by_time.get(end)
        stable_start = min(end, max(start, enter.transition[1])) if enter and enter.transition else start
        stable_end = max(start, min(end, leave.transition[0])) if leave and leave.transition else end
        yield start, end, stable_start, stable_end


def _shot_frame(capture, window, *, opening, canceled):
    start, end, stable_start, stable_end = window
    if stable_end - stable_start < 0.04:
        # Adjacent transitions can leave no clean frame to seek into.
        stable_start, stable_end = start, end
    return _representative_frame(capture, stable_start, stable_end, opening=opening, canceled=canceled)


def _font(size):
    from PIL import ImageFont

    for path in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _representative_frame(capture, start, end, *, opening=False, canceled=None):
    import cv2

    span = max(0.01, end - start)
    if opening:
        import numpy as np

        # The opening is a reference in its own right, not a sharpness contest.
        # Read sequentially so a short opening cannot be replaced by a later
        # frame. Only skip nearly uniform black decoder/fade-in frames.
        capture.set(cv2.CAP_PROP_POS_MSEC, start * 1000)
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 25)
        if not math.isfinite(fps) or fps <= 0:
            fps = 25
        for _ in range(max(1, math.ceil(min(span, 2.0) * fps))):
            if canceled and canceled():
                raise AnalysisCanceled("已取消生成分镜图。")
            ok, frame = capture.read()
            if not ok:
                break
            grey = cv2.cvtColor(cv2.resize(frame, (48, 27)), cv2.COLOR_BGR2GRAY)
            if float(grey.mean()) > 4 or float(np.percentile(grey, 99)) > 12:
                return frame
    best = None
    best_quality = -1.0
    for fraction in (0.35, 0.55, 0.72):
        if canceled and canceled():
            raise AnalysisCanceled("已取消生成分镜图。")
        timestamp = max(start, min(end - 0.02, start + span * fraction))
        capture.set(cv2.CAP_PROP_POS_MSEC, max(0.0, timestamp) * 1000)
        ok, frame = capture.read()
        if not ok:
            continue
        scale = min(1.0, 640 / max(frame.shape[0], frame.shape[1]))
        preview = cv2.resize(
            frame,
            (max(1, round(frame.shape[1] * scale)), max(1, round(frame.shape[0] * scale))),
            interpolation=cv2.INTER_AREA,
        )
        grey = cv2.cvtColor(preview, cv2.COLOR_BGR2GRAY)
        quality = float(cv2.Laplacian(grey, cv2.CV_64F).var())
        if float(grey.mean()) < 12:
            quality *= 0.1
        if quality > best_quality:
            best = frame
            best_quality = quality
    return best


def render_contact_sheets(video_path, duration, cuts, output_dir, *, title="视频", progress=None, canceled=None,
                          separate=False, filename_prefix=""):
    """Render all shots, splitting only when one image would become unwieldy."""
    import cv2
    from PIL import Image, ImageDraw, ImageOps

    output_dir = Path(output_dir)
    data_directory(output_dir).ensure(parents=True, exist_ok=True)
    if duration <= 0:
        raise ValueError("视频时长不足，无法生成分镜图。")
    windows = tuple(_shot_windows(cuts, duration))
    shot_count = len(windows)
    if shot_count < 1:
        raise ValueError("视频时长不足，无法生成分镜图。")
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise ValueError("无法重新读取视频画面。")
    prefix=re.sub(r'[^A-Za-z0-9_-]', '_', str(filename_prefix))[:40]
    prefix=(prefix+'_') if prefix else ''
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(title)).strip(" ._")[:58] or "视频"
    paths = []
    if separate:
        try:
            for index in range(shot_count):
                if canceled and canceled():raise AnalysisCanceled("已取消生成分镜图。")
                start = windows[index][0]
                frame=_shot_frame(capture, windows[index], opening=index==0, canceled=canceled)
                if frame is None:raise ValueError(f"第{index+1}个镜头无法读取画面，未标记生成完成。")
                timestamp=format_timestamp(start).replace(':','-')
                path=output_dir/f'{prefix}{stem}_分镜{index+1:03d}_{timestamp}.jpg'
                image=Image.fromarray(cv2.cvtColor(frame,cv2.COLOR_BGR2RGB))
                with data_file(path).atomic_writer(binary=True) as stream:
                    image.save(stream,'JPEG',quality=95,optimize=True)
                paths.append(path)
                if progress:progress(int((index+1)/shot_count*100))
        finally:capture.release()
        return paths
    portrait = capture.get(cv2.CAP_PROP_FRAME_HEIGHT) > capture.get(cv2.CAP_PROP_FRAME_WIDTH)
    columns, cell_width, cell_height = 4, 310, 465 if portrait else 255
    margin, label_height, per_page = 14, 36, 80 if portrait else 120
    font = _font(16)
    try:
        for page_start in range(0, shot_count, per_page):
            page_end = min(shot_count, page_start + per_page)
            rows = math.ceil((page_end - page_start) / columns)
            sheet = Image.new("RGB", (margin + columns * (cell_width + margin), margin + rows * (cell_height + margin)), "#161b22")
            draw = ImageDraw.Draw(sheet)
            for shot_index in range(page_start, page_end):
                if canceled and canceled():
                    raise AnalysisCanceled("已取消生成分镜图。")
                start, end = windows[shot_index][:2]
                frame = _shot_frame(capture, windows[shot_index], opening=shot_index == 0, canceled=canceled)
                col = (shot_index - page_start) % columns
                row = (shot_index - page_start) // columns
                x = margin + col * (cell_width + margin)
                y = margin + row * (cell_height + margin)
                draw.rectangle((x, y, x + cell_width, y + cell_height), fill="#242b34")
                if frame is not None:
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    image = Image.fromarray(rgb)
                    image = ImageOps.contain(image, (cell_width, cell_height - label_height), Image.Resampling.LANCZOS)
                    sheet.paste(image, (x + (cell_width - image.width) // 2, y + (cell_height - label_height - image.height) // 2))
                label = f"#{shot_index + 1:03d}  {format_timestamp(start)}–{format_timestamp(end)}"
                draw.text((x + 8, y + cell_height - label_height + 8), label, font=font, fill="#f5f7fa")
                if progress:
                    progress(int((shot_index + 1) / shot_count * 100))
            suffix = f"_{len(paths) + 1:02d}" if shot_count > per_page else ""
            path = output_dir / f"{prefix}{stem}_分镜速览{suffix}.jpg"
            with data_file(path).atomic_writer(binary=True) as stream:
                sheet.save(stream, "JPEG", quality=90, optimize=True)
            paths.append(path)
    finally:
        capture.release()
    return paths
