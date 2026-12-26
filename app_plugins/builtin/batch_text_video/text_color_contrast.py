"""Choose a readable shade of an outline without changing the glyph fill."""
from functools import lru_cache

from qt_compat import QtGui

SETTING = 'outline_auto_contrast'
THRESHOLD = 'outline_dark_threshold'
DEFAULT_THRESHOLD = 27
MAX_THRESHOLD = 60
RUNTIME = '_outline_contrast_active'
MIN_CONTRAST = 3.0
RANDOM_FIELDS = {'color', 'outline_color', 'caption_group_palette',
                 'caption_effects/color_text', 'caption_effects/color_high',
                 'caption_effects/keyword_color'}


def enabled(layer):
    if layer.get(SETTING) is not None:
        return layer[SETTING]
    rules = layer.get('color_rules', {})
    return (layer.get(RUNTIME, False) or layer.get('color_mode') == 'family'
            or any(field in RANDOM_FIELDS for field in rules)
            or any(layer.get(prefix + '_gradient', 'none') != 'none' and prefix + '_gradient_end' in rules
                   for prefix in ('color', 'outline')))


@lru_cache(maxsize=4096)
def luminance(value):
    color = QtGui.QColor(value)
    channels = (color.redF(), color.greenF(), color.blueF())
    red, green, blue = map(linear_channel, channels)
    return .2126 * red + .7152 * green + .0722 * blue


def contrast(first, second):
    dark, light = sorted((luminance(first), luminance(second)))
    return (light + .05) / (dark + .05)


def linear_channel(channel):
    return channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4


@lru_cache(maxsize=4096)
def adjusted_outline(fills, original, threshold=DEFAULT_THRESHOLD):
    floor = max(.001, linear_channel(threshold / 100))

    def score(stroke):
        return min(contrast(fill, stroke) for fill in fills)

    def usable(stroke):
        return luminance(stroke) >= floor and score(stroke) >= MIN_CONTRAST

    if usable(original):
        return original
    source = QtGui.QColor(original)
    hue, saturation, value, alpha = source.getHsvF()
    rgb = source.red(), source.green(), source.blue()
    same_hue = []
    for step in range(1, 41):
        for endpoint in (0, 255):
            sample = QtGui.QColor(*(round(c + (endpoint - c) * step / 40) for c in rgb))
            same_hue.append(sample.name())
    nearest = next((stroke for stroke in same_hue if usable(stroke)), None)

    # A safe, reasonably saturated shade retains the selected outline hue.
    # Prefer a hue change if that shade is deep or becomes nearly grey.
    if nearest and luminance(nearest) >= floor + .025 and (
            saturation < .12 and luminance(original) >= floor
            or QtGui.QColor(nearest).hsvSaturationF() >= .30):
        replacement = nearest
    else:
        if hue < 0 or saturation < .12:
            fill_hue = QtGui.QColor(fills[0]).hsvHueF()
            hue = fill_hue if fill_hue >= 0 else .59
        shifted = []
        for degrees in (24, -24, 48, -48, 72, -72, 96, -96, 120, -120, 144, -144, 180):
            rotated = (hue + degrees / 360) % 1
            for brightness in (max(.56, value), .65, .78, .90, 1.):
                for chroma in (max(.55, saturation), .50, .36):
                    shifted.append(QtGui.QColor.fromHsvF(rotated, chroma, brightness).name())
        replacement = next((stroke for stroke in shifted if usable(stroke)), None)
        if replacement is None:
            # Some gradients span both sides of every possible outline.
            # In that case use the best minimum contrast of the available
            # shades and still keep the outline out of the near-black range.
            replacement = nearest or max(
                (stroke for stroke in (*same_hue, *shifted) if luminance(stroke) >= floor),
                key=score)
    if alpha < 1:
        color = QtGui.QColor(replacement)
        color.setAlpha(source.alpha())
        return color.name(QtGui.QColor.NameFormat.HexArgb)
    return replacement


def stroke_for(layer, fill):
    original = layer.get('outline_color', '#000000')
    if not layer.get('outline_width', 0) or not layer.get('outline_opacity', 100) or not enabled(layer):
        return original
    fills = fill if isinstance(fill, list) else fill.split(',')
    return adjusted_outline(tuple(sorted({color.strip() for color in fills})), original,
                            layer.get(THRESHOLD, DEFAULT_THRESHOLD))
