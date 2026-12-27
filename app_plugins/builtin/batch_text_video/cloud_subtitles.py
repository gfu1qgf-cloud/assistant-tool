"""Import public style data into the batch editor's native subtitle settings."""
import copy
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from model.AppDataStorage import data_file

from .caption_style_catalog import STYLE_DEFAULTS


STYLE = 'caption_cloud_style'
IMPORTED = 'caption_cloud_native'
CATEGORIES = ('字幕', '覆层')
CATALOG_FILE = Path(__file__).with_name('cloud_native_catalog.json')
_CODE = re.compile(r'(?:[SO]-[0-9]{1,9}|C-[A-Z0-9]{4,12})\Z')
_HEX = re.compile(r'#[0-9A-Fa-f]{6}\Z')
_SNAPSHOT_WIPES = frozenset('''S-037 S-1058 S-1070 S-124 S-154 S-171 S-266 S-269 S-273 S-275 S-276 S-284
S-287 S-309 S-351 S-353 S-356 S-357 S-359 S-362 S-363 S-365 S-368 S-369 S-371 S-374 S-375 S-377 S-380 S-381
S-383 S-386 S-387 S-389 S-392 S-393 S-395 S-398 S-399 S-401 S-404 S-405 S-407 S-410 S-451 S-459 S-562 S-563
S-565 S-566 S-568 S-572 S-574 S-575 S-580 S-598 S-616 S-864 S-912'''.split())

_MOTION_EQUIVALENTS = {
    'box_wipe': 'slide_up', 'feather_wipe': 'blur_sharp', 'speech_feather_wipe': 'blur_sharp',
    'underline_sweep': 'slide_right', 'underline_brush_draw': 'slide_right', 'wipe': 'slide_right',
    'three_word_focus_stack': 'word_pop_random_pulse', 'line_focus': 'fade', 'word_stack_radiant': 'holy_glow',
    'rolling_quill_karaoke': 'floating', 'rolling_rainbow_karaoke': 'fade', 'rolling_word_escalator': 'slide_up',
    'kinetic_glow_stack': 'holy_glow', 'sticker_word_zoom': 'letter_jump', 'zoom_bounce': 'pop',
    'gold_foil_emboss_card': 'pop', 'extruded_3d_flip': 'pop', 'extruded_3d_gold': 'holy_glow',
    'gold_bar_editorial_pop': 'pop', 'saber_light_trace': 'holy_glow', 'liquid_molten_gold': 'floating',
    'aura_cloud_glow': 'holy_glow', 'neon_flip_bloom': 'word_pop_random_pulse',
    'particle_morph_gold': 'blur_sharp', 'whip_streak_sticker': 'slide_left', 'motion_blur_whip_slam': 'slide_left',
    'magnetic_wave_karaoke': 'floating', 'ae_magnetic_karaoke': 'char_bounce', 'ae_jelly_cascade': 'word_pop_random_pulse',
    'ae_brush_reveal': 'slide_right', 'ae_3d_extrude': 'pop', 'ae_whip_slam': 'slide_left',
    'ae_gold_sweep': 'holy_glow', 'ae_holy_rays': 'holy_glow', 'ae_saber_glow': 'holy_glow',
    'ae_particle_sparkle': 'flash_highlight', 'ae_split_curtain': 'slide_up', 'ae_prism_wave': 'floating', 'ae_swing_drop': 'slide_down',
    'char_wave': 'char_bounce', 'char_wave_pop': 'char_bounce', 'char_float_up': 'slide_up',
    'char_pop_elastic': 'word_pop_random_pulse', 'char_squash_bounce': 'char_bounce',
    'char_center_spread': 'pop', 'char_drop_bounce': 'slide_down', 'char_mist_blur_dissolve': 'blur_sharp',
}

