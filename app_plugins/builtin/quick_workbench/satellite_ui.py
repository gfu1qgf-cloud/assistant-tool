"""Painted clipboard satellites and their non-interactive previews."""
from dataclasses import dataclass
import math
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from .clipboard import DEFAULT_PREVIEW


RADIUS = 14
MAX_VISIBLE_TRACES = 12
SPAWN_DURATION = 0.88
TRACE_SPLIT = 0.42
EVICT_DURATION = 0.66
DISCHARGE_DURATION = 0.44
TONES = {
    "text": ("#193F45", "#67E5D1", "#D9FFF7"),
    "files": ("#2C2B51", "#B29CF9", "#F0E7FF"),
    "image": ("#473325", "#F3AD6D", "#FFF0DC"),
}


_STAGGER = (-2, 8, -6, 1, 9, -4, 4, -3, 7, -7, 0, 6)
_PITCH = 36
_MARGIN = RADIUS + 6


@dataclass(frozen=True)
class SatelliteRoute:
    points: tuple


def _available_slots(anchor, area, diameter, desired_count=None):
    """Order both ports and terminals strictly from top to bottom without crossing."""
    x, y = anchor.x(), anchor.y()
    left, right = x - area.left(), area.right() - x
    direction = 1 if right >= left else -1
    free = max(left, right) - _MARGIN
    radius = diameter / 2
    lo, hi = area.top() + _MARGIN, area.bottom() - _MARGIN
    if hi < lo or free < radius + RADIUS + 20:
        return []
    max_count = min(MAX_VISIBLE_TRACES, (hi - lo) // _PITCH + 1)
    count = max_count if desired_count is None else min(max_count, max(0, desired_count))
    if count <= 0:
        return []
    span = (count - 1) * _PITCH
    first = max(lo, min(y - span / 2, hi - span))
    depth = max(_PITCH, abs(first - y), abs(first + span - y))
    gate = radius + 7
    elbow = min(radius + 57, free - RADIUS - 8)
    slots = []
    for index in range(count):
        yy = first + index * _PITCH
        offset = yy - y
        # Expand wider near the center with small offsets to avoid a rigid rail.
        reach = min(free, max(elbow + RADIUS + 8,
                    radius + 126 - 53 * (abs(offset) / depth)**1.55 + _STAGGER[index]))
        port_y = radius * .88 * (2 * index / (count - 1) - 1) if count > 1 else 0.
        port_x = math.sqrt(radius * radius - port_y * port_y)
        route = SatelliteRoute((QtCore.QPointF(x + direction * port_x, y + port_y),
                                QtCore.QPointF(x + direction * gate, y + port_y),
                                QtCore.QPointF(x + direction * elbow, yy),
                                QtCore.QPointF(x + direction * (reach - RADIUS + .35), yy)))
        slots.append((QtCore.QPointF(x + direction * reach, yy), route))
    return slots


def satellite_layout(anchor, area, diameter, items, previous=None):
    """Assign items in fixed order (newest at top slot 0, descending by recency)."""
    if not items:
        return {}, {}, {}
    slots = _available_slots(anchor, area, diameter, len(items))
    rects, routes, assigned = {}, {}, {}
    for index, (item, (point, route)) in enumerate(zip(items, slots)):
        assigned[item.key] = index
        rects[item.key] = QtCore.QRectF(point.x() - RADIUS, point.y() - RADIUS, RADIUS * 2, RADIUS * 2)
        routes[item.key] = route
    return rects, routes, assigned


def overflow_slot(anchor, area, diameter, existing_rects, evict_index=0):
    """Compute the next rail slot (e.g. #11 below #10) so a displaced orb slides there before dissolving."""
    x, y = float(anchor.x()), float(anchor.y())
    left, right = x - area.left(), area.right() - x
    direction = 1 if right >= left else -1
    free = max(left, right) - _MARGIN
    radius = diameter / 2.0
    lo, hi = area.top() + _MARGIN, area.bottom() - _MARGIN
    gate = radius + 7.0
    elbow = min(radius + 57.0, free - RADIUS - 8.0)
    if existing_rects:
        ys = [r.center().y() for r in existing_rects.values()]
        bottom_y, top_y = max(ys), min(ys)
        depth = max(_PITCH, abs(top_y - y), abs(bottom_y - y) + _PITCH)
    else:
        bottom_y, top_y, depth = y, y, float(_PITCH)
    yy = bottom_y + _PITCH * (evict_index + 1)
    extra_out = 0.0
    if yy > hi:
        if top_y - _PITCH * (evict_index + 1) >= lo:
            yy = top_y - _PITCH * (evict_index + 1)
        else:
            yy = hi
            extra_out = RADIUS * 2.4
    offset = yy - y
    stagger = _STAGGER[(len(existing_rects) + evict_index) % len(_STAGGER)]
    reach = min(free, max(elbow + RADIUS + 8.0,
                radius + 126.0 - 53.0 * (min(1.15, abs(offset) / max(1.0, depth)) ** 1.55) + stagger + extra_out))
    port_y = radius * 0.88 * (1.0 if yy >= y else -1.0)
    port_x = math.sqrt(max(0.0, radius * radius - port_y * port_y))
    route = SatelliteRoute((
        QtCore.QPointF(x + direction * port_x, y + port_y),
        QtCore.QPointF(x + direction * gate, y + port_y),
        QtCore.QPointF(x + direction * elbow, yy),
        QtCore.QPointF(x + direction * (reach - RADIUS + 0.35), yy),
    ))
    point = QtCore.QPointF(x + direction * reach, yy)
    rect = QtCore.QRectF(point.x() - RADIUS, point.y() - RADIUS, RADIUS * 2, RADIUS * 2)
    return rect, route


def satellite_rects(anchor, area, diameter, items):
    return satellite_layout(anchor, area, diameter, items)[0]


def circuit_lines(routes):
    return [QtCore.QLineF(first, second) for route in routes for first, second in zip(route.points, route.points[1:])]


def rounded_route(route):
    points = route.points
    path = QtGui.QPainterPath(points[0])
    for before, corner, after in zip(points, points[1:], points[2:]):
        incoming, outgoing = QtCore.QLineF(corner, before), QtCore.QLineF(corner, after)
        bend = min(4.5, incoming.length() / 3, outgoing.length() / 3)
        if bend > 0:
            path.lineTo(incoming.pointAt(bend / incoming.length()))
            path.quadTo(corner, outgoing.pointAt(bend / outgoing.length()))
    path.lineTo(points[-1])
    return path


def partial_path(path, fraction):
    """Return (sub_path, tip_point) representing [0, fraction] along a rounded QPainterPath."""
    frac = max(0.0, min(1.0, float(fraction)))
    if frac <= 1e-4 or path.elementCount() == 0:
        pt = path.pointAtPercent(0.0) if path.elementCount() else QtCore.QPointF()
        return QtGui.QPainterPath(pt), pt
    if frac >= 0.9995:
        return path, path.pointAtPercent(1.0)
    steps = max(14, int(round(34 * frac)))
    sub = QtGui.QPainterPath(path.pointAtPercent(0.0))
    tip = path.pointAtPercent(0.0)
    for i in range(1, steps + 1):
        tip = path.pointAtPercent(frac * i / steps)
        sub.lineTo(tip)
    return sub, tip


def _via_percents(route):
    pts = route.points
    if len(pts) <= 2:
        return ()
    seg_lens = [QtCore.QLineF(a, b).length() for a, b in zip(pts, pts[1:])]
    total = sum(seg_lens)
    if total <= 1e-3:
        return tuple((pt, 0.5) for pt in pts[1:-1])
    acc = 0.0
    out = []
    for idx in range(1, len(pts) - 1):
        acc += seg_lens[idx - 1]
        out.append((pts[idx], acc / total))
    return tuple(out)


def paint_connections(painter, idle_path, selected, *, routes=None, hot_key=None, phase=0.0,
                      paths=None, spawn_progress=None):
    painter.save()
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    pen = QtGui.QPen()
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)

    spawning = {k: v for k, v in (spawn_progress or {}).items() if v < 1.0}
    if spawning and paths:
        static_path = QtGui.QPainterPath()
        for key, path in paths.items():
            if key not in spawning:
                static_path.addPath(path)
    else:
        static_path = idle_path

    # 1. Idle fiber-optic PCB traces (soft outer cyan halo + crisp circuit core)
    if not static_path.isEmpty():
        for color, width in (("#1C38BDF8", 3.4), ("#686AD6F0", 1.15)):
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawPath(static_path)

    # 1b. Extending energized circuit traces for newly spawning satellites
    if spawning and paths:
        for key, p in spawning.items():
            if p < 0.0:
                continue
            path = paths.get(key)
            if path is None:
                continue
            u = min(1.0, p / TRACE_SPLIT)
            trace_frac = 1.0 - (1.0 - u) ** 3
            sub, tip = partial_path(path, trace_frac)
            cool = 0.0 if p < TRACE_SPLIT else min(1.0, (p - TRACE_SPLIT) / (1.0 - TRACE_SPLIT))
            outer_a = int(round(78 * (1.0 - cool) + 28 * cool))
            mid_a = int(round(225 * (1.0 - cool) + 104 * cool))
            core_a = int(round(245 * (1.0 - cool)))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            for rgba, width in (
                (QtGui.QColor(56, 189, 248, outer_a), 5.6 - 2.2 * cool),
                (QtGui.QColor(105, 247, 215, mid_a), 2.3 - 1.15 * cool),
            ):
                pen.setWidthF(width)
                pen.setColor(rgba)
                painter.setPen(pen)
                painter.drawPath(sub)
            if core_a > 12:
                pen.setWidthF(1.0)
                pen.setColor(QtGui.QColor(248, 252, 255, core_a))
                painter.setPen(pen)
                painter.drawPath(sub)
            if u < 1.0:
                flare_r = 8.5
                flare = QtGui.QRadialGradient(tip, flare_r)
                flare.setColorAt(0.0, QtGui.QColor(255, 255, 255, 255))
                flare.setColorAt(0.38, QtGui.QColor(125, 249, 232, 230))
                flare.setColorAt(0.72, QtGui.QColor(168, 85, 247, 130))
                flare.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(flare)
                painter.drawEllipse(tip, flare_r, flare_r)
                painter.setBrush(QtGui.QColor("#FFFFFF"))
                painter.drawEllipse(tip, 2.1, 2.1)

    # 2. Micro PCB Via rings at intermediate 45-degree elbows
    if routes:
        for key, route in routes.items():
            p = spawning.get(key)
            if p is not None and p < 0.0:
                continue
            trace_frac = 1.0
            if p is not None:
                u = min(1.0, p / TRACE_SPLIT)
                trace_frac = 1.0 - (1.0 - u) ** 3
            is_hot = key == hot_key
            for pt, pct in _via_percents(route):
                if trace_frac + 0.02 < pct:
                    continue
                just_lit = p is not None and abs(trace_frac - pct) < 0.14
                if is_hot or just_lit:
                    painter.setPen(QtCore.Qt.PenStyle.NoPen)
                    painter.setBrush(QtGui.QColor("#7869F7D7" if just_lit else "#5569F7D7"))
                    painter.drawEllipse(pt, 4.6 if just_lit else 4.0, 4.6 if just_lit else 4.0)
                painter.setBrush(QtGui.QColor("#091629"))
                painter.setPen(QtGui.QPen(QtGui.QColor("#E0FFF9" if (is_hot or just_lit) else "#6E65C7E8"),
                                          1.2 if (is_hot or just_lit) else 0.9))
                painter.drawEllipse(pt, 2.0 if (is_hot or just_lit) else 1.45, 2.0 if (is_hot or just_lit) else 1.45)

    # 3. Active / hovered 3-layer laser fiber beam + live traveling photon pulse
    if selected is not None and hot_key not in spawning:
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for color, width in (("#3638BDF8", 6.8), ("#C85CF2DE", 2.4), ("#F5ECFFFF", 1.0)):
            pen.setWidthF(width)
            pen.setColor(QtGui.QColor(color))
            painter.setPen(pen)
            painter.drawPath(selected)
        if selected.length() > 12:
            t = (phase * 1.15) % 1.0
            head = selected.pointAtPercent(t)
            flare = QtGui.QRadialGradient(head, 6.5)
            flare.setColorAt(0.0, QtGui.QColor("#FFFFFFFF"))
            flare.setColorAt(0.45, QtGui.QColor("#CC69F7D7"))
            flare.setColorAt(1.0, QtGui.QColor("#0038BDF8"))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(flare)
            painter.drawEllipse(head, 6.5, 6.5)
            painter.setBrush(QtGui.QColor("#FFFFFF"))
            painter.drawEllipse(head, 1.7, 1.7)
    painter.restore()


