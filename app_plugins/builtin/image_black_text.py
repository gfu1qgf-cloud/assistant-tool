"""Fast, model-free proposal boxes for dark printed text; not OCR."""
from collections import defaultdict


def black_text_boxes(rgb, *, sensitive=False):
    """Return normalized (left, top, right, bottom) boxes in an RGB thumbnail."""
    import cv2
    import numpy as np

    height, width = rgb.shape[:2]
    if min(height, width) < 20:
        return []
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    red, green, blue = cv2.split(rgb)
    chroma = cv2.subtract(cv2.max(cv2.max(red, green), blue), cv2.min(cv2.min(red, green), blue))
    mask = ((gray <= (100 if sensitive else 78)) & (chroma <= (52 if sensitive else 38))).astype(np.uint8)
    if cv2.countNonZero(mask) < 20:
        return []
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8, ltype=cv2.CV_32S)
    del labels
    value = cv2.integral(gray)
    valid = stats[1:]
    x, y, w, h, area = valid.T
    valid = valid[(w >= 2) & (h >= (5 if sensitive else 7)) & (h <= max(42, min(height * .37, 210)))
                  & (area >= 9) & (w <= h * (2.6 if sensitive else 1.95)) & (w >= h * .09)
                  & (area >= (w * h) * .09) & ((area <= (w * h) * .92) | (w <= h * .28))]
    if len(valid) < 2:
        return []

    def pixel_sum(x1, y1, x2, y2):
        return int(value[y2, x2]) - int(value[y1, x2]) - int(value[y2, x1]) + int(value[y1, x1])

    glyphs = []
    for xx, yy, ww, hh, _area in valid.tolist():
        pad = max(2, min(12, round(hh * .24)))
        lx, ty = max(0, xx-pad), max(0, yy-pad)
        rx, by = min(width, xx+ww+pad), min(height, yy+hh+pad)
        core = pixel_sum(xx, yy, xx+ww, yy+hh)
        ring_area = (rx-lx)*(by-ty) - ww*hh
        if ring_area and (pixel_sum(lx, ty, rx, by) - core) / ring_area >= (
                max(80 if sensitive else 95, core / (ww*hh) + (13 if sensitive else 21))):
            glyphs.append((xx, yy, ww, hh))
    if len(glyphs) < (2 if sensitive else 3):
        return []

    # Size bands (including an overlap) and two baseline offsets avoid
    # comparing every box with every other box on cluttered backgrounds.
    proposals = set()
    for low, high in ((5, 12), (9, 20), (15, 34), (25, 55), (42, 90), (70, 145), (114, 215)):
        buckets = defaultdict(list)
        step = max(4, round(low * .58))
        for box in glyphs:
            if low <= box[3] <= high:
                bottom = box[1] + box[3]
                buckets[(0, bottom // step)].append(box)
                buckets[(1, (bottom + step // 2) // step)].append(box)
        for line in buckets.values():
            if len(line) < 2:
                continue
            line.sort()
            start, right = 0, line[0][0] + line[0][2]
            for index in range(1, len(line) + 1):
                if index < len(line) and line[index][0] <= right + high * (1.10 if sensitive else .87):
                    right = max(right, line[index][0] + line[index][2])
                    continue
                part = line[start:index]
                minimum = 2 if sensitive else 3
                if len(part) >= minimum:
                    left, top = part[0][0], min(box[1] for box in part)
                    bottom = max(box[1] + box[3] for box in part)
                    text_height = bottom - top
                    occupied = sum(box[2] for box in part)
                    if right-left >= text_height * (1.05 if sensitive else 1.32) and occupied >= (right-left) * .41:
                        proposals.add((left, top, right, bottom))
                if index < len(line):
                    start, right = index, line[index][0] + line[index][2]

    def bounds(box):
        l, t, r, b = box
        return (r-l)*(b-t)

    boxes = []
    for box in sorted(proposals, key=lambda b: (-bounds(b), b)):
        l, t, r, b = box
        if any(max(0, min(r, rr)-max(l, ll)) * max(0, min(b, bb)-max(t, tt)) >= .60*bounds(box)
               for ll, tt, rr, bb in boxes):
            continue
        boxes.append(box)
        if len(boxes) == 25:
            break
    return [(l/width, t/height, r/width, b/height) for l, t, r, b in sorted(boxes, key=lambda x: (x[1], x[0]))]
