"""A bounded show window applied to an isolated alpha plane, never the base video."""
from dataclasses import dataclass
import math


DEFAULTS = {"start": 0., "end": 0., "enter": "cut", "exit": "cut",
            "enter_duration": .4, "exit_duration": .4, "fade_in": 0., "fade_out": 0.,
            "distance": 12., "clock": "auto"}
EFFECTS = frozenset({"cut", "fade", "left", "right", "up", "down", "small", "large"})
ENTER_CHOICES = (("cut", "无位移／缩放"), ("left", "从左滑入"),
                 ("right", "从右滑入"), ("up", "从上滑入"),
                 ("down", "从下滑入"), ("small", "由小放大"), ("large", "由大缩小"))
EXIT_CHOICES = (("cut", "无位移／缩放"), ("left", "向左滑出"),
                ("right", "向右滑出"), ("up", "向上滑出"),
                ("down", "向下滑出"), ("small", "缩小"), ("large", "放大"))


def normalize_timing(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("显示时段设置格式无效。")
    result = {**DEFAULTS, **value}
    for key, maximum in (("start", 86400), ("end", 86400), ("enter_duration", 60),
                         ("exit_duration", 60), ("fade_in", 60), ("fade_out", 60), ("distance", 80)):
        number = result[key]
        if type(number) not in (int, float) or not math.isfinite(number) or not 0 <= number <= maximum:
            raise ValueError("显示时段的时间／运动幅度必须是范围内的有限数值。")
        result[key] = float(number)
    # Old pure-fade settings remain readable. Motion choices no longer imply
    # opacity changes; the two fade durations own alpha independently.
    for phase, fade in (("enter", "fade_in"), ("exit", "fade_out")):
        if result[phase] == 'fade':
            result[phase] = 'cut'
            result[fade] = result[phase+'_duration']
    if result["end"] and result["end"] <= result["start"]:
        raise ValueError("显示时段的结束秒必须大于开始秒；0表示直到视频结束。")
    if result["enter"] not in EFFECTS or result["exit"] not in EFFECTS:
        raise ValueError("显示时段的出入场方式无效。")
    if result["clock"] not in {"auto", "restart", "global"}:
        raise ValueError("显示时段的素材时钟无效。")
    return result


@dataclass(frozen=True)
class ShowWindow:
    start: float
    end: float
    enter: str
    exit: str
    enter_duration: float
    exit_duration: float
    distance: float
    clock: str
    fade_in: float = 0.
    fade_out: float = 0.

    def source_duration(self, video_duration):
        return self.end - self.start if self.clock == "restart" else video_duration


def resolve_window(value, duration, *, automatic_clock="restart", report=None):
    settings = normalize_timing(value)
    if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400:
        raise ValueError("显示时段缺少有效的视频时长。")
    end = min(settings["end"] or duration, duration)
    start = settings["start"]
    if start >= end:
        raise ValueError(f"显示开始为{start:g}秒，但视频只有{duration:g}秒，没有可显示的时段。")
    if settings["end"] > duration and report:
        report(f"显示时段：结束超过视频长度，按视频末尾{duration:g}秒结束。", None)
    enter = 0. if settings["enter"] == "cut" else settings["enter_duration"]
    exit = 0. if settings["exit"] == "cut" else settings["exit_duration"]
    span = end - start
    if enter + exit > span:
        # Keep a short fully-visible hold even when the caller supplied a tiny window.
        factor = span * .9 / (enter + exit)
        enter, exit = enter * factor, exit * factor
        if report:
            report("显示时段太短，已按比例缩短出入场动画，保留完整显示阶段。", None)
    fade_in, fade_out = settings['fade_in'], settings['fade_out']
    if fade_in + fade_out > span:
        factor = span * .9 / (fade_in + fade_out)
        fade_in, fade_out = fade_in * factor, fade_out * factor
        if report: report('显示时段太短，已按比例缩短淡入淡出，保留完整显示阶段。', None)
    clock = automatic_clock if settings["clock"] == "auto" else settings["clock"]
    if clock not in {"restart", "global"}:
        raise ValueError("显示时段的默认素材时钟无效。")
    return ShowWindow(start, end, settings["enter"], settings["exit"], enter, exit,
                      settings["distance"] / 100, clock, fade_in, fade_out)


def transform_at(window, time, *, bounds=(0., 0., 1., 1.), center=(.5, .5), margin=(0., 0.)):
    """Design-preview counterpart of add_timed_plane's fade/easing expressions."""
    if type(time) not in (int, float) or not math.isfinite(time):
        raise ValueError('动画快览时间无效。')
    if time < window.start or time >= window.end:
        return 0., 1., 0., 0.
    incoming = max(0., min(1., (time-window.start)/window.enter_duration)) if window.enter_duration else 1.
    outgoing = max(0., min(1., (time-window.end+window.exit_duration)/window.exit_duration)) if window.exit_duration else 0.
    fade_in = max(0., min(1., (time-window.start)/window.fade_in)) if window.fade_in else 1.
    fade_out = max(0., min(1., (time-window.end+window.fade_out)/window.fade_out)) if window.fade_out else 0.
    opacity, scale, x, y = fade_in*(1-fade_out), 1., 0., 0.
    phases = ((window.enter, (1-incoming)**3), (window.exit, outgoing**3))
    for mode, progress in phases:
        if mode == 'small': scale -= window.distance*progress
        elif mode == 'large': scale += window.distance*progress
    # Geometry is normalized to the canvas, after source motion but before the
    # show-window scale. Expand around the same component pivot as FFmpeg.
    left, top, right, bottom = (center[i % 2]+(n-center[i % 2])*scale for i,n in enumerate(bounds))
    for mode, progress in phases:
        if mode == 'left': x -= max(window.distance, right+margin[0])*progress
        elif mode == 'right': x += max(window.distance, 1-left+margin[0])*progress
        elif mode == 'up': y -= max(window.distance, bottom+margin[1])*progress
        elif mode == 'down': y += max(window.distance, 1-top+margin[1])*progress
    return opacity, scale, x, y


def add_timed_plane(filters, plane, label, width, height, duration, fps, window, *, center=None, raw_object=False,
                    vertical_movement='0', raw_anchor=(.5, .5), follow='', hold_end=False):
    """Input is a full-canvas RGBA layer on its source clock; output is global RGBA.

    Entrance/exit affect only this plane. The full-canvas output continues before
    and after it, so disabling/fading an element cannot blacken or trim the video.
    Animation expressions are compiled from enums and checked numbers, not user code.
    """
    if not isinstance(window, ShowWindow):
        raise TypeError("出入场需要已解析的显示时段。")
    cx, cy = center or (width / 2, height / 2)
    if not all(math.isfinite(n) for n in (cx, cy)):
        raise ValueError("出入场中心坐标无效。")
    effect = [f"setpts=PTS-STARTPTS+{window.start if window.clock == 'restart' else 0:.9f}/TB",
              "format=rgba"]
    # Cubic ease-out for entering; ease-in for exiting. Fade itself stays linear.
    incoming = (f"pow(1-clip((t-{window.start:.9f})/{window.enter_duration:.9f},0,1),3)"
                if window.enter_duration else "0")
    outgoing = (f"pow(clip((t-{window.end-window.exit_duration:.9f})/{window.exit_duration:.9f},0,1),3)"
                if window.exit_duration else "0")
    scale = []
    phases = ((window.enter, incoming), (window.exit, outgoing))
    for mode, progress in phases:
        if mode in {"small", "large"}:
            sign = -1 if mode == "small" else 1
            scale.append(f"{sign*window.distance:.9f}*({progress})")
    factor = "1+" + "+".join(scale) if scale and window.distance else '1'
    if scale and window.distance:
        base_w, base_h = ('iw', 'ih') if raw_object else (str(width), str(height))
        effect.append(f"scale=w='max(2,round({base_w}*({factor})/2)*2)':"
                      f"h='max(2,round({base_h}*({factor})/2)*2)':eval=frame")
    # Alpha fading must be after the animated resize (avoid bicubic ringing),
    # but FFmpeg 9.1's fade rejects variable-size inputs. Apply it after
    # compositing onto the fixed-size transparent canvas, on the global clock.
    fades = []
    if window.fade_in:
        fades.append(f"fade=t=in:st={window.start:.9f}:d={window.fade_in:.9f}:alpha=1")
    if window.fade_out:
        fades.append(f"fade=t=out:st={window.end-window.fade_out:.9f}:d={window.fade_out:.9f}:alpha=1")
    filters.append(f"[{plane}]" + ",".join(effect) + f"[{label}_moving]")
    filters.append(f"color=c=black@0:s={width}x{height}:r={float(fps):.9f}:d={duration:.9f},"
                   f"format=rgba[{label}_blank]")
    # Compensate scaling around the object's center, not the video corner.
    xx = f"{cx:.9f}*(1-overlay_w/{width})"
    yy = f"{cy:.9f}*(1-overlay_h/{height})"
    if raw_object:
        import re
        movement = re.sub(r'\bt\b', f'(t-{window.start:.9f})', vertical_movement) if window.clock == 'restart' else vertical_movement
        ax, ay = raw_anchor
        if not all(math.isfinite(n) and 0 <= n <= 1 for n in (ax, ay)): raise ValueError('素材定位点无效。')
        xx = f'{cx:.9f}-overlay_w/2' if ax == .5 else f'{cx:.9f}-{ax:.9f}*overlay_w'
        yy = (f'{cy:.9f}-overlay_h/2' if ay == .5 else f'{cy:.9f}-{ay:.9f}*overlay_h')+f'+({movement})*({factor})'
    base_x, base_y = xx, yy
    # Use the actual post-scale rectangle. A canvas percentage alone leaves
    # large/off-centre objects partly visible at the first frame. Two pixels
    # cover overlay integer rounding and the antialiased edge in Qt.
    for mode, progress in phases:
        if mode == 'left':
            travel = f'max({width*window.distance:.9f},({base_x})+overlay_w+2)'
            xx += f'-({travel})*({progress})'
        elif mode == 'right':
            travel = f'max({width*window.distance:.9f},{width}-({base_x})+2)'
            xx += f'+({travel})*({progress})'
        elif mode == 'up':
            travel = f'max({height*window.distance:.9f},({base_y})+overlay_h+2)'
            yy += f'-({travel})*({progress})'
        elif mode == 'down':
            travel = f'max({height*window.distance:.9f},{height}-({base_y})+2)'
            yy += f'+({travel})*({progress})'
    if follow:
        yy += f'+({follow})'
    enabled = (f"gte(t,{window.start:.9f})" if window.end >= duration - 1e-6
               else f"gte(t,{window.start:.9f})*lt(t,{window.end:.9f})")
    eof_opt = "eof_action=repeat:repeatlast=1" if hold_end else "eof_action=pass:repeatlast=0"
    composited = f"{label}_composited" if fades else label
    filters.append(f"[{label}_blank][{label}_moving]overlay=x='{xx}':y='{yy}':eval=frame:"
                   f"enable='{enabled}':format=auto:{eof_opt}[{composited}]")
    if fades:
        filters.append(f"[{composited}]" + ",".join(fades) + f"[{label}]")
    return label
