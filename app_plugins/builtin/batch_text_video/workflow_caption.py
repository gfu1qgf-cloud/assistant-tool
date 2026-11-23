"""Full caption adapter: a plain deferred plan, compiled only at settlement."""
import copy
import json
from pathlib import Path
import re
from uuid import uuid4

from qt_compat import QtCore, QtGui
from model.node_workflow.contracts import FilterOperation, SubtitleTrack
from model.node_workflow.operations import validate_subtitle


def normalize_node_caption(value):
    from .layers import normalize_layers
    if not isinstance(value, dict) or value.get("kind") != "caption":
        raise ValueError("节点的字幕设置必须是字幕组件。")
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > 524288:
        raise ValueError("字幕组件设置超过512KB。")
    layer = copy.deepcopy(value)
    if layer.get("caption_timing", "task") not in {"task", "uniform"}:
        raise ValueError("字幕节点只使用输入字幕；请选择原时间戳或匀速动画。")
    layer.update(source="voice", source_file="", caption_file="", sequence_items=[],
                 caption_timing=layer.get("caption_timing", "task"))
    return next(item for item in normalize_layers([layer]) if item["kind"] == "caption")


def prepare_caption(_task, params, _services):
    if params.get("caption") is not None:
        layer=normalize_node_caption(params["caption"])
        if QtGui.QGuiApplication.instance() is None:
            raise ValueError("动态字幕需要程序的字体环境，请从主程序执行工作流。")
        if QtCore.QThread.currentThread() != QtGui.QGuiApplication.instance().thread():
            raise ValueError("字幕字体准备必须在主线程完成。")
        # Application-font registration is GUI-thread work, not worker work.
        from .layout import ensure_fonts
        ensure_fonts()
        from .caption_rotation import active,prepare_node as prepare_rotation
        if active(layer):return prepare_rotation(layer,_services)
        from .cursor_pool import prepare_node
        return prepare_node(layer,_services)
    return {}


def validate_caption_parameters(params):
    from .text_colors import normalize_color
    from .text_color_contrast import SETTING, THRESHOLD
    normalize_color({key: params[key] for key in (SETTING, THRESHOLD) if params.get(key) is not None})
    if 'color_rules' in params:
        from .palette_rules import normalize
        normalize(params['color_rules'])
    if params.get("caption") is not None:
        normalize_node_caption(params["caption"])


def subtitle_words(asset, duration, uniform=False):
    from .captions import read_task_subtitle, validate_words, uniform_word_timings, word_srt_timings
    validate_subtitle(asset, duration)
    if isinstance(asset, SubtitleTrack):
        words = [{"text": word, "start": cue.start, "end": cue.end, "cue": index}
                 for index, cue in enumerate(asset.cues) for word in re.findall(r"\S+", cue.text)]
        if asset.timing == 'word_aligned' and not uniform:
            for word in words: word.pop('cue', None)
        words = validate_words(words, duration)
    else:
        words = read_task_subtitle(asset.path, duration)
    return uniform_word_timings(words, duration) if uniform else word_srt_timings(words)


def compile_caption(operation, directory, context, video_info, *, timing=None):
    from .captions import write_caption_ass
    from .caption_styles import uses_style_renderer
    if QtGui.QGuiApplication.instance() is None:
        raise ValueError("动态字幕缺少字体环境；不会在后台线程创建Qt窗口。")
    options, assets = dict(operation.options), dict(operation.assets)
    if (set(options) != {"layer"} or set(assets) not in ({"filename"},{"filename","cursor_image"})
            or not isinstance(options["layer"], str) or len(options["layer"].encode("utf-8")) > 65536):
        raise ValueError("动态字幕操作格式无效。")
    layer = normalize_node_caption(json.loads(options["layer"]))
    from .caption_cursor import image_enabled
    if image_enabled(layer):
        ref=assets.get('cursor_image')
        if ref is None:raise ValueError('图片光标缺少资源快照，请重新提交节点。')
        ref.verify()
        if Path(ref.path).resolve()!=Path(layer['caption_cursor_image']).resolve():raise ValueError('光标资源与字幕设置不一致。')
    from .palette_rules import node_scope, node_palette_scope
    from .text_colors import resolve_colors
    layer = resolve_colors([layer], node_scope(context), palette_scope=node_palette_scope(context))[0]
    context.report(f"字幕节点：每组最多{layer['caption_words']}词，每行最多{layer['caption_per_line']}词；使用输入字幕时间。", None)
    context.check_canceled()
    words = subtitle_words(assets["filename"], video_info["duration"], layer["caption_timing"] == "uniform")
    if layer["caption_timing"] == "uniform":
        context.report("字幕：按输入字幕块近似均分词时间（匀速动画，不调用模型）", None)
    stream = video_info["video"]
    width, height = stream.get("display_width", stream["width"]), stream.get("display_height", stream["height"])
    name = "caption_" + uuid4().hex + ".ass"
    path = Path(directory) / name
    if layer["enabled"] and layer["opacity"] > 0:
        from .caption_ass_stream import checking
        with checking(context.check_canceled):
            write_caption_ass(path, words, layer, width, height, video_info["duration"])
    else:
        return (FilterOperation("字幕已禁用", operation.video, "null"),)
    context.check_canceled()
    assets["filename"].verify()
    from .caption_clip import geometry as clip_geometry
    soft_clip=clip_geometry(layer,width,height) is not None
    cursor=path.with_suffix('.cursor.json').is_file()
    from .layer_transform import angle
    rotated = bool(angle(layer))
    from .layer_timing import active
    from .caption_resources import ass_filter,FONT_FOLDER
    if active(layer) and not (timing or soft_clip or cursor or rotated):
        # Keep libass blending onto the original canvas. Rendering semi-opaque
        # text onto a new transparent plane would change its coverage/brightness.
        from model.node_workflow.contracts import VideoFilterFragment
        from .captions import filter_path
        from .layer_timing import begin_gate, end_gate
        filters=[]
        source, output, _ = begin_gate(filters, 'input', 'output', layer, video_info['duration'])
        format_filter = 'format=rgba,' if uses_style_renderer(layer) else ''
        filters.append(f'[{source}]{format_filter}{ass_filter(path)}[{output}]')
        end_gate(filters, 'output', layer, video_info['duration'])
        return (VideoFilterFragment(operation.video, (), tuple(filters)),)
    if timing or soft_clip or cursor or rotated:
        from .workflow_timing import caption_plane
        return caption_plane(operation, name, "ass", "", context, video_info, timing,
                             center=(width*layer['x']/100, height*layer['y']/100),
                             clip_layer=layer if soft_clip or cursor or rotated or active(layer) else None,directory=directory)
    if (path.parent/FONT_FOLDER).is_dir():
        from model.node_workflow.contracts import VideoFilterFragment
        prefix='format=rgba,' if uses_style_renderer(layer) else ''
        return (VideoFilterFragment(operation.video,(),(f'[input]{prefix}{ass_filter(path)}[output]',)),)
    native = (FilterOperation(operation.title, operation.video, "ass", (("filename", name),)),)
    # Exactly the full-chroma blending used by the existing batch renderer.
    return ((FilterOperation("字幕全色彩混合", operation.video, "format", (("pix_fmts", "rgba"),)),) + native
            if uses_style_renderer(layer) else native)