_RANGES = {
    'fontsize': (8, 200), 'font_weight': (100, 900), 'line_spacing': (.8, 3),
    'letter_spacing': (-30, 30), 'word_spacing': (-20, 80), 'border_width': (0, 80),
    'shadow_offset_x': (-100, 100), 'shadow_offset_y': (-100, 100), 'rotation': (-180, 180),
    'wrap_width_percent': (1, 100), 'pos_x': (0, 1), 'pos_y': (0, 1),
    'lzx_pop_scale': (1, 2), 'high_offset_y': (-150, 150), 'dynamic_box_stroke_width': (0, 30),
    'scrolling_visible_lines': (1, 5), 'scatter_max_words': (1, 12), 'metronome_bpm': (1, 300),
    'stroke_expand_layers': (1, 6), 'speed_trail_layers': (1, 8),
    'text_depth_size': (0, 80), 'text_depth_angle': (0, 360), 'text_depth_opacity': (0, 100),
    'floating_period': (.1, 30), 'holy_glow_period': (.1, 30),
}
for _name in ('opacity_bg', 'opacity_outline', 'opacity_shadow', 'opacity_high_bg', 'speed_trail_opacity'):
    _RANGES[_name] = (0, 255)
for _name in ('scrolling_opacity_context', 'scatter_accum_prob', 'ambient_glow_opacity',
              'ambient_dark_opacity', 'global_mask_opacity', 'opacity_text_global'):
    _RANGES[_name] = (0, 1)
for _name in ('box_padding_x', 'box_padding_y', 'high_padding', 'box_radius', 'dynamic_radius',
              'box_blur', 'shadow_blur', 'floating_amplitude', 'char_bounce_height', 'holy_glow_radius'):
    _RANGES[_name] = (0, 150)
_BOUNDS_PAIRS = (('scatter_min_scale', 'scatter_max_scale'),
                 ('word_pop_random_min_scale', 'word_pop_random_max_scale'),
                 ('word_pop_random_pulse_min_scale', 'word_pop_random_pulse_max_scale'),
                 ('block_scale_min', 'block_scale_max'), ('scatter_min_rotate', 'scatter_max_rotate'))
for _name in ('pop_start', 'pop_peak', 'letter_jump_scale', 'dyn_box_anim_overshoot',
              *(k for pair in _BOUNDS_PAIRS[:-1] for k in pair)):
    _RANGES[_name] = (.1, 3)


def normalize_code(value):
    if not isinstance(value, str):
        raise ValueError('字幕样式编号无效。')
    code = value.strip().upper()
    if code and not _CODE.fullmatch(code):
        raise ValueError('字幕样式编号无效。')
    return code


def _number(value, default, low, high):
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    return min(high, max(low, n)) if math.isfinite(n) else default


def _palette(value):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:8]:
        color = str(item).strip()
        if re.fullmatch(r'[0-9a-fA-F]{6}', color):
            color = '#' + color
        if _HEX.fullmatch(color):
            result.append(color.lower())
    return result


