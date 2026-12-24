"""Resolve nodes: fixed sockets and a bounded, local scripting subprocess."""
from functools import partial
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from app_paths import APP_ROOT
from app_plugins.api import NodeDefinition, NodeParameter, NodePort
from davinci_legacy.node_operations import COLORS, READS, TRACKS, WRITES
from davinci_remote_worker import RESULT_PREFIX
from model.node_workflow.python_values import PythonValue, unpack


OWNER = "davinci_remote"
RESOURCE = "davinci:local-resolve"
PROJECT = "工程引用"
TIMELINE = "时间线引用"
BIN = "媒体箱引用"
DATA = "结果数据"
PAGING = (NodeParameter("first", "起始序号（从 1 开始）", "integer", 1, 1, 1000000),
          NodeParameter("limit", "最多读取条数", "integer", 100, 1, 300))
INDEX = NodeParameter("index", "时间线序号", "integer", 1, 1, 100000)
TRACK_TYPE = NodeParameter("track_type", "轨道类型", "choice", "video",
                           choices=tuple(zip(TRACKS, ("视频", "音频", "字幕"))))
TRACK = (TRACK_TYPE, NodeParameter("track", "轨道序号", "integer", 1, 1, 10000))
NAME = NodeParameter("name", "名称")
JOB = NodeParameter("job_id", "渲染作业 ID")
CLIP = NodeParameter("media_id", "素材 ID")
ITEM = NodeParameter("item_id", "片段 ID")
RENDER_JOB_OUTPUT = NodePort("job_id", "渲染作业 ID", "text")
CONFIRM = NodeParameter("confirm", "允许此节点操作 Resolve", "choice", "no",
                        choices=(("no", "不允许"), ("yes", "允许正式运行")))
FILES = NodePort("files", "本地素材文件", "files")
DIRECTORY = NodePort("directory", "本地输出目录", "directory")

