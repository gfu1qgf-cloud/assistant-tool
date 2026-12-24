"""Whole-directory ORB sorting, with exact-content checks before moving files."""
import os
from pathlib import Path
import traceback
from qt_compat import QtCore, pyqtSignal
from model.AppDataStorage import data_io
from model.BackgroundTasks import BackgroundTaskCanceled
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp
from model.VideoHelper import FeatureMatcher
from .duplicates import RECOVERY_FOLDER, VIDEO_TYPES, VideoDuplicates, is_recovery_folder, recycle_duplicate


class VideoAssignmentThread(QtCore.QThread):
    log = pyqtSignal(str)
    completed = pyqtSignal(int, int)
    failed = pyqtSignal(str, str)

    def __init__(self, today_dir, video_root_dir, match_ratio_threshold=0.03, parent=None, *, recycle_duplicates=False):
        super().__init__(parent)
        self.today_dir = str(today_dir)
        self.video_root_dir = str(video_root_dir)
        self.match_ratio_threshold = float(match_ratio_threshold)
        self.recycle_duplicates = recycle_duplicates is True
        self._interruption_requested = False
        self.phase = '准备扫描'

    def requestInterruption(self):
        self._interruption_requested = True
        super().requestInterruption()

    def isInterruptionRequested(self):
        return self._interruption_requested or super().isInterruptionRequested()

    def _check_interrupted(self):
        if self.isInterruptionRequested():
            raise BackgroundTaskCanceled('视频分拣已取消。')

    def _enter_phase(self, name):
        self.phase = name
        self._check_interrupted()

    def _report_duplicate(self, source, existing, stamp, kind):
        if not self.recycle_duplicates:
            self.log.emit(f'[{kind}] {source.name} 与 {existing.name} 内容相同，原件保留。')
            return None
        try:
            self._enter_phase('回收重复视频')
            recovered = recycle_duplicate(source, existing, Path(self.today_dir).absolute(), stamp,
                                          self._check_interrupted)
        except StorageUnavailable:
            raise
        except (OSError, ValueError) as error:
            self.log.emit(f'[未清理] {source.name}：{error}')
            return None
        if recovered is not None:
            self.log.emit(f'[重复已暂存，可恢复] {source.name} → {recovered}；保留 {existing.name}')
            return 'quarantined'
        self.log.emit(f'[重复已移入回收站] {source.name}；保留 {existing.name}')
        return 'recycled'

    def run(self):
        moved = processed = duplicates = recycled = quarantined = 0

        def summary():
            text = f'跳过重复 {duplicates - recycled - quarantined} 个；移入回收站 {recycled} 个。'
            return text + (f'另有 {quarantined} 个已移到「{RECOVERY_FOLDER}」。' if quarantined else '')

        try:
            if self.isInterruptionRequested():
                self.log.emit("视频分拣已在启动前取消。")
                self.completed.emit(0, 0)
                return
            if is_recovery_folder(self.video_root_dir):
                self.log.emit('可恢复暂存目录不会作为分拣来源；请先将要恢复的文件取出。')
                self.completed.emit(0, 0)
                return

            self._enter_phase('扫描任务参考图')
            self.log.emit(f"正在建立图片特征库 (ORB模式): {self.today_dir} ...")
            matcher = FeatureMatcher()

            img_db = FeatureMatcher.scan_images_recursively(self.today_dir, matcher, check=self._check_interrupted)
            if self.isInterruptionRequested():
                self.log.emit("视频分拣已由用户取消。")
                self.completed.emit(0, 0)
                return

            if not img_db:
                self.log.emit(f"任务目录下未找到有效图片特征库: {self.today_dir}")
                self.completed.emit(0, 0)
                return

            self._enter_phase('扫描视频来源目录')
            self.log.emit(f"开始扫描视频: {self.video_root_dir} ...")

            checker = VideoDuplicates(self._check_interrupted)
            cancelled = False

            for root, dirs, files in os.walk(self.video_root_dir):
                if self.isInterruptionRequested():
                    cancelled = True
                    break

                dirs[:] = sorted((name for name in dirs if name.casefold() != RECOVERY_FOLDER.casefold()),
                                 key=str.casefold)
                for file in sorted(files, key=str.casefold):
                    if self.isInterruptionRequested():
                        cancelled = True
                        break

                    file_path = os.path.join(root, file)
                    ext = os.path.splitext(file)[1].lower()
                    if ext not in VIDEO_TYPES:
                        continue

                    source = Path(file_path).absolute()
                    try:
                        self._enter_phase('核对重复视频')
                        source_stamp = local_file_stamp(source)
                        existing = checker.batch_copy(source)
                    except StorageUnavailable:
                        raise
                    except (OSError, ValueError) as error:
                        processed += 1
                        self.log.emit(f'[未移动] {file}：无法完成源视频查重，原件保留。{error}')
                        continue
                    if existing is not None:
                        duplicates += 1
                        processed += 1
                        disposition = self._report_duplicate(source, existing, source_stamp, '本批重复')
                        recycled += disposition == 'recycled'
                        quarantined += disposition == 'quarantined'
                        continue

                    self.log.emit(f"正在分析: {file} ...")

                    self._enter_phase('读取视频帧')
                    frame = FeatureMatcher.get_video_frame_clean(file_path)
                    if frame is None:
                        continue

                    if self.isInterruptionRequested():
                        cancelled = True
                        break

                    self._enter_phase('比对参考图')
                    _, video_desc = matcher.get_features(frame)
                    if video_desc is None:
                        continue

                    best_score = 0.0
                    best_match = None

                    for img_data in img_db:
                        if self.isInterruptionRequested():
                            cancelled = True
                            break
                        score = matcher.match(img_data['desc'], video_desc)
                        if score > best_score:
                            best_score = score
                            best_match = img_data

                    if cancelled:
                        break

                    if best_match is not None and best_score >= self.match_ratio_threshold:
                        target_dir = best_match['folder']
                        if os.path.abspath(root) == os.path.abspath(target_dir):
                            processed += 1
                            continue

                        try:
                            self._enter_phase('核对目标目录中的重复视频')
                            existing = checker.target_copy(source, target_dir)
                        except StorageUnavailable:
                            raise
                        except (OSError, ValueError) as error:
                            processed += 1
                            self.log.emit(f'[未移动] {file}：无法完成目标任务查重，原件保留。{error}')
                            continue
                        if existing is not None:
                            processed += 1
                            duplicates += 1
                            disposition = self._report_duplicate(source, existing, source_stamp, '任务中已有')
                            recycled += disposition == 'recycled'
                            quarantined += disposition == 'quarantined'
                            continue

                        target_path = os.path.join(target_dir, file)
                        if os.path.exists(target_path):
                            base, ex = os.path.splitext(file)
                            target_path = os.path.join(target_dir, f"{base}_match{ex}")
                            suffix = 2
                            while os.path.exists(target_path):
                                self._check_interrupted()
                                target_path = os.path.join(target_dir, f"{base}_match{suffix}{ex}")
                                suffix += 1

                        self._enter_phase('移动当前视频')
                        try:
                            self.log.emit(
                                f"\n[匹配成功] {file}\n"
                                f"         目标图片: {best_match['name']}\n"
                                f"         特征重合度: {best_score:.2%}"
                            )
                            data_io.move(file_path, target_path)
                            moved += 1
                            checker.remember_placed(target_dir, Path(target_path).absolute())
                        except Exception as e:
                            self.log.emit(f"\n[错误] 移动文件失败: {e}")

                    processed += 1

            if cancelled or self.isInterruptionRequested():
                self.log.emit("\n" + "=" * 30)
                self.log.emit(f"视频分拣已被用户中止。已处理: {moved}/{processed}；{summary()}")
            else:
                self.log.emit("\n" + "=" * 30)
                self.log.emit(f"处理完成。归类: {moved}/{processed}；{summary()}")

            self.completed.emit(moved, processed)

        except BackgroundTaskCanceled:
            self.log.emit(f"视频分拣已被用户中止。已处理: {moved}/{processed}；{summary()}")
            self.completed.emit(moved, processed)
        except (Exception, SystemExit) as error:
            self.failed.emit(
                f"{type(error).__name__}: {error}",
                traceback.format_exc(),
            )
