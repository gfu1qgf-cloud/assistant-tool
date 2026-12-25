"""Local $P point-cloud multi-stroke text gesture recognizer and default templates.

Zero external dependencies, zero network access, sub-millisecond matching.
"""
import math
from .gesture_config import VALID_ACTION_IDS

CLOUD_POINTS = 32

TRIGGER_MODIFIER_CHOICES = (
    ("Ctrl + 右键（续笔直接右键）", "ctrl"),
    ("Alt + 右键（续笔直接右键）", "alt"),
    ("Shift + 右键（续笔直接右键）", "shift"),
)
VALID_TRIGGER_MODIFIERS = frozenset(code for _label, code in TRIGGER_MODIFIER_CHOICES)


def _polyline_length(pts):
    total = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        total += math.hypot(x2 - x1, y2 - y1)
    return total


def _resample_stroke(pts, count):
    if not pts:
        return []
    if count <= 1 or len(pts) == 1:
        return [(float(pts[0][0]), float(pts[0][1]))]
    length = _polyline_length(pts)
    if length <= 1e-6:
        return [(float(pts[0][0]), float(pts[0][1]))] * count
    step = length / (count - 1)
    out = [(float(pts[0][0]), float(pts[0][1]))]
    work = [(float(x), float(y)) for x, y in pts]
    accum = 0.0
    i = 1
    while i < len(work):
        x1, y1 = work[i - 1]
        x2, y2 = work[i]
        d = math.hypot(x2 - x1, y2 - y1)
        if accum + d >= step and d > 1e-6:
            t = (step - accum) / d
            nx = x1 + t * (x2 - x1)
            ny = y1 + t * (y2 - y1)
            out.append((nx, ny))
            work.insert(i, (nx, ny))
            accum = 0.0
            i += 1
            if len(out) >= count:
                break
        else:
            accum += d
            i += 1
    while len(out) < count:
        out.append(work[-1])
    return out[:count]


def normalize_strokes_to_cloud(strokes, n_points=CLOUD_POINTS):
    """Convert multi-stroke raw coordinates into a normalized (x, y, stroke_id) point cloud."""
    clean = [s for s in (strokes or ()) if len(s) >= 2]
    if not clean:
        return []
    lengths = [max(_polyline_length(s), 1.0) for s in clean]
    total_len = sum(lengths)
    # Allocate points proportionally across strokes (min 2 points per stroke)
    counts = [max(2, int(round(n_points * (ln / total_len)))) for ln in lengths]
    while sum(counts) > n_points:
        idx = max(range(len(counts)), key=lambda i: counts[i])
        if counts[idx] <= 2:
            break
        counts[idx] -= 1
    while sum(counts) < n_points:
        idx = max(range(len(counts)), key=lambda i: lengths[i])
        counts[idx] += 1

    cloud = []
    for s_idx, (stroke, cnt) in enumerate(zip(clean, counts)):
        for x, y in _resample_stroke(stroke, cnt):
            cloud.append((x, y, s_idx))

    if not cloud:
        return []
    xs = [p[0] for p in cloud]
    ys = [p[1] for p in cloud]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    scale = max(max_x - min_x, max_y - min_y, 1.0)
    cx = sum(xs) / len(xs)
    cy = sum(ys) / len(ys)
    return [((x - cx) / scale, (y - cy) / scale, sid) for x, y, sid in cloud]


def normalize_strokes_for_storage(strokes):
    """Compactly normalize raw strokes into [0..1] space for lightweight config storage."""
    clean = [s for s in (strokes or ()) if len(s) >= 2]
    if not clean:
        return []
    xs = [float(p[0]) for s in clean for p in s]
    ys = [float(p[1]) for s in clean for p in s]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    scale = max(max_x - min_x, max_y - min_y, 1.0)
    out = []
    for s in clean:
        sampled = _resample_stroke(s, min(16, max(4, len(s))))
        out.append([[round((x - min_x) / scale, 4), round((y - min_y) / scale, 4)] for x, y in sampled])
    return out


def _greedy_cloud_distance(pts1, pts2, start_index):
    n = len(pts1)
    matched = [False] * n
    total = 0.0
    i = start_index
    step = 0
    while step < n:
        x1, y1, _s1 = pts1[i]
        best_d = 1e9
        best_j = -1
        for j in range(n):
            if matched[j]:
                continue
            x2, y2, _s2 = pts2[j]
            d = math.hypot(x1 - x2, y1 - y2)
            if d < best_d:
                best_d = d
                best_j = j
        if best_j >= 0:
            matched[best_j] = True
            weight = 1.0 - (step / n)
            total += weight * best_d
        i = (i + 1) % n
        step += 1
    return total


def cloud_similarity(cloud1, cloud2, stroke_count_diff=0):
    """Return a similarity score in [0.0, 1.0] between two normalized point clouds."""
    n = min(len(cloud1), len(cloud2))
    if n < 4:
        return 0.0
    c1 = cloud1[:n]
    c2 = cloud2[:n]
    stride = max(1, int(math.sqrt(n)))
    best = 1e9
    for i in range(0, n, stride):
        d1 = _greedy_cloud_distance(c1, c2, i)
        d2 = _greedy_cloud_distance(c2, c1, i)
        best = min(best, d1, d2)
    # Normalize weighted distance (sum of weights ~= n / 2)
    avg_dist = best / max(1.0, n * 0.5)
    # Gentle penalty when stroke count differs significantly (e.g. 1-stroke vs 3-stroke)
    penalty = 0.04 * min(3, abs(stroke_count_diff))
    score = max(0.0, min(1.0, 1.0 - avg_dist * 1.45 - penalty))
    return score


