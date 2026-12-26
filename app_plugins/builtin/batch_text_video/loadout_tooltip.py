"""RPG-style Floating Item Inspector Card ("装备悬浮预览小窗") for batch_text_video."""

from pathlib import Path
import uuid
from qt_compat import QtCore, QtGui, QtWidgets
from .layers import IMAGE_SUFFIXES
from .engine import VIDEO_SUFFIXES
from . import thumbnails


ACCENT_MAP = {
    "sky": "#38BDF8",
    "amber": "#F59E0B",
    "emerald": "#34D399",
    "violet": "#A78BFA",
    "cyan": "#69F7D7",
    "rose": "#FB7185",
    "gold": "#FBBF24",
}

KIND_LABELS = {
    "image": "视觉饰品",
    "text": "文本饰品",
    "watermark": "四角水印",
    "audio_visualizer": "音频波形",
    "node_effect": "节点效果",
    "background": "核心背景",
    "copy": "核心文案",
    "voice": "人声与字幕",
    "music": "背景音乐",
    "rune": "全局符文",
    "empty": "空饰品槽",
}

SOURCE_LABELS = {
    "file": "固定单素材",
    "pool": "素材池自动轮换",
    "sequence": "自定义序列轮换",
    "custom": "固定自定义内容",
    "task": "跟随任务自动匹配",
}


def _pool_name_and_count(state, pool_id, *, default_name="默认图片池", default_key="image_pool"):
    if not pool_id:
        items = state.get(default_key, [])
        return default_name, len(items)
    for pool in state.get("resource_pools", []) or ():
        if isinstance(pool, dict) and pool.get("id") == pool_id:
            return str(pool.get("name") or "自定义池"), len(pool.get("items", []))
    for pool in state.get("shared_music_pools", []) or ():
        if isinstance(pool, dict) and pool.get("id") == pool_id:
            return f"{pool.get('name', '共享音乐池')}（共享）", len(pool.get("items", []))
    return "自定义池", 0


def _timing_summary(layer):
    mode = str(layer.get("time_mode") or layer.get("visibility_mode") or "always")
    start = layer.get("start_sec")
    end = layer.get("end_sec")
    if mode in ("window", "range", "custom") and (start is not None or end is not None):
        s_txt = f"{float(start or 0):.1f}s"
        e_txt = f"{float(end):.1f}s" if end is not None else "结尾"
        return f"生效时段：{s_txt} ～ {e_txt}"
    return ""


