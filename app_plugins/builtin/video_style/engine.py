"""Local original-size look conversion. No network or paid inference."""
import hashlib
import json
import math
import os
from fractions import Fraction
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from app_paths import APP_ROOT
from model.AppDataStorage import data_file, data_io
from model.MediaStorage import media_temporary, require_media_output
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskResultError, TaskCancellationToken
from model.node_workflow.artistic_lut import cube_text, artistic_size
from app_plugins.builtin.video_stitch.engine import resolve_tools, probe, signature, run_process, Canceled

MODEL = APP_ROOT / "PluginData" / "video_style" / "mosaic-9.onnx"
MODEL_SHA256 = "fa646dedade881243f8d5a2ceb7de2b93675b21fc24f7482894ac4851a9a0a47"
MODEL_BYTES = 6_728_029
AI_MODES = {"ai_keyframe", "ai_frame"}

def green_mask(frame):
    import numpy as np
    b,g,r = (frame[:,:,i].astype(np.float32) for i in range(3))
    return (np.clip((g-np.maximum(r,b)-10)/40,0,1)*np.clip((g-40)/40,0,1))[...,None]

def style_native(net, frame, strength, protect):
    import cv2
    import numpy as np
    h,w=frame.shape[:2]
    mask=green_mask(frame) if protect else 0.
    source=frame.astype(np.float32)
    base=source*(1-mask)+151*mask
    # Original pixels enter the neural network. Only pad to convolution stride.
    padded=cv2.copyMakeBorder(base,0,(-h)%4,0,(-w)%4,cv2.BORDER_REFLECT_101)
    net.setInput(cv2.dnn.blobFromImage(padded,swapRB=True))
    output=net.forward()
    if output.shape != (1,3,padded.shape[0],padded.shape[1]) or not np.isfinite(output).all():
        raise RuntimeError("模型没有输出原尺寸有效像素，未生成降级成品。")
    styled=np.clip(output[0].transpose(1,2,0)[:h,:w,::-1],0,255)
    return np.clip(source+(styled-source)*strength*(1-mask),0,255).astype(np.uint8)