def _native_effects(raw):
    from .caption_styles import ANIMATIONS, COLOR_KEYS
    effects = {'styled_layout': True, 'box_follow_motion': True}
    for key, default in STYLE_DEFAULTS.items():
        if key not in raw:
            continue
        value = raw[key]
        if key in COLOR_KEYS:
            palette = _palette(value)
            if palette:
                effects[key] = palette if isinstance(default, list) and key != 'text_depth_color' else ','.join(
                    palette[:1] if key == 'text_depth_color' else palette)
        elif isinstance(default, bool):
            if type(value) is bool or type(value) is int and value in (0, 1):
                effects[key] = bool(value)
        elif isinstance(default, (int, float)) and type(value) is not bool:
            low, high = _RANGES.get(key, (0, 5) if key.endswith('_duration') else (-10000, 10000))
            number = _number(value, default, low, high)
            effects[key] = round(number) if isinstance(default, int) else number
        elif isinstance(default, str) and isinstance(value, str) and 0 < len(value) <= 200:
            effects[key] = value
    if 'opacity_high_bg' in effects and 0 <= effects['opacity_high_bg'] <= 1:
        effects['opacity_high_bg'] *= 255
    if raw.get('shadow') is False:
        effects.update(shadow_blur=0, shadow_offset_x=0, shadow_offset_y=0, opacity_shadow=0)
    source_motion = raw.get('anim_in_type', 'fade')
    reveal = 'char' if source_motion in {'typewriter', 'zoom_typewriter'} else 'line' if source_motion == 'bullet_reveal' else 'group'
    if raw.get('fullpage_typewriter'):
        reveal = raw.get('fullpage_typewriter_reveal_type', 'char')
    effects['anim_in_type'] = source_motion if source_motion in ANIMATIONS else _MOTION_EQUIVALENTS.get(source_motion, 'none')
    effects['anim_out_type'] = raw.get('anim_out_type', 'fade')
    if effects['anim_out_type'] not in ANIMATIONS:
        effects['anim_out_type'] = 'fade'
    effects['text_transform'] = 'uppercase' if raw.get('uppercase') else effects.get('text_transform', 'none')
    if effects['text_transform'] not in {'none', 'uppercase', 'lowercase', 'smallcaps'}:
        effects['text_transform'] = 'none'
    if len(_palette(raw.get('color_text'))) > 1:
        effects.setdefault('text_gradient_enabled', True)
    source_width = effects.get('border_width', STYLE_DEFAULTS['border_width'])
    if source_width > 15:
        effects['border_width'] = 15
        if effects.get('use_stroke', True) and not effects.get('stroke_expand_enabled'):
            effects.update(stroke_expand_enabled=True, stroke_expand_layers=1, stroke_expand_step=source_width-15,
                           stroke_expand_colors=_palette(effects.get('color_outline')) or ['#000000'])
    for lo, hi in _BOUNDS_PAIRS:
        a, b = effects.get(lo, STYLE_DEFAULTS[lo]), effects.get(hi, STYLE_DEFAULTS[hi])
        if a > b:
            effects[lo], effects[hi] = b, a
    return effects, reveal, source_motion


def _section(style, name):
    data = style.get(name)
    return data if isinstance(data, dict) else {}


def _common_fields(style):
    font, colors, layout = (_section(style, name) for name in ('typography', 'colors', 'layout'))
    values = {'font_family': font.get('font_family'), 'fontsize': font.get('fontsize_1080p'),
        'bold': font.get('bold'), 'italic': font.get('italic'), 'uppercase': font.get('uppercase'),
        'letter_spacing': font.get('letter_spacing'), 'line_spacing': font.get('line_spacing'),
        'color_text': colors.get('text'), 'color_high': colors.get('highlight'),
        'color_outline': colors.get('outline'), 'border_width': colors.get('outline_width_px'),
        'color_bg': colors.get('box_bg'), 'opacity_bg': colors.get('box_opacity_0_255'),
        'box_radius': colors.get('box_radius_px'), 'pos_x': layout.get('pos_x_norm'), 'pos_y': layout.get('pos_y_norm'),
        'wrap_width_percent': layout.get('wrap_width_percent'), 'text_align': layout.get('text_align')}
    return {key: value for key, value in values.items() if value is not None}


