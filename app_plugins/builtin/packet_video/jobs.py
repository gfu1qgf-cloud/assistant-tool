"""A resumable local receipt; reconnecting never resubmits a generation."""
import os
from pathlib import Path
import tempfile
import time
from uuid import UUID, uuid4

from app_plugins.builtin.video_stitch.engine import probe, resolve_tools, run_process
from model.AppDataStorage import data_file, data_directory, data_io, require_managed_file
from model.MediaStorage import require_media_output
from model.BackgroundTasks import TaskCancellationToken
from .client import ComfyError, ConnectionLost, output_item, tunnel
from .workflow import bind


def connection_check(payload, ctx):
    with tunnel(payload["profile"], ctx) as (_client, info):
        names = [str(gpu.get("name", ""))[:120] for gpu in info["devices"] if isinstance(gpu, dict)]
    return {"paths": [], "message": "SSH 已连接，ComfyUI 可用" + (" · " + "、".join(names) if names else "")}


def _wait(client, job_id, ctx, *, timeout=2700, interval=3):
    until = time.monotonic() + timeout
    last_stage = ""
    missing = 0
    failures = 0
    while time.monotonic() < until:
        ctx.check_canceled()
        try:
            history = client.read_json(f"/history/{job_id}")
            if job_id in history:
                if not isinstance(history[job_id], dict):
                    raise ComfyError("远端任务记录格式不可识别。")
                return history[job_id]
            queues = client.read_json("/queue")
            failures = 0
            def contains(entries):
                return any(isinstance(row, list) and len(row) >= 2 and row[1] == job_id
                           for row in entries if isinstance(entries, list))
            if contains(queues.get("queue_running", [])):
                stage, missing = "远端正在生成画面和音轨", 0
            elif contains(queues.get("queue_pending", [])):
                stage, missing = "远端排队中", 0
            else:
                stage, missing = "正在核对远端任务 ID", missing + 1
                if missing >= 6:
                    raise ComfyError("该实例暂未找到任务（可能已重启或提交未确认）。已保留任务 ID，未重新生成。")
        except ConnectionLost:
            failures += 1
            if failures >= 3:
                raise ComfyError("远端连接连续中断。可点「继续收取」，不必重新生成。")
            stage = "连接短暂中断，正在重新查结果"
        if last_stage != stage:
            ctx.report(stage)
            last_stage = stage
        pause = time.monotonic() + interval
        while time.monotonic() < pause:
            ctx.check_canceled()
            time.sleep(min(0.15, max(0, pause - time.monotonic())))
    raise ComfyError("等待超过 45 分钟。可重新连接并继续收取；远端任务没有被取消。")


def _collect(client, state, ctx, ffmpeg, ffprobe):
    job_id = str(UUID(state["id"]))
    record = _wait(client, job_id, ctx)
    item = output_item(record, state["output_node"])
    folder = Path(state["directory"]) / f"Packet_{job_id}"
    require_media_output(folder / "成片.mp4")
    data_directory(folder).ensure(parents=False, exist_ok=True)
    final, workflow = folder / "成片.mp4", folder / "工作流-API.json"
    cancel = TaskCancellationToken(ctx)
    def verify(path):
        media = probe(path, ffprobe, cancel)
        if media.audio_index < 0:
            raise ComfyError("成片没有音轨，请确认工作流把模型的音频输出接到了保存节点。")
        if media.width >= media.height or abs(media.duration - state["seconds"]) > 0.75:
            raise ComfyError(f"成片为 {media.width}×{media.height}、{media.duration:.2f} 秒，与竖屏/时长设置不符。")
        run_process([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe,crypto",
                     "-i", str(path), "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], cancel, timeout=90)
        return media
    if not final.is_file():
        ctx.report("正在下载成品")
        with data_io.NamedTemporaryFile(dir=folder, suffix=".part.mp4", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                client.download(item, stream, ctx)
                stream.close()
                ctx.report("正在验证画面和音轨")
                media = verify(temporary)
                if final.exists():
                    raise ComfyError("本地已有成片，未覆盖原文件。")
                # Publish without overwriting even if another process wins the
                # race after the exists() check. Keep the receipt on conflict.
                try:
                    if os.name == 'nt':
                        data_io.rename(temporary, final)
                    else:
                        data_io.link(temporary, final)
                except FileExistsError as error:
                    raise ComfyError("本地已有成片，未覆盖原文件。") from error
            finally:
                stream.close()
                data_file(temporary).remove(missing_ok=True)
    else:
        media = verify(final)
    if not workflow.is_file():
        data_file(workflow).write_json(state["graph"])
    return {"paths": [str(final), str(workflow)],
            "message": f"已收取并验证 · {media.width}×{media.height} · {media.duration:.2f} 秒 · 含音轨"}


def run_job(payload, ctx, receipt):
    receipt = require_managed_file(receipt)
    ffmpeg, ffprobe = resolve_tools()
    state = payload.get("receipt")
    directory = Path((state or payload)["directory"])
    if not directory.is_dir():
        raise ComfyError("下载目录不可用；请恢复该位置，再继续收取。")
    require_media_output(directory / "成片.mp4")
    profile = state["profile"] if state else payload["profile"]
    with tunnel(profile, ctx) as (client, _info):
        if not state:
            ctx.report("正在上传参考图")
            image = client.upload(payload["image"])
            graph = bind(payload["graph"], payload["fields"], {**payload["values"], "image": image})
            state = {"id": str(uuid4()), "profile": profile, "graph": graph,
                     "directory": payload["directory"], "seconds": payload["seconds"],
                     "output_node": payload["fields"]["output"], "submitting": True}
            receipt.write_json(state)
            ctx.report("正在提交生成")
            prompt_id = client.submit(graph, state["id"])
            state.update(id=prompt_id, submitting=False)
            receipt.write_json(state)
        result = _collect(client, state, ctx, ffmpeg, ffprobe)
        receipt.unlink(missing_ok=True)
    return result