class NativeStylizer:
    def __init__(self, model, strength, protect, keyframes=True, interval=12):
        import cv2
        import numpy as np
        self.cv=cv2
        try:
            with data_file(model).open("rb") as stream:
                blob=stream.read(MODEL_BYTES+1)
        except FileNotFoundError:
            blob=b""
        if len(blob)!=MODEL_BYTES or hashlib.sha256(blob).hexdigest()!=MODEL_SHA256:
            raise ValueError("本地Mosaic模型未安装或校验失败；LUT功能不需要此模型。")
        self.net=cv2.dnn.readNetFromONNX(np.frombuffer(blob,dtype=np.uint8))
        self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        self.flow=cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        self.strength,self.protect,self.keyframes,self.interval=strength,protect,keyframes,interval
        self.ref=None; self.ref_gray=None; self.ref_style=None; self.last=-interval
        self.calls=0

    def frame(self, frame, index):
        import numpy as np
        cv=self.cv
        h,w=frame.shape[:2]; small=(max(16,w//2),max(16,h//2))
        gray=cv.resize(cv.cvtColor(frame,cv.COLOR_BGR2GRAY),small,interpolation=cv.INTER_AREA)
        def infer():
            result=style_native(self.net,frame,self.strength,self.protect)
            self.ref,self.ref_gray,self.ref_style,self.last=frame.copy(),gray,result,index
            self.calls+=1
            return result
        if self.ref is None or (self.keyframes and index-self.last>=self.interval):
            return infer()
        # Motion only is estimated at half size. The color/texture samples remain native resolution.
        def warp(prev,prevgray):
            back=self.flow.calc(gray,prevgray,None)
            forward=self.flow.calc(prevgray,gray,None)
            sw,sh=small
            x,y=np.meshgrid(np.arange(sw,dtype=np.float32),np.arange(sh,dtype=np.float32))
            mx,my=x+back[:,:,0],y+back[:,:,1]
            fwd=cv.remap(forward,mx,my,cv.INTER_LINEAR,borderMode=cv.BORDER_CONSTANT)
            err=np.linalg.norm(back+fwd,axis=2)
            warped_gray=cv.remap(prevgray,mx,my,cv.INTER_LINEAR,borderMode=cv.BORDER_REFLECT101)
            diff=np.abs(warped_gray.astype(np.float32)-gray.astype(np.float32))
            conf=(np.exp(-err/2.5-diff/35)*((mx>=0)&(mx<sw-1)&(my>=0)&(my<sh-1))).astype(np.float32)
            full=cv.resize(back,(w,h),interpolation=cv.INTER_LINEAR)
            full[:,:,0]*=w/sw; full[:,:,1]*=h/sh
            X,Y=np.meshgrid(np.arange(w,dtype=np.float32),np.arange(h,dtype=np.float32))
            out=cv.remap(prev,X+full[:,:,0],Y+full[:,:,1],cv.INTER_LINEAR,borderMode=cv.BORDER_REFLECT101)
            return out,cv.resize(conf,(w,h),interpolation=cv.INTER_LINEAR)[...,None]
        warped,conf=warp(self.ref_style,self.ref_gray)
        mask=green_mask(frame) if self.protect else np.zeros((h,w,1),np.float32)
        fg=1-mask
        low=float(np.sum((conf<.34)*fg)/max(1.,np.sum(fg)))
        if self.keyframes:
            if low>.18: return infer()
            mix=(.35+.65*conf)*fg
            return np.clip(frame.astype(np.float32)+(warped.astype(np.float32)-frame)*mix,0,255).astype(np.uint8)
        result=infer()
        mix=.20*conf*fg
        return np.clip(result.astype(np.float32)+(warped.astype(np.float32)-result)*mix,0,255).astype(np.uint8)

def _metadata(path, ffprobe, cancel):
    data=json.loads(run_process([ffprobe,"-v","error","-protocol_whitelist","file,pipe,crypto",
        "-show_streams","-show_format","-of","json",str(path)],cancel))
    video=next((s for s in data["streams"] if s.get("codec_type")=="video" and not s.get("disposition",{}).get("attached_pic")),None)
    if not video: raise ValueError("没有可播放视频轨。")
    if video.get("color_transfer") in {"smpte2084","arib-std-b67","smpte428"} or video.get("color_primaries") in {"bt2020","smpte432"}:
        raise ValueError("本功能仅处理普通SDR；HDR或宽色域请先转换。")
    return video,[s for s in data["streams"] if s.get("codec_type")=="audio"]

def _process(args, folder, output, context, duration):
    # Poll without blocking on stderr/progress pipe, and terminate on cancellation.
    with data_file(Path(folder)/"ffmpeg.log").open("wb") as err:
        proc=subprocess.Popen(args, cwd=folder, stdin=subprocess.DEVNULL, stdout=err, stderr=err,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        started=time.monotonic()
        try:
            while proc.poll() is None:
                context.check_canceled(); require_media_output(output)
                if time.monotonic()-started > max(180, duration*30+60): raise TimeoutError("FFmpeg处理超时。")
                time.sleep(.1)
            if proc.returncode: raise RuntimeError("FFmpeg转换失败："+data_file(Path(folder)/"ffmpeg.log").read_text(encoding="utf-8",errors="replace")[-2500:])
        finally:
            if proc.poll() is None: proc.kill(); proc.wait(timeout=10)

def render_one(source, target, mode, strength, protect, context, *, interval=12, model=MODEL):
    from math import isfinite
    source,target=Path(source).resolve(),Path(target).resolve()
    if not source.is_file() or target.suffix.lower()!=".mp4" or target.exists() or source==target:
        raise ValueError("请输入现有视频和未使用的MP4成品路径，禁止覆盖。")
    if not target.parent.is_dir(): raise ValueError("请选择已存在的输出目录。")
    if not isfinite(strength) or not 0<=strength<=1 or mode not in AI_MODES and not artistic_size(mode):
        raise ValueError("处理模式或强度无效。")
    if not 1<=interval<=120: raise ValueError("关键帧间隔必须为1–120。")
    require_media_output(target); cancel=TaskCancellationToken(context)
    ffmpeg,ffprobe=resolve_tools(); original=signature(source)
    video,audio=_metadata(source,ffprobe,cancel)
    media=probe(source,ffprobe,cancel); w,h=media.width,media.height
    pix="yuv420p" if w%2==h%2==0 else "yuv444p"
    # Keep aligned original audio; MP4-compatible tracks are copied, other audio encoded to AAC.
    audio_args=["-c:a","copy"] if all(a.get("codec_name") in {"aac","mp3","alac","ac3","eac3"} for a in audio) else ["-c:a","aac","-b:a","192k"]
    common=[ffmpeg,"-hide_banner","-loglevel","error","-nostdin","-n"]
    codec=["-c:v","libx264","-preset","veryfast","-crf","16","-threads","4","-pix_fmt",pix,*audio_args,"-movflags","+faststart"]
    temp=target.parent/(".video-style-"+uuid4().hex+".mp4")
    calls=0; frames=0
    try:
        with media_temporary(target.parent,prefix=".video-style-work-") as folder:
            folder=Path(folder)
            if mode not in AI_MODES or strength==0:
                filters="null"
                if strength and mode not in AI_MODES:
                    selected=mode.removesuffix("_green")+("_green" if protect or mode.endswith("_green") else "")
                    data_file(folder/"look.cube").write_text_direct(cube_text(selected,strength),encoding="utf-8")
                    filters="format=gbrp16le,lut3d=file=look.cube:interp=tetrahedral"
                context.report("原尺寸 LUT 调色，正在编码",5)
                args=common+["-protocol_whitelist","file,pipe,crypto","-i",str(source),"-map",f"0:{media.video_index}","-map","0:a?","-vf",filters,"-fps_mode","passthrough",*codec,str(temp)]
                _process(args,folder,temp,context,media.duration)
            else:
                import cv2
                import numpy as np
                if w*h>2_600_000 or min(w,h)<16 or max(w,h)>2560:
                    raise ValueError("当前高清AI模式安全上限约1080p；4K请使用LUT，不会偷偷缩小视频。")
                if (int(video["width"]),int(video["height"]))!=(w,h):
                    raise ValueError("AI模式暂不支持旋转或非方形像素素材，请先转正。")
                try:
                    if Fraction(video["r_frame_rate"])!=Fraction(video["avg_frame_rate"]):
                        raise ValueError("AI模式暂不支持可变帧率，请先转恒定帧率。LUT可直接使用。")
                except (KeyError,ZeroDivisionError):
                    raise ValueError("无法确认恒定帧率，AI模式未生成。")
                sty=NativeStylizer(Path(model),strength,protect,mode=="ai_keyframe",1 if mode=="ai_frame" else interval)
                with data_file(folder/"dec.log").open("wb") as derr, data_file(folder/"enc.log").open("wb") as eerr:
                    dec=subprocess.Popen(common+["-threads","2","-protocol_whitelist","file,pipe,crypto","-i",str(source),"-map",f"0:{media.video_index}","-an","-fps_mode","passthrough","-f","rawvideo","-pix_fmt","bgr24","pipe:1"],stdout=subprocess.PIPE,stderr=derr,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                    enc=None
                    try:
                        enc=subprocess.Popen(common+["-f","rawvideo","-pix_fmt","bgr24","-video_size",f"{w}x{h}","-framerate",str(media.fps),"-i","pipe:0","-protocol_whitelist","file,pipe,crypto","-i",str(source),"-map","0:v:0","-map","1:a?",*codec,str(temp)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=eerr,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                        total=max(1,round(media.duration*float(media.fps)))
                        while True:
                            context.check_canceled()
                            raw=dec.stdout.read(w*h*3)
                            if not raw: break
                            if len(raw)!=w*h*3: raise RuntimeError("视频帧读取不完整。")
                            f=np.frombuffer(raw,np.uint8).reshape(h,w,3)
                            out=sty.frame(f,frames)
                            enc.stdin.write(np.ascontiguousarray(out).tobytes())
                            frames+=1
                            if frames%4==0: context.report(f"原尺寸AI {w}×{h}，{frames}/{total}帧",min(96,frames*96//total))
                        enc.stdin.close()
                        if dec.wait(timeout=10) or enc.wait(timeout=45): raise RuntimeError("AI帧解码/编码失败。")
                        calls=sty.calls
                    finally:
                        for proc in (dec,enc):
                            if proc is not None and proc.poll() is None: proc.kill();proc.wait(timeout=10)
                        if dec.stdout: dec.stdout.close()
                        if enc is not None and enc.stdin and not enc.stdin.closed: enc.stdin.close()
            context.check_canceled()
            result=probe(temp,ffprobe,cancel)
            if (result.width,result.height)!=(w,h) or abs(result.duration-media.duration)>max(.10,2/float(media.fps)):
                raise RuntimeError("成品分辨率/时长不一致，没有发布。")
            result_video,result_audio=_metadata(temp,ffprobe,cancel)
            if len(audio)!=len(result_audio): raise RuntimeError("声音轨校验失败。")
            def frame_count(stream):
                value=str(stream.get("nb_frames",""))
                return int(value) if value.isdecimal() else None
            before,after=frame_count(video),frame_count(result_video)
            if before is not None and after is not None and before!=after:
                raise RuntimeError("成品帧数发生变化，没有发布。")
            if frames and after is not None and frames!=after:
                raise RuntimeError("AI编码帧数与解码不一致。")
            frames=after if after is not None else frames
            if signature(source)!=original: raise RuntimeError("源视频已变化，成品未发布。")
            require_media_output(target)
            if os.name=="nt": data_io.rename(temp,target)
            else: data_io.link(temp,target); data_file(temp).remove()
            context.report("校验完成，原文件保留",100)
            return {"output":str(target),"width":w,"height":h,"duration":result.duration,"model_frames":calls,"frames":frames}
    except Canceled:
        raise BackgroundTaskCanceled("已取消。") from None
    finally:
        if temp.exists(): data_file(temp).remove()

def run_job(payload,context):
    output=Path(payload["directory"]).resolve()
    paths=[]; errors=[]
    for source in payload["sources"]:
        context.check_canceled()
        p=Path(source)
        stem=p.stem+"_风格化"
        candidate=output/(stem+".mp4"); i=2
        while candidate.exists():
            candidate=output/(f"{stem}_{i:03}.mp4"); i+=1
        try:
            result=render_one(p,candidate,payload["mode"],payload["strength"],payload["protect"],context)
            paths.append(result["output"])
        except BackgroundTaskCanceled: raise
        except Exception as exc:
            errors.append(f"{p.name}: {exc}")
            context.log(errors[-1])
    if errors: raise BackgroundTaskResultError("部分或全部转换失败："+errors[0],{"paths":paths,"errors":errors})
    return {"paths":paths,"count":len(paths)}
