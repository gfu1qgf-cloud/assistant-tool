"""Small, explicit Resolve API adapter. Live scripting objects never leave the worker."""
from decimal import Decimal, ROUND_HALF_UP
import math
import os
from pathlib import Path
import re


TRACKS = ("video", "audio", "subtitle")
COLORS = ("Blue", "Cyan", "Green", "Yellow", "Red", "Pink", "Purple", "Fuchsia", "Rose",
          "Lavender", "Sky", "Mint", "Lemon", "Sand", "Cocoa", "Cream")
READS = frozenset({
    "connection", "project_library", "current_project", "project_settings", "timelines",
    "current_timeline", "timeline_at", "timeline_info", "tracks", "track_items", "timeline_markers",
    "timeline_item", "color_nodes", "current_bin", "root_bin", "bin_contents", "sub_bin", "media_clip",
    "render_options", "render_jobs", "render_status", "project_libraries", "remote_workstations",
    "clip_transcription",
})
WRITES = frozenset({
    "create_timeline", "select_timeline", "add_track", "enable_track", "add_marker", "seek", "import_media",
    "create_bin", "append_clip", "append_stills",
    "save_project", "queue_render", "start_render", "import_timeline", "rename_bin",
    "trim_item_edge", "assign_render_workstation", "transcribe_clip",
})
MAX_ROWS = 300
TIMELINE_FORMATS = {".aaf", ".adl", ".edl", ".xml", ".fcpxml", ".otio"}
TRANSCRIBING = {"initializing", "analyzing", "cancelling"}
STILL_SUFFIXES = {".png", ".jpg", ".jpeg"}
MAX_STILLS = 30
MAX_STILL_SECONDS = 600


def uid(obj):
    value = obj.GetUniqueId() if obj else None
    if not isinstance(value, str) or not value:
        raise ValueError("Resolve 未返回稳定 ID，无法安全引用这个对象。")
    return value


def index(value, length, label):
    if type(value) is not int or not 1 <= value <= length:
        raise ValueError(f"{label}须在 1–{length} 之间；找不到对应对象。")
    return value


def text(value, label, *, optional=False, limit=500):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value or (not optional and not value.strip()):
        raise ValueError(f"{label}无效或过长。")
    return value if optional else value.strip()


def page(items, args):
    first, limit = args.get("first", 1), args.get("limit", 100)
    index(first, 1000000, "起始序号")
    index(limit, MAX_ROWS, "读取条数")
    return list(enumerate(items[first - 1:first - 1 + limit], first)), len(items)


def rows(items, args, describe):
    entries, total = page(items, args)
    return {"rows": [describe(i, item) for i, item in entries], "total": total, "first": args.get("first", 1)}


