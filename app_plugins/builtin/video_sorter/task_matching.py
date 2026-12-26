"""Read-only ORB suggestions for selected tasks, then explicitly approved moves."""
import math
import os
from pathlib import Path

import cv2
from model.BackgroundTasks import BackgroundTaskCanceled
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp, move_previewed_file, task_drop_directory
from model.VideoHelper import FeatureMatcher, IMAGE_EXTS, cv_imread
from .duplicates import RECOVERY_FOLDER, VideoDuplicates, VIDEO_TYPES, media_files, recycle_duplicate

READY = '可移动'
AMBIGUOUS = '多个任务相近'
LOW_SCORE = '未达到阈值'
NO_FRAME = '无法识别视频画面'
IN_PROJECT = '已在任务项目内'
UNAVAILABLE = '源文件不可用'
MOVED = '已移动'
COPIED = '已放入，原件保留'
FAILED = '未移动'
DUPLICATE_BATCH = '本批重复'
DUPLICATE_TARGET = '任务中已有'
DUPLICATE_UNCHECKED = '查重未完成'
DUPLICATE_STATES = frozenset({DUPLICATE_BATCH, DUPLICATE_TARGET})
RECYCLED = '已移入回收站'
QUARANTINED = '已暂存重复件'
NO_KEPT_COPY = '未清理'
IMAGE_TYPES = frozenset(IMAGE_EXTS)


def _directory(value, boundary=None):
    folder = Path(value)
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError('目录不可用。')
    return no_reparse(folder, boundary or folder.anchor)


