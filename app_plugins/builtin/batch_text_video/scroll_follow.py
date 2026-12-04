"""Follow a scrolling text box's first wrapped row on the composition clock."""
from dataclasses import dataclass
import math

from .layer_timing import bounds
from .scrolling_text import is_scrolling, scroll_geometry, scroll_timing

KEY = 'scroll_follow_target'


def can_follow(layer):
    return layer['kind'] in {'image', 'text', 'title', 'body', 'watermark'} and not is_scrolling(layer)


def target_id(layer):
    identifier = layer['id']
    return identifier.rsplit(':', 1)[0] if layer.get('_watermark_corner') else identifier


def bindings(layers):
    eligible = {target_id(layer) for layer in layers if can_follow(layer)}
    return {layer[KEY]: layer for layer in layers if layer.get(KEY) in eligible
            and layer['enabled'] and layer['opacity'] and is_scrolling(layer) and layer.get('text', '').strip()}


@dataclass(frozen=True)
class FirstRowMotion:
    window: tuple
    timing: tuple
    row: tuple
    height: int
    bleed: int
    vertical_scale: float

    def _position_at(self, local_time):
        start, finish, first, last = self.timing
        progress = min(1., max(0., (local_time-start)/(finish-start)))
        y = math.trunc(first+(last-first)*progress-self.bleed)+self.bleed
        # On either side of the visible row, hold at the boundary it crossed.
        return min(self.height-self.row[0], max(-self.row[1], y))

    def offset_at(self, time):
        begin, end = self.window
        local_time = min(end, max(begin, time))-begin
        return (self._position_at(local_time)-self._position_at(0.))*self.vertical_scale

    def expression(self):
        begin, end = self.window
        start, finish, first, last = self.timing
        time = f'(clip(t,{begin:.9f},{end:.9f})-{begin:.9f})'
        y = (f'(trunc({first:.9f}+({last-first:.9f})*'
             f'clip(({time}-({start:.9f}))/{finish-start:.9f},0,1)-{self.bleed})+{self.bleed})')
        limit = f'clip({y},{-self.row[1]:.9f},{self.height-self.row[0]:.9f})'
        return f'({limit}-({self._position_at(0.):.9f}))*{self.vertical_scale:.9f}'


def motion(layer, assets, duration):
    from .layer_transform import angle
    window = bounds(layer, duration)
    timing = assets.get('timing')
    if timing is None:
        local_duration = window[1]-window[0] or duration
        timing = scroll_timing(layer, local_duration, assets['height'], assets['text_height'],
                               line_bounds=assets['line_bounds'])
    return FirstRowMotion(window, timing, assets['line_bounds'][0], assets['height'], assets['strip_top'],
                          math.cos(math.radians(angle(layer))))


def preview_offsets(layers, width, height, timing):
    if timing is None:
        return {}
    result = {}
    for identifier, source in bindings(layers).items():
        try:
            geometry = scroll_geometry(source, width, height)
            result[identifier] = motion(source, geometry, timing['duration']).offset_at(timing['time'])
        except ValueError:
            continue  # The source text renderer reports the layout error.
    return result