def _overlay_fields(layer, canvas):
    width = _number(canvas.get('width'), 1080, 1, 8192)
    height = _number(canvas.get('height'), 1920, 1, 8192)
    w = _number(layer.get('w'), width*.86, 1, width)
    h = _number(layer.get('h'), height*.42, 1, height)
    size = _number(layer.get('fontsize'), 70, 8, 200)
    body = layer.get('scroll_body_bg_enabled', False)
    color = layer.get('scroll_tw_active_color') or layer.get('scroll_highlight_color') or '#FFD700'
    return dict(font_family=layer.get('font_family', 'Arimo'), fontsize=size,
        font_weight=layer.get('font_weight', 700), bold=layer.get('bold', True), italic=layer.get('italic', False),
        text_align=layer.get('text_align', 'center'), letter_spacing=layer.get('scroll_letter_spacing', 0),
        uppercase=layer.get('scroll_uppercase', False),
        line_spacing=1 + _number(layer.get('line_spacing'), 12, -4, size*1.5)/size,
        color_text=layer.get('color', '#FFFFFF'), color_high=color,
        karaoke_highlight=bool(layer.get('scroll_word_karaoke') or layer.get('scroll_tw_active_highlight')),
        use_stroke=bool(layer.get('use_stroke', False)), border_width=layer.get('stroke_width', 0),
        color_outline=layer.get('stroke_color', '#000000'), shadow=bool(layer.get('shadow_enabled', False)),
        color_shadow=layer.get('shadow_color', '#000000'), opacity_shadow=layer.get('shadow_opacity', 150),
        shadow_blur=layer.get('shadow_blur', 0), shadow_offset_x=layer.get('shadow_offset_x', 0),
        shadow_offset_y=layer.get('shadow_offset_y', 0), use_box=bool(body or layer.get('bg_enabled')),
        color_bg=layer.get('scroll_body_bg_color' if body else 'bg_color', '#000000'),
        opacity_bg=layer.get('scroll_body_bg_opacity' if body else 'bg_opacity', 150),
        box_padding_x=layer.get('scroll_body_bg_pad_h', 12), box_padding_y=layer.get('scroll_body_bg_pad_top', 8),
        box_radius=layer.get('scroll_body_bg_radius' if body else 'bg_radius', 8), box_adaptive_width=bool(body),
        anim_in_type=layer.get('anim_in_type', 'none'), anim_out_type=layer.get('anim_out_type', 'none'),
        pos_x=(_number(layer.get('x'), (width-w)/2, -width, width) + w/2)/width,
        pos_y=(_number(layer.get('y'), (height-h)/2, -height, height) + h/2)/height,
        wrap_width_percent=_number(layer.get('text_width'), w, 1, width)*100/width,
        overlay_height=h*100/height)


def _theme(reference):
    value = reference.casefold()
    for pattern, kind, tint, base in (
        ('雪|冰|霜|冬|snow|frost|ash', 'snow', '#dceeff', '#28364e'),
        ('念珠|灯带|灯串|彩灯|bauble|bokeh|bead|firefly', 'beads', '#ffc476', '#4b142b'),
        ('卷|缎|帘|纸|牌|印|礼带|filigree|holly', 'ribbon', '#ffd797', '#642034'),
        ('十字|圣痕|花窗|圣架|arch|fili|vine', 'frame', '#eac89b', '#381a47'),
        ('弧|旋|星轨|交接|orbit|meteor', 'orbit', '#ffdb96', '#27203d'),
        ('天幕|穹顶|晨曦|光墙|圣光|破晓|ray|light_leak|halo', 'rays', '#ffca78', '#372340'),
        ('火|焰|金|ember|grain|dust|spark|star|mist', 'glints', '#ffd287', '#551e24'),
    ):
        if re.search(pattern, value):
            return kind, tint, base
    return 'glints', '#f6d682', '#332347'


