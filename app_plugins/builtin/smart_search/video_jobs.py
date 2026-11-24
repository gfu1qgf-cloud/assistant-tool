"""Headless host jobs; UI and worker model instances never cross threads."""
import sqlite3

from model.image_retrieval.encoder import MODEL_SPECS, ChineseImageEncoder
from model.video_retrieval.frames import VIDEO_SUFFIXES, resolve_tools, Canceled
from model.video_retrieval.index import DELETED_VIDEOS_FOLDER, VideoSearchIndex, discover_videos
from model.AppDataStorage import application_storage
from model.MediaLibraryDeletion import delete_library_files
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskResultError
from .settings import normalize_video_settings


def run_video_index_job(payload, context):
    settings = normalize_video_settings(payload['settings'])
    encoder = index = None
    def progress(done, total, message):
        context.report(message, min(99, int(done / total * 100)) if total else None)
    try:
        # Older queued payloads can contain auto-appended inventory paths.
        # Rebuild the scope from the explicit settings even for those jobs.
        roots = settings['library_roots']
        if not roots:
            raise ValueError('尚未添加视频目录。请在“视频库 / 索引设置…”中手动添加，旧索引保留。')
        context.report('正在扫描视频库…')
        paths = discover_videos(roots, context.is_canceled)
        if not paths:
            raise ValueError('这些目录没有支持的视频文件；请检查视频库目录，旧索引保留。')
        encoder = ChineseImageEncoder(settings['model'])
        index = VideoSearchIndex(payload['index_root'], settings['model'])
        ffmpeg, ffprobe = resolve_tools(settings['ffmpeg_path'])
        result = index.sync(paths, encoder, settings, ffmpeg, ffprobe, progress, context.is_canceled)
        if result['canceled']:
            raise BackgroundTaskCanceled('已取消，已经完成的视频索引保留。')
        if result['errors']:
            raise BackgroundTaskResultError(
                f"视频索引：更新 {result['updated']}，未变 {result['unchanged']}，失败 {len(result['errors'])}；可查看详情。", result)
        context.report('视频索引已保存', 100)
        return result
    except Canceled as error:
        raise BackgroundTaskCanceled(str(error)) from error
    finally:
        if encoder is not None:
            encoder.release()
        if index is not None:
            index.release()


def run_video_delete_job(payload, context):
    expected_stats = payload['files']
    def progress(done, total, message):
        try:
            context.report(message, int(done / total * 100))
        except (BackgroundTaskCanceled, OSError):
            # A file may already have moved when reporting is interrupted.
            # Return its result so the caller can still reconcile the index.
            pass

    result = delete_library_files(list(expected_stats), payload['roots'], progress, context.is_canceled,
        suffixes=VIDEO_SUFFIXES, retained_folder=DELETED_VIDEOS_FOLDER, media_label='视频',
        permanent=payload['permanent'], expected_stats=expected_stats)
    if result['deleted']:
        root = application_storage().resolve(payload['index_root'])
        for model in MODEL_SPECS:
            try:
                if application_storage().check(root / f'index-{model}.sqlite3').is_file():
                    VideoSearchIndex(root, model).remove_paths(result['deleted'])
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                result['failures'].append(f'{model} 索引更新失败：{error}')
                result['index_error'] = True
    return result