def match_text_gesture(raw_strokes, templates):
    """Match drawn strokes against enabled templates.

    Returns a sorted list of (score, template_dict) descending.
    """
    drawn_strokes = [s for s in (raw_strokes or ()) if len(s) >= 2]
    if not drawn_strokes or not templates:
        return []
    query_cloud = normalize_strokes_to_cloud(drawn_strokes)
    if not query_cloud:
        return []
    q_count = len(drawn_strokes)
    results = []
    for tpl in templates:
        if not tpl.get("enabled", True):
            continue
        tpl_strokes = tpl.get("strokes") or ()
        tpl_cloud = normalize_strokes_to_cloud(tpl_strokes)
        if not tpl_cloud:
            continue
        score = cloud_similarity(query_cloud, tpl_cloud, stroke_count_diff=q_count - len(tpl_strokes))
        results.append((score, tpl))
    results.sort(key=lambda pair: pair[0], reverse=True)
    return results


# Built-in starter text gesture templates (normalized [0..1] multi-stroke geometry)
DEFAULT_TEXT_TEMPLATES = (
    {
        "name": "丁",
        "action": "window_toggle_topmost",
        "shortcut": "",
        "enabled": True,
        "strokes": [
            [[0.05, 0.12], [0.50, 0.12], [0.95, 0.12]],
            [[0.52, 0.14], [0.52, 0.56], [0.52, 0.94], [0.36, 0.80]],
        ],
    },
    {
        "name": "X",
        "action": "window_close",
        "shortcut": "",
        "enabled": True,
        "strokes": [
            [[0.12, 0.12], [0.50, 0.50], [0.88, 0.88]],
            [[0.88, 0.12], [0.50, 0.50], [0.12, 0.88]],
        ],
    },
    {
        "name": "O",
        "action": "window_maximize_restore",
        "shortcut": "",
        "enabled": True,
        "strokes": [
            [
                [0.50, 0.06], [0.81, 0.19], [0.94, 0.50], [0.81, 0.81],
                [0.50, 0.94], [0.19, 0.81], [0.06, 0.50], [0.19, 0.19], [0.50, 0.06],
            ],
        ],
    },
    {
        "name": "十",
        "action": "window_opacity_toggle",
        "shortcut": "",
        "enabled": True,
        "strokes": [
            [[0.08, 0.48], [0.50, 0.48], [0.92, 0.48]],
            [[0.50, 0.08], [0.50, 0.50], [0.50, 0.92]],
        ],
    },
)


def default_text_gesture_settings():
    return {
        "enabled": True,
        "trigger_modifier": "ctrl",
        "stroke_timeout_ms": 650,
        "templates": [
            {
                "name": row["name"],
                "action": row["action"],
                "shortcut": row["shortcut"],
                "enabled": row["enabled"],
                "strokes": [[list(pt) for pt in stroke] for stroke in row["strokes"]],
            }
            for row in DEFAULT_TEXT_TEMPLATES
        ],
    }


def normalize_text_gesture_settings(raw):
    defaults = default_text_gesture_settings()
    if not isinstance(raw, dict):
        return defaults
    enabled = bool(raw.get("enabled", defaults["enabled"]))
    trigger = str(raw.get("trigger_modifier") or defaults["trigger_modifier"]).strip().lower()
    if trigger not in VALID_TRIGGER_MODIFIERS:
        trigger = defaults["trigger_modifier"]
    try:
        timeout_ms = max(250, min(2000, int(raw.get("stroke_timeout_ms", defaults["stroke_timeout_ms"]))))
    except (TypeError, ValueError):
        timeout_ms = defaults["stroke_timeout_ms"]

    raw_tpls = raw.get("templates")
    if isinstance(raw_tpls, list):
        templates = []
        seen_names = set()
        for entry in raw_tpls:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()[:12]
            action = str(entry.get("action") or "").strip()
            strokes = entry.get("strokes")
            if not name or action not in VALID_ACTION_IDS or not isinstance(strokes, list):
                continue
            clean_strokes = []
            for stroke in strokes:
                if not isinstance(stroke, list) or len(stroke) < 2:
                    continue
                pts = []
                for pt in stroke:
                    if isinstance(pt, (list, tuple)) and len(pt) == 2:
                        try:
                            pts.append([float(pt[0]), float(pt[1])])
                        except (TypeError, ValueError):
                            continue
                if len(pts) >= 2:
                    clean_strokes.append(pts)
            if not clean_strokes or name in seen_names:
                continue
            seen_names.add(name)
            templates.append({
                "name": name,
                "action": action,
                "shortcut": str(entry.get("shortcut") or "").strip()[:64],
                "enabled": bool(entry.get("enabled", True)),
                "strokes": clean_strokes,
            })
    else:
        templates = defaults["templates"]

    return {
        "enabled": enabled,
        "trigger_modifier": trigger,
        "stroke_timeout_ms": timeout_ms,
        "templates": templates,
    }