# operation, title, category, reference input, data output, parameters, extra input, native APIs
SPECS = (
    ("connection", "检测连接", "工程", "", DATA, (), (), "GetProductName / GetVersionString"),
    ("project_library", "列出当前工程库目录", "工程", "", DATA, (), (), "GetProjectListInCurrentFolder / GetFolderListInCurrentFolder；不打开或切换工程"),
    ("project_libraries", "列出工程库", "工程", "", DATA, PAGING, (),
     "21.2.1 · GetCurrentProjectLibrary / GetProjectLibraryList；不切换工程库"),
    ("current_project", "当前工程", "工程", "", PROJECT, (), (), "GetCurrentProject / GetUniqueId"),
    ("project_settings", "读取工程设置", "工程", PROJECT, DATA, (), (), "Project.GetSettings"),
    ("save_project", "保存当前工程", "工程", PROJECT, PROJECT, (), (), "ProjectManager.SaveProject；会保存工程中的其他未保存改动"),
    ("timelines", "列出时间线", "时间线", PROJECT, DATA, PAGING, (), "GetTimelineCount / GetTimelineByIndex"),
    ("current_timeline", "当前时间线", "时间线", PROJECT, TIMELINE, (), (), "Project.GetCurrentTimeline"),
    ("timeline_at", "按序号取时间线", "时间线", PROJECT, TIMELINE, (INDEX,), (), "Project.GetTimelineByIndex；编号从 1 开始"),
    ("timeline_info", "读取时间线设置", "时间线", TIMELINE, DATA, (), (), "GetStartFrame / GetEndFrame / GetCurrentTimecode / GetSettings"),
    ("tracks", "列出轨道", "时间线", TIMELINE, DATA, (), (), "GetTrackCount / GetTrackName / GetIsTrackEnabled"),
    ("track_items", "列出轨道片段", "时间线", TIMELINE, DATA, TRACK + PAGING, (), "GetItemListInTrack；输出区间、片段 ID"),
    ("timeline_item", "读取片段与 Fusion 合成", "时间线", TIMELINE, DATA,
     TRACK + (ITEM,) + PAGING, (),
     "TimelineItem.GetProperties / GetMarkers / GetFlagList / GetFusionCompNameList"),
    ("color_nodes", "读取片段的调色节点", "时间线", TIMELINE, DATA, (TRACK[1], ITEM) + PAGING, (),
     "TimelineItem.GetNodeGraph / Graph.GetNumNodes / GetNodeLabel / GetLUT / GetToolsInNode；视频轨道"),
    ("timeline_markers", "读取时间线标记", "时间线", TIMELINE, DATA, PAGING, (), "Timeline.GetMarkers；相对时间线起点的帧"),
    ("create_timeline", "新建空时间线", "时间线", PROJECT, TIMELINE, (NAME,), (), "MediaPool.CreateEmptyTimeline；重名不创建"),
    ("import_timeline", "导入时间线（保留工程设置）", "时间线", PROJECT, TIMELINE,
     (NAME, NodeParameter("source_clips", "来源素材", "choice", "import",
                          choices=(("import", "同时导入"), ("reuse", "只用媒体池已有素材")))),
     (NodePort("files", "单个时间线交换文件", "files"),),
     "21.2.1 · ImportTimelineFromFile；OTIO / FCPXML / XML / AAF / EDL / ADL，不套用文件的工程设置"),
    ("trim_item_edge", "向内修剪片段边界", "时间线", TIMELINE, TIMELINE, TRACK + (ITEM,
     NodeParameter("edge", "修剪边界", "choice", "start", choices=(("start", "片段开头"), ("end", "片段末尾"))),
     NodeParameter("frame", "新边界 · 时间线绝对帧", "integer", 0, -10000000, 10000000)), (),
     "21.2.1 · SetStart / SetEnd；仅向内修剪，仅修改指定片段，不修改链接片段"),
    ("select_timeline", "切换到该时间线", "时间线", TIMELINE, TIMELINE, (), (), "Project.SetCurrentTimeline"),
    ("add_track", "添加轨道", "时间线", TIMELINE, TIMELINE, (TRACK_TYPE,), (), "Timeline.AddTrack；音轨用 Resolve 默认类型"),
    ("enable_track", "启用或关闭轨道", "时间线", TIMELINE, TIMELINE, TRACK +
     (NodeParameter("enabled", "轨道状态", "choice", "on", choices=(("on", "启用"), ("off", "关闭"))),), (),
     "Timeline.SetTrackEnable；不删除轨道"),
    ("seek", "定位播放头", "时间线", TIMELINE, TIMELINE, (NodeParameter("timecode", "时间码", default="01:00:00:00"),), (),
     "SetCurrentTimecode；该时间线必须已打开"),
    ("add_marker", "添加时间线标记", "时间线", TIMELINE, TIMELINE,
     (NAME, NodeParameter("frame", "相对起点帧（从 0 开始）", "integer", 0, 0, 10000000),
      NodeParameter("duration", "持续帧数", "integer", 1, 1, 10000000),
      NodeParameter("note", "备注", "multiline", required=False),
      NodeParameter("color", "标记颜色", "choice", "Blue", choices=tuple((c, c) for c in COLORS))), (),
     "Timeline.AddMarker；已有同帧标记时不覆盖"),
    ("root_bin", "素材池根目录", "素材池", PROJECT, BIN, (), (), "MediaPool.GetRootFolder"),
    ("current_bin", "当前媒体箱", "素材池", PROJECT, BIN, (), (), "MediaPool.GetCurrentFolder"),
    ("bin_contents", "列出媒体箱里的素材", "素材池", BIN, DATA, PAGING, (), "Folder.GetSubFolderList / GetClipList；只读一层"),
    ("sub_bin", "按名称选子媒体箱", "素材池", BIN, BIN, (NAME,), (), "Folder.GetSubFolderList；重名不自动猜测"),
    ("create_bin", "新建子媒体箱", "素材池", BIN, BIN, (NAME,), (), "MediaPool.AddSubFolder；重名不创建"),
    ("rename_bin", "重命名媒体箱", "素材池", BIN, BIN, (NAME,), (),
     "21.2.1 · Folder.SetName；不改根目录，不用同名覆盖其他箱"),
    ("media_clip", "读取素材属性和元数据", "素材池", BIN, DATA,
     (CLIP,) + PAGING, (), "MediaPoolItem.GetMetadata / GetClipProperty / GetMarkers / GetFlagList"),
    ("transcribe_clip", "提交素材音频转录", "素材池", BIN, DATA,
     (CLIP, NodeParameter("speakers", "检测说话人", "choice", "off", choices=(("off", "不检测"), ("on", "检测")))),
     (), "Studio · MediaPoolItem.TranscribeAudio；只提交，不等待完成，不覆盖已有转录"),
    ("clip_transcription", "读取已有素材转录", "素材池", BIN, DATA,
     (CLIP,) + PAGING, (), "Studio · MediaPoolItem.GetTranscription；原样保留词级时间码，不编造缺失结果"),
    ("import_media", "导入本地素材", "素材池", BIN, DATA, (), (FILES,), "MediaPool.ImportMedia；目标媒体箱必须是当前媒体箱"),
    ("append_clip", "把素材追加到时间线末尾", "时间线", TIMELINE, TIMELINE,
     (CLIP,), (NodePort("folder", BIN, "data"),),
     "MediaPool.AppendToTimeline；时间线须为当前时间线，轨道沿用 Resolve 默认落点"),
    ("append_stills", "添加图片 · 指定时长", "时间线", TIMELINE, TIMELINE,
     (TRACK[1], NodeParameter("seconds", "每张图片时长 · 秒", "number", 5.0, 0.01, 600)),
     (NodePort("files", "本地 PNG / JPEG 图片", "files"),),
     "AppendToTimeline；顺序追加到所选视频轨末尾，空轨从时间线起点；逐张回读帧数，不改标准静帧时长"),
    ("render_options", "读取预设、格式和编码器", "渲染", PROJECT, DATA,
     (NodeParameter("format", "查询编码器的格式（例如 mp4）", required=False),), (),
     "GetRenderPresetList / GetRenderFormats / GetRenderCodecs / GetCurrentRenderFormatAndCodec"),
    ("render_jobs", "列出渲染队列", "渲染", PROJECT, DATA, PAGING, (), "GetRenderJobList / IsRenderingInProgress"),
    ("remote_workstations", "列出在线渲染工作站", "渲染", PROJECT, DATA, PAGING, (),
     "21.2.1 · GetRemoteRenderingWorkstations；只查询 Resolve 已配置且当前可用的工作站"),
    ("render_status", "读取渲染作业状态", "渲染", PROJECT, DATA, (JOB,), (), "GetRenderJobStatus；只读指定 ID"),
    ("assign_render_workstation", "为指定作业分配渲染机", "渲染", PROJECT, DATA,
     (JOB, NodeParameter("target", "渲染位置", "choice", "remote", choices=(("remote", "指定远程工作站"), ("local", "本机"))),
      NodeParameter("hostname", "远程工作站名称", required=False)), (),
     "21.2.1 · SetRenderJobRemoteWorkstation；仅分配待渲染的指定作业，读回确认，不启动渲染"),
    ("queue_render", "按预设加入渲染队列", "渲染", TIMELINE, DATA,
     (NodeParameter("preset", "渲染预设名称"), NodeParameter("name", "成品名")), (DIRECTORY,),
     "LoadRenderPreset / SetRenderSettings / AddRenderJob；当前整条时间线，创建独立同名子目录，不启动渲染"),
    ("start_render", "启动指定渲染作业", "渲染", PROJECT, DATA, (JOB,), (),
     "StartRendering；仅启动明确待渲染的指定 ID，不启动整队列、不等待成片"),
)


