#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DaVinci Resolve 分组视频循环 + 组内原生 24 帧交叉叠化脚本

核心保证：
1. 按组独立循环：按参照轨（默认 A1）识别每一个独立片段/区间（例如 69 条独立旁白），
   每组只循环该组时间范围内对应的源视频素材，严格保留组间空隙，绝不跨组覆盖或填补空位。
2. 只在组内加原生 24 帧叠化（默认 xml 模式）：
   导出当前时间线的 FCP7 XML 副本，在 XML 中按组展开各自的视频循环，
   并在「每组内部衔接点」插入原生 24 帧 Cross Dissolve（组间绝不加转场），
   最后通过 ImportTimelineFromFile 导入为全新副本时间线，原时间线零改动。
3. 零误报 & 非破坏性写入（track 模式）：
   轨道直写模式默认写入新建空白轨（永不默认清空 V1）；
   严格校验 AppendToTimeline 返回数量与轨道读回结果，任何部分写入立刻回滚并报错，绝不报成功。

用法：
- 图形弹窗模式（也可放入达芬奇 Scripts\\Edit 目录从菜单运行）：
    python davinci_legacy/loop_video_dissolve.py
- 仅查看当前时间线轨道和分组信息：
    python davinci_legacy/loop_video_dissolve.py --probe
- 仅预览分组循环计划（不修改时间线、不导入）：
    python davinci_legacy/loop_video_dissolve.py --dry-run
- 默认模式（生成带原生 24 帧叠化的新副本时间线，不碰原时间线）：
    python davinci_legacy/loop_video_dissolve.py --no-ui --mode xml --dissolve 24
- 轨道直写模式（默认新建空白轨，严格校验防部分写入）：
    python davinci_legacy/loop_video_dissolve.py --no-ui --mode track --dissolve 24