def compile_style(row):
    """Convert public JSON fields to inert values consumed by the native engine."""
    code = normalize_code(row['id'])
    style = row['style']
    advent = style.get('engine') == 'advent-1'
    is_overlay = row['kind'] == 'overlay'
    raw = _common_fields(style)
    visual = _section(style, 'raw_style_params')
    overlays = style.get('layers', ()) if is_overlay else ()
    overlay = next((layer for layer in overlays if layer.get('type') == 'scroll'), None)
    decor = next((layer for layer in overlays if layer.get('type') == 'decor'), None)
    mask = next((layer for layer in overlays if layer.get('type') == 'solid_mask'), None)
    if overlay is not None:
        raw.update(_overlay_fields(overlay, _section(style, 'canvas')))
    raw.update(visual)
    noel = _section(style, 'noel_vi')
    inferred_theme = advent and not noel
    if noel:
        theme_palette = _palette(noel.get('palette'))
        if theme_palette:
            raw.setdefault('color_high', theme_palette[0])
            raw.setdefault('color_bg', theme_palette[-1])
        raw.setdefault('anim_in_type', ('pop', 'holy_glow', 'fade', 'slide_up')[int(_number(noel.get('mode'), 0, 0, 99)) % 4])
    if advent or decor:
        subject = ' '.join(str(value) for value in (row['title'], noel.get('action', ''),
                                                    decor.get('decor_style', '') if decor else ''))
        kind, tint, base = _theme(subject)
        raw.setdefault('color_high', tint)
        raw.update(ornament_enabled=True, ornament_kind=kind, ornament_color=tint,
                   ornament_size=14 if kind in {'snow', 'beads'} else 20,
                   ornament_density=15 if kind == 'snow' else 10)
        if inferred_theme:
            raw.setdefault('fontsize', 76 if is_overlay else 90)
            raw.setdefault('color_text', '#fff4da')
            raw.setdefault('color_outline', base)
            raw.setdefault('anim_in_type', {'beads': 'fade', 'ribbon': 'pop', 'rays': 'holy_glow',
                                             'orbit': 'floating', 'snow': 'slide_down'}.get(kind, 'word_pop_random_pulse'))
            if is_overlay or kind == 'ribbon':
                raw.update(use_box=True, box_adaptive_width=True, color_bg=base, opacity_bg=183, box_radius=20)
    if mask:
        raw.update(global_mask_enabled=True, global_mask_color=mask.get('color', '#000000'),
                   global_mask_opacity=_number(mask.get('opacity'), 80, 0, 255)/255)
    if raw.get('extrude_3d_enabled') or raw.get('anim_in_type') in {'ae_3d_extrude', 'extruded_3d_gold', 'extruded_3d_flip'}:
        raw.update(text_depth_enabled=True, text_depth_size=raw.get('extrude_3d_depth', 10),
                   text_depth_color=raw.get('extrude_3d_color', '#41201B'))
    if raw.get('anim_in_type') in {'underline_sweep', 'underline_brush_draw', 'ae_brush_reveal'}:
        raw.update(use_underline=True, color_underline=raw.get('color_high', '#FFD700'))
    if raw.get('text_gradient_enabled') and _palette(raw.get('text_gradient_colors')):
        raw['color_text'] = raw['text_gradient_colors']
    if raw.get('high_gradient_enabled') and _palette(raw.get('high_gradient_colors')):
        raw['color_high'] = raw['high_gradient_colors']
    effects, reveal, motion = _native_effects(raw)
    if raw.get('box_wipe_enabled') or motion == 'box_wipe':
        effects.update(wipe_enabled=True, wipe_duration=_number(raw.get('anim_in_duration'), .30, 0., 5.))
        if motion == 'box_wipe':
            effects['anim_in_type'] = 'none'
    for target, source in (('row_palette', 'ph_line_colors'), ('row_glow', 'ph_line_glow_colors')):
        if colors := _palette(raw.get(source)):
            effects[target] = colors
    line_scales = raw.get('ph_line_scales') or raw.get('line_scales')
    if isinstance(line_scales, str):
        line_scales = line_scales.split(',')
    if not isinstance(line_scales, list):
        line_scales = {'stairs': [.82, 1., 1.18], 'stack': [1.2, .86, 1.],
                       'focus': [.86, 1.2, .86], 'collage': [1.14, .82, 1.02],
                       'cycle': [.85, 1.05, 1.18]}.get(raw.get('mixed_layout'), [])
    if line_scales:
        effects['row_scales'] = [_number(value, 1., .3, 2.5) for value in line_scales[:8]]
    if overlay and overlay.get('scroll_typewriter_enabled'):
        reveal = overlay.get('scroll_tw_reveal_type', 'word') if overlay.get('scroll_tw_hide_unread') else 'group'
    scrolling = bool((overlay is not None and not overlay.get('scroll_static')) or
                     (advent and is_overlay) or effects.get('scrolling_mode'))
    if scrolling:
        effects['scrolling_mode'] = False  # Existing line-follow viewport owns this movement.
    return dict(id=code, title=str(row['title'])[:250], category=row['category'], effects=effects,
        align=raw.get('text_align') if raw.get('text_align') in {'left', 'center', 'right'} else 'center',
        words=round(_number(raw.get('max_words_per_segment'), 8, 1, 32)),
        per_line=round(_number(raw.get('max_words_per_line'), 6 if is_overlay else 4, 1, 12)),
        height=_number(raw.get('overlay_height'), 62 if scrolling else 43, 10, 100),
        reveal=reveal if reveal in {'group', 'word', 'char', 'line'} else 'group', follow=scrolling,
        clip_feather=_number(overlay.get('feather_top'), 0, 0, 250)/10 if overlay else 0.,
        cursor=bool(overlay and overlay.get('scroll_tw_cursor_enabled')),
        # Advanced combinations and decorations are inventoried separately for visual verification.
        variant='advent' if advent else 'overlay' if is_overlay else 'subtitle', source_motion=str(motion)[:60],
        native_interpretation=bool(inferred_theme or advent or decor or motion in _MOTION_EQUIVALENTS))