def build_accessory_card(layer, state):
    """Build structured RPG tooltip data explaining what an accessory modifies on the video."""
    kind = str(layer.get("kind") or "image")
    enabled = bool(layer.get("enabled", True))
    title = str(layer.get("name") or KIND_LABELS.get(kind, "饰品"))
    accent = {
        "image": "cyan",
        "text": "amber",
        "watermark": "violet",
        "audio_visualizer": "emerald",
        "node_effect": "rose",
    }.get(kind, "cyan")

    opacity = int(round(float(layer.get("opacity", 100))))
    rot = float(layer.get("layer_rotation", 0) or 0)
    x = float(layer.get("x", 50))
    y = float(layer.get("y", 50))
    w = float(layer.get("width", 30))
    h = float(layer.get("height", 30))

    effects = []
    thumb = ""
    preview_text = ""
    stage_box = None
    watermark_corners = None

    media_source = ""
    media_legacy = ""
    text_style = None
    preview_highlight = None
    accent_hex = ACCENT_MAP.get(accent, "#69F7D7")
    hl_prefix = "⏸ 已停用区域 · " if not enabled else "🎯 影响区域 · "

    def _pick_first_media(items):
        for it in items or ():
            if isinstance(it, dict):
                p = str(it.get("path") or "")
                leg = str(it.get("thumbnail") or "")
            else:
                p, leg = str(it or ""), ""
            if p and Path(p).is_file():
                return p, leg
            if leg and Path(leg).is_file():
                return leg, ""
        return "", ""

    if kind == "image":
        stage_box = (x, y, w, h, rot)
        preview_highlight = {
            "mode": "layer",
            "layer_ids": [layer.get("id", "")],
            "boxes": [] if enabled else [(x, y, w, h)],
            "color": accent_hex,
            "disabled": not enabled,
            "label": f"{hl_prefix}{title}",
        }
        raw_path = str(layer.get("path") or "")
        raw_legacy = str(layer.get("thumbnail") or "")
        if raw_path and Path(raw_path).is_file():
            media_source, media_legacy = raw_path, raw_legacy
        elif raw_legacy and Path(raw_legacy).is_file():
            media_source = raw_legacy
        src = str(layer.get("source") or "file")
        effects.append(f"在画面 ({int(round(x))}%, {int(round(y))}%) 叠加视觉层，尺寸约 {int(round(w))}% × {int(round(h))}%")
        if src == "pool":
            pname, pcount = _pool_name_and_count(state, str(layer.get("pool_id") or ""))
            effects.append(f"来源：{SOURCE_LABELS[src]} · 「{pname}」（{pcount} 项）")
            if not media_source:
                pool_items = (
                    state.get("image_pool", [])
                    if not layer.get("pool_id")
                    else next((p.get("items", []) for p in state.get("resource_pools", []) if p.get("id") == layer.get("pool_id")), [])
                )
                media_source, media_legacy = _pick_first_media(pool_items)
        elif src == "sequence":
            seq_items = layer.get("sequence_items", []) or ()
            effects.append(f"来源：{SOURCE_LABELS[src]}（共 {len(seq_items)} 个素材依次切换）")
            if not media_source:
                media_source, media_legacy = _pick_first_media(seq_items)
        else:
            fname = Path(raw_path).name if raw_path else "未指定文件"
            effects.append(f"来源：固定素材 · {fname}")
        if media_source and Path(media_source).suffix.casefold() in IMAGE_SUFFIXES:
            thumb = media_source
        elif media_legacy and Path(media_legacy).suffix.casefold() in IMAGE_SUFFIXES and Path(media_legacy).is_file():
            thumb = media_legacy
        style_bits = [f"不透明度 {opacity}%"]
        if abs(rot) >= 0.5:
            style_bits.append(f"旋转 {rot:+.0f}°")
        if layer.get("chroma_enabled") or layer.get("matting_enabled") or layer.get("key_enabled"):
            style_bits.append("已开启抠像去背")
        if layer.get("blend_mode") and layer.get("blend_mode") != "normal":
            style_bits.append(f"混合模式：{layer.get('blend_mode')}")
        effects.append("画面效果：" + " · ".join(style_bits))

    elif kind == "text":
        stage_box = (x, y, w, h, rot)
        preview_highlight = {
            "mode": "layer",
            "layer_ids": [layer.get("id", "")],
            "boxes": [] if enabled else [(x, y, w, h)],
            "color": accent_hex,
            "disabled": not enabled,
            "label": f"{hl_prefix}{title}",
        }
        raw_text = str(layer.get("text") or layer.get("content") or "").strip()
        preview_text = (raw_text[:48] + "…") if len(raw_text) > 48 else (raw_text or "（动态/绑定文本内容）")
        text_style = {
            "color": str(layer.get("color") or "#FFFFFF"),
            "outline": str(layer.get("outline_color") or "#000000") if float(layer.get("outline_width", 0) or 0) > 0 else "",
            "bg": str(layer.get("background_color") or "#0D172B") if layer.get("background_enabled") else "",
        }
        effects.append(f"在画面 ({int(round(x))}%, {int(round(y))}%) 叠加文本框，区域 {int(round(w))}% × {int(round(h))}%")
        fmin = int(round(float(layer.get("font_min", 26))))
        fmax = int(round(float(layer.get("font_max", 42))))
        font_name = str(layer.get("font") or "默认字体")
        effects.append(f"排版：{font_name} · 字号 {fmin}–{fmax} · 颜色 {layer.get('color', '#FFFFFF')}")
        extras = [f"不透明度 {opacity}%"]
        if float(layer.get("outline_width", 0)) > 0:
            extras.append(f"描边 {int(round(float(layer['outline_width'])))}px")
        if layer.get("shadow_enabled"):
            extras.append("阴影")
        if layer.get("background_enabled"):
            extras.append("底框背景")
        if layer.get("scroll_enabled") or layer.get("scrolling"):
            extras.append("滚动字幕模式")
        effects.append("样式修饰：" + " · ".join(extras))

    elif kind == "watermark":
        corners = []
        corner_map = (("top_left", "左上"), ("top_right", "右上"), ("bottom_left", "左下"), ("bottom_right", "右下"))
        items = layer.get("corners") if isinstance(layer.get("corners"), dict) else {}
        active_keys = set()
        texts = []
        for k, label in corner_map:
            entry = items.get(k) if isinstance(items, dict) else None
            if isinstance(entry, dict) and entry.get("enabled", bool(entry.get("text") or entry.get("path"))):
                corners.append(label)
                active_keys.add(k)
                if entry.get("text"):
                    texts.append(f"{label}:{str(entry['text'])[:10]}")
        watermark_corners = active_keys or {"top_left", "bottom_right"}
        effects.append("在视频角落加印水印：" + (" / ".join(corners) if corners else "四角防盗/品牌标记"))
        if texts:
            preview_text = " · ".join(texts[:2])
        effects.append(f"透明度：{opacity}%（防搬运与账号标识）")

    elif kind == "audio_visualizer":
        stage_box = (x, y, w, h, rot)
        vis_style = str(layer.get("visualizer_style") or layer.get("style") or "柱状频谱")
        effects.append(f"在画面 ({int(round(x))}%, {int(round(y))}%) 叠加实时音频律动波形")
        effects.append(f"区域尺寸：{int(round(w))}% × {int(round(h))}% · 样式：{vis_style}")
        effects.append(f"不透明度：{opacity}%（随人声/音乐节奏实时跳动）")

    elif kind == "node_effect":
        wf_name = str(layer.get("workflow_name") or layer.get("workflow_id") or title)
        effects.append(f"挂载节点后处理工作流：「{wf_name}」")
        effects.append("作用：渲染时对当前视频画面执行自定义节点滤镜／合成特效")
        effects.append(f"混合强度 / 不透明度：{opacity}%")

    if preview_highlight is None:
        if kind == "watermark":
            corner_boxes = []
            corner_map = {"top_left": (25, 7, 44, 8), "top_right": (75, 7, 44, 8), "bottom_left": (25, 93, 44, 8), "bottom_right": (75, 93, 44, 8)}
            corners_dict = layer.get("corners") or {}
            for ckey in (watermark_corners or ()):
                child = corners_dict.get(ckey) if isinstance(corners_dict, dict) else None
                if isinstance(child, dict) and all(k in child for k in ("x", "y", "width", "height")):
                    corner_boxes.append((child["x"], child["y"], child["width"], child["height"]))
                elif ckey in corner_map:
                    corner_boxes.append(corner_map[ckey])
            if corner_boxes:
                preview_highlight = {
                    "mode": "corners",
                    "boxes": corner_boxes,
                    "color": accent_hex,
                    "disabled": not enabled,
                    "label": f"{hl_prefix}{title}",
                }
        elif kind == "audio_visualizer":
            preview_highlight = {
                "mode": "layer",
                "layer_ids": [layer.get("id", "")],
                "boxes": [] if enabled else [(x, y, w, h)],
                "color": accent_hex,
                "disabled": not enabled,
                "label": f"{hl_prefix}{title}",
            }
        elif kind == "node_effect":
            preview_highlight = {
                "mode": "canvas",
                "color": accent_hex,
                "disabled": not enabled,
                "label": f"{hl_prefix}全画面节点特效 · {title}",
            }

    t_sum = _timing_summary(layer)
    if t_sum:
        effects.append(t_sum)

    return {
        "title": title,
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, "饰品"),
        "state": "equipped" if enabled else "disabled",
        "accent": accent,
        "thumb": thumb,
        "media_source": media_source,
        "media_legacy": media_legacy,
        "preview_text": preview_text,
        "text_style": text_style,
        "stage_box": stage_box,
        "watermark_corners": watermark_corners,
        "preview_highlight": preview_highlight,
        "effects": effects,
        "footer": "左键/右键：停用、切换来源或去工坊精调 · 拖拽背包物品到此替换",
    }