def paint_ports(painter, routes, hot, *, phase=0.0, spawn_progress=None):
    painter.save()
    spawns = spawn_progress or {}
    for key, route in routes.items():
        p = spawns.get(key)
        if p is not None and p < 0.0:
            continue
        launching = p is not None and p < TRACE_SPLIT + 0.12
        point, active = route.points[0], (key == hot or launching)
        if active:
            pulse = (6.6 if launching else 5.4) + 1.2 * math.sin(phase * math.tau * 2.0)
            glow = QtGui.QRadialGradient(point, pulse)
            glow.setColorAt(0, QtGui.QColor("#E88CFFF4" if launching else "#D87CFFF0"))
            glow.setColorAt(0.55, QtGui.QColor("#8838BDF8" if launching else "#6638BDF8"))
            glow.setColorAt(1, QtGui.QColor("#004BC9FF"))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(point, pulse, pulse)
            painter.setBrush(QtGui.QColor("#091629"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#D8FFF9"), 1.3))
            painter.drawEllipse(point, 2.5, 2.5)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor("#FFFFFF"))
            painter.drawEllipse(point, 1.1, 1.1)
        else:
            painter.setBrush(QtGui.QColor("#0A172B"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#7878D4EE"), 1.0))
            painter.drawEllipse(point, 1.8, 1.8)
    painter.restore()


def _paint_syndra_coalesce(painter, item, rect, progress, *, hot=False, flash=False, phase=0.0):
    """Two-phase Syndra Dark Sphere style condensation: arcane ring + inward wisps -> pop + shockwave."""
    if progress < 0.0:
        return
    fill, edge_hex, _ink = TONES[item.kind]
    if item.locked:
        edge_hex = "#FFDA83"
    edge_c = QtGui.QColor(edge_hex)
    arcane_c = QtGui.QColor("#A855F7")
    center = rect.center()
    base_r = rect.width() * 0.5
    seed = (sum(ord(ch) for ch in str(item.key)) % 97) * 0.618

    # Pre-arrival telegraph ring just before the circuit reaches the target
    if progress < TRACE_SPLIT:
        lead = (progress - (TRACE_SPLIT - 0.12)) / 0.12
        if lead <= 0.0:
            return
        painter.save()
        ring_r = base_r * (2.35 - 0.25 * lead)
        c = QtGui.QColor(arcane_c)
        c.setAlpha(int(85 * lead))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.setPen(QtGui.QPen(c, 1.2, QtCore.Qt.PenStyle.DashLine))
        painter.drawEllipse(center, ring_r, ring_r)
        painter.restore()
        return

    c = min(1.0, (progress - TRACE_SPLIT) / (1.0 - TRACE_SPLIT))

    # Phase 2A (c: 0.00 -> 0.72): Swirling dark-energy sphere condensing inward
    if c < 0.72:
        g = c / 0.72
        painter.save()
        # 1. Outer contracting arcane halo & segmented rune arcs
        ring_r = base_r * (2.15 - 1.15 * (g ** 1.45))
        halo = QtGui.QRadialGradient(center, ring_r + 6.0)
        h_in = QtGui.QColor(arcane_c)
        h_in.setAlpha(int(115 * (0.35 + 0.65 * g)))
        h_mid = QtGui.QColor(edge_c)
        h_mid.setAlpha(int(85 * (1.0 - 0.3 * g)))
        halo.setColorAt(0.0, h_in)
        halo.setColorAt(0.58, h_mid)
        halo.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(center, ring_r + 6.0, ring_r + 6.0)

        ring_rect = QtCore.QRectF(center.x() - ring_r, center.y() - ring_r, ring_r * 2.0, ring_r * 2.0)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        outer_pen_c = QtGui.QColor(arcane_c)
        outer_pen_c.setAlpha(int(195 * (0.3 + 0.7 * g)))
        painter.setPen(QtGui.QPen(outer_pen_c, 1.3 + 0.7 * g))
        painter.drawEllipse(ring_rect)

        spin_deg = int((seed * 57.3 + g * 240.0) % 360)
        arc_c = QtGui.QColor(edge_c)
        arc_c.setAlpha(int(235 * (0.4 + 0.6 * g)))
        painter.setPen(QtGui.QPen(arc_c, 1.8, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
        for k in range(3):
            painter.drawArc(ring_rect.adjusted(-1.8, -1.8, 1.8, 1.8), (spin_deg + k * 120) * 16, 48 * 16)

        # 2. Six inward-spiraling Syndra energy wisps / tendrils
        for i in range(6):
            base_ang = seed + i * (math.tau / 6.0)
            ang = base_ang + g * 2.75
            ang_prev = base_ang + max(0.0, g - 0.16) * 2.75
            r_now = base_r * (2.25 - 1.92 * (g ** 1.28))
            r_prev = base_r * (2.25 - 1.92 * (max(0.0, g - 0.16) ** 1.28))
            p_now = QtCore.QPointF(center.x() + math.cos(ang) * r_now, center.y() + math.sin(ang) * r_now)
            p_prev = QtCore.QPointF(center.x() + math.cos(ang_prev) * r_prev, center.y() + math.sin(ang_prev) * r_prev)
            tail_c = QtGui.QColor(edge_c if i % 2 == 0 else arcane_c)
            tail_c.setAlpha(int(210 * (1.0 - 0.25 * g)))
            painter.setPen(QtGui.QPen(tail_c, 1.7, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
            painter.drawLine(p_prev, p_now)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(QtGui.QColor(255, 255, 255, int(235 * (0.4 + 0.6 * g))))
            painter.drawEllipse(p_now, 1.8, 1.8)

        # 3. Unstable dark-void core swelling then compressing right before materialization
        inhale = 1.0 - 0.12 * math.sin(((g - 0.78) / 0.22) * math.pi) if g > 0.78 else 1.0
        core_r = max(2.2, base_r * (0.22 + 0.68 * (g ** 0.72)) * inhale)
        core_grad = QtGui.QRadialGradient(center, core_r)
        core_grad.setColorAt(0.0, QtGui.QColor("#0B0618"))
        core_grad.setColorAt(0.55, QtGui.QColor(fill))
        core_grad.setColorAt(0.85, QtGui.QColor(arcane_c))
        core_grad.setColorAt(1.0, edge_c)
        painter.setBrush(core_grad)
        painter.setPen(QtGui.QPen(QtGui.QColor(240, 224, 255, int(180 + 75 * g)), 1.4))
        painter.drawEllipse(center, core_r, core_r)

        # Crisp hot white singularity spark inside the condensing orb
        spark_r = 2.0 + 2.8 * (g ** 2)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(255, 255, 255, int(190 * g)))
        painter.drawEllipse(center, spark_r, spark_r)
        painter.restore()
        return

    # Phase 2B (c: 0.72 -> 1.00): Syndra snap-in pop + expanding shockwave ring + flash
    b = (c - 0.72) / 0.28
    scale = 0.84 + 0.16 * b + 0.16 * math.sin(b * math.pi) * (1.0 - 0.35 * b)
    painter.save()
    painter.translate(center)
    painter.scale(scale, scale)
    painter.translate(-center)
    paint_satellite(painter, item, rect, hot=hot, flash=True, phase=phase, spawn_progress=None)
    painter.restore()

    painter.save()
    # Expanding shockwave ring
    wave_eased = 1.0 - (1.0 - b) ** 2
    wave_r = base_r * (0.95 + 1.30 * wave_eased)
    wave_a = int(round(230 * (1.0 - b) ** 1.4))
    if wave_a > 4:
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        outer_w = QtGui.QColor(arcane_c)
        outer_w.setAlpha(int(wave_a * 0.85))
        painter.setPen(QtGui.QPen(outer_w, max(0.8, 3.4 * (1.0 - b))))
        painter.drawEllipse(center, wave_r, wave_r)
        inner_w = QtGui.QColor(edge_c)
        inner_w.setAlpha(wave_a)
        painter.setPen(QtGui.QPen(inner_w, max(0.6, 1.6 * (1.0 - b))))
        painter.drawEllipse(center, wave_r * 0.92, wave_r * 0.92)

    # Core flash burst fading out
    if b < 0.70:
        f_alpha = int(round(195 * (1.0 - b / 0.70) ** 1.5))
        flash_grad = QtGui.QRadialGradient(center, base_r * 1.25)
        flash_grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, f_alpha))
        flash_grad.setColorAt(0.55, QtGui.QColor(edge_c.red(), edge_c.green(), edge_c.blue(), int(f_alpha * 0.55)))
        flash_grad.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(flash_grad)
        painter.drawEllipse(center, base_r * 1.25, base_r * 1.25)
    painter.restore()


def paint_satellite(painter, item, rect, hot=False, flash=False, *, phase=0.0, spawn_progress=None):
    if spawn_progress is not None and spawn_progress < 1.0:
        _paint_syndra_coalesce(painter, item, rect, spawn_progress, hot=hot, flash=flash, phase=phase)
        return
    fill, edge, ink = TONES[item.kind]
    if item.locked:
        edge = "#FFDA83"
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    bloom_r = rect.width() * 0.78
    bloom = QtGui.QRadialGradient(rect.center(), bloom_r)
    glow_color = QtGui.QColor(edge)
    glow_color.setAlpha(115 if (hot or flash) else 48)
    bloom.setColorAt(0.0, glow_color)
    bloom.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
    painter.setBrush(bloom)
    painter.drawEllipse(rect.adjusted(-6, -6, 6, 6))

    # Outer HUD radar targeting arcs
    hud_ring = rect.adjusted(-2.6, -2.6, 2.6, 2.6)
    spin = int((phase * 140) % 360) if hot else 0
    arc_color = QtGui.QColor(edge)
    arc_color.setAlpha(225 if (hot or flash) else 105)
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(arc_color, 1.35 if hot else 0.9, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
    painter.drawArc(hud_ring, (25 + spin) * 16, 65 * 16)
    painter.drawArc(hud_ring, (205 + spin) * 16, 65 * 16)

    gradient = QtGui.QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0, QtGui.QColor(fill))
    gradient.setColorAt(1, QtGui.QColor("#091324"))
    painter.setBrush(gradient)
    painter.setPen(QtGui.QPen(QtGui.QColor(edge), 1.9 if item.locked or hot else 1.25))
    painter.drawEllipse(rect)

    # Subtle top glass specular crescent
    gloss = QtCore.QRectF(rect.left() + 4, rect.top() + 2.5, rect.width() - 8, rect.height() * 0.36)
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(QtGui.QColor(255, 255, 255, 36 if hot else 22))
    painter.drawEllipse(gloss)

    painter.translate(rect.center())
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QColor(ink), 1.35, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
    if item.kind == "text":
        for y, width in ((-4, 10), (0, 13), (4, 8)):
            painter.drawLine(QtCore.QPointF(-6, y), QtCore.QPointF(-6 + width, y))
    elif item.kind == "files":
        painter.drawRoundedRect(QtCore.QRectF(-6, -6, 12, 12), 2, 2)
        painter.drawLine(QtCore.QPointF(-6, -2), QtCore.QPointF(6, -2))
    else:
        painter.drawRoundedRect(QtCore.QRectF(-7, -5.5, 14, 11), 2, 2)
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-5, 3), QtCore.QPointF(-1, -1),
                                             QtCore.QPointF(2, 2), QtCore.QPointF(5, 0)]))
    if item.locked:
        painter.setBrush(QtGui.QColor("#16202C"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#FFDA83"), 1.1))
        painter.drawEllipse(QtCore.QPointF(9, -9), 6, 6)
        painter.drawArc(QtCore.QRectF(7, -13, 4, 5), 0, 180 * 16)
        painter.drawRoundedRect(QtCore.QRectF(6, -10, 6, 4), 1, 1)
    painter.restore()


def paint_evicted_satellite(painter, evict, progress):
    """Displaced orb slides into overflow slot #11 (0..0.34), then shatters & retracts its trace (0.34..1.0)."""
    p = max(0.0, min(1.0, float(progress)))
    if p >= 1.0:
        return
    origin_rect = evict["rect"]
    target_rect = evict.get("target_rect", origin_rect)
    path = evict.get("target_path") or evict.get("path")
    kind = evict.get("kind", "text")
    locked = bool(evict.get("locked", False))
    fill, edge_hex, ink = TONES.get(kind, TONES["text"])
    if locked:
        edge_hex = "#FFDA83"
    edge_c = QtGui.QColor(edge_hex)
    ember_c = QtGui.QColor("#F472B6")
    has_slide = (origin_rect.center() - target_rect.center()).manhattanLength() > 2.0
    slide_split = 0.34 if has_slide else 0.0
    base_r = target_rect.width() * 0.5
    seed = (sum(ord(ch) for ch in str(evict.get("key", ""))) % 89) * 0.713

    painter.save()
    # Stage 1: Slide intact orb smoothly from old slot #10 into overflow slot #11
    if has_slide and p < slide_split:
        u = p / slide_split
        eased = 1.0 - (1.0 - u) ** 3
        cx = origin_rect.center().x() + (target_rect.center().x() - origin_rect.center().x()) * eased
        cy = origin_rect.center().y() + (target_rect.center().y() - origin_rect.center().y()) * eased
        cur_rect = QtCore.QRectF(cx - base_r, cy - base_r, base_r * 2.0, base_r * 2.0)

        if path is not None:
            pen = QtGui.QPen()
            pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            for rgba, width in (
                (QtGui.QColor(244, 114, 182, int(65 + 45 * u)), 3.8),
                (QtGui.QColor(edge_c.red(), edge_c.green(), edge_c.blue(), 170), 1.3),
            ):
                pen.setWidthF(width)
                pen.setColor(rgba)
                painter.setPen(pen)
                painter.drawPath(path)

        gradient = QtGui.QLinearGradient(cur_rect.topLeft(), cur_rect.bottomRight())
        gradient.setColorAt(0, QtGui.QColor(fill))
        gradient.setColorAt(1, QtGui.QColor("#091324"))
        painter.setBrush(gradient)
        painter.setPen(QtGui.QPen(ember_c if u > 0.55 else edge_c, 1.7))
        painter.drawEllipse(cur_rect)

        ring_c = QtGui.QColor(ember_c)
        ring_c.setAlpha(int(180 * u))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.setPen(QtGui.QPen(ring_c, 1.3, QtCore.Qt.PenStyle.DashLine))
        painter.drawEllipse(cur_rect.adjusted(-3.0, -3.0, 3.0, 3.0))

        painter.translate(cur_rect.center())
        painter.setPen(QtGui.QPen(QtGui.QColor(ink), 1.35, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
        if kind == "text":
            for y, width in ((-4, 10), (0, 13), (4, 8)):
                painter.drawLine(QtCore.QPointF(-6, y), QtCore.QPointF(-6 + width, y))
        elif kind == "files":
            painter.drawRoundedRect(QtCore.QRectF(-6, -6, 12, 12), 2, 2)
            painter.drawLine(QtCore.QPointF(-6, -2), QtCore.QPointF(6, -2))
        else:
            painter.drawRoundedRect(QtCore.QRectF(-7, -5.5, 14, 11), 2, 2)
            painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-5, 3), QtCore.QPointF(-1, -1),
                                                  QtCore.QPointF(2, 2), QtCore.QPointF(5, 0)]))
        painter.restore()
        return

    # Stage 2: Now clearly occupying slot #11 -> shatter, dissolve & retract trace
    d = (p - slide_split) / max(1e-4, 1.0 - slide_split)
    center = target_rect.center()

    if path is not None and d < 0.88:
        u = d / 0.88
        remain = max(0.0, 1.0 - u ** 1.35)
        if remain > 0.01:
            sub, tip = partial_path(path, remain)
            pen = QtGui.QPen()
            pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            fade = 1.0 - u
            for rgba, width in (
                (QtGui.QColor(244, 114, 182, int(105 * fade)), 4.2 * fade + 1.0),
                (QtGui.QColor(edge_c.red(), edge_c.green(), edge_c.blue(), int(195 * fade)), 1.6),
            ):
                pen.setWidthF(width)
                pen.setColor(rgba)
                painter.setPen(pen)
                painter.drawPath(sub)
            spark = QtGui.QRadialGradient(tip, 6.2)
            spark.setColorAt(0.0, QtGui.QColor(255, 255, 255, int(235 * fade)))
            spark.setColorAt(0.5, QtGui.QColor(244, 114, 182, int(180 * fade)))
            spark.setColorAt(1.0, QtGui.QColor(0, 0, 0, 0))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(spark)
            painter.drawEllipse(tip, 6.2, 6.2)

    if d < 0.42:
        u = d / 0.42
        core_r = max(2.0, base_r * (1.0 - 0.78 * (u ** 1.15)))
        alpha = int(round(240 * (1.0 - u)))
        core_grad = QtGui.QRadialGradient(center, core_r)
        core_grad.setColorAt(0.0, QtGui.QColor(fill))
        core_grad.setColorAt(0.70, QtGui.QColor(ember_c.red(), ember_c.green(), ember_c.blue(), alpha))
        core_grad.setColorAt(1.0, QtGui.QColor(255, 255, 255, alpha))
        painter.setBrush(core_grad)
        painter.setPen(QtGui.QPen(QtGui.QColor(edge_c.red(), edge_c.green(), edge_c.blue(), alpha), 1.5))
        painter.drawEllipse(center, core_r, core_r)

    if d > 0.04:
        e = (d - 0.04) / 0.96
        ring_r = base_r * (0.85 + 1.35 * (1.0 - (1.0 - e) ** 2))
        ring_a = int(round(205 * (1.0 - e) ** 1.4))
        if ring_a > 4:
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(QtGui.QPen(QtGui.QColor(ember_c.red(), ember_c.green(), ember_c.blue(), ring_a),
                                      max(0.7, 2.3 * (1.0 - e)), QtCore.Qt.PenStyle.DashLine))
            painter.drawEllipse(center, ring_r, ring_r)

        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        for i in range(10):
            ang = seed + i * (math.tau / 10.0) + 0.16 * math.sin(seed + i * 2.1)
            speed = 0.85 + 0.50 * ((i * 5 + 3) % 4) / 3.0
            dist = base_r * (0.42 + 1.75 * speed * (1.0 - (1.0 - e) ** 1.8))
            drift_y = 7.0 * (e ** 1.7)
            pt = QtCore.QPointF(center.x() + math.cos(ang) * dist, center.y() + math.sin(ang) * dist + drift_y)
            shard_r = max(0.8, (2.8 if i % 2 == 0 else 2.0) * (1.0 - 0.70 * e))
            shard_a = int(round(245 * (1.0 - e) ** 1.25))
            sc = QtGui.QColor(edge_c if i % 2 == 0 else ember_c)
            sc.setAlpha(shard_a)
            painter.setBrush(sc)
            painter.drawEllipse(pt, shard_r * 1.5, shard_r * 1.5)
            painter.setBrush(QtGui.QColor(255, 255, 255, int(shard_a * 0.92)))
            painter.drawEllipse(pt, shard_r * 0.65, shard_r * 0.65)
    painter.restore()


