"""Rectangular wipe geometry shared by Qt and the native ASS writer."""


def clip_at(primitive, time, width, height, *, include_end=False):
    fixed = primitive.get('screen_clip')
    sweep = primitive.get('wipe')
    if not sweep or (not include_end and time >= sweep[3]):
        return fixed
    left, right, start, end, reverse = sweep
    progress = min(1., max(0., (time-start)/(end-start)))
    lower = right-(right-left)*progress if reverse else 0.
    upper = float(width) if reverse else left+(right-left)*progress
    return intersect(fixed, (lower, 0., upper, float(height)))


def intersect(first, second):
    if first is None:
        return second
    if second is None:
        return first
    x, y = max(first[0], second[0]), max(first[1], second[1])
    return x, y, max(x, min(first[2], second[2])), max(y, min(first[3], second[3]))