def build_core_slot_card(slot_key, snap_entry, state, layers):
    """Build structured RPG tooltip data for the 4 core slots + Rune slot."""
    settings = state.get("settings") or {}
    st = snap_entry.get("state", "empty")
    title = snap_entry.get("title", KIND_LABELS.get(slot_key, "槽位"))
    accent = {"background": "sky", "copy": "amber", "voice": "emerald", "music": "violet", "rune": "gold"}.get(slot_key, "sky")
    accent_hex = ACCENT_MAP.get(accent, "#38BDF8")
    thumb = snap_entry.get("thumb", "")
    media_source = str(snap_entry.get("media_source") or thumb or "")
    media_legacy = ""
    preview_text = ""
    preview_highlight = None
    effects = []

    if slot_key == "background":
        if st == "disabled":
            effects.append("底层背景已关闭：仅使用纯色画布与上层饰品合成")
        elif st == "empty":
            effects.append("尚未装入背景素材：拖入视频或图片即可作为视频底层画面")
        else:
            w = int(settings.get("width", 1080) or 1080)
            h = int(settings.get("height", 1920) or 1920)
            fps = settings.get("fps", 30)
            effects.append(f"提供视频底层全屏画面（输出画幅 {w}×{h} · {fps}fps）")
            bg_pool_id = str(settings.get("background_pool_id") or "")
            if bg_pool_id == "builtin:background":
                effects.append(f"轮换模式：背景池自动轮换（共 {len(state.get('backgrounds', []))} 个素材）")
                if not media_source:
                    for p in state.get("backgrounds", ()):
                        if p and Path(str(p)).is_file():
                            media_source = str(p)
                            break
            elif bg_pool_id:
                pname, pcount = _pool_name_and_count(state, bg_pool_id)
                effects.append(f"轮换模式：自定义池「{pname}」（{pcount} 项）")
                if not media_source:
                    pool = next((p for p in state.get("resource_pools", []) if p.get("id") == bg_pool_id), None)
                    for it in (pool.get("items", []) if pool else ()):
                        p = str(it.get("path", "") if isinstance(it, dict) else it)
                        if p and Path(p).is_file():
                            media_source = p
                            media_legacy = str(it.get("thumbnail", "") if isinstance(it, dict) else "")
                            break
            else:
                effects.append("模式：按队列中每条任务绑定的背景视频／图片渲染")
                if not media_source:
                    for p in state.get("backgrounds", ()):
                        if p and Path(str(p)).is_file():
                            media_source = str(p)
                            break
            dim = float(settings.get("background_dim", 0) or 0)
            if dim > 0:
                effects.append(f"画面压暗：{int(round(dim))}%（提升上层文字可读性）")
        preview_highlight = {
            "mode": "canvas",
            "color": accent_hex,
            "disabled": st == "disabled",
            "label": "⏸ 已关闭底层背景" if st == "disabled" else f"🎯 底层背景 · {title}",
        }
        footer = "拖入视频/图片或背包视觉池即可替换 · 点击切换轮换模式"

    elif slot_key == "copy":
        pool = state.get("copy_pool", [])
        if pool:
            sample = pool[0] if isinstance(pool[0], dict) else {}
            sample_title = str(sample.get("title") or "").strip()
            sample_body = str(sample.get("body") or "").strip()
            preview_text = (sample_title + " — " + sample_body) if sample_title else sample_body
            preview_text = (preview_text[:54] + "…") if len(preview_text) > 54 else preview_text
            effects.append(f"提供批量视频的标题与正文文案（当前共 {len(pool)} 条）")
            with_voice = sum(1 for item in pool if isinstance(item, dict) and item.get("voice_path"))
            if with_voice:
                effects.append(f"其中 {with_voice} 条自带配对人声／字幕路径")
            effects.append("渲染时自动填入画面的「标题」与「正文」文字层")
        else:
            effects.append("尚未导入文案：支持导入任务表格、任务目录或手动添加")
        footer = "拖入任务目录或点击导入文案 · 双击背包文案池可逐条预览"

    elif slot_key == "voice":
        use_voice = bool(settings.get("use_voice"))
        mode = str(settings.get("voice_pool_mode") or "task")
        caps = [l for l in (layers or ()) if isinstance(l, dict) and l.get("kind") == "caption"]
        active_caps = [c for c in caps if c.get("enabled", True)]
        if use_voice:
            effects.append("开启人声配音轨道：成品视频时长将自动跟随人声长度")
            effects.append("人声来源：" + ("人声池自动轮换" if mode == "pool" else "按任务目录自动匹配人声"))
        else:
            effects.append("人声轨道已临时关闭：视频将仅使用背景音乐或静音渲染")
        if active_caps:
            cap_names = "、".join(str(c.get("name") or "动态字幕") for c in active_caps[:2])
            effects.append(f"✨ 已附魔 {len(active_caps)} 层动态字幕：{cap_names}（自动对齐人声时间轴）")
        elif caps:
            effects.append(f"✨ 已有 {len(caps)} 层动态字幕，但当前全部处于停用状态")
        else:
            effects.append("✨ 尚未附魔字幕：点击右下角「字」菱形宝石可一键添加动态字幕")
        footer = "点击主槽开关人声 · 点击右下角「字」宝石配置字幕附魔"

    elif slot_key == "music":
        enabled = bool(settings.get("music_enabled", True))
        if not enabled:
            effects.append("背景音乐已临时关闭（静音），保留已选曲库和进度")
        elif st == "empty":
            effects.append("音乐池为空：拖入 MP3/WAV 等音频即可自动循环配乐")
        else:
            mp_id = str(settings.get("music_pool_id") or "")
            if mp_id:
                pname, pcount = _pool_name_and_count(state, mp_id, default_name="默认音乐池", default_key="music")
                effects.append(f"配乐来源：「{pname}」（{pcount} 首，续播轮换不重复）")
            else:
                effects.append(f"配乐来源：默认音乐池（{len(state.get('music', []))} 首，续播轮换）")
            effects.append("有人声时自动配合闪避压低背景音量，避免盖住人声")
        footer = "拖入音频或背包音乐池即可装备 · 点击一键静音或切换共享曲库"

    else:
        effects.append("全局特效／滤镜符文槽位（预留扩展）")
        footer = "后续将支持一键装载全局调色 LUT 与动态转场符文"

    if preview_highlight is None:
        if slot_key == "copy":
            text_ids = [l["id"] for l in (layers or ()) if isinstance(l, dict) and l.get("kind") in ("title", "body") and l.get("id")]
            if text_ids:
                preview_highlight = {
                    "mode": "layer",
                    "layer_ids": text_ids,
                    "color": accent_hex,
                    "disabled": st != "equipped",
                    "label": f"🎯 文案渲染区 · {title}",
                }
        elif slot_key == "voice":
            cap_ids = [l["id"] for l in (layers or ()) if isinstance(l, dict) and l.get("kind") == "caption" and l.get("id")]
            if cap_ids:
                preview_highlight = {
                    "mode": "layer",
                    "layer_ids": cap_ids,
                    "color": accent_hex,
                    "disabled": st == "disabled",
                    "label": "🎯 动态字幕渲染区",
                }

    return {
        "title": title,
        "kind": slot_key,
        "kind_label": KIND_LABELS.get(slot_key, "装备槽"),
        "state": st,
        "accent": accent,
        "thumb": thumb,
        "media_source": media_source,
        "media_legacy": media_legacy,
        "preview_text": preview_text,
        "text_style": None,
        "stage_box": None,
        "watermark_corners": None,
        "preview_highlight": preview_highlight,
        "effects": effects,
        "footer": footer,
    }