def plain(value, depth=0):
    if depth > 24:
        raise ValueError("Resolve 返回的数据层级过深。")
    if value is None or type(value) in (str, bool, int, float):
        return value
    if isinstance(value, (list, tuple)):
        return [plain(item, depth + 1) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if type(key) not in (str, int, float) or str(key) in result:
                raise ValueError("Resolve 返回了不能安全转换的字典键。")
            result[str(key)] = plain(item, depth + 1)
        return result
    raise ValueError("Resolve 返回了不能直接输出的对象。")


def markers(items, args):
    return rows(sorted((items or {}).items(), key=lambda item: float(item[0])), args,
                lambda _i, pair: {"frame": float(pair[0]), **pair[1]})


def timeline_ref(project_id, timeline):
    return {"project_id": project_id, "timeline_id": uid(timeline), "name": timeline.GetName()}


def child_ref(project_id, path, folder):
    return {"project_id": project_id, "folder_ids": [*path, uid(folder)], "name": folder.GetName()}


def find_timeline(project, ref):
    target = ref.get("timeline_id")
    if not isinstance(target, str) or not target:
        raise ValueError("缺少时间线标识，请连接达芬奇时间线输出。")
    current = project.GetCurrentTimeline()
    if current and uid(current) == target:
        return current
    for i in range(1, project.GetTimelineCount() + 1):
        item = project.GetTimelineByIndex(i)
        if item and uid(item) == target:
            return item
    raise ValueError("引用的时间线已不存在；未使用同名时间线替代。")


def find_bin(pool, ref):
    ids = ref.get("folder_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 32 or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("缺少媒体箱引用。")
    folder = pool.GetRootFolder()
    if uid(folder) != ids[0]:
        raise ValueError("素材池根目录已变化。")
    for target in ids[1:]:
        folder = next((item for item in folder.GetSubFolderList() or [] if uid(item) == target), None)
        if folder is None:
            raise ValueError("媒体箱已移动或删除，请重新读取。")
    return folder


def current_bin_ref(pool, project_id):
    current_id = uid(pool.GetCurrentFolder())
    root = pool.GetRootFolder()
    stack = [(root, [uid(root)])]
    visited = set()
    while stack:
        folder, path = stack.pop()
        if path[-1] == current_id:
            return {"project_id": project_id, "folder_ids": path, "name": folder.GetName()}
        if path[-1] in visited:
            continue
        visited.add(path[-1])
        if len(visited) >= 10000:
            break
        if len(path) < 32:
            stack.extend((item, [*path, uid(item)]) for item in folder.GetSubFolderList() or [])
    raise ValueError("未在根目录下找到当前媒体箱；可以从素材池根目录逐级选择。")


def accepted(value, action):
    if not value:
        raise RuntimeError(f"Resolve 未确认{action}成功，请先回 Resolve 核对，不要直接重试写入。")
    return value


def require_sdk_version(resolve, operation, minimum):
    version = str(resolve.GetVersionString())
    match = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", version)
    if not match or tuple(int(part or 0) for part in match.groups()) < minimum:
        raise ValueError(f"{operation} 需要 Resolve {'.'.join(map(str, minimum))} 或更高版本；当前为 {version}。")


def sdk(resolve, target, method, minimum=(21, 2, 1)):
    require_sdk_version(resolve, method, minimum)
    action = getattr(target, method, None)
    if not callable(action):
        raise ValueError(f"当前 Resolve 脚本接口未开放 {method}；请检查版本与 Studio 授权。")
    return action


def render_job_state(project, job):
    return project.GetRenderJobStatus(job) or {}


def require_pending_render(status):
    if str(status.get("JobStatus") or "").strip().casefold() not in {"ready", "queued"}:
        raise ValueError("只操作状态明确为待渲染的作业；请先在 Resolve 检查作业状态。")


def still_frames(project, timeline, seconds):
    if type(seconds) not in (int, float) or not 0 < seconds <= MAX_STILL_SECONDS:
        raise ValueError("每张图片的时长须大于 0 秒且不超过 600 秒。")
    value = timeline.GetSetting("timelineFrameRate") or project.GetSetting("timelineFrameRate")
    fps_text = re.fullmatch(r"(\d+(?:\.\d+)?)(?:\s*(?:DF|NDF))?", str(value).strip(), re.IGNORECASE)
    if not fps_text:
        raise ValueError("未读到时间线帧率；没有猜测默认帧率。")
    fps = Decimal(fps_text[1])
    if not 0 < fps <= 1000:
        raise ValueError("时间线帧率无效。")
    frames = int((Decimal(str(seconds)) * fps).to_integral_value(rounding=ROUND_HALF_UP))
    if frames < 1:
        raise ValueError("指定时长不足一帧；请增大秒数。")
    return frames, float(fps)


def integral_frame(value):
    if type(value) not in (float, int) or not math.isfinite(value) or int(value) != value:
        raise ValueError("Resolve 未返回有效的整帧边界。")
    return int(value)


def still_path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def check_still_target(project, timeline, track, timeline_id):
    if uid(project.GetCurrentTimeline()) != timeline_id:
        raise ValueError("输入时间线不是当前时间线；不会切换时间线。")
    if timeline.GetIsTrackLocked("video", track):
        raise ValueError("目标视频轨已锁定；未添加图片。")
    if project.IsRenderingInProgress():
        raise ValueError("Resolve 正在渲染；未继续添加图片。")


def still_track_items(timeline, track):
    return {uid(item): item for item in timeline.GetItemListInTrack("video", track) or []}


def still_interval(item):
    position = integral_frame(item.GetStart())
    return position, position + integral_frame(item.GetDuration())


def append_stills(resolve, project, timeline, args):
    require_sdk_version(resolve, "图片定长", (21, 2, 1))
    track = index(args.get("track", 1), timeline.GetTrackCount("video"), "视频轨道序号")
    timeline_id = uid(timeline)
    check_still_target(project, timeline, track, timeline_id)
    frames, fps = still_frames(project, timeline, args.get("seconds", 5))
    sources = args.get("paths")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_STILLS:
        raise ValueError("请选择 1–30 张本地 PNG 或 JPEG 图片。")
    files = []
    for source in sources:
        path = Path(text(source, "图片路径", limit=4096))
        if not path.is_absolute() or path.suffix.lower() not in STILL_SUFFIXES or not path.is_file():
            raise ValueError("只接受已存在的本地 PNG / JPG / JPEG 图片；本批未导入。")
        files.append(path)
    requested = [still_path_key(path) for path in files]
    pool = project.GetMediaPool()
    imported = {}
    for clip in pool.ImportMedia(list(dict.fromkeys(map(str, files)))) or []:
        name = clip.GetClipProperty("File Path")
        if isinstance(name, str) and name:
            imported[still_path_key(name)] = clip
    if any(key not in imported for key in requested):
        raise RuntimeError("Resolve 未逐一返回对应的图片素材；没有添加片段，已导入的素材可能保留在媒体池。")
    start = integral_frame(timeline.GetStartFrame())
    items = still_track_items(timeline, track)
    cursor = max((start, *(still_interval(item)[1] for item in items.values())))
    records = []
    for file, key in zip(files, requested):
        clip = imported[key]
        try:
            check_still_target(project, timeline, track, timeline_id)
            existing = still_track_items(timeline, track)
            if existing.keys() != items.keys() or any(still_interval(item)[1] > cursor for item in existing.values()):
                raise RuntimeError("目标轨道在运行中发生变化；未覆盖后续片段。")
            result = pool.AppendToTimeline([{
                "mediaPoolItem": clip, "startFrame": 0, "endFrame": frames, "mediaType": 1,
                "trackIndex": track, "recordFrame": cursor,
            }]) or []
            if len(result) != 1:
                raise RuntimeError("没有收到唯一的新片段，未尝试重插。")
            identifier = uid(result[0])
            items = still_track_items(timeline, track)
            if identifier in existing or items.keys() != (existing.keys() | {identifier}):
                raise RuntimeError("放入后目标轨道与预期不符，请核对。")
            source_id = uid(clip)

            def measure(items):
                item = items.get(identifier)
                if (item is None or integral_frame(item.GetStart()) != cursor
                        or uid(item.GetMediaPoolItem()) != source_id):
                    raise RuntimeError("目标轨上的新片段位置或素材不符，请核对。")
                return item, integral_frame(item.GetDuration())

            item, actual = measure(items)
            if actual != frames:
                # Resolve can ignore source ranges for stills. Only resize the
                # verified new clip, then read the timeline again independent
                # of the SetEnd result (some SDK calls can silently no-op).
                check_still_target(project, timeline, track, timeline_id)
                items = still_track_items(timeline, track)
                item, actual = measure(items)
                if items.keys() != (existing.keys() | {identifier}) or any(
                    still_interval(other)[1] > cursor for i, other in items.items() if i != identifier
                ):
                    raise RuntimeError("目标轨道在运行中发生变化；未调整时长。")
                if actual != frames:
                    offset = integral_frame(item.GetEnd()) - cursor - actual
                    if offset in (0, -1):
                        sdk(resolve, item, "SetEnd")(cursor + frames + offset, False, False)
                items = still_track_items(timeline, track)
                if items.keys() != (existing.keys() | {identifier}):
                    raise RuntimeError("调整后目标轨道与预期不符，请核对。")
                item, actual = measure(items)
                if actual != frames:
                    check_still_target(project, timeline, track, timeline_id)
                    accepted(timeline.DeleteClips([item], False), "撤销本次定长不符的新片段")
                    raise RuntimeError(f"期望 {frames} 帧，Resolve 实际放入 {actual} 帧；已撤销这一张，不把它计为成功。")
            records.append({"id": identifier, "start": cursor, "duration_frames": actual})
            cursor += actual
        except Exception as error:
            raise RuntimeError(f"已核实添加 {len(records)}/{len(files)} 张；{file.name}：{error}") from error
    return {"fps": fps, "track": track, "clips": records, "duration_frames": frames}


def job_id(row):
    return str(row.get("JobId") or row.get("JobID") or "")


def dispatch(resolve, op, ref, args, *, allow_write=False):
    if op not in READS | WRITES or not isinstance(ref, dict) or not isinstance(args, dict):
        raise ValueError("未注册的 Resolve 操作或无效输入。")
    if op in WRITES and allow_write is not True:
        raise ValueError("预览或未确认的操作不得写入 Resolve。")
    return plain(_dispatch(resolve, op, ref, args))


def _dispatch(resolve, op, ref, args):
    args = dict(args)
    if op == "connection":
        return {"version": resolve.GetVersionString(), "product": resolve.GetProductName()}
    manager = resolve.GetProjectManager()
    if op == "project_library":
        return {"projects": manager.GetProjectListInCurrentFolder() or [],
                "folders": manager.GetFolderListInCurrentFolder() or []}
    if op == "project_libraries":
        current = sdk(resolve, manager, "GetCurrentProjectLibrary")()
        libraries = sdk(resolve, manager, "GetProjectLibraryList")()
        return {"current": current or {}, **rows(libraries or [], args, lambda _i, library: library)}
    project = manager.GetCurrentProject()
    if not project:
        raise ValueError("请先在 Resolve 打开一个工程。")
    project_id = uid(project)
    project_ref = {"project_id": project_id, "name": project.GetName()}
    if op == "current_project":
        return project_ref
    if ref.get("project_id") != project_id:
        raise ValueError("当前 Resolve 工程已切换，未操作其他工程；请重新从当前工程节点取引用。")
    if op in WRITES and project.IsRenderingInProgress():
        raise ValueError("Resolve 正在渲染，未修改工程或队列。")
    if op == "project_settings":
        return project.GetSettings() or {}
    if op == "timelines":
        indexes, total = page(range(1, project.GetTimelineCount() + 1), args)
        return {"rows": [{"index": i, **timeline_ref(project_id, project.GetTimelineByIndex(i))}
                         for i, _ in indexes], "total": total, "first": args.get("first", 1)}
    if op in {"current_timeline", "timeline_at"}:
        timeline = (project.GetCurrentTimeline() if op == "current_timeline" else
                    project.GetTimelineByIndex(index(args.get("index"), project.GetTimelineCount(), "时间线序号")))
        if not timeline:
            raise ValueError("Resolve 没有可用的时间线。")
        return timeline_ref(project_id, timeline)
    if op == "save_project":
        accepted(manager.SaveProject(), "保存工程")
        return project_ref
    if op in {"create_timeline", "import_timeline"}:
        name = text(args.get("name"), "时间线名称")
        for i in range(1, project.GetTimelineCount() + 1):
            existing = project.GetTimelineByIndex(i)
            if existing and existing.GetName() == name:
                raise ValueError("已有同名时间线，未重复创建。")
        pool = project.GetMediaPool()
        if op == "create_timeline":
            return timeline_ref(project_id, accepted(pool.CreateEmptyTimeline(name), "创建时间线"))
        paths = args.get("paths")
        if not isinstance(paths, list) or len(paths) != 1:
            raise ValueError("请选择单个时间线交换文件。")
        source = Path(text(paths[0], "时间线文件", limit=4096))
        if not source.is_absolute() or not source.is_file() or source.suffix.lower() not in TIMELINE_FORMATS:
            raise ValueError("需要已存在的本地 OTIO、FCPXML、XML、AAF、EDL 或 ADL 文件。")
        mode = args.get("source_clips", "import")
        if mode not in {"import", "reuse"}:
            raise ValueError("请选择导入来源素材或使用媒体池现有素材。")
        imported = sdk(resolve, pool, "ImportTimelineFromFile")(str(source), {
            "timelineName": name, "importSourceClips": mode == "import", "setProjectSettings": False,
        })
        return timeline_ref(project_id, accepted(imported, "导入时间线"))

    if op == "render_options":
        fmt = text(args.get("format", ""), "格式", optional=True)
        return {"presets": project.GetRenderPresetList() or [], "formats": project.GetRenderFormats() or {},
                "current": project.GetCurrentRenderFormatAndCodec() or {},
                "codecs": project.GetRenderCodecs(fmt.strip()) or {} if fmt.strip() else {}}
    if op == "render_jobs":
        result = rows(project.GetRenderJobList() or [], args, lambda _i, item: item)
        result["rendering"] = bool(project.IsRenderingInProgress())
        return result
    if op == "remote_workstations":
        hosts = sdk(resolve, project, "GetRemoteRenderingWorkstations")() or []
        return rows(hosts, args, lambda _i, host: {"hostname": host})
    if op in {"render_status", "start_render", "assign_render_workstation"}:
        job = text(args.get("job_id"), "渲染作业 ID")
        if not any(job_id(row) == job for row in project.GetRenderJobList() or []):
            raise ValueError("当前工程队列没有这个作业 ID。")
        if op == "render_status":
            return render_job_state(project, job)
        require_pending_render(render_job_state(project, job))
        if op == "assign_render_workstation":
            mode = args.get("target", "remote")
            if mode == "remote":
                host = text(args.get("hostname"), "远程工作站名称")
                if host in {"*", "?"} or host not in (sdk(resolve, project, "GetRemoteRenderingWorkstations")() or []):
                    raise ValueError("指定工作站不在线或不存在；未改派作业。")
            elif mode == "local":
                host = ""
            else:
                raise ValueError("请选择指定远程工作站或本机渲染。")
            set_host = sdk(resolve, project, "SetRenderJobRemoteWorkstation")
            get_host = sdk(resolve, project, "GetRenderJobRemoteWorkstation")
            accepted(set_host(job, host), "分配渲染工作站")
            actual = get_host(job)
            if actual != host:
                raise RuntimeError("Resolve 未读回预期的工作站；请检查队列，不要盲目重试。")
            return {"job_id": job, "project_id": project_id, "hostname": host, "started": False}
        accepted(project.StartRendering([job], False), "启动指定作业")
        return {"job_id": job, "started": True}

    if op in {"root_bin", "current_bin", "bin_contents", "sub_bin", "media_clip", "import_media", "create_bin",
              "rename_bin", "clip_transcription", "transcribe_clip"}:
        pool = project.GetMediaPool()
        if op == "root_bin":
            return child_ref(project_id, [], pool.GetRootFolder())
        if op == "current_bin":
            return current_bin_ref(pool, project_id)
        folder = find_bin(pool, ref)
        if op == "rename_bin":
            folder_ids = ref["folder_ids"]
            if len(folder_ids) == 1:
                raise ValueError("不改名素材池根目录。")
            name = text(args.get("name"), "新媒体箱名称")
            if name != folder.GetName():
                parent = find_bin(pool, {"folder_ids": folder_ids[:-1]})
                if any(child.GetName().casefold() == name.casefold() and uid(child) != folder_ids[-1]
                       for child in parent.GetSubFolderList() or []):
                    raise ValueError("同层已有同名媒体箱，未改名。")
                accepted(sdk(resolve, folder, "SetName")(name), "重命名媒体箱")
            return child_ref(project_id, folder_ids[:-1], folder)
        if op == "create_bin":
            name = text(args.get("name"), "媒体箱名称")
            if any(item.GetName() == name for item in folder.GetSubFolderList() or []):
                raise ValueError("已有同名子媒体箱，未重复创建。")
            return child_ref(project_id, ref["folder_ids"], accepted(pool.AddSubFolder(folder, name), "创建媒体箱"))
        if op == "sub_bin":
            name = text(args.get("name"), "媒体箱名称")
            matches = [item for item in folder.GetSubFolderList() or [] if item.GetName() == name]
            if len(matches) != 1:
                raise ValueError("子媒体箱不存在或有重名；未猜测选择。")
            return child_ref(project_id, ref["folder_ids"], matches[0])
        if op == "bin_contents":
            return {"folders": rows(folder.GetSubFolderList() or [], args,
                                    lambda _i, item: child_ref(project_id, ref["folder_ids"], item)),
                    "clips": rows(folder.GetClipList() or [], args,
                                  lambda i, item: {"index": i, "id": uid(item), "name": item.GetName()})}
        if op in {"media_clip", "clip_transcription", "transcribe_clip"}:
            media_id = text(args.get("media_id"), "素材 ID")
            item = next((entry for entry in folder.GetClipList() or [] if uid(entry) == media_id), None)
            if item is None:
                raise ValueError("媒体箱里找不到该素材 ID。")
            if op != "media_clip":
                transcript = sdk(resolve, item, "GetTranscription", (21, 1, 0))() or {}
                segments = transcript.get("segments") or []
                if op == "clip_transcription":
                    return {"id": media_id, "available": bool(segments), "language": transcript.get("language"),
                            **rows(segments, args, lambda _i, segment: segment)}
                if segments:
                    return {"id": media_id, "submitted": False, "already_available": True}
                status = sdk(resolve, project, "GetTranscribeAudioStatus", (21, 1, 1))() or {}
                if str(status.get("JobStatus") or "").strip().casefold() in TRANSCRIBING:
                    raise ValueError("Resolve 已有转录进行中；请不要重复提交。")
                speakers = args.get("speakers", "off")
                if speakers not in {"off", "on"}:
                    raise ValueError("说话人检测设置无效。")
                accepted(sdk(resolve, item, "TranscribeAudio", (21, 1, 1))(speakers == "on", False), "提交素材转录")
                return {"id": media_id, "submitted": True, "already_available": False}
            return {"id": media_id, "name": item.GetName(), "properties": item.GetClipProperty() or {},
                    "metadata": item.GetMetadata() or {}, "markers": markers(item.GetMarkers(), args),
                    "flags": item.GetFlagList() or []}
        if uid(pool.GetCurrentFolder()) != uid(folder):
            raise ValueError("Resolve 当前媒体箱与输入不一致；未切换目录或导入文件。")
        paths = args.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_ROWS:
            raise ValueError("请选择 1–300 个本地素材文件。")
        for source in paths:
            name = Path(text(source, "素材路径", limit=4096))
            if not name.is_absolute() or not name.is_file():
                raise ValueError("素材不存在或不是绝对文件路径；未开始导入。")
        items = accepted(pool.ImportMedia([{"FilePath": path} for path in paths]), "导入素材")
        return {"requested": len(paths), "imported": len(items),
                "clips": [{"id": uid(item), "name": item.GetName()} for item in items]}

    timeline = find_timeline(project, ref)
    if op == "timeline_info":
        return {**timeline_ref(project_id, timeline), "start": timeline.GetStartFrame(), "end": timeline.GetEndFrame(),
                "timecode": timeline.GetCurrentTimecode(), "settings": timeline.GetSettings() or {}}
    if op == "timeline_markers":
        return markers(timeline.GetMarkers(), args)
    if op == "tracks":
        return {kind: [{"index": i, "name": timeline.GetTrackName(kind, i),
                        "enabled": timeline.GetIsTrackEnabled(kind, i)}
                       for i in range(1, timeline.GetTrackCount(kind) + 1)] for kind in TRACKS}
    if op in {"track_items", "timeline_item", "add_track", "enable_track", "color_nodes", "trim_item_edge"}:
        kind = "video" if op == "color_nodes" else args.get("track_type")
        if kind not in TRACKS:
            raise ValueError("不支持的轨道类型。")
        if op == "add_track":
            accepted(timeline.AddTrack(kind), "添加轨道")
            return timeline_ref(project_id, timeline)
        track = index(args.get("track"), timeline.GetTrackCount(kind), "轨道序号")
        if op == "enable_track":
            enabled = args.get("enabled")
            if enabled not in {"on", "off"}:
                raise ValueError("请选择启用或关闭轨道。")
            accepted(timeline.SetTrackEnable(kind, track, enabled == "on"), "设置轨道状态")
            return timeline_ref(project_id, timeline)
        items = timeline.GetItemListInTrack(kind, track) or []
        if op == "track_items":
            return rows(items, args, lambda i, item: {
                "index": i, "id": uid(item), "name": item.GetName(),
                "start": item.GetStart(), "end": item.GetEnd(), "duration": item.GetDuration(),
            })
        item_id = text(args.get("item_id"), "片段 ID")
        item = next((entry for entry in items if uid(entry) == item_id), None)
        if item is None:
            raise ValueError("此轨道没有对应片段。")
        if op == "trim_item_edge":
            if uid(project.GetCurrentTimeline()) != uid(timeline):
                raise ValueError("只修剪当前时间线的片段；请先切换时间线。")
            if timeline.GetIsTrackLocked(kind, track):
                raise ValueError("轨道已锁定；未修剪。")
            edge, frame = args.get("edge", "start"), args.get("frame")
            if edge not in {"start", "end"} or type(frame) is not int:
                raise ValueError("请选择片段边界并输入整数帧号。")
            start, end = item.GetStart(), item.GetEnd()
            if not start < frame < end:
                raise ValueError("修剪帧必须严格位于片段起止帧之间；不延长或覆盖相邻片段。")
            method = "SetStart" if edge == "start" else "SetEnd"
            accepted(sdk(resolve, item, method)(frame, False, False), "修剪片段边界")
            return {**timeline_ref(project_id, timeline), "item_id": item_id,
                    "start": item.GetStart(), "end": item.GetEnd()}
        if op == "color_nodes":
            graph = item.GetNodeGraph()
            if not graph:
                raise ValueError("片段没有可读的调色节点图。")
            return rows(range(1, graph.GetNumNodes() + 1), args, lambda i, _value: {
                "index": i, "label": graph.GetNodeLabel(i), "lut": graph.GetLUT(i),
                "tools": graph.GetToolsInNode(i) or []})
        return {"id": item_id, "name": item.GetName(), "properties": item.GetProperties() or {},
                "markers": markers(item.GetMarkers(), args), "flags": item.GetFlagList() or [],
                "fusion_comps": item.GetFusionCompNameList() or []}
    if op == "select_timeline":
        accepted(project.SetCurrentTimeline(timeline), "切换时间线")
        return timeline_ref(project_id, timeline)
    if op == "append_stills":
        return {**timeline_ref(project_id, timeline), **append_stills(resolve, project, timeline, args)}
    if op == "append_clip":
        if uid(project.GetCurrentTimeline()) != uid(timeline):
            raise ValueError("输入时间线不是当前时间线；未追加素材。")
        folder_ref = args.get("folder")
        if not isinstance(folder_ref, dict) or folder_ref.get("project_id") != project_id:
            raise ValueError("素材媒体箱与时间线必须属于同一当前工程。")
        pool = project.GetMediaPool()
        folder = find_bin(pool, folder_ref)
        media_id = text(args.get("media_id"), "素材 ID")
        clip = next((item for item in folder.GetClipList() or [] if uid(item) == media_id), None)
        if clip is None:
            raise ValueError("媒体箱里找不到该素材 ID。")
        items = accepted(pool.AppendToTimeline([{"mediaPoolItem": clip}]), "向当前时间线末尾追加素材")
        return {**timeline_ref(project_id, timeline), "appended": [uid(item) for item in items]}
    if op == "seek":
        if uid(project.GetCurrentTimeline()) != uid(timeline):
            raise ValueError("所选时间线不是当前时间线；请显式连接「切换时间线」。")
        timecode = text(args.get("timecode"), "时间码")
        if not re.fullmatch(r"\d{2}:\d{2}:\d{2}[:;]\d{2,3}", timecode):
            raise ValueError("时间码格式应为 HH:MM:SS:FF 或 HH:MM:SS;FF。")
        accepted(timeline.SetCurrentTimecode(timecode), "定位播放头")
        return timeline_ref(project_id, timeline)
    if op == "add_marker":
        frame, length = args.get("frame"), args.get("duration")
        span = timeline.GetEndFrame() - timeline.GetStartFrame()
        if type(frame) is not int or type(length) is not int or not 0 <= frame < span or not 1 <= length <= span - frame:
            raise ValueError("标记使用相对时间线起点的帧号，位置和时长必须在时间线内。")
        if any(float(key) == frame for key in (timeline.GetMarkers() or {})):
            raise ValueError("这一帧已经有标记，未覆盖。")
        color = args.get("color")
        if color not in COLORS:
            raise ValueError("不支持的标记颜色。")
        accepted(timeline.AddMarker(frame, color, text(args.get("name"), "标记名"),
                                    text(args.get("note", ""), "备注", optional=True, limit=4000), length), "添加标记")
        return timeline_ref(project_id, timeline)
    if op == "queue_render":
        if uid(project.GetCurrentTimeline()) != uid(timeline):
            raise ValueError("引用的时间线不是当前时间线；不会悄悄渲染其他时间线。")
        preset = text(args.get("preset"), "渲染预设")
        if preset not in (project.GetRenderPresetList() or []):
            raise ValueError("指定的渲染预设不存在。")
        target = Path(text(args.get("directory"), "输出目录", limit=4096))
        if not target.is_absolute() or not target.is_dir():
            raise ValueError("请连接已存在的本地输出目录。")
        name = text(args.get("name"), "成品名", limit=160)
        if (name in {".", ".."} or name.endswith((".", " ")) or not name.strip()
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)):
            raise ValueError("成品名只能是有效文件名，不能包含路径。")
        # Isolate this job from existing files and jobs, including retries.
        output = target / name
        output.mkdir(exist_ok=False)
        accepted(project.LoadRenderPreset(preset), "加载预设")
        accepted(project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(output),
                                            "CustomName": name}), "设置渲染参数")
        new_id = accepted(project.AddRenderJob(), "加入渲染队列")
        return {"job_id": new_id, "project_id": project_id, "directory": str(output)}
    raise ValueError("未实现的 Resolve 操作。")