def _directory_stamp(folder):
    info = folder.stat()
    return (info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', 0))


def _task_directory(project, item):
    expected = task_drop_directory(project, item['task_type'], item['task_id'])
    if expected != Path(item['target_dir']):
        raise ValueError('任务目录发生变化。')
    return _directory(expected, project)


def _load_references(project, targets, matcher, context):
    available, warnings = [], []
    seen = set()
    for item in targets:
        context.check_canceled()
        try:
            folder = _task_directory(project, item)
            if folder in seen:
                continue
            seen.add(folder)
            stamp = _directory_stamp(folder)
        except (OSError, ValueError):
            warnings.append(f"{item['label']}：任务目录不存在或不可用")
            continue
        reference_images = []
        for image in media_files(folder, IMAGE_TYPES, context.check_canceled):
            context.check_canceled()
            try:
                no_reparse(image, folder)
                local_file_stamp(image)
                _, features = matcher.get_features(cv_imread(str(image)))
            except (OSError, ValueError, cv2.error):
                continue
            if features is not None and len(features) >= 5:
                reference_images.append((str(image), features))
        if not reference_images:
            warnings.append(f"{item['label']}：没有可匹配的图片")
            continue
        available.append(({**item, 'folder_stamp': stamp}, reference_images))
    return available, warnings


def _best_by_task(matcher, references, video_descriptors, context):
    """Distinct destinations compete; two refs in one task are not ambiguous."""
    scores = []
    compared = 0
    for task, images in references:
        best_score, best_image = 0.0, ''
        for image, descriptors in images:
            if compared % 64 == 0:
                context.check_canceled()
            compared += 1
            score = matcher.match(descriptors, video_descriptors)
            if score > best_score:
                best_score, best_image = score, image
        if best_score > 0:
            scores.append((best_score, task, best_image))
    scores.sort(key=lambda candidate: candidate[0], reverse=True)
    return scores


def _preview_video(source, project, matcher, references, threshold, context):
    entry = {'source': str(source), 'state': UNAVAILABLE}
    if source.is_absolute() and source.is_relative_to(project):
        return {**entry, 'state': IN_PROJECT, 'detail': '不会挪动已放在任务项目中的视频。'}
    try:
        no_reparse(source, source.anchor)
        stamp = local_file_stamp(source)
        frame = FeatureMatcher.get_video_frame_clean(str(source))
        _, descriptors = matcher.get_features(frame)
    except (OSError, ValueError):
        return entry
    except cv2.error:
        return {**entry, 'state': NO_FRAME}
    if descriptors is None or len(descriptors) < 5:
        return {**entry, 'state': NO_FRAME}
    scores = _best_by_task(matcher, references, descriptors, context)
    if not scores:
        return {**entry, 'state': LOW_SCORE}
    best, target, image = scores[0]
    entry.update(target=target, reference=image, score=best, source_stamp=stamp)
    if best < threshold:
        entry['state'] = LOW_SCORE
    elif len(scores) > 1 and best < scores[1][0] * 1.15:
        candidates = [{'target': task, 'reference': image, 'score': score}
                      for score, task, image in scores if best < score * 1.15]
        entry.update(state=AMBIGUOUS, candidates=candidates,
                     detail='多个候选分数相近，未自动移动。可右键选定目标任务。')
    else:
        entry['state'] = READY
    return entry


def _check_for_duplicate(source, target, checker):
    existing = checker.target_copy(source, target)
    if existing is not None:
        return {'state': DUPLICATE_TARGET, 'duplicate_of': str(existing),
                'detail': f'与目标任务中的 {existing} 内容完全相同。'}
    existing = checker.batch_copy(source)
    if existing is not None:
        return {'state': DUPLICATE_BATCH, 'duplicate_of': str(existing),
                'detail': f'与本批的 {existing} 内容完全相同；另一份放入任务后才清理。'}
    return None


def preview_task_videos(payload, context):
    project = _directory(payload['project'])
    stamp = _directory_stamp(project)
    threshold = float(payload['threshold'])
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError('匹配阈值无效。')
    context.report('正在读取所选任务的参考图片…')
    matcher = FeatureMatcher()
    references, warnings = _load_references(project, payload['targets'], matcher, context)
    if not references:
        return {'entries': [], 'warnings': warnings, 'summary': '所选任务没有可匹配的图片。'}
    if payload['files']:
        sources = tuple(dict.fromkeys(Path(path) for path in payload['files']
                                       if Path(path).suffix.casefold() in VIDEO_TYPES))
    else:
        source_dir = _directory(payload['source_dir'])
        if project.is_relative_to(source_dir) or source_dir.is_relative_to(project):
            raise ValueError('请选与当天任务目录分开的待分拣目录，或直接选择要分拣的视频。')
        context.report('正在扫描待分拣目录…')
        sources = tuple(media_files(source_dir, VIDEO_TYPES, context.check_canceled))
    entries = []
    checker = VideoDuplicates(context.check_canceled)
    for index, source in enumerate(sources, 1):
        context.check_canceled()
        if index == 1 or index % max(1, len(sources) // 100) == 0:
            context.report(f'匹配并查重 {index}/{len(sources)} · {source.name}', (index - 1) * 100 // len(sources))
        entry = _preview_video(source, project, matcher, references, threshold, context)
        if entry['state'] == READY:
            try:
                if local_file_stamp(source) != tuple(entry['source_stamp']):
                    raise ValueError('视频在预览时发生变化。')
                other = _check_for_duplicate(source, entry['target']['target_dir'], checker)
                if other:
                    entry.update(other)
                else:
                    checker.remember_candidate(source)
            except StorageUnavailable:
                raise
            except (OSError, ValueError) as error:
                entry.update(state=DUPLICATE_UNCHECKED, detail=f'{error}；未勾选，原件保留。')
        entries.append(entry)
    ready = sum(entry['state'] == READY for entry in entries)
    duplicates = sum(entry['state'] in DUPLICATE_STATES for entry in entries)
    unchecked = sum(entry['state'] == DUPLICATE_UNCHECKED for entry in entries)
    check_summary = (f'，发现 {duplicates} 个重复' if duplicates else '')
    if unchecked:
        check_summary += f'，{unchecked} 个未能查重'
    summary = (f'扫描 {len(entries)} 个视频，{ready} 个可移动{check_summary}；预览未改动文件。'
               if entries else '没有找到可分拣的视频。')
    if warnings:
        summary += f' 有 {len(warnings)} 个任务未参与匹配。'
    return {'project': str(project), 'project_stamp': stamp, 'entries': entries,
            'warnings': warnings, 'summary': summary}


def move_task_videos(payload, context, *, watch_verify=None):
    """Only accept approved rows; ensure neither file nor task changed after preview."""
    paths, updates = [], []
    moved = preserved = failed = duplicates = recycled = quarantined = keep_pending = 0
    canceled = False
    stopped_for_storage = ''
    project = Path(payload['project'])
    checker = VideoDuplicates(context.check_canceled)
    approved = [entry for entry in payload['entries'] if entry['state'] == READY]
    cleanup = payload.get('recycle_duplicates') is True
    chosen_target = payload.get('confirm_ambiguous_target')
    if chosen_target:
        entries = payload['entries']
        if cleanup or len(entries) != 1:
            raise ValueError('手动选择候选时，只能处理当前视频，不会清理重复。')
        approved = [choose_ambiguous_target(entries[0], chosen_target)]
    if payload.get('confirm_low_score') is True and not cleanup:
        approved.extend(entry for entry in payload['entries'] if can_confirm_low_score(entry))
    if cleanup:
        # Place the approved primary copies first, then clean their extras.
        approved.extend(entry for entry in payload['entries'] if entry['state'] in DUPLICATE_STATES)
    for index, entry in enumerate(approved, 1):
        source = Path(entry['source'])
        target = entry['target']
        update = {'source': str(source)}
        if chosen_target:
            update.update(target=target, reference=entry['reference'], score=entry['score'])

        def verify():
            if _directory_stamp(_directory(project)) != tuple(payload['project_stamp']):
                raise ValueError('任务项目已变化，请重新预览。')
            if _directory_stamp(_task_directory(project, target)) != tuple(target['folder_stamp']):
                raise ValueError('目标任务目录已变化，请重新预览。')
            if watch_verify is not None:
                watch_verify(source)

        try:
            context.check_canceled()
            stage = '复核重复' if entry['state'] in DUPLICATE_STATES else '移动'
            context.report(f'{stage} {index}/{len(approved)} · {source.name}', (index - 1) * 100 // len(approved))
            if source.is_relative_to(project) or source.suffix.casefold() not in VIDEO_TYPES:
                raise ValueError('不是待分拣视频。')
            no_reparse(source, source.anchor)
            verify()
            if local_file_stamp(source) != tuple(entry['source_stamp']):
                raise ValueError('视频在预览后已变化；请重新预览，原件保留。')
            # Use a fresh index here: the task may have received a video after the preview.
            other = _check_for_duplicate(source, target['target_dir'], checker)
            if other:
                if cleanup:
                    keeper = other['duplicate_of']
                    recovered = recycle_duplicate(source, keeper, project, entry['source_stamp'],
                                                  context.check_canceled, verify)
                    if recovered is None:
                        recycled += 1
                        updates.append({**update, 'state': RECYCLED, 'detail': f'保留的任务文件：{keeper}'})
                    else:
                        quarantined += 1
                        detail = f'系统回收站不可用，重复件可从此处取回：{recovered}；保留的任务文件：{keeper}'
                        updates.append({**update, 'state': QUARANTINED, 'placed': str(recovered), 'detail': detail})
                        context.log(f'{source.name}：{detail}')
                else:
                    duplicates += 1
                    updates.append({**update, **other})
                continue
            if entry['state'] in DUPLICATE_STATES:
                keep_pending += 1
                updates.append({'source': str(source), 'state': NO_KEPT_COPY,
                                'detail': '任务目录里还没有另一份完整副本，保留原件。'})
                continue
            destination, note = move_previewed_file(source, target['target_dir'], entry['source_stamp'],
                                                    verify, context.check_canceled)
            paths.append(str(destination))
            checker.remember_placed(target['target_dir'], destination)
            updates.append({**update, 'placed': str(destination),
                            'state': COPIED if note else MOVED, 'detail': note})
            if note:
                preserved += 1
                context.log(f'{source.name}：{note}')
            else:
                moved += 1
        except BackgroundTaskCanceled:
            canceled = True
            break
        except StorageUnavailable as error:
            stopped_for_storage = str(error)
            break
        except (OSError, ValueError) as error:
            failed += 1
            updates.append({**update, 'state': FAILED, 'detail': str(error)})
            context.log(f'{source.name}：未移动，{error}')
    summary = f'已移动 {moved} 个'
    if preserved:
        summary += f'，另有 {preserved} 个已放入任务但保留了源文件'
    if duplicates:
        summary += f'，{duplicates} 个重复未移动'
    if recycled:
        summary += f'，{recycled} 个重复副本已移入回收站'
    if quarantined:
        summary += f'，{quarantined} 个重复副本已移到「{RECOVERY_FOLDER}」（可恢复）'
    if keep_pending:
        summary += f'，{keep_pending} 个因未找到保留副本而未清理'
    if failed:
        summary += f'，{failed} 个未移动（详情见表格）'
    if canceled or context.is_canceled():
        summary += '；已停止，未处理的原件保留'
    if stopped_for_storage:
        summary += '；加密存储不可用，剩余视频未移动'
        context.log(stopped_for_storage)
    return {'paths': paths, 'updates': updates, 'summary': summary + '。'}


def can_confirm_low_score(entry):
    return (entry['state'] == LOW_SCORE and bool(entry.get('target'))
            and bool(entry.get('reference')) and bool(entry.get('source_stamp')))


def ambiguous_candidates(entry):
    if entry['state'] == AMBIGUOUS and entry.get('source_stamp'):
        return entry.get('candidates', ())
    return ()


def choose_ambiguous_target(entry, target_dir):
    for candidate in ambiguous_candidates(entry):
        if candidate['target']['target_dir'] == target_dir:
            return {**entry, **candidate}
    raise ValueError('该目录不是本次预览的候选任务，请重新扫描。')
