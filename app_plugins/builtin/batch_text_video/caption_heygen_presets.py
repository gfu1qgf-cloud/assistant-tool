"""Editable caption looks inspired by HeyGen's public caption examples."""
from .caption_modern_presets import preset

CATEGORY = 'HeyGen 风格'


def look(name, *, style, layer=None, sample=None):
    value = preset('HeyGen · ' + name, CATEGORY, style=style, layer=layer)
    if sample:
        value['sample'] = sample
    return value


PRESETS = {
    'heygen:red_follow': look('红框跟词', style={
        'font_family': 'Open Sans', 'font_weight': 750, 'fontsize': 81,
        'color_text': '#FFFDFC', 'color_outline': '#161014', 'border_width': 2.5,
        'dynamic_box': True, 'color_high_bg': '#B51432', 'opacity_high_bg': 255,
        'dynamic_radius': 6, 'high_padding': 11,
    }, layer={'caption_per_line': 4, 'word_spacing': 12}),
    'heygen:karaoke_pill': look('浅底卡拉 OK', style={
        'font_weight': 650, 'fontsize': 67, 'color_text': '#233052',
        'use_stroke': False, 'opacity_shadow': 0,
        'use_box': True, 'color_bg': '#F4F2FC', 'opacity_bg': 250,
        'box_radius': 50, 'box_padding_x': 24, 'box_padding_y': 11,
        'box_adaptive_width': True, 'karaoke_highlight': True, 'color_high': '#9A206C',
    }, layer={'caption_per_line': 4, 'word_spacing': 9}),
    'heygen:word_slam': look('冲击大字', style={
        'font_family': 'Impact', 'fontsize': 154, 'font_weight': 900, 'text_transform': 'uppercase',
        'color_text': '#FFD85D', 'color_outline': '#24160B', 'border_width': 6,
        'only_show_active_word': True, 'anim_in_type': 'pop', 'anim_in_duration': .18,
        'pop_start': .48, 'pop_peak': 1.18,
    }, layer={'caption_display_mode': 'word', 'caption_words': 1, 'caption_per_line': 1},
        sample=('Teraz príde zmena', .55)),
    'heygen:playful_bounce': look('软糖弹字', style={
        'font_family': 'Arial', 'fontsize': 89, 'font_weight': 800,
        'color_text': '#FFDBED', 'color_outline': '#661F56', 'border_width': 5,
        'anim_in_type': 'word_pop_random_pulse', 'word_pop_random_pulse_duration': .26,
        'word_pop_random_pulse_min_scale': .82, 'word_pop_random_pulse_max_scale': 1.16,
        'dynamic_box': True, 'color_high_bg': '#8434A3', 'opacity_high_bg': 255,
        'dynamic_radius': 14, 'high_padding': 13, 'dyn_box_anim': True,
        'dyn_box_anim_duration': .18, 'dyn_box_anim_overshoot': 1.09,
    }, layer={'caption_display_mode': 'word', 'caption_per_line': 3, 'word_spacing': 16}),
    'heygen:neon_glow': look('蓝粉霓虹', style={
        'fontsize': 84, 'color_text': ['#FFF2FC', '#80F6FF'],
        'color_outline': '#281535', 'border_width': 2.5,
        'anim_in_type': 'holy_glow', 'anim_in_duration': .18,
        'holy_glow_color': '#F92DBB', 'holy_glow_radius': 8,
    }, layer={'caption_per_line': 4}),
    'heygen:editorial': look('杂志衬线', style={
        'font_family': 'Cinzel', 'bold': False, 'italic': True, 'fontsize': 86,
        'color_text': '#FFF3DB', 'color_outline': '#281E27', 'border_width': 1.5,
        'karaoke_highlight': True, 'color_high': '#FFC978',
        'anim_in_type': 'fade', 'anim_in_duration': .16,
    }, layer={'caption_per_line': 3, 'caption_first_line_emphasis': True,
              'caption_first_line_scale': 1.20, 'caption_first_line_bold': False, 'word_spacing': 12},
        sample=('Každý deň začína novou nádejou', 1.2)),
    'heygen:headline': look('首行粗体', style={
        'font_family': 'Open Sans', 'fontsize': 72, 'font_weight': 450,
        'color_text': '#F4FAFF', 'color_outline': '#19273B', 'border_width': 2,
        'use_box': True, 'color_bg': '#162339', 'opacity_bg': 214,
        'box_adaptive_width': True, 'box_radius': 9, 'box_padding_x': 18, 'box_padding_y': 9,
    }, layer={'caption_per_line': 2, 'caption_first_line_emphasis': True,
              'caption_first_line_scale': 1.27, 'caption_first_line_bold': True},
        sample=('NOVÝ ZAČIATOK každý deň', .85)),
    'heygen:slide': look('青色滑入', style={
        'fontsize': 88, 'color_text': '#B5FFF4', 'color_outline': '#073A3F',
        'border_width': 4, 'only_show_active_word': True,
        'anim_in_type': 'slide_right', 'anim_in_duration': .24,
        'anim_out_type': 'fade', 'anim_out_duration': .09,
    }, layer={'caption_display_mode': 'word', 'caption_words': 1, 'caption_per_line': 1},
        sample=('Sprav prvý krok', .70)),
    'heygen:rgb_offset': look('红蓝错位', style={
        'font_family': 'Consolas', 'fontsize': 81, 'text_transform': 'uppercase',
        'color_text': '#FFF8FF', 'color_outline': '#26223B', 'border_width': 2,
        'stroke_expand_enabled': True, 'stroke_expand_layers': 1,
        'stroke_expand_step': 3, 'stroke_expand_feather': 0,
        'stroke_expand_colors': ['#0A98B0'],
        'color_shadow': '#C6225B', 'opacity_shadow': 255,
        'shadow_blur': 0, 'shadow_offset_x': 5, 'shadow_offset_y': 3,
    }, layer={'caption_per_line': 4, 'word_spacing': 12}),
    'heygen:gradient_bounce': look('日落渐变', style={
        'fontsize': 96, 'font_weight': 800, 'color_text': ['#FFF2AE', '#FF87A3'],
        'color_outline': '#48223C', 'border_width': 4,
        'anim_in_type': 'lzx_word_pop', 'anim_in_duration': .22, 'lzx_pop_scale': 1.10,
    }, layer={'caption_display_mode': 'word', 'caption_per_line': 3},
        sample=('Božia láska dáva nádej', .86)),
    'heygen:terminal': look('终端打字', style={
        'font_family': 'Consolas', 'fontsize': 73, 'color_text': '#A0FFBA',
        'use_stroke': False, 'opacity_shadow': 0,
        'use_box': True, 'color_bg': '#10231B', 'opacity_bg': 246,
        'box_radius': 5, 'box_padding_x': 22, 'box_padding_y': 11, 'box_adaptive_width': True,
    }, layer={'caption_display_mode': 'char', 'caption_cursor': True, 'caption_cursor_mode': 'bar',
              'caption_cursor_width': 3, 'caption_cursor_color': '#A0FFBA',
              'caption_per_line': 4, 'word_spacing': 10}, sample=('Načítavam nový príbeh', .78)),
    'heygen:accent': look('青光着重', style={
        'fontsize': 83, 'font_weight': 700, 'color_text': '#FCFDFF',
        'color_outline': '#101F38', 'border_width': 3, 'karaoke_highlight': True,
        'color_high': '#6CF6FF', 'use_underline': True, 'color_underline': '#34A4BE',
    }, layer={'caption_per_line': 4, 'word_spacing': 12}),
}
