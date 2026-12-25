"""Grow a rounded background as text scrolls through its box."""
from bisect import bisect_right
from fractions import Fraction
import math

import numpy as np
from qt_compat import QtCore, QtGui


class GrowingBackground:
    def __init__(self, layer, rows, width, height, scale):
        self.rows = np.array([(row.left(), row.top(), row.right(), row.bottom()) for row in rows],
                             dtype=float).reshape(-1, 4)
        self.rows = self.rows[(self.rows[:, 0] < width) & (self.rows[:, 2] > 0)]
        self.width, self.height = width, height
        self.expansion = tuple(layer.get('background_extra_'+side, 0)*scale
                               for side in ('left', 'top', 'right', 'bottom'))
        left, top, right, bottom = self.expansion
        # Keep the padded surface centered on the original rotation pivot.
        self.pad_x = math.ceil(max(left, right))
        self.pad_y = math.ceil(max(top, bottom))
        self.surface_size = (width+2*self.pad_x, height+2*self.pad_y)
        self.radius = layer['background_radius']*scale
        self.color = QtGui.QColor(layer['background_color'])
        self.opacity = round(layer['background_opacity']*255/100)
        # Pre-calculate horizontal bounds across all rows so the box width stays
        # consistent and never jumps wider/narrower as lines scroll into view.
        if len(self.rows):
            self._min_x = math.floor(max(0, self.rows[:, 0].min())-left)
            self._max_x = math.ceil(min(self.width, self.rows[:, 2].max())+right)
        else:
            self._min_x = 0
            self._max_x = 0

    def rect_at(self, y, *, since=None):
        # Match the integer Y position of the native text overlay.
        y = math.trunc(y)
        min_y, max_y = (y, y) if since is None else sorted((y, since))
        rows = self.rows[(self.rows[:, 1]+min_y < self.height) & (self.rows[:, 3]+max_y > 0)]
        if not self.opacity or not len(rows):
            return None
        _, top, _, bottom = self.expansion
        # Clip the text vertical bounds first so the background can extend past them.
        return (self._min_x,
                math.floor(max(0, rows[:, 1].min()+min_y)-top),
                self._max_x,
                math.ceil(min(self.height, rows[:, 3].max()+max_y)+bottom))

    def _hold_position(self, first, direction):
        first = math.trunc(first)
        if direction < 0:
            return min(first, -math.floor(self.rows[:, 1].min()))
        return max(first, self.height-math.ceil(self.rows[:, 3].max()))

    def _rolling_rect(self, y, hold, direction):
        # Keep the region swept out since the leading row reached the edge.
        # This is independent of playback order, including when scrubbing.
        since = hold if direction*(y-hold) > 0 else None
        return self.rect_at(y, since=since)

    def path(self, bounds):
        left, top, right, bottom = bounds
        rect = QtCore.QRectF(left, top, max(0, right-left), max(0, bottom-top))
        path = QtGui.QPainterPath()
        if not rect.isEmpty():
            radius = min(self.radius, rect.width()/2, rect.height()/2)
            path.addRoundedRect(rect, radius, radius)
        return path

    def paint(self, painter, y, first, last):
        if not len(self.rows) or not self.opacity:
            return
        direction = 1 if last >= first else -1
        bounds = self._rolling_rect(math.trunc(y), self._hold_position(first, direction), direction)
        if bounds is not None:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            color = QtGui.QColor(self.color)
            color.setAlpha(self.opacity)
            painter.fillPath(self.path(bounds), color)

    def intervals(self, timing, duration, fps, cancel):
        if not len(self.rows) or not self.opacity:
            return
        start, finish, first, last = timing
        frame_count = math.ceil(duration*fps-1e-8)
        low = math.floor(-self.rows[:, 3].max())-1
        high = math.ceil(self.height-self.rows[:, 1].min())+1
        direction = 1 if last >= first else -1
        hold = self._hold_position(first, direction)

        def position(frame):
            progress = min(1., max(0., (frame/fps-start)/(finish-start)))
            y = math.trunc(first+(last-first)*progress)
            return direction*min(high, max(low, y))

        cursor, since, previous = 0, 0, None
        while cursor < frame_count:
            if cancel and cancel.is_set():
                from .engine import Cancelled
                raise Cancelled('已取消生成滚动文字底框。')
            value = position(cursor)
            bounds = self._rolling_rect(direction*value, hold, direction)
            if bounds != previous:
                if previous is not None:
                    yield since, cursor, previous
                since, previous = cursor, bounds
            # Skip runs of identical pixel positions, including long pauses.
            cursor = bisect_right(range(frame_count), value, lo=cursor+1, key=position)
        if previous is not None:
            yield since, frame_count, previous

    def write_mask(self, path, timing, duration, fps, cancel):
        from model.AppDataStorage import data_file
        from .captions import _ass_time, _path_commands

        rate = Fraction(str(fps))
        width, height = self.surface_size
        # Libass event timestamps have centisecond precision. Stretch the
        # internal clock so even adjacent 120 fps frames remain distinct.
        def stamp(frame):
            return _ass_time((frame*400//rate)/100)

        with data_file(path).atomic_writer(encoding='utf-8', newline='\n') as output:
            output.write(f'''[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
YCbCr Matrix: None
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Mask,Arial,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
''')
            for first, last, bounds in self.intervals(timing, duration, float(rate), cancel):
                commands = _path_commands(self.path(bounds).translated(self.pad_x, self.pad_y))
                if commands:
                    output.write(f'Dialogue: 0,{stamp(first)},{stamp(last)},Mask,,0,0,0,,'
                                 r'{\an7\pos(0,0)\p1}'+commands+'\n')