def _draw_checkerboard(painter, rect, cell=6):
    c1 = QtGui.QColor("#1E293B")
    c2 = QtGui.QColor("#0F172A")
    x0, y0 = int(rect.left()), int(rect.top())
    w, h = int(rect.width()), int(rect.height())
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    for row, y in enumerate(range(y0, y0 + h, cell)):
        for col, x in enumerate(range(x0, x0 + w, cell)):
            painter.setBrush(c1 if (row + col) % 2 == 0 else c2)
            painter.drawRect(x, y, min(cell, x0 + w - x), min(cell, y0 + h - y))


class RpgItemHoverCard(QtWidgets.QWidget):
    """Frameless game-style item tooltip showing real preview, 9:16 stage map, and video effects."""

    def __init__(self, parent=None):
        flags = (
            QtCore.Qt.WindowType.ToolTip
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(parent, flags)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._data = None
        self._pixmap = None
        self._pending_payload = None
        self._thumb_owner = f"rpg_hover_{uuid.uuid4().hex[:8]}"
        self._card_w = 344
        try:
            thumbnails.service().changed.connect(self._on_thumbnail_ready)
        except Exception:
            pass

    def _on_thumbnail_ready(self, payload):
        if not self._pending_payload or tuple(payload) != tuple(self._pending_payload):
            return
        icon = thumbnails.service().icon(payload)
        if not icon.isNull():
            pm = icon.pixmap(128, 128)
            if not pm.isNull():
                self._pixmap = pm
                self._resize_to_fit()
                self.update()

    def set_card_data(self, data):
        self._data = dict(data or {})
        self._pixmap = None
        self._pending_payload = None
        media_src = str(self._data.get("media_source") or self._data.get("thumb") or "")
        media_leg = str(self._data.get("media_legacy") or "")
        if media_src and Path(media_src).suffix.casefold() in IMAGE_SUFFIXES and Path(media_src).is_file():
            pm = QtGui.QPixmap(media_src)
            if not pm.isNull():
                self._pixmap = pm
        if self._pixmap is None and (media_src or media_leg):
            payload = thumbnails.descriptor(media_src, media_leg)
            if payload:
                self._pending_payload = payload
                try:
                    svc = thumbnails.service()
                    icon = svc.icon(payload)
                    if not icon.isNull():
                        pm = icon.pixmap(128, 128)
                        if not pm.isNull():
                            self._pixmap = pm
                    else:
                        svc.want(self._thumb_owner, [payload])
                except Exception:
                    pass
        self._resize_to_fit()
        self.update()

    def _has_visual_row(self):
        if not self._data:
            return False
        return bool(
            self._pixmap is not None
            or self._pending_payload is not None
            or self._data.get("stage_box") is not None
            or self._data.get("watermark_corners") is not None
            or self._data.get("preview_text")
        )

    def _measure_effects(self, width):
        font = QtGui.QFont(self.font())
        font.setPointSize(8)
        fm = QtGui.QFontMetrics(font)
        total = 0
        for line in self._data.get("effects", ()):
            rect = fm.boundingRect(0, 0, width, 400, QtCore.Qt.TextFlag.TextWordWrap, f"◆ {line}")
            total += rect.height() + 4
        return total

    def _resize_to_fit(self):
        if not self._data:
            self.resize(260, 120)
            return
        w = self._card_w
        h = 54  # header + padding
        if self._data.get("state") == "disabled":
            h += 30
        if self._has_visual_row():
            h += 96
        h += 20  # section title "对视频的修改效果"
        h += self._measure_effects(w - 34)
        h += 28  # footer + bottom margin
        self.resize(w, max(140, min(460, h)))

    def paintEvent(self, _event):
        if not self._data:
            return
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

        rect = QtCore.QRectF(4, 4, self.width() - 8, self.height() - 8)
        state = self._data.get("state", "empty")
        accent = QtGui.QColor(ACCENT_MAP.get(self._data.get("accent", "cyan"), "#69F7D7"))
        border_color = QtGui.QColor("#F59E0B") if state == "disabled" else (accent if state == "equipped" else QtGui.QColor("#334155"))

        # Soft outer shadow
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(2, 6, 16, 175))
        p.drawRoundedRect(rect.adjusted(-2, -1, 3, 4), 11, 11)

        # Obsidian RPG card body
        bg = QtGui.QLinearGradient(rect.topLeft(), rect.bottomLeft())
        bg.setColorAt(0.0, QtGui.QColor("#111C33"))
        bg.setColorAt(1.0, QtGui.QColor("#09101E"))
        p.setBrush(bg)
        pen_style = QtCore.Qt.PenStyle.DashLine if state == "disabled" else QtCore.Qt.PenStyle.SolidLine
        p.setPen(QtGui.QPen(border_color, 1.6, pen_style))
        p.drawRoundedRect(rect, 10, 10)

        # Top rarity accent bar
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        bar_color = QtGui.QColor("#F59E0B") if state == "disabled" else accent
        p.setBrush(bar_color)
        p.drawRoundedRect(QtCore.QRectF(rect.left() + 14, rect.top() + 1, rect.width() - 28, 3), 1.5, 1.5)

        x = rect.left() + 13
        cw = rect.width() - 26
        y = rect.top() + 12

        # 1. Header: Title + Kind Badge + Status Pill
        status_text, status_fg, status_bg = {
            "equipped": ("● 生效中", "#6EE7B7", "#064E3B"),
            "disabled": ("⏸ 临时停用", "#FDE68A", "#78350F"),
            "empty": ("○ 空槽位", "#94A3B8", "#1E293B"),
        }.get(state, ("● 生效中", "#6EE7B7", "#064E3B"))

        sf = QtGui.QFont(p.font())
        sf.setPointSize(7)
        sf.setBold(True)
        p.setFont(sf)
        sfm = QtGui.QFontMetrics(sf)
        sw = sfm.horizontalAdvance(status_text) + 12
        status_rect = QtCore.QRectF(rect.right() - 13 - sw, y + 1, sw, 18)
        p.setBrush(QtGui.QColor(status_bg))
        p.setPen(QtGui.QPen(QtGui.QColor(status_fg), 0.9))
        p.drawRoundedRect(status_rect, 9, 9)
        p.setPen(QtGui.QColor(status_fg))
        p.drawText(status_rect, QtCore.Qt.AlignmentFlag.AlignCenter, status_text)

        tf = QtGui.QFont(p.font())
        tf.setPointSize(10)
        tf.setBold(True)
        p.setFont(tf)
        title_w = cw - sw - 8
        title_str = QtGui.QFontMetrics(tf).elidedText(str(self._data.get("title") or ""), QtCore.Qt.TextElideMode.ElideRight, int(title_w))
        p.setPen(QtGui.QColor("#FDE68A" if state == "disabled" else "#F1F5F9"))
        p.drawText(QtCore.QRectF(x, y, title_w, 20), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, title_str)

        kf = QtGui.QFont(p.font())
        kf.setPointSize(7)
        p.setFont(kf)
        p.setPen(accent if state != "disabled" else QtGui.QColor("#FBBF24"))
        p.drawText(QtCore.QRectF(x, y + 19, cw, 14), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                   f"类型：{self._data.get('kind_label', '装备')}")
        y += 38

        # 2. Disabled amber banner
        if state == "disabled":
            banner = QtCore.QRectF(x, y, cw, 24)
            p.setBrush(QtGui.QColor(180, 83, 9, 75))
            p.setPen(QtGui.QPen(QtGui.QColor("#F59E0B"), 1.0))
            p.drawRoundedRect(banner, 5, 5)
            bf = QtGui.QFont(p.font())
            bf.setPointSize(7)
            bf.setBold(True)
            p.setFont(bf)
            p.setPen(QtGui.QColor("#FEF3C7"))
            p.drawText(banner.adjusted(7, 0, -7, 0), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                       "⏸ 已临时停用：装备与参数保留，当前不参与渲染")
            y += 30

        # 3. Visual Preview Row (Real Asset Thumbnail / Styled Text + 9:16 Mini Stage Map)
        if self._has_visual_row():
            row_h = 90
            left_x = x
            stage_w = 52
            has_stage = self._data.get("stage_box") is not None or self._data.get("watermark_corners") is not None
            left_w = cw - (stage_w + 10) if has_stage else cw
            media_src = str(self._data.get("media_source") or "")
            is_video_media = bool(media_src) and Path(media_src).suffix.casefold() in VIDEO_SUFFIXES
            is_gif_media = bool(media_src) and Path(media_src).suffix.casefold() == ".gif"

            if self._pixmap is not None:
                thumb_w = min(148, left_w) if has_stage else min(168, left_w)
                thumb_rect = QtCore.QRectF(left_x, y, thumb_w, row_h)
                p.save()
                clip = QtGui.QPainterPath()
                clip.addRoundedRect(thumb_rect, 6, 6)
                p.setClipPath(clip)
                _draw_checkerboard(p, thumb_rect, cell=6)
                scaled = self._pixmap.scaled(
                    int(thumb_rect.width()), int(thumb_rect.height()),
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
                dx = thumb_rect.left() + (thumb_rect.width() - scaled.width()) / 2
                dy = thumb_rect.top() + (thumb_rect.height() - scaled.height()) / 2
                if state == "disabled":
                    p.setOpacity(0.72)
                p.drawPixmap(QtCore.QPointF(dx, dy), scaled)
                p.restore()
                p.setPen(QtGui.QPen(border_color, 1.1))
                p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(thumb_rect, 6, 6)
                if is_video_media or is_gif_media:
                    tag = "🎬 视频帧" if is_video_media else "🎞 动图"
                    tf2 = QtGui.QFont(p.font())
                    tf2.setPointSize(6)
                    tf2.setBold(True)
                    p.setFont(tf2)
                    tr = QtCore.QRectF(thumb_rect.left() + 4, thumb_rect.bottom() - 16, 46, 13)
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor(7, 12, 24, 215))
                    p.drawRoundedRect(tr, 3, 3)
                    p.setPen(QtGui.QColor("#69F7D7"))
                    p.drawText(tr, QtCore.Qt.AlignmentFlag.AlignCenter, tag)
                info_x = thumb_rect.right() + 8
                info_w = left_w - thumb_rect.width() - 8
                if info_w > 46:
                    nf = QtGui.QFont(p.font())
                    nf.setPointSize(7)
                    p.setFont(nf)
                    p.setPen(QtGui.QColor("#94A3B8"))
                    fname = Path(media_src).name if media_src else ""
                    cap_txt = f"素材预览\n{fname}" if fname else "素材实际预览图样"
                    p.drawText(
                        QtCore.QRectF(info_x, y + 4, info_w, row_h - 8),
                        QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.TextFlag.TextWordWrap,
                        cap_txt,
                    )
            elif self._pending_payload is not None:
                box = QtCore.QRectF(left_x, y, left_w, row_h)
                _draw_checkerboard(p, box, cell=6)
                p.setPen(QtGui.QPen(border_color, 1.0))
                p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                p.drawRoundedRect(box, 6, 6)
                pf = QtGui.QFont(p.font())
                pf.setPointSize(8)
                p.setFont(pf)
                p.setPen(QtGui.QColor("#9DD9F3"))
                p.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, "🎬 正在读取素材预览帧…")
            elif self._data.get("preview_text"):
                box = QtCore.QRectF(left_x, y, left_w, row_h)
                ts = self._data.get("text_style") or {}
                bg_col = QtGui.QColor(ts["bg"]) if ts.get("bg") else QtGui.QColor("#0D172B")
                p.setBrush(bg_col)
                p.setPen(QtGui.QPen(QtGui.QColor(ts.get("outline") or "#283E63"), 1.2))
                p.drawRoundedRect(box, 6, 6)
                pf = QtGui.QFont(p.font())
                pf.setPointSize(9)
                pf.setBold(True)
                p.setFont(pf)
                p.setPen(QtGui.QColor(ts.get("color") or "#E2F1FF"))
                p.drawText(box.adjusted(8, 6, -8, -6),
                           QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap,
                           f"「{self._data['preview_text']}」")
            elif has_stage:
                box = QtCore.QRectF(left_x, y, left_w, row_h)
                p.setBrush(QtGui.QColor("#0D172B"))
                p.setPen(QtGui.QPen(QtGui.QColor("#24385A"), 1.0))
                p.drawRoundedRect(box, 6, 6)
                pf = QtGui.QFont(p.font())
                pf.setPointSize(8)
                p.setFont(pf)
                p.setPen(QtGui.QColor("#9DD9F3"))
                p.drawText(box.adjusted(8, 6, -8, -6),
                           QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.TextFlag.TextWordWrap,
                           "此装备为动态生成图层；右侧实时预览已同步高亮它的影响区域。")

            # Right 9:16 Mini Video Stage Position Map!
            if has_stage:
                sx = rect.right() - 13 - stage_w
                stage = QtCore.QRectF(sx, y, stage_w, row_h)
                p.setBrush(QtGui.QColor("#070D19"))
                p.setPen(QtGui.QPen(QtGui.QColor("#334155"), 1.1))
                p.drawRoundedRect(stage, 4, 4)
                # Subtle center crosshair
                p.setPen(QtGui.QPen(QtGui.QColor(71, 85, 105, 80), 0.8, QtCore.Qt.PenStyle.DotLine))
                p.drawLine(QtCore.QPointF(stage.center().x(), stage.top() + 3), QtCore.QPointF(stage.center().x(), stage.bottom() - 3))
                p.drawLine(QtCore.QPointF(stage.left() + 3, stage.center().y()), QtCore.QPointF(stage.right() - 3, stage.center().y()))

                if self._data.get("stage_box") is not None:
                    bx, by, bw, bh, brot = self._data["stage_box"]
                    ow = max(6.0, min(stage.width() - 4, stage.width() * min(bw, 100.0) / 100.0))
                    oh = max(6.0, min(stage.height() - 4, stage.height() * min(bh, 100.0) / 100.0))
                    cx = stage.left() + stage.width() * max(0.0, min(100.0, bx)) / 100.0
                    cy = stage.top() + stage.height() * max(0.0, min(100.0, by)) / 100.0
                    ov = QtCore.QRectF(-ow / 2, -oh / 2, ow, oh)
                    p.save()
                    p.setClipRect(stage.adjusted(1, 1, -1, -1))
                    p.translate(cx, cy)
                    if abs(brot) >= 0.5:
                        p.rotate(brot)
                    fill_c = QtGui.QColor("#F59E0B" if state == "disabled" else accent)
                    fill_c.setAlpha(110)
                    p.setBrush(fill_c)
                    p.setPen(QtGui.QPen(QtGui.QColor("#FDE68A" if state == "disabled" else "#FFFFFF"), 1.2))
                    p.drawRoundedRect(ov, 2, 2)
                    p.restore()
                elif self._data.get("watermark_corners"):
                    corners = self._data["watermark_corners"]
                    c_color = QtGui.QColor("#F59E0B" if state == "disabled" else accent)
                    p.setBrush(c_color)
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    coords = {
                        "top_left": (stage.left() + 4, stage.top() + 4),
                        "top_right": (stage.right() - 14, stage.top() + 4),
                        "bottom_left": (stage.left() + 4, stage.bottom() - 10),
                        "bottom_right": (stage.right() - 14, stage.bottom() - 10),
                    }
                    for key in corners:
                        if key in coords:
                            cx, cy = coords[key]
                            p.drawRoundedRect(QtCore.QRectF(cx, cy, 10, 6), 1.5, 1.5)
            y += row_h + 10

        # 4. Effects / RPG Affix Section
        hf = QtGui.QFont(p.font())
        hf.setPointSize(7)
        hf.setBold(True)
        p.setFont(hf)
        p.setPen(QtGui.QColor("#69F7D7"))
        p.drawText(QtCore.QRectF(x, y, cw, 14), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                   "✦ 对视频的修改效果")
        y += 18

        ef = QtGui.QFont(p.font())
        ef.setPointSize(8)
        p.setFont(ef)
        efm = QtGui.QFontMetrics(ef)
        for line in self._data.get("effects", ()):
            text = f"◆ {line}"
            br = efm.boundingRect(0, 0, int(cw), 400, QtCore.Qt.TextFlag.TextWordWrap, text)
            p.setPen(QtGui.QColor("#CBD5E1" if state == "disabled" else "#E2F1FF"))
            p.drawText(QtCore.QRectF(x, y, cw, br.height() + 2),
                       QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.TextFlag.TextWordWrap,
                       text)
            y += br.height() + 4

        # 5. Footer hint
        footer = str(self._data.get("footer") or "")
        if footer:
            p.setPen(QtGui.QPen(QtGui.QColor("#1E3252"), 1.0))
            p.drawLine(QtCore.QPointF(x, rect.bottom() - 22), QtCore.QPointF(rect.right() - 13, rect.bottom() - 22))
            ff = QtGui.QFont(p.font())
            ff.setPointSize(7)
            p.setFont(ff)
            p.setPen(QtGui.QColor("#64748B"))
            p.drawText(QtCore.QRectF(x, rect.bottom() - 19, cw, 14),
                       QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, footer)