def invoke(operation, reference, args, context, *, allow_write=False):
    command = ([sys.executable, "--davinci-worker", "workflow_node"] if getattr(sys, "frozen", False) else
               [sys.executable, "-B", "-X", "utf8", str(Path(APP_ROOT) / "davinci_remote_worker.py"), "workflow_node"])
    raw = json.dumps({"operation": operation, "reference": reference, "args": args,
                      "allow_write": allow_write}, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > 1024 * 1024:
        raise ValueError("Resolve 节点请求超过 1 MB。")
    context.check_canceled()
    env = {key: value for key, value in os.environ.items() if key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
    env["PYTHONIOENCODING"] = "utf-8"
    with subprocess.Popen(command, cwd=str(APP_ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as worker:
        deadline = time.monotonic() + (90 if operation == "append_stills" else 30)
        try:
            while True:
                context.check_canceled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Resolve 未及时响应。" + (
                        "写入结果未确认，请先核对当前工程和队列，不要盲目重试。" if allow_write else "请检查连接后再试。"))
                try:
                    output, _ = worker.communicate(raw, timeout=min(0.15, remaining))
                    break
                except subprocess.TimeoutExpired:
                    raw = None
        finally:
            if worker.poll() is None:
                worker.kill()
    prefix = RESULT_PREFIX.encode()
    line = next((part for part in reversed(output.splitlines()) if part.startswith(prefix)), None)
    if line is None or len(line) > 1024 * 1024 + len(prefix):
        raise RuntimeError("未取得 Resolve 工作进程的结果。" +
                           ("可能已经执行，请在 Resolve 核对，不要盲目重试。" if allow_write else "请检查外部脚本连接。"))
    result = json.loads(line[len(prefix):])
    if not result.get("ok") or worker.returncode:
        raise RuntimeError(result.get("error") or "Resolve 工作进程异常退出。")
    return result["data"]


def build(operation, fields, inputs, params, context):
    writing = operation in WRITES
    if writing:
        flags = getattr(context, "workflow_globals", None)
        if getattr(flags, "is_preview", None) is not False:
            raise ValueError("预览不修改 Resolve；要执行请接到「数据输出」并正式运行。")
        if params.get("confirm") != "yes":
            raise ValueError("默认不执行，请在节点设置里明确允许本操作。")
    ref = unpack(inputs["ref"]) if inputs.get("ref") is not None else {}
    args = {p.key: inputs[p.key] if inputs.get(p.key) is not None else params.get(p.key, p.default) for p in fields}
    if inputs.get("files") is not None:
        files = inputs["files"].verify(context.check_canceled)
        args["paths"] = [item.path for item in files.files]
    if inputs.get("directory") is not None:
        args["directory"] = inputs["directory"].verify().path
    if inputs.get("folder") is not None:
        args["folder"] = unpack(inputs["folder"])
    value = invoke(operation, ref, args, context, allow_write=writing)
    result = {"data": PythonValue.capture(value)}
    if operation in {"queue_render", "assign_render_workstation"}:
        result["job_id"] = value["job_id"]
    return result


def register_workflow_nodes(context):
    declared = {spec[0] for spec in SPECS}
    if declared != READS | WRITES or len(declared) != len(SPECS):
        raise ValueError("Resolve 节点目录和工作进程接口不一致。")
    for operation, title, category, reference, output, fields, extra, api in SPECS:
        writing = operation in WRITES
        arguments = tuple(NodePort.bound(p.key, p.title, p.kind if p.kind in {"integer", "number"} else "text")
                          for p in fields if p.kind in {"integer", "number", "text", "multiline"})
        inputs = ((NodePort("ref", reference, "data"),) if reference else ()) + arguments + extra
        outputs = (NodePort("data", output, "data"),)
        if operation in {"queue_render", "assign_render_workstation"}:
            outputs += (RENDER_JOB_OUTPUT,)
        context.register_node(NodeDefinition(
            f"{OWNER}.{operation}", f"达芬奇 · {title}", inputs=inputs, outputs=outputs,
            parameters=fields + ((CONFIRM,) if writing else ()), build=partial(build, operation, fields),
            prepare=lambda _task, _params, _services: {"resources": [RESOURCE]},
            execution="compute", mutex=RESOURCE, category=f"达芬奇 · {category}",
            keywords=("DaVinci Resolve", "Blackmagic", api),
            description=api + ("。默认禁用写入；只在正式运行且本节点明确允许时执行。" if writing
                               else "。只读；显式预览会查询当前本机 Resolve。"),
        ))
