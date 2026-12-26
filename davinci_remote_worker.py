"""Isolated Resolve API worker for the PyQt DaVinci remote.

The GUI launches this module through main.py (also in PyInstaller builds).
Only JSON-compatible data crosses the process boundary; Resolve objects stay
inside this process so a scripting bridge failure cannot crash Qt itself.
"""

import json
import os
import sys
import time
import traceback

from davinci_legacy.timeline_naming import get_timeline_task_name


RESULT_PREFIX = "__DAVINCI_RESULT__"


def _resolve_module():
    if sys.platform.startswith("win"):
        module_dir = os.path.join(
            os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
            "Blackmagic Design", "DaVinci Resolve", "Support", "Developer",
            "Scripting", "Modules",
        )
    elif sys.platform == "darwin":
        module_dir = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
    else:
        module_dir = "/opt/resolve/Developer/Scripting/Modules"
    if module_dir not in sys.path:
        sys.path.append(module_dir)
    import DaVinciResolveScript  # type: ignore[import-not-found]
    return DaVinciResolveScript


def _current_timeline():
    # Connecting must not restore or foreground Resolve. Preview/apply retain
    # their timeline and clip checks without changing the user's active app.
    api = _resolve_module()
    resolve = api.scriptapp("Resolve")
    if not resolve:
        raise RuntimeError(
            "无法连接 DaVinci Resolve。请先启动达芬奇并打开项目；"
            "如果使用免费版，外部脚本连接可能不可用。"
        )
    manager = resolve.GetProjectManager()
    project = manager.GetCurrentProject() if manager else None
    if not project:
        raise RuntimeError("达芬奇尚未打开项目。")
    timeline = project.GetCurrentTimeline()
    # A switch made just before the request may still be in Resolve's queue.
    # A second read is cheap and must happen before any editing/export action.
    time.sleep(0.1)
    timeline = project.GetCurrentTimeline() or timeline
    if not timeline:
        raise RuntimeError("达芬奇尚未打开时间线。")
    return resolve, project, timeline


def _probe(_payload):
    from davinci_legacy import subtitle_review

    _resolve, project, timeline = _current_timeline()
    video_tracks = []
    for number in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        clips = timeline.GetItemListInTrack("video", number) or []
        video_tracks.append({"track": number, "count": len(clips)})
    subtitles = subtitle_review.get_all_subtitle_items(timeline)
    return {
        "project": str(project.GetName() or ""),
        "timeline": str(timeline.GetName() or ""),
        "task_name": get_timeline_task_name(timeline),
        "subtitle_count": len(subtitles),
        "video_tracks": video_tracks,
        "subtitles": [
            {"index": index, "start": int(item["start"]),
             "original": str(item.get("original_text") or "")}
            for index, item in enumerate(subtitles, 1)
        ],
    }


def _export(payload):
    from davinci_legacy import batch_export

    _resolve, project, timeline = _current_timeline()
    settings = dict(batch_export.DEFAULTS)
    settings.update(payload.get("settings") or {})
    # The old routine displays a Fusion error dialog only if ui is supplied.
    # Run the same preflight here so failure is returned to the Qt interface.
    if settings.get("preflight_alignment", True):
        audio = batch_export.sort_timeline_items(
            timeline.GetItemListInTrack("audio", settings["audio_track"]) or []
        )
        if audio:
            check = batch_export.check_video_audio_alignment(timeline, audio, settings)
            if check["issues"]:
                raise RuntimeError(batch_export.format_preflight_report(settings, check))
            print("导出前音视频对齐检查通过。")
            settings["preflight_alignment"] = False  # Do not scan twice.
    jobs = batch_export.execute_export(project, timeline, settings, ui=None)
    return {"message": "已创建 {} 个渲染任务。".format(len(jobs)), "job_count": len(jobs)}


def _subtitle(payload):
    from davinci_legacy import subtitle_review

    resolve, _project, timeline = _current_timeline()
    subtitles = subtitle_review.get_all_subtitle_items(timeline)
    if not subtitles:
        raise RuntimeError("当前时间线没有字幕。")
    settings = payload.get("settings") or {}
    correct_text = str(settings.get("correct_text") or "").strip()
    if not correct_text:
        raise ValueError("请先输入正确文稿。")
    result = {"message": "", "reviews": [], "ai_review_prompt": ""}

    def capture_review(_resolve, _project, _timeline, _fusion, message, items, prompt):
        result["message"] = str(message)
        result["reviews"] = [
            {key: item.get(key) for key in (
                "index", "start", "original", "review_text", "color_name",
                "severity", "accuracy", "error_ratio", "error_count",
            )}
            for item in items
        ]
        result["ai_review_prompt"] = str(prompt)

    subtitle_review.show_review_dialog = capture_review
    subtitle_review.show_result_dialog = lambda _fusion, _title, message: result.update(
        message=str(message)
    )
    ok = subtitle_review.process_subtitles(
        resolve, resolve.Fusion(), timeline, subtitles, correct_text,
        int(settings.get("pink_threshold", 35)),
        bool(settings.get("clear_previous_marks", True)),
        bool(settings.get("force_first_block", True)),
    )
    if not ok:
        raise RuntimeError(result["message"] or "无法可靠核对当前字幕范围。")
    return result


def _track(payload):
    from davinci_legacy import track_fill

    _resolve, project, timeline = _current_timeline()
    settings = payload.get("settings") or {}
    if settings.get("operation") == "watermark_batch":
        count = track_fill.run_watermark_batch(timeline, project, settings)
        return {"message": "水印铺设完成：{} 个片段。".format(count)}
    if not track_fill.match_media_to_clips(timeline, project, settings):
        raise RuntimeError("轨道铺设未完成，请查看上方执行日志中的 ERROR 说明。")
    return {"message": "轨道铺设完成；请在时间线上核对结果。"}