class HoverCardController(QtCore.QObject):
    """Delayed, flicker-free floating RPG tooltip controller owned by LoadoutBoard."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._card = RpgItemHoverCard(parent)
        self._pending_widget = None
        self._pending_data = None
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(130)
        self._timer.timeout.connect(self._show_pending)

    def schedule_show(self, widget, data):
        if not data:
            self.hide()
            return
        self._pending_widget = widget
        self._pending_data = data
        self._timer.start()

    def hide(self, widget=None):
        if widget is not None and self._pending_widget is not None and widget is not self._pending_widget:
            return
        self._timer.stop()
        self._pending_widget = None
        self._pending_data = None
        if self._card.isVisible():
            self._card.hide()

    def _show_pending(self):
        widget = self._pending_widget
        data = self._pending_data
        if widget is None or not data or not widget.isVisible():
            return
        self._card.set_card_data(data)
        anchor = widget.mapToGlobal(QtCore.QPoint(widget.width(), 0))
        screen = QtGui.QGuiApplication.screenAt(anchor) or QtGui.QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QtCore.QRect(0, 0, 1920, 1080)
        cw, ch = self._card.width(), self._card.height()

        x = anchor.x() + 8
        if x + cw > area.right() - 6:
            x = widget.mapToGlobal(QtCore.QPoint(0, 0)).x() - cw - 8
        x = max(area.left() + 6, min(x, area.right() - cw - 6))

        y = anchor.y() - 6
        if y + ch > area.bottom() - 6:
            y = area.bottom() - ch - 6
        y = max(area.top() + 6, y)

        self._card.move(x, y)
        self._card.show()
        self._card.raise_()