def paint_discharge(painter, discharge, progress):
    """High-voltage reverse lightning bolt surging from a clicked satellite orb into the main ball."""
    p = max(0.0, min(1.0, float(progress)))
    if p >= 1.0:
        return
    path = discharge.get("path")
    if path is None or path.elementCount() == 0:
        return
    rect = discharge.get("rect")
    kind = discharge.get("kind", "text")
    _fill, edge_hex, _ink = TONES.get(kind, TONES["text"])
    edge_c = QtGui.QColor(edge_hex)

    painter.save()
    # Phase A (0.0 -> 0.74): Crackling lightning bolt racing from satellite (1.0) -> main ball (0.0)
    if p < 0.74:
        u = p / 0.74
        head_pct = max(0.0, 1.0 - (u ** 0.82))
        tail_pct = min(1.0, head_pct + 0.48 * (1.0 - 0.35 * u))
        fade = 1.0 if u < 0.72 else max(0.0, (1.0 - u) / 0.28)
        frame_tick = int(p * 42)
        seed = sum(ord(ch) for ch in str(discharge.get("key", "")))

        samples = 14
        pts = []
        for i in range(samples + 1):
            frac = i / samples
            pct = tail_pct + (head_pct - tail_pct) * frac
            base_pt = path.pointAtPercent(max(0.0, min(1.0, pct)))
            if 0 < i < samples:
                # Perpendicular electric jitter along path tangent
                ang = math.radians(path.angleAtPercent(max(0.0, min(1.0, pct))))
                nx, ny = math.sin(ang), math.cos(ang)
                jitter_sign = math.sin(frame_tick * 3.7 + i * 2.9 + seed)
                amp = (4.8 * math.sin(frac * math.pi)) * jitter_sign
                pts.append(QtCore.QPointF(base_pt.x() + nx * amp, base_pt.y() + ny * amp))
            else:
                pts.append(base_pt)

        bolt = QtGui.QPainterPath(pts[0])
        for pt in pts[1:]:
            bolt.lineTo(pt)

        pen = QtGui.QPen()
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(QtCore.Qt.PenJoinStyle.BevelJoin)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for rgba, width in (
            (QtGui.QColor(56, 189, 248, int(115 * fade)), 6.6),
            (QtGui.QColor(edge_c.red(), edge_c.green(), edge_c.blue(), int(235 * fade)), 2.5),
            (QtGui.QColor(255, 255, 255, int(250 * fade)), 1.25),
        ):
            pen.setWidthF(width)
            pen.setColor(rgba)
            painter.setPen(pen)
            painter.drawPath(bolt)

        # Two tiny crackling side forks near mid-bolt
        for fork_idx in (4, 9):
            if fork_idx < len(pts) - 1:
                origin = pts[fork_idx]
                fang = math.radians(path.angleAtPercent(max(0.0, min(1.0, head_pct)))) + (0.95 if fork_idx == 4 else -0.95)
                flen = 7.5 + 3.5 * abs(math.sin(frame_tick * 2.3 + fork_idx))
                end_pt = QtCore.QPointF(origin.x() + math.cos(fang) * flen, origin.y() - math.sin(fang) * flen)
                pen.setWidthF(1.0)
                pen.setColor(QtGui.QColor(200, 250, 255, int(195 * fade)))
                painter.setPen(pen)
                painter.drawLine(origin, end_pt)

        # Bright electric tip racing into the main ball
        tip = pts[-1]
        tip_grad = QtGui.QRadialGradient(tip, 8.0)
        tip_grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, int(255 * fade)))
        tip_grad.setColorAt(0.45, QtGui.QColor(105, 247, 215, int(215 * fade)))
        tip_grad.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(tip_grad)
        painter.drawEllipse(tip, 8.0, 8.0)

        # Launch electric crackle ring on the source satellite orb (0.0 -> 0.35)
        if rect is not None and u < 0.45:
            lu = u / 0.45
            la = int(round(215 * (1.0 - lu)))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(QtGui.QPen(QtGui.QColor(224, 255, 252, la), 1.8))
            painter.drawEllipse(rect.adjusted(-2.5 * lu, -2.5 * lu, 2.5 * lu, 2.5 * lu))
    painter.restore()