"""

import argparse
import copy
import math
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from fractions import Fraction
from uuid import uuid4


def load_resolve_api():
    if sys.platform.startswith("win"):
        module_dir = os.path.join(
            os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
            "Blackmagic Design",
            "DaVinci Resolve",
            "Support",
            "Developer",
            "Scripting",
            "Modules",
        )
    elif sys.platform == "darwin":
        module_dir = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
    else:
        module_dir = "/opt/resolve/Developer/Scripting/Modules"

    if module_dir not in sys.path:
        sys.path.append(module_dir)
    import DaVinciResolveScript as dvr  # type: ignore[import-not-found]
    return dvr


def connect_resolve():
    dvr = load_resolve_api()
    resolve = dvr.scriptapp("Resolve")
    if not resolve:
        raise RuntimeError(
            "无法连接 DaVinci Resolve。请确认达芬奇已启动并打开项目（免费版可能不支持外部脚本连接）。"
        )
    pm = resolve.GetProjectManager()
    project = pm.GetCurrentProject() if pm else None
    if not project:
        raise RuntimeError("达芬奇尚未打开项目。")
    timeline = project.GetCurrentTimeline()
    if not timeline:
        raise RuntimeError("达芬奇尚未打开时间线。")
    return dvr, resolve, project, timeline


def parse_fps(value, default=24.0):
    try:
        fps = float(str(value).strip().split()[0])
        return fps if fps > 0 else default
    except Exception:
        return default


def _frame_rate(value):
    """Canonicalize common Resolve display rates without accumulating float drift."""
    try:
        rate = Fraction(str(value).strip().split()[0])
    except (ValueError, IndexError, ZeroDivisionError):
        raise RuntimeError("无法确认素材或时间线帧率。") from None
    for label, nominal in (("23.976", 24), ("23.98", 24), ("29.97", 30),
                           ("47.952", 48), ("59.94", 60), ("119.88", 120)):
        if rate == Fraction(label):
            return Fraction(nominal * 1000, 1001)
    if not 0 < rate <= 1000:
        raise RuntimeError("素材或时间线帧率无效。")
    return rate


def _round_frame(value):
    return int(value + Fraction(1, 2))


def parse_int(value, default=0):
    try:
        return int(round(float(str(value).strip())))
    except Exception:
        return default


def get_timeline_fps(project, timeline):
    raw = timeline.GetSetting("timelineFrameRate") or project.GetSetting("timelineFrameRate")
    return parse_fps(raw, 24.0)


def _clip_source_bounds(clip):
    """Return media, native source-frame count and native rate."""
    mpi = clip.GetMediaPoolItem()
    if not mpi:
        raise RuntimeError("片段不能关联到媒体池素材。")
    props = mpi.GetClipProperty() or {}
    source_total = parse_int(props.get("Frames"), 0)
    if source_total <= 0:
        raise RuntimeError("无法确认素材总帧数。")
    return mpi, source_total, _frame_rate(props.get("FPS") or props.get("Frame Rate"))


def collect_reference_groups(timeline, ref_type="audio", ref_track=1, merge_tolerance=0):
    """
    从参照轨读取独立片段并按空隙分组。
    相邻间隔 > merge_tolerance（默认 0 帧）的片段会被严格拆分为独立组，保留组间空隙。
    """
    items = list(timeline.GetItemListInTrack(ref_type, ref_track) or [])
    if not items:
        label = ("V" if ref_type == "video" else "A") + str(ref_track)
        raise RuntimeError(f"参照轨道 {label} 上没有任何片段。")

    tol = max(0, int(merge_tolerance))
    sorted_items = sorted(items, key=lambda it: (int(it.GetStart()), int(it.GetEnd())))
    groups = []
    for it in sorted_items:
        s = int(it.GetStart())
        e = int(it.GetEnd())
        if e <= s:
            continue
        name = str(it.GetName() or "")
        if groups and s <= groups[-1]["end"] + tol:
            groups[-1]["end"] = max(groups[-1]["end"], e)
            groups[-1]["duration"] = groups[-1]["end"] - groups[-1]["start"]
            groups[-1]["ref_names"].append(name)
        else:
            groups.append(
                {
                    "group_index": len(groups) + 1,
                    "start": s,
                    "end": e,
                    "duration": e - s,
                    "ref_names": [name],
                }
            )
    if not groups:
        raise RuntimeError("参照轨道上没有有效时长（>0 帧）的片段。")
    return groups


def build_loop_plan(
    source_start,
    source_end,
    target_start,
    target_end,
    dissolve_frames=24,
):
    """
    为单个组计算循环铺设方案，确保该组内部每个衔接点前后各留有 ceil(dissolve_frames / 2) 帧余量。

    - 第 1 段：可用 [source_start, source_end - handle]（保留尾部余量）
    - 中间段：可用 [source_start + handle, source_end - handle]（首尾都留余量）
    - 末段：从 source_start + handle 开始，精确截断到 target_end（尾部不跨组）
    """
    total_need = int(target_end - target_start)
    if total_need <= 0:
        raise RuntimeError("目标区间长度必须大于 0 帧。")

    src_total = int(source_end - source_start)
    handle = max(0, int(math.ceil(dissolve_frames / 2.0)))

    if src_total <= 0:
        raise RuntimeError("源视频片段时长无效。")

    if total_need <= src_total:
        return [
            {
                "index": 1,
                "src_start": int(source_start),
                "src_end": int(source_start + total_need),
                "rec_start": int(target_start),
                "rec_end": int(target_start + total_need),
                "duration": int(total_need),
            }
        ]

    min_usable_middle = src_total - 2 * handle
    if min_usable_middle <= 0:
        raise RuntimeError(
            f"源视频片段太短（{src_total} 帧），无法为 {dissolve_frames} 帧叠化预留前后各 {handle} 帧余量。"
            f"请把叠化帧数调小到 {max(0, src_total - 2)} 帧以内，或换用更长的素材。"
        )

    plan = []
    cursor = int(target_start)
    idx = 1

    while cursor < target_end:
        remaining = int(target_end - cursor)
        is_first = idx == 1

        seg_src_start = source_start if is_first else (source_start + handle)
        max_if_last = source_end - seg_src_start
        if remaining <= max_if_last:
            seg_len = remaining
        else:
            seg_len = (source_end - handle) - seg_src_start
            if seg_len <= 0:
                raise RuntimeError("计算循环分段时可用帧数不足，请减小叠化帧数。")

        plan.append(
            {
                "index": idx,
                "src_start": int(seg_src_start),
                "src_end": int(seg_src_start + seg_len),
                "rec_start": int(cursor),
                "rec_end": int(cursor + seg_len),
                "duration": int(seg_len),
            }
        )
        cursor += seg_len
        idx += 1

    return plan


def plan_grouped_loops(
    timeline,
    video_track=1,
    ref_type="audio",
    ref_track=1,
    dissolve_frames=24,
    merge_tolerance=0,
    timeline_fps=None,
):
    """
    为参照轨上的每一组独立匹配其在 V{video_track} 上自己的源视频素材并生成循环方案。
    - 每组只用自己的重叠视频素材，绝不跨组借用第一段素材。
    - 严格保留组间空隙。
    - 仅在每组内部的循环衔接点记录叠化位置（internal_cuts）。
    """
    groups = collect_reference_groups(timeline, ref_type, ref_track, merge_tolerance=merge_tolerance)
    # Resolve objects are remote proxies. Read each item's bounds once, rather
    # than requesting them again for every reference group.
    video_bounds = [
        (int(item.GetStart()), int(item.GetEnd()), item)
        for item in timeline.GetItemListInTrack("video", video_track) or []
    ]
    video_bounds.sort(key=lambda bounds: bounds[:2])
    if not video_bounds:
        raise RuntimeError(f"视频轨 V{video_track} 上没有找到任何视频片段。")

    tl_start = int(timeline.GetStartFrame())
    timeline_rate = _frame_rate(timeline_fps or timeline.GetSetting("timelineFrameRate"))
    group_plans = []
    for grp in groups:
        g_start, g_end = grp["start"], grp["end"]
        overlapping = []
        for vs, ve, v_item in video_bounds:
            if vs >= g_end:
                break
            overlap = min(g_end, ve) - max(g_start, vs)
            if overlap > 0:
                overlapping.append((overlap, -abs(vs - g_start), vs, ve, v_item))

        if not overlapping:
            group_plans.append(
                {
                    **grp,
                    "status": "skipped_no_video",
                    "source_clip": None,
                    "source_name": "",
                    "media_pool_item": None,
                    "segments": [],
                    "internal_cuts": [],
                    "rel_start": g_start - tl_start,
                    "rel_end": g_end - tl_start,
                }
            )
            continue

        # An already-edited group may contain many consecutive clips and
        # transitions. Leave it alone if their union covers the whole group.
        cursor = g_start
        for _, _, vs, ve, _ in overlapping:
            if vs > cursor:
                break
            cursor = max(cursor, ve)
        if cursor < g_end and len(overlapping) > 1:
            group_plans.append({
                **grp, "status": "skipped_ambiguous", "source_clip": None, "source_name": "",
                "media_pool_item": None, "segments": [], "internal_cuts": [],
                "rel_start": g_start - tl_start, "rel_end": g_end - tl_start,
            })
            continue

        # 选择与本组重叠最长的视频片段作为本组专属素材
        overlapping.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        _, _, clip_start, clip_end, matched_clip = overlapping[0]
        already_covered = cursor >= g_end
        mpi, src_len, segments = None, 0, []
        if not already_covered:
            try:
                mpi, src_len, source_rate = _clip_source_bounds(matched_clip)
                # The planner and dissolve handles are in timeline frames;
                # conversion to native source offsets happens only afterward.
                segments = build_loop_plan(
                    source_start=0,
                    source_end=int(src_len * timeline_rate / source_rate),
                    target_start=g_start,
                    target_end=g_end,
                    dissolve_frames=dissolve_frames,
                )
                half = Fraction(math.ceil(dissolve_frames / 2)) * source_rate / timeline_rate
                for index, seg in enumerate(segments):
                    start = max(math.ceil(half) if index else 0,
                                _round_frame(seg["src_start"] * source_rate / timeline_rate))
                    end_limit = src_len - math.ceil(half) if index + 1 < len(segments) else src_len
                    end = min(end_limit, _round_frame(seg["src_end"] * source_rate / timeline_rate))
                    if not 0 <= start < end <= src_len:
                        raise RuntimeError("换算后没有足够的有效源帧或叠化余量。")
                    seg.update(src_start=start, src_end=end)
            except RuntimeError as exc:
                raise RuntimeError(f"第 {grp['group_index']} 组「{matched_clip.GetName()}」：{exc}") from exc
        internal_cuts = [seg["rec_start"] for seg in segments[1:]]
        group_plans.append(
            {
                **grp,
                "status": "already_covered" if already_covered else "looped",
                "source_clip": matched_clip,
                "source_name": str(matched_clip.GetName() or ""),
                "source_clip_start": clip_start,
                "source_clip_end": clip_end,
                "source_total_frames": src_len,
                "media_pool_item": mpi,
                "segments": segments,
                "internal_cuts": internal_cuts,
                "rel_start": g_start - tl_start,
                "rel_end": g_end - tl_start,
                "tl_start": tl_start,
            }
        )
    return group_plans


def probe_timeline(project, timeline, video_track=1, ref_type="audio", ref_track=1, merge_tolerance=0):
    fps = get_timeline_fps(project, timeline)
    start_f = int(timeline.GetStartFrame())
    end_f = int(timeline.GetEndFrame())
    print(f"项目: {project.GetName()}")
    print(f"时间线: {timeline.GetName()} | 帧率: {fps:g} fps | 范围: {start_f} ~ {end_f} (共 {end_f - start_f} 帧, {(end_f - start_f)/fps:.2f} 秒)")
    print("-" * 72)
    for track_type, prefix in (("video", "V"), ("audio", "A")):
        count = int(timeline.GetTrackCount(track_type) or 0)
        for idx in range(1, count + 1):
            items = timeline.GetItemListInTrack(track_type, idx) or []
            if not items:
                continue
            first_s = min(int(it.GetStart()) for it in items)
            last_e = max(int(it.GetEnd()) for it in items)
            span = last_e - first_s
            print(f"[{prefix}{idx}] 共 {len(items)} 个片段 | {first_s} ~ {last_e} ({span} 帧 / {span/fps:.2f}s)")
            for i, it in enumerate(items[:6], 1):
                mpi = it.GetMediaPoolItem()
                src_frames = ""
                if mpi:
                    props = mpi.GetClipProperty() or {}
                    if props.get("Frames"):
                        src_frames = f" | 源素材总帧数: {props.get('Frames')}"
                print(
                    f"    #{i} {it.GetName()} : {it.GetStart()}~{it.GetEnd()} "
                    f"(时长 {it.GetDuration()} 帧 / {it.GetDuration()/fps:.2f}s{src_frames})"
                )
            if len(items) > 6:
                print(f"    ... 其余 {len(items) - 6} 个片段省略")
    try:
        plans = plan_grouped_loops(timeline, video_track, ref_type, ref_track, dissolve_frames=24, merge_tolerance=merge_tolerance)
        need_loop = sum(1 for g in plans if g["status"] == "looped" and len(g["segments"]) > 1)
        skipped = sum(1 for g in plans if g["status"] == "skipped_no_video")
        print("-" * 72)
        print(f"按参照轨分组识别结果：共 {len(plans)} 组（需循环 {need_loop} 组，无对应视频跳过 {skipped} 组）。")
    except Exception as exc:
        print(f"分组预览跳过：{exc}")


def _make_fcp7_transition_elem(cut_rel_frame, dissolve_frames, timebase, ntsc):
    """Build a standard FCP7 XML (xmeml) native Cross Dissolve <transitionitem>."""
    half_left = dissolve_frames // 2
    half_right = dissolve_frames - half_left
    trans = ET.Element("transitionitem")
    ET.SubElement(trans, "start").text = str(int(cut_rel_frame - half_left))
    ET.SubElement(trans, "end").text = str(int(cut_rel_frame + half_right))
    ET.SubElement(trans, "alignment").text = "center"
    rate = ET.SubElement(trans, "rate")
    ET.SubElement(rate, "timebase").text = str(timebase)
    ET.SubElement(rate, "ntsc").text = str(ntsc)
    eff = ET.SubElement(trans, "effect")
    ET.SubElement(eff, "name").text = "Cross Dissolve"
    ET.SubElement(eff, "effectid").text = "Cross Dissolve"
    ET.SubElement(eff, "effectcategory").text = "Dissolve"
    ET.SubElement(eff, "effecttype").text = "transition"
    ET.SubElement(eff, "mediatype").text = "video"
    ET.SubElement(eff, "wipecode").text = "0"
    ET.SubElement(eff, "wipeaccuracy").text = "100"
    ET.SubElement(eff, "startratio").text = "0"
    ET.SubElement(eff, "endratio").text = "1"
    ET.SubElement(eff, "reverse").text = "FALSE"
    return trans


def _xml_int(elem, tag, default=0):
    child = elem.find(tag)
    if child is None or child.text is None:
        return default
    return parse_int(child.text, default)


def _set_xml_text(elem, tag, value):
    child = elem.find(tag)
    if child is None:
        child = ET.SubElement(elem, tag)
    child.text = str(value)


def rewrite_fcp7_xml_with_group_loops(
    xml_text,
    group_plans,
    video_track=1,
    dissolve_frames=24,
    new_timeline_name=None,
):
    """
    在 FCP7 XML (xmeml) 中，针对目标视频轨按组展开各自的视频循环，
    并只在每组内部相邻循环片段之间插入原生 Cross Dissolve (<transitionitem>)。
    组与组之间的空隙完全保留，绝不在组间添加转场。
    """
    root = ET.fromstring(xml_text)
    sequence = root.find(".//sequence")
    if sequence is None:
        raise RuntimeError("导出的 FCP7 XML 中未找到 <sequence> 节点。")

    if new_timeline_name:
        _set_xml_text(sequence, "name", new_timeline_name)

    seq_rate = sequence.find("rate")
    timebase = _xml_int(seq_rate, "timebase", 24) if seq_rate is not None else 24
    ntsc_elem = seq_rate.find("ntsc") if seq_rate is not None else None
    ntsc = (ntsc_elem.text or "FALSE").strip() if ntsc_elem is not None else "FALSE"

    video_node = sequence.find("media/video")
    if video_node is None:
        raise RuntimeError("导出的 FCP7 XML 中未找到 <media><video> 节点。")

    tracks = video_node.findall("track")
    track_idx = int(video_track) - 1
    if track_idx < 0 or track_idx >= len(tracks):
        raise RuntimeError(f"导出的 FCP7 XML 中不存在视频轨 V{video_track}（共有 {len(tracks)} 条视频轨）。")
    track = tracks[track_idx]

    # 仅处理需要展开/循环的组
    active_groups = [g for g in group_plans if g["status"] == "looped" and g["segments"]]

    # 收集轨道原有子节点（保留 <enabled>/<locked> 等非 clip 元素）
    original_children = list(track)
    clip_elems = [el for el in original_children if el.tag == "clipitem"]

    # 为每个 active_group 在 XML 轨道上匹配其对应的源 <clipitem>
    matched_xml_clips = {}
    used_clip_objs = set()
    for grp in active_groups:
        g_rel_s = grp["rel_start"]
        g_rel_e = grp["rel_end"]
        src_rel_s = grp["source_clip_start"] - grp["tl_start"]
        src_rel_e = grp["source_clip_end"] - grp["tl_start"]

        best_el = None
        best_score = (-1, -1)
        for el in clip_elems:
            if id(el) in used_clip_objs:
                continue
            cs = _xml_int(el, "start", -1)
            ce = _xml_int(el, "end", -1)
            if cs < 0 or ce < 0:
                continue
            overlap_src = min(src_rel_e, ce) - max(src_rel_s, cs)
            overlap_grp = min(g_rel_e, ce) - max(g_rel_s, cs)
            if overlap_src <= 0 and overlap_grp <= 0:
                continue
            score = (overlap_src, overlap_grp)
            if score > best_score:
                best_score = score
                best_el = el
        if best_el is None:
            raise RuntimeError(
                f"在导出的 FCP7 XML 视频轨 V{video_track} 中找不到第 {grp['group_index']} 组"
                f"（相对帧 {g_rel_s}~{g_rel_e}，素材 {grp['source_name']}）对应的 <clipitem>。"
            )
        matched_xml_clips[id(best_el)] = grp
        used_clip_objs.add(id(best_el))

    # 重建该视频轨子节点，保留原轨道其他非目标片段及属性
    new_children = []
    inserted_clips = 0
    inserted_transitions = 0
    max_end_rel = _xml_int(sequence, "duration", 0)

    for child in original_children:
        if child.tag == "clipitem" and id(child) in matched_xml_clips:
            grp = matched_xml_clips[id(child)]
            tl_start = grp["tl_start"]
            segs = grp["segments"]
            base_id = child.attrib.get("id", f"clipitem-g{grp['group_index']}")
            file_el = child.find("file")
            file_id = file_el.attrib.get("id") if file_el is not None else None

            for s_idx, seg in enumerate(segs):
                seg_el = copy.deepcopy(child)
                seg_el.attrib["id"] = f"{base_id}-g{grp['group_index']}-s{s_idx + 1}"

                # 首个片段保留完整 <file> 定义，后续复用同组素材的 <file id="..."/> 避免重复定义冲突
                if s_idx > 0 and file_id:
                    dup_file = seg_el.find("file")
                    if dup_file is not None:
                        dup_file.clear()
                        dup_file.attrib["id"] = file_id

                # 移除可能指向旧链接音轨的 <link>（新生成的循环视频片段不应错误链接原音轨）
                for link_el in list(seg_el.findall("link")):
                    seg_el.remove(link_el)

                rel_start = int(seg["rec_start"] - tl_start)
                rel_end = int(seg["rec_end"] - tl_start)
                max_end_rel = max(max_end_rel, rel_end)

                has_prev_trans = dissolve_frames > 0 and s_idx > 0
                has_next_trans = dissolve_frames > 0 and s_idx < len(segs) - 1

                _set_xml_text(seg_el, "start", -1 if has_prev_trans else rel_start)
                _set_xml_text(seg_el, "end", -1 if has_next_trans else rel_end)
                _set_xml_text(seg_el, "in", int(seg["src_start"]))
                _set_xml_text(seg_el, "out", int(seg["src_end"]))

                new_children.append(seg_el)
                inserted_clips += 1

                # 仅在组内相邻两段之间插入原生 Cross Dissolve
                if has_next_trans:
                    trans_el = _make_fcp7_transition_elem(rel_end, dissolve_frames, timebase, ntsc)
                    new_children.append(trans_el)
                    inserted_transitions += 1
        else:
            new_children.append(child)

    # 替换轨道子节点
    for child in list(track):
        track.remove(child)
    for child in new_children:
        track.append(child)

    _set_xml_text(sequence, "duration", max_end_rel)

    xml_body = ET.tostring(root, encoding="unicode")
    full_xml = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + xml_body
    return full_xml, {
        "inserted_clips": inserted_clips,
        "inserted_transitions": inserted_transitions,
        "groups_expanded": len(active_groups),
    }


def _verify_track_write(timeline, dest_track, expected_segments, returned_items):
    """
    严格校验 AppendToTimeline 的写入结果：
    1. 返回的 item 数量必须严格等于计划段数，且不能包含 None；
    2. 轨道上必须能真实读回每一段对应的 (rec_start, rec_end) 片段。
    任意一项不满足即判定为部分写入失败，抛出异常（绝不误报成功）。
    """
    expected_count = len(expected_segments)
    valid_returned = [it for it in (returned_items or []) if it is not None]
    if len(valid_returned) != expected_count:
        raise RuntimeError(
            f"部分写入失败：计划写入 {expected_count} 段，但达芬奇仅返回 {len(valid_returned)} 段。"
        )

    track_items = list(timeline.GetItemListInTrack("video", dest_track) or [])
    actual_spans = {}
    for it in track_items:
        key = (int(it.GetStart()), int(it.GetEnd()))
        actual_spans[key] = actual_spans.get(key, 0) + 1

    expected_spans = Counter((int(seg["rec_start"]), int(seg["rec_end"])) for seg in expected_segments)
    if actual_spans == expected_spans:
        return
    missing = []
    for seg in expected_segments:
        key = (int(seg["rec_start"]), int(seg["rec_end"]))
        if actual_spans.get(key, 0) <= 0:
            missing.append(f"{seg['rec_start']}~{seg['rec_end']}")
        else:
            actual_spans[key] -= 1

    sample = ", ".join(missing[:5])
    raise RuntimeError(f"V{dest_track} 落点不符合预期：缺失 {len(missing)} 段（{sample}），或存在额外片段。")


def _items(timeline, kind, track):
    result = timeline.GetItemListInTrack(kind, track)
    if not isinstance(result, (list, tuple)):
        raise RuntimeError(f"无法确认 {kind} {track} 的实际片段。")
    return list(result)


def _object_id(obj):
    getter = getattr(obj, "GetUniqueId", None) if obj is not None else None
    return str(getter() or "") if callable(getter) else ""


def _media_identity(media):
    if media is None:
        return None
    uid = _object_id(media)
    if not uid:
        get_id = getattr(media, "GetMediaId", None)
        uid = str(get_id() or "") if callable(get_id) else ""
    return ("media", uid) if uid else ("handle", id(media))


def _rollback_track(timeline, dest_track, requests, receipts, added_tracks):
    """Inspect the initially empty destination even if the call gave no receipts."""
    try:
        planned = {(entry["recordFrame"], _media_identity(entry["mediaPoolItem"])) for entry in requests}
        receipt_ids = {_object_id(item) for item in (receipts or [])} - {""}
        current = _items(timeline, "video", dest_track) if dest_track <= int(timeline.GetTrackCount("video")) else []
        owned = [item for item in current if _object_id(item) in receipt_ids or
                 (int(item.GetStart()), _media_identity(item.GetMediaPoolItem())) in planned]
        if owned:
            timeline.DeleteClips(owned, False)
        # Verify the result rather than trusting DeleteClips/AppendToTimeline receipts.
        if dest_track <= int(timeline.GetTrackCount("video")) and _items(timeline, "video", dest_track):
            return False
        for track in reversed(added_tracks):
            if track != int(timeline.GetTrackCount("video")) or _items(timeline, "video", track):
                return False
            if not timeline.DeleteTrack("video", track) or int(timeline.GetTrackCount("video")) != track - 1:
                return False
        return True
    except Exception:
        return False


def _video_xml_track(xml_text, track):
    sequence = ET.fromstring(xml_text).find(".//sequence")
    if sequence is None:
        raise RuntimeError("没有从 XML 读回时间线。")
    tracks = sequence.findall("media/video/track")
    if not 1 <= track <= len(tracks):
        raise RuntimeError(f"XML 中没有 V{track}。")
    return sequence, tracks[track - 1]


def _xml_track_signature(xml_text, track):
    """Read bounds and transition intervals from a Resolve-exported xmeml track."""
    sequence, node = _video_xml_track(xml_text, track)
    children = [el for el in node if el.tag in {"clipitem", "transitionitem"}]
    cuts, clips = Counter(), Counter()
    for index, el in enumerate(children):
        start, end = _xml_int(el, "start", -2), _xml_int(el, "end", -2)
        if el.tag == "transitionitem":
            name = "".join(ch for ch in (el.findtext("effect/name") or el.findtext("effect/effectid") or "").casefold() if ch.isalnum())
            if start < 0 or end <= start or not name:
                raise RuntimeError(f"无法确认 V{track} 转场的类型或区间。")
            cuts[(start, end, name)] += 1
            continue
        if start == -1:
            start = _xml_cut_frame(children[index - 1]) if index else -2
        if end == -1:
            end = _xml_cut_frame(children[index + 1]) if index + 1 < len(children) else -2
        if start < 0 or end <= start:
            raise RuntimeError(f"无法确认 V{track} 视频片段的落点。")
        clips[(start, end)] += 1
    rate = (_xml_int(sequence, "rate/timebase"), (sequence.findtext("rate/ntsc") or "FALSE").strip().upper())
    return rate, clips, cuts


def _xml_cut_frame(el):
    if el.tag != "transitionitem":
        return -2
    start, end = _xml_int(el, "start", -2), _xml_int(el, "end", -2)
    alignment = (el.findtext("alignment") or "center").strip().casefold()
    if start < 0 or end <= start:
        return -2
    if alignment in {"start", "start-black"}:
        return start
    if alignment in {"end", "end-black"}:
        return end
    if alignment == "center":
        return start + (end - start) // 2
    return -2


def _untouched_track_layout(timeline, edited_track):
    """Ensure round-tripping the copy did not move/remove unrelated material."""
    layout = {}
    for kind in ("video", "audio", "subtitle"):
        count = int(timeline.GetTrackCount(kind))
        layout[(kind, 0)] = count
        for index in range(1, count + 1):
            if kind == "video" and index == edited_track:
                continue
            layout[(kind, index)] = Counter((int(item.GetStart()), int(item.GetEnd()))
                                            for item in _items(timeline, kind, index))
    return layout


def _verify_imported_xml(timeline, expected, origin, track, untouched, export_type, export_subtype, directory):
    if int(timeline.GetStartFrame()) != origin:
        raise RuntimeError("导入副本起始帧与原时间线不同。")
    receipt = os.path.join(directory, "verified_import.xml")
    if not timeline.Export(receipt, export_type, export_subtype):
        raise RuntimeError("无法从新时间线重新导出 XML，不能确认落点和转场。")
    with open(receipt, "r", encoding="utf-8-sig") as file:
        actual = _xml_track_signature(file.read(), track)
    if actual[0] != expected[0] or actual[1] != expected[1]:
        raise RuntimeError(f"导入验收失败：V{track} 帧率或片段落点与计划不符。")
    if actual[2] != expected[2]:
        raise RuntimeError(f"导入验收失败：V{track} 的转场类型、时长或落点与计划不符。")
    if _untouched_track_layout(timeline, track) != untouched:
        raise RuntimeError("导入验收失败：未编辑轨道的数量、片段或落点发生变化。")


def _timeline_catalog(project):
    result = {}
    for index in range(1, int(project.GetTimelineCount()) + 1):
        item = project.GetTimelineByIndex(index)
        uid = _object_id(item)
        if not uid or uid in result:
            raise RuntimeError("无法确认工程中的时间线身份，已停止写入。")
        result[uid] = item
    return result


def _rollback_import(project, pool, name, before, original):
    try:
        catalog = _timeline_catalog(project)
        new = [(uid, item) for uid, item in catalog.items() if uid not in before and item.GetName() == name]
        if not new:
            return catalog.keys() == before.keys()
        if len(new) != 1:
            return False
        uid, item = new[0]
        if _object_id(project.GetCurrentTimeline()) == uid and not project.SetCurrentTimeline(original):
            return False
        if not pool.DeleteTimelines([item]):
            return False
        after = _timeline_catalog(project)
        return uid not in after and all(key in after for key in before)
    except Exception:
        return False
def execute_loop_fill(
    project,
    timeline,
    resolve=None,
    video_track=1,
    ref_type="audio",
    ref_track=1,
    dissolve_frames=24,
    merge_tolerance=0,
    mode="xml",
    output_track=0,
    xml_output_path="",
    dry_run=False,
):
    """
    执行分组循环铺设。

    mode="xml"（默认推荐）：
      导出当前时间线为 FCP7 XML -> 按组展开各自循环并只在组内插入原生 24 帧 Cross Dissolve ->
      导入为全新副本时间线，原时间线零修改。
    mode="track"：
      在当前时间线的新建空白视频轨（默认不覆盖原 V1）上按组写入循环片段，
      并严格校验写入数量与落点；发生任何部分写入立即回滚并报错。
    """
    if mode not in {"xml", "track"} or not 0 <= int(dissolve_frames) <= 600:
        raise ValueError("执行模式或叠化帧数无效。")
    raw_rate = timeline.GetSetting("timelineFrameRate") or project.GetSetting("timelineFrameRate")
    fps = _frame_rate(raw_rate)
    timeline_origin = int(timeline.GetStartFrame())
    media_pool = project.GetMediaPool()
    group_plans = plan_grouped_loops(
        timeline=timeline,
        video_track=video_track,
        ref_type=ref_type,
        ref_track=ref_track,
        dissolve_frames=dissolve_frames,
        merge_tolerance=merge_tolerance,
        timeline_fps=fps,
    )

    handle = int(math.ceil(dissolve_frames / 2.0))
    looped_groups = [g for g in group_plans if g["status"] == "looped"]
    covered_groups = [g for g in group_plans if g["status"] == "already_covered"]
    skipped_groups = [g for g in group_plans if g["status"] == "skipped_no_video"]
    ambiguous_groups = [g for g in group_plans if g["status"] == "skipped_ambiguous"]
    total_segments = sum(len(g["segments"]) for g in looped_groups)
    total_internal_cuts = sum(len(g["internal_cuts"]) for g in looped_groups) if dissolve_frames else 0

    summary_lines = [
        f"时间线: {timeline.GetName()} ({float(fps):g} fps) | 模式: {'FCP7 XML 原生叠化副本' if mode == 'xml' else '安全新轨直写'}",
        f"分组识别: 共 {len(group_plans)} 组（需展开 {len(looped_groups)} 组，已覆盖保留 {len(covered_groups)} 组，无视频跳过 {len(skipped_groups)} 组，素材不明确跳过 {len(ambiguous_groups)} 组）",
        f"计划产出: {total_segments} 个循环片段 | 组内叠化衔接点: {total_internal_cuts} 处（{dissolve_frames} 帧，前后各留 {handle} 帧余量，组间空隙完全保留）",
    ]

    if dry_run:
        summary_lines.append("【预览模式】未修改时间线，未导入新时间线。")
        for grp in group_plans[:12]:
            if grp["status"] in {"skipped_no_video", "skipped_ambiguous", "already_covered"}:
                label = {"skipped_no_video": "无匹配视频，已跳过", "skipped_ambiguous": "多素材且未铺满，已跳过",
                         "already_covered": "视频已铺满，保留现有剪辑"}[grp["status"]]
                summary_lines.append(
                    f"  组 #{grp['group_index']} [{grp['start']}~{grp['end']}]: {label}"
                )
            else:
                summary_lines.append(
                    f"  组 #{grp['group_index']} [{grp['start']}~{grp['end']}] ({grp['duration']}帧) "
                    f"<- 素材「{grp['source_name']}」: {len(grp['segments'])} 段, 组内叠化 {len(grp['internal_cuts'])} 处"
                )
        if len(group_plans) > 12:
            summary_lines.append(f"  ... 其余 {len(group_plans) - 12} 组省略")
        return "\n".join(summary_lines)

    if not looped_groups:
        raise RuntimeError("没有找到可安全循环的组。请查看预览：已覆盖、多素材和没有对应视频的组均未修改。")

    # ---------------- Mode 1: FCP7 XML 原生 24 帧叠化副本 ----------------
    if mode == "xml":
        export_type = getattr(resolve, "EXPORT_FCP_7_XML", None) if resolve is not None else None
        export_subtype = getattr(resolve, "EXPORT_NONE", 0) if resolve is not None else 0
        if export_type is None:
            raise RuntimeError("当前 Resolve 对象缺少 EXPORT_FCP_7_XML 常量，无法使用 XML 模式。")

        before = _timeline_catalog(project)
        if _object_id(timeline) not in before:
            raise RuntimeError("无法在当前工程中确认原时间线，未导入副本。")
        untouched = _untouched_track_layout(timeline, video_track)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8]
        new_tl_name = f"{timeline.GetName()}_循环叠化_{stamp}"

        work_dir = os.path.dirname(os.path.abspath(xml_output_path)) if xml_output_path else tempfile.mkdtemp(prefix="sol_resolve_loop_")
        os.makedirs(work_dir, exist_ok=True)
        src_xml_path = os.path.join(work_dir, f"source_{stamp}.xml")
        dst_xml_path = os.path.abspath(xml_output_path) if xml_output_path else os.path.join(work_dir, "loop_plan.xml")

        exported_ok = timeline.Export(src_xml_path, export_type, export_subtype)
        if not exported_ok or not os.path.isfile(src_xml_path):
            raise RuntimeError(f"导出原时间线 FCP7 XML 失败：{src_xml_path}")

        with open(src_xml_path, "r", encoding="utf-8-sig") as fh:
            src_xml_text = fh.read()

        rewritten_xml, stats = rewrite_fcp7_xml_with_group_loops(
            xml_text=src_xml_text,
            group_plans=group_plans,
            video_track=video_track,
            dissolve_frames=dissolve_frames,
            new_timeline_name=new_tl_name,
        )
        expected = _xml_track_signature(rewritten_xml, video_track)
        if stats["inserted_transitions"] != total_internal_cuts:
            raise RuntimeError("生成的 XML 转场数量与分组方案不符，未导入。")
        with open(dst_xml_path, "x", encoding="utf-8") as fh:
            fh.write(rewritten_xml)

        try:
            imported_tl = media_pool.ImportTimelineFromFile(
                dst_xml_path, {"timelineName": new_tl_name, "importSourceClips": False},
            )
            uid = _object_id(imported_tl)
            if not uid or uid in before or imported_tl.GetName() != new_tl_name:
                raise RuntimeError("导入没有返回可确认的新时间线。")
            with tempfile.TemporaryDirectory(prefix="resolve-loop-verification-") as readback:
                _verify_imported_xml(imported_tl, expected, timeline_origin, video_track,
                                     untouched, export_type, export_subtype, readback)
        except Exception as exc:
            rolled_back = _rollback_import(project, media_pool, new_tl_name, before, timeline)
            note = "失败副本已清理或未创建。" if rolled_back else "不能确认失败副本已清理；请检查，不要直接重跑。"
            raise RuntimeError(f"{exc} {note}\n计划 XML：{dst_xml_path}") from exc

        summary_lines.append(
            f"已导入全新副本时间线「{new_tl_name}」（原时间线未改动）！"
            f"\n已读回核对落点及转场：{stats['inserted_clips']} 个分组循环片段、{stats['inserted_transitions']} 处原生 {dissolve_frames} 帧交叉叠化。"
            f"\nXML 存档：{dst_xml_path}"
        )
        return "\n".join(summary_lines)

    # ---------------- Mode 2: 轨道直写模式（非破坏性 + 严格校验防部分写入） ----------------
    current_v_tracks = int(timeline.GetTrackCount("video") or 0)
    if output_track and int(output_track) == int(video_track):
        raise RuntimeError(
            f"为防止破坏原剪辑，轨道直写模式禁止直接覆盖源视频轨 V{video_track}。"
            f"请将输出轨留空（自动新建 V{current_v_tracks + 1}）或指定空白轨。"
        )
    dest_track = int(output_track) if (output_track and int(output_track) > 0) else (current_v_tracks + 1)

    if not _object_id(timeline) or _object_id(project.GetCurrentTimeline()) != _object_id(timeline):
        raise RuntimeError("当前活动时间线已改变，未写入。")
    if dest_track <= current_v_tracks and _items(timeline, "video", dest_track):
        raise RuntimeError(f"目标输出轨 V{dest_track} 非空，未修改任何片段。")

    all_clip_infos = []
    all_expected_segments = []
    for grp in looped_groups:
        mpi = grp["media_pool_item"]
        for seg in grp["segments"]:
            all_clip_infos.append(
                {
                    "mediaPoolItem": mpi,
                    "startFrame": seg["src_start"],
                    "endFrame": seg["src_end"] - 1,  # Resolve AppendToTimeline endFrame 为闭区间
                    "mediaType": 1,
                    "trackIndex": dest_track,
                    "recordFrame": seg["rec_start"],
                }
            )
            all_expected_segments.append(seg)

    added_tracks = []
    created = []
    append_started = False
    try:
        while current_v_tracks < dest_track:
            ok = timeline.AddTrack("video")
            count_after = int(timeline.GetTrackCount("video"))
            if count_after == current_v_tracks + 1:
                added_tracks.append(count_after)
            if not ok or count_after != current_v_tracks + 1:
                raise RuntimeError(f"无法确认新建 V{current_v_tracks + 1}。")
            current_v_tracks = count_after
        if _object_id(project.GetCurrentTimeline()) != _object_id(timeline):
            raise RuntimeError("当前活动时间线发生变化，未提交片段。")
        if _items(timeline, "video", dest_track):
            raise RuntimeError("输出轨已有其他片段，未提交片段。")
        append_started = True
        created = media_pool.AppendToTimeline(all_clip_infos)
        _verify_track_write(timeline, dest_track, all_expected_segments, created)
    except Exception as exc:
        rolled_back = _rollback_track(timeline, dest_track, all_clip_infos if append_started else (), created, added_tracks)
        rb_note = "已读回确认半成品已清理。" if rolled_back else "不能确认已回滚，请检查输出轨，不要直接重跑。"
        raise RuntimeError(f"{exc} {rb_note}") from exc

    summary_lines.append(
        f"已安全写入 {len(all_expected_segments)} 个分组循环片段到空白轨 V{dest_track}（原轨 V{video_track} 未改动）。"
    )
    if total_internal_cuts > 0:
        summary_lines.append(
            f"注意：track 模式仅完成余量预留（每组内 {total_internal_cuts} 处衔接点），不添加转场。"
            "如需全自动只在组内生成原生 24 帧交叉叠化，请改用默认 xml 模式。"
        )
    return "\n".join(summary_lines)


def show_fusion_dialog(dvr, resolve, project, timeline):
    fusion = globals().get("fusion") or resolve.Fusion() or dvr.scriptapp("Fusion")
    ui = getattr(fusion, "UIManager", None) if fusion else None
    disp_cls = getattr(dvr, "UIDispatcher", None)
    if not ui or not disp_cls:
        return None

    dispatcher = disp_cls(ui)
    result = {"ok": False}

    win = dispatcher.AddWindow(
        {
            "ID": "LoopDissolveWin",
            "WindowTitle": "SOL · 分组视频循环（原生 24 帧叠化）",
            "Geometry": [420, 240, 480, 340],
        },
        [
            ui.VGroup(
                {"Spacing": 8},
                [
                    ui.Label({
                        "Text": f"当前时间线：{timeline.GetName()} ({get_timeline_fps(project, timeline):g} fps)",
                        "Weight": 0,
                    }),
                    ui.HGroup({"Weight": 0, "Spacing": 6}, [
                        ui.Label({"Text": "执行模式", "MinimumSize": [96, 24], "Weight": 0}),
                        ui.ComboBox({"ID": "ExecMode", "MinimumSize": [220, 24], "Weight": 1}),
                    ]),
                    ui.HGroup({"Weight": 0, "Spacing": 6}, [
                        ui.Label({"Text": "源视频轨 V", "MinimumSize": [96, 24], "Weight": 0}),
                        ui.LineEdit({"ID": "VideoTrack", "Text": "1", "MinimumSize": [52, 24], "Weight": 0}),
                        ui.Label({"Text": "输出轨 V(0=新轨)", "MinimumSize": [110, 24], "Weight": 0}),
                        ui.LineEdit({"ID": "OutputTrack", "Text": "0", "MinimumSize": [52, 24], "Weight": 0}),
                    ]),
                    ui.HGroup({"Weight": 0, "Spacing": 6}, [
                        ui.Label({"Text": "参照分组轨", "MinimumSize": [96, 24], "Weight": 0}),
                        ui.ComboBox({"ID": "RefType", "MinimumSize": [110, 24], "Weight": 1}),
                        ui.Label({"Text": "编号", "MinimumSize": [36, 24], "Weight": 0}),
                        ui.LineEdit({"ID": "RefTrack", "Text": "1", "MinimumSize": [52, 24], "Weight": 0}),
                    ]),
                    ui.HGroup({"Weight": 0, "Spacing": 6}, [
                        ui.Label({"Text": "叠化帧数", "MinimumSize": [96, 24], "Weight": 0}),
                        ui.LineEdit({"ID": "DissolveFrames", "Text": "24", "MinimumSize": [60, 24], "Weight": 0}),
                        ui.Label({"Text": "合并容差(帧)", "MinimumSize": [82, 24], "Weight": 0}),
                        ui.LineEdit({"ID": "MergeTol", "Text": "0", "MinimumSize": [52, 24], "Weight": 0}),
                    ]),
                    ui.Label({
                        "ID": "StatusLabel",
                        "Text": "推荐 XML 副本模式：每组循环各自素材，只在组内生成原生 24 帧叠化，原时间线零修改。",
                        "WordWrap": True,
                        "Weight": 1,
                    }),
                    ui.HGroup({"Weight": 0, "Spacing": 8}, [
                        ui.Button({"ID": "PreviewBtn", "Text": "预览分组方案"}),
                        ui.Button({"ID": "RunBtn", "Text": "开始执行"}),
                        ui.Button({"ID": "CloseBtn", "Text": "关闭"}),
                    ]),
                ],
            )
        ],
    )

    items = win.GetItems()
    items["ExecMode"].AddItem("FCP7 XML 原生叠化副本（推荐，不动原时间线）")
    items["ExecMode"].AddItem("新建空白轨直写（仅铺设余量，不动原 V1）")
    items["ExecMode"].CurrentIndex = 0

    items["RefType"].AddItem("音频轨 (Audio)")
    items["RefType"].AddItem("视频轨 (Video)")
    items["RefType"].CurrentIndex = 0

    def read_params():
        return {
            "mode": "xml" if items["ExecMode"].CurrentIndex == 0 else "track",
            "video_track": max(1, parse_int(items["VideoTrack"].Text, 1)),
            "output_track": max(0, parse_int(items["OutputTrack"].Text, 0)),
            "ref_type": "audio" if items["RefType"].CurrentIndex == 0 else "video",
            "ref_track": max(1, parse_int(items["RefTrack"].Text, 1)),
            "dissolve_frames": max(0, parse_int(items["DissolveFrames"].Text, 24)),
            "merge_tolerance": max(0, parse_int(items["MergeTol"].Text, 0)),
        }

    def on_preview(_ev):
        try:
            msg = execute_loop_fill(project, timeline, resolve=resolve, dry_run=True, **read_params())
            items["StatusLabel"].Text = msg
        except Exception as exc:
            items["StatusLabel"].Text = f"错误：{exc}"

    def on_run(_ev):
        try:
            msg = execute_loop_fill(project, timeline, resolve=resolve, dry_run=False, **read_params())
            items["StatusLabel"].Text = msg
            result["ok"] = True
        except Exception as exc:
            items["StatusLabel"].Text = f"失败：{exc}"

    def on_close(_ev):
        dispatcher.ExitLoop()

    win.On.PreviewBtn.Clicked = on_preview
    win.On.RunBtn.Clicked = on_run
    win.On.CloseBtn.Clicked = on_close
    win.On.LoopDissolveWin.Close = on_close

    win.Show()
    dispatcher.RunLoop()
    win.Hide()
    return result


def main():
    parser = argparse.ArgumentParser(description="达芬奇分组视频循环 + 组内原生 24 帧叠化脚本")
    parser.add_argument("--probe", action="store_true", help="仅查看当前时间线各轨道与分组信息")
    parser.add_argument("--no-ui", action="store_true", help="跳过弹窗直接按命令行参数执行")
    parser.add_argument("--dry-run", action="store_true", help="仅预览分组循环计算结果，不修改时间线")
    parser.add_argument("--mode", choices=["xml", "track"], default="xml", help="xml=生成带原生叠化的新副本时间线（默认）；track=新建空白轨直写")
    parser.add_argument("--video-track", type=int, default=1, help="源视频轨编号（默认 1）")
    parser.add_argument("--output-track", type=int, default=0, help="track 模式的输出轨编号（0=自动新建空白轨，禁止覆盖源轨）")
    parser.add_argument("--ref-type", choices=["audio", "video"], default="audio", help="参照分组轨道类型（默认 audio）")
    parser.add_argument("--ref-track", type=int, default=1, help="参照分组轨道编号（默认 1）")
    parser.add_argument("--dissolve", type=int, default=24, help="组内叠化总帧数（默认 24，前后各留 12 帧余量）")
    parser.add_argument("--merge-tolerance", type=int, default=0, help="参照轨相邻片段合并容差帧数（默认 0，严格保留组间空隙）")
    parser.add_argument("--xml-out", default="", help="可选：指定生成的 FCP7 XML 保存路径")
    args = parser.parse_args()

    dvr, resolve, project, timeline = connect_resolve()

    if args.probe:
        probe_timeline(
            project,
            timeline,
            video_track=args.video_track,
            ref_type=args.ref_type,
            ref_track=args.ref_track,
            merge_tolerance=args.merge_tolerance,
        )
        return

    if not args.no_ui and not args.dry_run:
        shown = show_fusion_dialog(dvr, resolve, project, timeline)
        if shown is not None:
            return

    report = execute_loop_fill(
        project=project,
        timeline=timeline,
        resolve=resolve,
        video_track=args.video_track,
        ref_type=args.ref_type,
        ref_track=args.ref_track,
        dissolve_frames=args.dissolve,
        merge_tolerance=args.merge_tolerance,
        mode=args.mode,
        output_track=args.output_track,
        xml_output_path=args.xml_out,
        dry_run=args.dry_run,
    )
    print(report)


if __name__ == "__main__":
    main()
