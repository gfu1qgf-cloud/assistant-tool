"""A scrollable, lightweight canvas for the auxiliary editor's tracks."""
from bisect import bisect_left

from qt_compat import QtCore, QtGui, QtWidgets


class TrackCanvas(QtWidgets.QWidget):
    seek = QtCore.pyqtSignal(int)
    selection = QtCore.pyqtSignal(str, str)
    moved = QtCore.pyqtSignal(str, str, int)
    edit = QtCore.pyqtSignal(str)
    filesDropped = QtCore.pyqtSignal(object, str, int)

    HEADER = 140
    RULER = 28
    ROW = 36
    COLORS = {"main": "#316F9E", "voice": "#26716C", "captions": "#725798", "video": "#287B91",
              "image": "#387FBA", "text": "#9B603F", "subtitle": "#8B6095", "audio": "#357C55"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.lanes = []
        self.selected = ""
        self.playhead = self.total = 0
        self.pixels_per_second = 80.0
        self._visible_width = 880
        self._by_key = {}
        self._possible_snaps = ()
        self._press = self._ghost = None
        self.setMinimumHeight(108)

    def set_content(self, spans, cues, tracks, total):
        def main(kind, title):
            return ("", kind, title, True, [(None, span.at, span.end, span.title) for span in spans])
        self.total = total
        self.lanes = [main("main", "V1 · 主画面"), main("voice", "A1 · 同步原声"),
                      ("", "captions", "任务字幕 · SRT", True,
                       [(None, round(c["start"] * 1000), round(c["end"] * 1000), c["text"]) for c in cues])]
        self._by_key = {}
        for track in tracks:
            lane = [(item.uid, item.at, item.end, item.title) for item in sorted(track.items, key=lambda item: item.at)]
            self.lanes.append((track.uid, track.kind, track.name, track.enabled, lane))
            for item in track.items:
                self._by_key[item.uid] = (track.uid, track.kind, track.enabled, item.at, item.length)
        self._possible_snaps = tuple(sorted({0, total, *(s.at for s in spans), *(s.end for s in spans),
                                           *(pos for _, _, _, a, length in self._by_key.values()
                                             for pos in (a, a + length))}))
        self._resize_canvas()

    def set_scale(self, scale, visible):
        self._visible_width = max(240, visible)
        self.pixels_per_second = max(.01, float(scale))
        self._resize_canvas()

    def _resize_canvas(self):
        width = round(self.HEADER + self.total / 1000 * self.pixels_per_second + 25)
        self.setFixedSize(max(self._visible_width, width), self.RULER + len(self.lanes) * self.ROW)
        self.update()

    def set_playhead(self, value):
        self.playhead = max(0, min(self.total, int(value)))
        self.update()

    def pixel_at(self, time):
        return self.HEADER + time * self.pixels_per_second / 1000

    def time_at(self, x):
        return max(0, min(self.total, round((x - self.HEADER) * 1000 / self.pixels_per_second)))

    def _lane_at(self, y):
        row = int((y - self.RULER) // self.ROW)
        return (row, self.lanes[row]) if 0 <= row < len(self.lanes) else (-1, None)

    def _hit(self, point):
        row, lane = self._lane_at(point.y())
        if lane is None:
            return None, "", row
        key, _kind, _title, _visible, items = lane
        if point.x() >= self.HEADER and key:
            current = self.time_at(point.x())
            for uid, first, last, _name in reversed(items):
                if first <= current < last:
                    return uid, key, row
        return None, key, row

    def paintEvent(self, event):
        rect = event.rect()
        painter = QtGui.QPainter(self)
        painter.fillRect(rect, QtGui.QColor("#172431"))
        painter.setPen(QtGui.QColor("#AEC5D6"))
        for row, (key, kind, title, enabled, items) in enumerate(self.lanes):
            y = self.RULER + row * self.ROW
            if y + self.ROW < rect.top() or y > rect.bottom():
                continue
            painter.fillRect(0, y, self.width(), self.ROW - 1, QtGui.QColor("#213140" if row % 2 else "#1C2B39"))
            painter.fillRect(0, y, self.HEADER - 1, self.ROW - 1, QtGui.QColor("#263B4B"))
            name = title if enabled else title + " · 关闭"
            name = painter.fontMetrics().elidedText(name, QtCore.Qt.TextElideMode.ElideRight, self.HEADER-16)
            painter.setPen(QtGui.QColor("#DCE9F1" if enabled else "#9CB0BE"))
            painter.drawText(QtCore.QRect(7, y, self.HEADER - 14, self.ROW),
                             QtCore.Qt.AlignmentFlag.AlignVCenter, name)
            for uid, start, end, label in items:
                x = round(self.pixel_at(start))
                stop = round(self.pixel_at(end))
                if stop < rect.left() or x > rect.right():
                    continue
                shape = QtCore.QRect(x, y + 4, max(1, stop - x - 1), self.ROW - 8)
                painter.setBrush(QtGui.QColor(self.COLORS[kind] if enabled else "#526373"))
                painter.setPen(QtGui.QColor("#FFDC8A") if uid and uid == self.selected else QtCore.Qt.PenStyle.NoPen)
                painter.drawRoundedRect(shape, 4, 4)
                if shape.width() > 15:
                    text = painter.fontMetrics().elidedText(label, QtCore.Qt.TextElideMode.ElideRight, shape.width() - 10)
                    painter.setPen(QtGui.QColor("#F5F8FC"))
                    painter.drawText(shape.adjusted(5, 0, -4, 0), QtCore.Qt.AlignmentFlag.AlignVCenter, text)
        # Only tick the part of the ruler currently being painted.
        pixels = self.pixels_per_second
        tick = max(250, round(85 / pixels * 1000))
        tick = next((step for step in (250, 500, 1000, 2000, 5000, 10000, 30000, 60000, 300000,
                                       900000, 1800000, 3600000) if step >= tick), tick)
        first = (self.time_at(rect.left()) // tick) * tick
        last = min(self.total, self.time_at(rect.right()) + tick)
        painter.setPen(QtGui.QColor("#BBD4E3"))
        for time in range(first, last + 1, tick):
            x = round(self.pixel_at(time))
            painter.drawLine(x, self.RULER - 7, x, self.RULER)
            painter.drawText(x + 4, 17, f"{time // 60000:02d}:{(time % 60000) / 1000:05.2f}")
        head = round(self.pixel_at(self.playhead))
        painter.setPen(QtGui.QPen(QtGui.QColor("#FFD675"), 2))
        painter.drawLine(head, 0, head, self.height())
        if self._ghost:
            _uid, _key, row, start, length = self._ghost
            box = QtCore.QRect(round(self.pixel_at(start)), self.RULER + row * self.ROW + 4,
                               max(1, round(length * pixels / 1000)), self.ROW - 8)
            painter.setBrush(QtGui.QColor(250, 206, 121, 80))
            painter.drawRoundedRect(box, 4, 4)
        painter.end()

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        point = event.position()
        uid, key, row = self._hit(point)
        self._press = None
        if uid:
            self._press = (uid, self.time_at(point.x()) - self._by_key[uid][3], point, row)
        self.selection.emit(key, uid or "")
        if point.x() >= self.HEADER:
            self.seek.emit(self.time_at(point.x()))
        self.setFocus()

    def _snap(self, at, length):
        tolerance = 7 * 1000 / self.pixels_per_second
        points = self._possible_snaps
        candidate = at
        other = self.playhead
        distance = abs(at - other)
        if distance <= tolerance and 0 <= other <= self.total - length:
            candidate = other
        else:
            distance = tolerance
        for edge in (at, at + length):
            index = bisect_left(points, edge)
            for point in points[max(index - 1, 0):index + 1]:
                trial = at + point - edge
                if abs(point - edge) < distance and 0 <= trial <= self.total - length:
                    candidate, distance = trial, abs(point - edge)
        return candidate

    def mouseMoveEvent(self, event):
        if self._press is None or not event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            return super().mouseMoveEvent(event)
        uid, offset, first, old_row = self._press
        point = event.position()
        if (point - first).manhattanLength() < QtWidgets.QApplication.startDragDistance() and self._ghost is None:
            return
        key, kind, _visible, _old, length = self._by_key[uid]
        row, lane = self._lane_at(point.y())
        if lane is None or not lane[0] or lane[1] != kind:
            row, lane = old_row, self.lanes[old_row]
        at = max(0, min(self.total - length, self.time_at(point.x()) - offset))
        self._ghost = (uid, lane[0] or key, row, self._snap(at, length), length)
        self.update()

    def mouseReleaseEvent(self, event):
        ghost = self._ghost
        self._press = self._ghost = None
        if ghost is not None:
            uid, key, _row, at, _length = ghost
            self.moved.emit(uid, key, at)
            self.update()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        uid, _key, _row = self._hit(event.position())
        if uid and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._press = None
            self.edit.emit(uid)
        else:
            super().mouseDoubleClickEvent(event)

    @staticmethod
    def _files(event):
        return [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]

    def dragEnterEvent(self, event):
        if self._files(event):
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()

    def dragMoveEvent(self, event):
        if self._files(event):
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event):
        paths = self._files(event)
        if paths:
            _uid, key, _row = self._hit(event.position())
            self.filesDropped.emit(paths, key, self.time_at(event.position().x()))
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