def paint_ball_absorption(painter, ball_rect, discharges):
    """Draw main-ball electric absorption halo and port impact sparks when reverse lightning arrives."""
    if not discharges:
        return
    painter.save()
    center = ball_rect.center()
    radius = ball_rect.width() * 0.5
    max_imp = 0.0
    for d, p in discharges:
        if p < 0.50 or p >= 1.0:
            continue
        imp = (p - 0.50) / 0.50
        intensity = (1.0 - imp) ** 1.35
        max_imp = max(max_imp, intensity)
        route = d.get("route")
        if route and route.points:
            port = route.points[0]
            burst_r = 6.0 + 10.0 * imp
            grad = QtGui.QRadialGradient(port, burst_r)
            grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, int(245 * intensity)))
            grad.setColorAt(0.45, QtGui.QColor(105, 247, 215, int(205 * intensity)))
            grad.setColorAt(1.0, QtGui.QColor(56, 189, 248, 0))
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(grad)
            painter.drawEllipse(port, burst_r, burst_r)

    if max_imp > 0.02:
        # Electric charge rim + expanding energy absorption wave hugging the main ball
        glow_r = radius + 6.5 * (1.0 - max_imp) + 2.0
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.setPen(QtGui.QPen(QtGui.QColor(56, 189, 248, int(145 * max_imp)), 3.2))
        painter.drawEllipse(center, glow_r, glow_r)
        painter.setPen(QtGui.QPen(QtGui.QColor(224, 255, 252, int(225 * max_imp)), 1.4))
        painter.drawEllipse(center, radius + 1.2, radius + 1.2)
    painter.restore()