@lru_cache(maxsize=1)
def catalog():
    data = json.loads(data_file(CATALOG_FILE).read_text(encoding='utf-8'))
    records = data['items']
    result = {normalize_code(row['id']): row for row in records}
    if len(result) != len(records) or '' in result:
        raise ValueError('原生字幕样式目录有重复或无效编号。')
    from .cloud_subtitle_sync import additions
    result = {**additions(), **result}
    return result


def apply_template(layer, template):
    from .caption_display import preset_defaults
    from .caption_styles import apply_appearance, apply_style, effects
    native = apply_style(layer, 'appear', reset_layout=True)
    native.update(caption_cloud_style=template['id'], caption_cloud_native=True,
        caption_effects=copy.deepcopy(template['effects']), caption_effects_version=1,
        caption_group_colors=False, caption_rotation_enabled=layer.get('caption_rotation_enabled', False))
    parameters = native['caption_effects']
    if template['id'] in _SNAPSHOT_WIPES and 'wipe_enabled' not in parameters:
        parameters.update(wipe_enabled=True, wipe_duration=parameters.get('anim_in_duration', .30))
        if template.get('source_motion') == 'box_wipe':
            parameters['anim_in_type'] = 'none'
    style = effects(native, include_common=False)
    apply_appearance(native, style, reset_layout=True)
    native.update(preset_defaults(native))
    native.update(x=style['pos_x']*100, y=style['pos_y']*100,
        height=template['height'], align=template['align'], caption_words=template['words'],
        caption_per_line=template['per_line'], caption_display_mode=template['reveal'], font_min=8.,
        caption_follow_mode='line' if template['follow'] else 'none', caption_clip_feather=template['clip_feather'])
    if template['follow']:
        native['caption_context_opacity'] = 65.
    if template['cursor']:
        native.update(caption_cursor=True, caption_cursor_color=style['color_high'].split(',')[0])
    return native


def migrate_layer(layer):
    if layer.get(STYLE) and not layer.get(IMPORTED):
        row = catalog().get(layer[STYLE])
        if row is not None:
            layer.update(apply_template(layer, row))


def require_native_layer(layer):
    code = layer.get(STYLE)
    if code and not layer.get(IMPORTED):
        raise ValueError(f'{code} 暂无原生样式，请在「预设 → 样式图库」重新选择。')