def _jump(payload):
    from davinci_legacy import subtitle_review

    resolve, project, timeline = _current_timeline()
    frame = int(payload.get("frame"))
    timecode = subtitle_review.timeline_frame_to_timecode(project, timeline, frame)
    resolve.OpenPage("edit")
    if not timeline.SetCurrentTimecode(timecode):
        raise RuntimeError("达芬奇未接受时间码 {}。".format(timecode))
    return {"message": "已定位到 {}（帧 {}）。".format(timecode, frame)}


def _fusion_preview(payload):
    from davinci_legacy import fusion_batch

    api = _resolve_module()
    resolve, _project, timeline = _current_timeline()
    return fusion_batch.preview(api, resolve, timeline, str(payload.get("text") or ""),
                                int(payload.get("track") or 0))


def _fusion_apply(payload):
    from davinci_legacy import fusion_batch

    api = _resolve_module()
    resolve, _project, timeline = _current_timeline()
    return fusion_batch.apply(api, resolve, timeline, payload)


def _workflow_node(payload):
    from davinci_legacy.node_operations import dispatch

    resolve = _resolve_module().scriptapp("Resolve")
    if not resolve:
        raise RuntimeError("无法连接 DaVinci Resolve。请打开 Resolve Studio，启用外部脚本「本地」。")
    return dispatch(resolve, payload.get("operation"), payload.get("reference", {}),
                    payload.get("args", {}), allow_write=payload.get("allow_write") is True)


_SMART_EDIT_ACTIONS = {
    "snapshot", "timelines", "apply", "music", "music_batch",
    "subtitle", "subtitles", "gap_plan", "gap_repair", "number_slots",
}


def _smart_edit_execute(resolve, project, timeline, payload):
    from davinci_legacy.edit_timing import TIMING_PREFIX, measure, timing_scope
    from davinci_legacy.smart_edit import dispatch, select_destination, timeline_choices

    action = payload.get("action")
    if action not in _SMART_EDIT_ACTIONS:
        raise ValueError("智能剪辑的达芬奇操作无效。")

    def log_timing(message):
        print(TIMING_PREFIX + message, flush=True)

    with timing_scope(log_timing if payload.get("timing") is True else None):
        if action == "timelines":
            return timeline_choices(project, timeline)
        if action in {"apply", "music", "music_batch", "subtitle", "subtitles", "number_slots"}:
            with measure("确认目标时间线"):
                timeline = select_destination(resolve, project, payload["reference"])
        return dispatch(resolve, project, timeline, action, payload)


def _smart_edit(payload):
    from davinci_legacy.edit_timing import TIMING_PREFIX, measure, timing_scope

    def log_timing(message):
        print(TIMING_PREFIX + message, flush=True)

    with timing_scope(log_timing if payload.get("timing") is True else None):
        with measure("连接 Resolve 并读取当前时间线"):
            resolve, project, timeline = _current_timeline()
    return _smart_edit_execute(resolve, project, timeline, payload)


def _run_smart_edit_session():
    """Serve multiple sequential smart_edit requests over one live Resolve connection."""
    from davinci_legacy.edit_timing import TIMING_PREFIX, measure, timing_scope

    resolve = project = timeline = None
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
            if payload.get("action") == "close":
                print(RESULT_PREFIX + json.dumps({"ok": True, "data": {}}, ensure_ascii=False), flush=True)
                return 0
            if resolve is None:
                def log_timing(message):
                    print(TIMING_PREFIX + message, flush=True)

                with timing_scope(log_timing if payload.get("timing") is True else None):
                    with measure("连接 Resolve 并读取当前时间线（长驻会话）"):
                        resolve, project, timeline = _current_timeline()
            else:
                manager = resolve.GetProjectManager()
                project = manager.GetCurrentProject() if manager else None
                timeline = project.GetCurrentTimeline() if project else None
                if not project or not timeline:
                    resolve, project, timeline = _current_timeline()
            result = _smart_edit_execute(resolve, project, timeline, payload)
            encoded = json.dumps({"ok": True, "data": result}, ensure_ascii=False, allow_nan=True)
            print(RESULT_PREFIX + encoded, flush=True)
        except BaseException as exc:
            traceback.print_exc()
            print(RESULT_PREFIX + json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), flush=True)
    return 0


_ACTIONS = {
    "probe": _probe,
    "export": _export,
    "subtitle": _subtitle,
    "track": _track,
    "jump": _jump,
    "fusion_preview": _fusion_preview,
    "fusion_apply": _fusion_apply,
    "workflow_node": _workflow_node,
    "smart_edit": _smart_edit,
}


def main(args=None):
    args = list(sys.argv[1:] if args is None else args)
    action = args[0] if args else ""
    if action == "smart_edit_session":
        return _run_smart_edit_session()
    try:
        if action not in _ACTIONS:
            raise ValueError("未知达芬奇命令：{}".format(action))
        payload = json.load(sys.stdin)
        result = _ACTIONS[action](payload)
        encoded = json.dumps({"ok": True, "data": result}, ensure_ascii=False, allow_nan=action != "workflow_node")
        if action == "workflow_node" and len(encoded.encode("utf-8")) > 1024 * 1024:
            raise ValueError("节点结果超过 1 MB，请缩小分页或读取更具体的对象。")
        print(RESULT_PREFIX + encoded)
        return 0
    except BaseException as exc:
        traceback.print_exc()
        print(RESULT_PREFIX + json.dumps({
            "ok": False, "error": str(exc),
        }, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