def preview_text(item):
    if item.kind == "text":
        text = item.value.replace("\x00", "")
        return "剪贴板文字", text[:360] + ("…" if len(text) > 360 else ""), None
    if item.kind == "files":
        names = []
        for path in item.value[:5]:
            name = Path(path).name or path
            ext = Path(name).suffix.upper().lstrip(".")
            names.append((f"{ext[:12]} · " if ext else "") + (name[:43] + "…" if len(name) > 43 else name))
        if len(item.value) > 5:
            names.append(f"另有 {len(item.value) - 5} 项")
        return f"{len(item.value)} 项文件或目录", "\n".join(names), None
    image = QtGui.QImage.fromData(item.value, "PNG")
    if image.isNull():
        return "剪贴板图片", "预览不可用", None
    thumb = image.scaled(DEFAULT_PREVIEW, DEFAULT_PREVIEW, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                         QtCore.Qt.TransformationMode.SmoothTransformation)
    return "剪贴板图片", f"{image.width()} × {image.height()} px", QtGui.QPixmap.fromImage(thumb)


class SatellitePreview(QtWidgets.QFrame):
    def __init__(self, parent):
        super().__init__(parent, QtCore.Qt.WindowType.ToolTip | QtCore.Qt.WindowType.FramelessWindowHint
                         | QtCore.Qt.WindowType.WindowTransparentForInput)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setObjectName("clipboardSatellitePreview")
        self.setStyleSheet("#clipboardSatellitePreview {background:#162337;border:1px solid #547488;border-radius:9px;}"
                           "QLabel {color:#F1F7FC;background:transparent;}")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(5)
        self.title = self._label(layout, bold=True)
        self.bitmap = self._label(layout)
        self.body = self._label(layout)
        self.hint = self._label(layout)
        self.hint.setText("单击放入剪贴板 · 按住可拖出 · 右键管理")
        self.setFixedWidth(242)

    def _label(self, layout, bold=False):
        label = QtWidgets.QLabel(self)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        font = label.font()
        font.setFamilies(["Microsoft YaHei UI", "Microsoft YaHei", font.family()])
        font.setBold(bold)
        label.setFont(font)
        layout.addWidget(label)
        return label

    def open_for(self, item, rect, area):
        title, body, bitmap = preview_text(item)
        self.title.setText(title + (" · 已锁定" if item.locked else ""))
        self.body.setText(body)
        self.bitmap.clear()
        self.bitmap.setVisible(bitmap is not None)
        if bitmap is not None:
            self.bitmap.setPixmap(bitmap)
        self.adjustSize()
        x = round(rect.center().x() - self.width() / 2)
        y = round(rect.bottom() + 9)
        if y + self.height() > area.bottom():
            y = round(rect.top() - 9 - self.height())
        self.move(max(area.left(), min(x, area.right() - self.width() + 1)),
                  max(area.top(), min(y, area.bottom() - self.height() + 1)))
        self.show()
