"""Small, independent Drive upload or cloud copy for ad-hoc task files."""

from contextlib import nullcontext
from functools import partial
import os
from pathlib import Path

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from model.ClipboardHelper import set_internal_clipboard_text
from model.BackgroundTasks import BackgroundTaskCanceled
from model.DirectLinkUpload import import_url, parse_public_url
from model.DriveUploadQueue import DriveUploadQueue
from model.GoogleDriveHelper import (
    drive_folder_link,
    folder_name as drive_date_folder_name,
    get_or_create_remote_folder,
    get_or_create_remote_folder_path,
    load_drive_service,
    read_drive_parent_folder_id,
    sync_file,
)
from model.TaskDriveCopy import (
    CopyUnconfirmed, check_destination, copy_drive_item, drive_error_message, drive_errors,
    forbid_source_folder, parse_drive_source, plan_drive_copies, split_upload_sources,
)
from model.TaskResultOrganizer import get_upload_batch


def validate_folder_name(value):
    name = str(value or "").strip()
    if not name or name in {".", ".."} or any(
        char in name for char in "/\\\r\n\0"
    ):
        raise ValueError("请填写单层文件夹名称，不能包含斜杠或换行。")
    return name


def collect_upload_files(sources):
    """Plan everything before remote writes; reject target-name collisions."""
    paths = []
    seen_sources = set()
    for raw in sources or []:
        path = Path(raw).resolve()
        key = os.path.normcase(str(path))
        if key in seen_sources:
            continue
        if not path.is_file() and not path.is_dir():
            raise ValueError(f"文件或文件夹不存在：{path}")
        seen_sources.add(key)
        paths.append(path)
    if not paths:
        raise ValueError("请先添加要上传的文件或文件夹。")
    paths = [
        path for path in paths
        if not any(parent != path and parent.is_dir() and parent in path.parents
                   for parent in paths)
    ]
    plan = []
    target_names = set()
    for source in paths:
        if source.is_file():
            entries = [(source, Path(source.name))]
        else:
            entries = []
            for root, dirs, files in os.walk(source, followlinks=False):
                dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
                for name in sorted(files):
                    local = Path(root) / name
                    if local.is_file():
                        entries.append((local, Path(source.name) / local.relative_to(source)))
        for local, relative in entries:
            key = str(relative).replace("\\", "/").casefold()
            if key in target_names:
                raise ValueError(f"上传目标存在同名文件，请调整来源：{relative}")
            target_names.add(key)
            plan.append((local, relative))
    if not plan:
        raise ValueError("选择的文件夹中没有可上传的文件。")
    return plan


def _check_plan_names(local, cloud):
    """Detect path collisions before any cloud writes, including mixed inputs."""
    folders, files, explicit_cloud_folders = set(), set(), set()
    entries = [(path.parts, False) for _, path in local] + [
        (item.relative, item.folder) for item in cloud
    ]
    for parts, is_folder in entries:
        path = tuple(part.casefold() for part in parts)
        if is_folder:
            if path in explicit_cloud_folders:
                raise ValueError(f"有两个同名来源目录，请分批复制：{' / '.join(parts)}")
            explicit_cloud_folders.add(path)
        elif path in files:
            raise ValueError(f"上传目标存在同名文件，请调整来源：{' / '.join(parts)}")
        else:
            files.add(path)
        folders.update(path[:i] for i in range(1, len(path) + int(is_folder)))
    if folders & files:
        raise ValueError("来源内的文件名和目标子目录名冲突，请调整来源后重新提交。")


def split_quick_sources(sources):
    regular, direct = [], {}
    for source in sources or ():
        if not isinstance(source, dict):
            regular.append(source)
            continue
        if set(source) != {"download_url"}:
            raise ValueError("无法识别下载链接来源。")
        direct[parse_public_url(source["download_url"]).geturl()] = None
    paths, links = split_upload_sources(regular)
    return paths, links, list(direct)


def _upload_local_files(service, plan, target_id, folder_ids, total, workers, check, progress, observer):
    from model.GoogleDriveHelper import _report_upload, _upload_observer

    queue = DriveUploadQueue(service, min(len(plan), workers), observer)
    context = queue.context
    finished = {}

    def send(client, emit, local, parent, label):
        check()
        if emit is None or context is None:
            return sync_file(client, local, parent)
        from model.TaskDeliveryBackground import _LogSignal
        from model.TaskResultOrganizer import _SignalWriter
        from model.ThreadOutput import capture_thread_output

        token = _upload_observer.set({"context": context, "emit": emit})
        try:
            _report_upload(label)
            with capture_thread_output(_SignalWriter(_LogSignal(context))):
                return sync_file(client, local, parent)
        finally:
            _upload_observer.reset(token)

    def accept(_order, receipt, error, *, index, label):
        if error is not None:
            finished[index] = ("failed", f"{label}：{error}")
        elif receipt is None:
            finished[index] = ("failed", f"{label}：云端同名文件无法覆盖")
        elif str(receipt.get("action") or "").startswith("skipped"):
            finished[index] = ("skipped", "")
        else:
            finished[index] = ("uploaded", "")
        if progress:
            progress(len(finished), total, label)
        if queue.workers == 1:
            _report_upload(label, 1.0, finished=True)

    canceled = False
    try:
        with queue:
            if context is not None:
                note = f"简易上传：{len(plan)} 个本地文件，最多同时上传 {queue.workers} 个。"
                context.log(note)
                context.report(note, 0)
            for index, (local, relative) in enumerate(plan):
                check()
                queue.check()
                label = str(relative)
                if queue.workers == 1:
                    _report_upload(label)
                handle = partial(accept, index=index, label=label)
                directory_key = relative.parent.parts
                try:
                    # The coordinator alone establishes parent IDs; workers
                    # never race to create a shared folder.
                    if directory_key not in folder_ids:
                        folder_ids[directory_key] = get_or_create_remote_folder_path(
                            service, target_id, relative.parent)
                except BackgroundTaskCanceled:
                    raise
                except Exception as error:
                    handle(None, None, error)
                    if queue.workers > 1:
                        queue._progress(-(index + 1), label, finished=True)
                    continue
                parent = folder_ids[directory_key]
                queue.submit((parent, relative.name.casefold()), label,
                             partial(send, local=local, parent=parent, label=label), handle)
        queue.check()
        check()
    except BackgroundTaskCanceled:
        canceled = True
    if observer is not None:
        observer["done"] = len(finished)  # Continue the same count for URL and Drive links.
    outcomes = [finished[index] for index in sorted(finished)]
    return (sum(action == "uploaded" for action, _ in outcomes),
            sum(action == "skipped" for action, _ in outcomes),
            [message for action, message in outcomes if action == "failed"],
            total - len(finished) if canceled else None)


def upload_quick_files(sources, name, parent_folder, progress=None, *,
                       prepared_plan=None, batch=None, cancelled=None, context=None, workers=None):
    from model.DriveUploadQueue import UPLOAD_WORKERS_KEY, upload_workers
    from model.GoogleDriveHelper import _report_upload, _upload_observer, observe_uploads

    def check():
        if context is not None:
            context.check_canceled()
        elif cancelled and cancelled():
            raise BackgroundTaskCanceled()

    name = validate_folder_name(name)
    parent_id = read_drive_parent_folder_id(str(parent_folder or "").strip())
    paths, links, direct = split_quick_sources(sources)
    plan = prepared_plan if prepared_plan is not None else (collect_upload_files(paths) if paths else [])
    if not plan and not links and not direct:
        raise ValueError("请先添加文件、网盘链接或下载直链。")
    batch_date, batch_slot = batch or get_upload_batch({})  # Never use a manual batch override.
    check()
    service = load_drive_service()
    if links and context is not None:
        context.report("读取网盘链接及子目录（不下载文件）…", None)
    cloud, failures = plan_drive_copies(service, links, check) if links else ([], [])
    if not plan and not cloud and not direct:
        raise ValueError("没有可复制的网盘项目。\n" + "\n".join(failures[:8]))
    _check_plan_names(plan, cloud)
    source_folders = {item.source.file_id for item in cloud if item.folder}
    if cloud:
        check_destination(service, parent_id, source_folders, check)
    target_id = parent_id
    for part in (drive_date_folder_name(batch_date), batch_slot, name):
        check()
        target_id = get_or_create_remote_folder(service, target_id, part)
        forbid_source_folder(target_id, source_folders)

    uploaded = copied = imported = skipped = folders = 0
    folder_ids = {(): target_id}
    operations = [
        ("drive", f"云端复制 · {item.label}", item) for item in cloud
    ] + [
        ("url", f"网络文件 {index}", url) for index, url in enumerate(direct, 1)
    ]
    total = len(plan) + len(operations)
    with observe_uploads(context, total) if context is not None else nullcontext():
        if plan:
            limit = upload_workers({UPLOAD_WORKERS_KEY: workers})
            uploaded, skipped, errors, remaining = _upload_local_files(
                service, plan, target_id, folder_ids, total, limit, check, progress,
                _upload_observer.get())
            failures.extend(errors)
            if remaining is not None:
                if remaining:
                    failures.append(f"任务已取消，剩余 {remaining} 项未确认完成。请核对目标文件夹。")
                operations = []
        for index, (kind, label, relative) in enumerate(operations, len(plan) + 1):
            try:
                check()
                if progress:
                    progress(index - 1, total, label)
                _report_upload(label)
                if kind == "drive":
                    item = relative
                    parent = folder_ids.get(item.relative[:-1])
                    if not parent:
                        raise ValueError("目标父目录未能建立，未复制此项。")
                    new_id, action = copy_drive_item(service, item, parent, source_folders)
                    if action == "folder":
                        folder_ids[item.relative] = new_id
                        folders += 1
                    elif action == "copied":
                        copied += 1
                    else:
                        skipped += 1
                else:
                    label = import_url(service, target_id, relative, check,
                                       lambda filename, fraction: _report_upload(
                                           f"直链转存 · {filename}", fraction=fraction))
                    imported += 1
                if progress:
                    progress(index, total, label)
                _report_upload(label, fraction=1.0, finished=True)
            except BackgroundTaskCanceled:
                failures.append(f"任务已取消，剩余 {total - index + 1} 项未继续。请核对目标文件夹。")
                break
            except CopyUnconfirmed as error:
                failures.append(f"{label}：{error} 后续 {total - index} 项未提交。")
                break
            except Exception as error:
                detail = drive_error_message(error) if isinstance(error, drive_errors()) else str(error)
                failures.append(f"{label}：{detail}")
                _report_upload(label, fraction=1.0, finished=True)
    return {
        "batch": f"{batch_date:%m%d}/{batch_slot}",
        "folder_name": name,
        "folder_link": drive_folder_link(target_id),
        "uploaded": uploaded,
        "copied": copied,
        "url_imported": imported,
        "cloud_folders": folders,
        "skipped": skipped,
        "failures": failures,
        "total": total,
    }


class QuickUploadThread(QtCore.QThread):
    progress = QtCore.pyqtSignal(int, int, str)
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, sources, name, parent_folder, parent=None):
        super().__init__(parent)
        self.sources = list(sources)
        self.name = name
        self.parent_folder = parent_folder

    def run(self):
        try:
            result = upload_quick_files(
                self.sources, self.name, self.parent_folder,
                progress=self.progress.emit,
            )
        except (Exception, SystemExit) as error:
            self.failed.emit(f"{type(error).__name__}: {error}")
        else:
            self.completed.emit(result)


class _SourceList(QtWidgets.QListWidget):
    _value = QtCore.Qt.ItemDataRole.UserRole

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.DropOnly)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)

    def add_paths(self, paths):
        existing = {path.casefold() for path in self.paths() if isinstance(path, str) and "://" not in path}
        for raw in paths:
            path = str(Path(raw).resolve())
            if path.casefold() not in existing:
                existing.add(path.casefold())
                self.addItem(path)

    def add_drive_links(self, urls):
        entries = []
        for index, url in enumerate(urls, 1):
            try:
                entries.append((url, parse_drive_source(url)))
            except ValueError as error:
                raise ValueError(f"第 {index} 个链接：{error}") from None
        existing = {}
        for i in range(self.count()):
            item = self.item(i)
            if isinstance(item.data(self._value), str):
                existing[parse_drive_source(item.data(self._value)).file_id] = item
        for url, source in entries:
            item = existing.get(source.file_id)
            if item is None:
                item = QtWidgets.QListWidgetItem(f"Google Drive · {source.file_id}")
                item.setToolTip("网盘来源：直接在云端复制，不下载本地文件。")
                self.addItem(item)
                existing[source.file_id] = item
            if not item.data(self._value) or source.resource_key:
                item.setData(self._value, url)

    def add_download_links(self, urls):
        existing = {path["download_url"] for path in self.paths() if isinstance(path, dict)}
        entries = []
        for index, url in enumerate(urls, 1):
            try:
                parts = parse_public_url(url)
            except ValueError as error:
                raise ValueError(f"第 {index} 个链接：{error}") from None
            try:
                parse_drive_source(parts.geturl())
            except ValueError:
                entries.append(parts)
            else:
                raise ValueError(f"第 {index} 个链接是 Google Drive 来源，请使用「添加网盘链接」。")
        for parts in entries:
            url = parts.geturl()
            if url in existing:
                continue
            item = QtWidgets.QListWidgetItem(f"下载直链 · {parts.hostname}")
            item.setData(self._value, {"download_url": url})
            item.setToolTip("后台转存到网盘，不写本地文件；传输要使用本机网络。")
            self.addItem(item)
            existing.add(url)

    def paths(self):
        return [self.item(i).data(self._value) or self.item(i).text() for i in range(self.count())]

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        self.add_paths(url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile())
        event.acceptProposedAction()


class QuickUploadDialog(QtWidgets.QDialog):
    upload_requested = QtCore.pyqtSignal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("简易上传到 Google Drive")
        self.resize(650, 430)
        self.setModal(False)
        layout = QtWidgets.QVBoxLayout(self)
        intro = WrappedHint(
            "可拖入本地文件，也可添加 Google Drive 文件／文件夹链接。"
            "网盘链接直接云端复制，不下载也不覆盖同名文件；不填写任务表或审核表。",
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.name_edit = QtWidgets.QLineEdit(self)
        self.name_edit.setPlaceholderText("云端文件夹名称，例如：临时补交")
        name_row = QtWidgets.QFormLayout()
        name_row.addRow("文件夹名称：", self.name_edit)
        layout.addLayout(name_row)
        self.batch_label = WrappedHint(self)
        self.batch_label.setWordWrap(True)
        layout.addWidget(self.batch_label)
        layout.addWidget(QtWidgets.QLabel("待处理来源（可拖入本地文件）：", self))
        self.sources = _SourceList(self)
        layout.addWidget(self.sources, 1)
        source_buttons = QtWidgets.QHBoxLayout()
        add_files = QtWidgets.QPushButton("添加文件", self)
        add_folder = QtWidgets.QPushButton("添加文件夹", self)
        self.add_links = QtWidgets.QPushButton("添加网盘链接…", self)
        self.add_downloads = QtWidgets.QPushButton("从下载链接导入…", self)
        remove = QtWidgets.QPushButton("移除选中", self)
        for button in (add_files, add_folder, self.add_links, self.add_downloads, remove):
            source_buttons.addWidget(button)
        source_buttons.addStretch()
        layout.addLayout(source_buttons)
        self.progress_bar = QtWidgets.QProgressBar(self)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)
        self.status_label = WrappedHint("等待上传", self)
        self.status_label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        link_row = QtWidgets.QHBoxLayout()
        self.link_edit = QtWidgets.QLineEdit(self)
        self.link_edit.setReadOnly(True)
        self.link_edit.setPlaceholderText("上传后在这里显示文件夹链接")
        self.copy_button = QtWidgets.QPushButton("复制链接", self)
        self.copy_button.setEnabled(False)
        link_row.addWidget(self.link_edit, 1)
        link_row.addWidget(self.copy_button)
        layout.addLayout(link_row)
        self.upload_button = QtWidgets.QPushButton("开始上传", self)
        layout.addWidget(self.upload_button)
        add_files.clicked.connect(self._choose_files)
        add_folder.clicked.connect(self._choose_folder)
        self.add_links.clicked.connect(self._choose_links)
        self.add_downloads.clicked.connect(self._choose_download_links)
        remove.clicked.connect(self._remove_selected)
        self.name_edit.textChanged.connect(lambda _text: self.refresh_batch())
        self.upload_button.clicked.connect(self._request_upload)
        self.copy_button.clicked.connect(
            lambda: set_internal_clipboard_text(self.link_edit.text())
        )
        self._editing_controls = (self.name_edit, self.sources, add_files, add_folder, self.add_links, self.add_downloads, remove)
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self.refresh_batch)
        self.timer.start()
        self.refresh_batch()

    def refresh_batch(self):
        batch_date, slot = get_upload_batch({})
        name = self.name_edit.text().strip() or "〈填写的文件夹名〉"
        self.batch_label.setText(
            f"本次自动归档：{batch_date:%m%d}/{slot}/{name}"
            "（01 截至 12:00，02 截至 18:00，03 截至次日 07:00）"
        )

    def _choose_files(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, "选择上传文件")
        self.sources.add_paths(paths)

    def _choose_folder(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择上传文件夹")
        if path:
            self.sources.add_paths([path])

    def _choose_links(self):
        value, accepted = QtWidgets.QInputDialog.getMultiLineText(
            self, "添加网盘链接", "粘贴 Google Drive 的文件或文件夹链接（每行一个）。\n"
            "如果来自另一个账号，请先将源共享给任务交付的上传账号，并允许复制。")
        if accepted and value.strip():
            try:
                self.sources.add_drive_links(line.strip() for line in value.splitlines() if line.strip())
            except ValueError as error:
                QtWidgets.QMessageBox.warning(self, "网盘链接无效", str(error))

    def _remove_selected(self):
        for item in self.sources.selectedItems():
            self.sources.takeItem(self.sources.row(item))

    def _choose_download_links(self):
        text, accepted = QtWidgets.QInputDialog.getMultiLineText(
            self, "从下载链接导入",
            "每行一条公开 HTTPS 文件直链。无需先下载到磁盘；传输使用本机网络，请保持程序在线。")
        if accepted and text.strip():
            try:
                self.sources.add_download_links(line for line in text.splitlines() if line.strip())
            except ValueError as error:
                QtWidgets.QMessageBox.warning(self, "下载链接无效", str(error))

    def _request_upload(self):
        try:
            name = validate_folder_name(self.name_edit.text())
            if not self.sources.paths():
                raise ValueError("请先添加文件、网盘链接或下载直链。")
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "无法上传", str(error))
            return
        self.upload_requested.emit(name, self.sources.paths())

    def set_busy(self, busy):
        for control in self._editing_controls:
            control.setEnabled(not busy)
        self.upload_button.setEnabled(not busy)
        self.upload_button.setText("正在上传…" if busy else "开始上传")

    def update_progress(self, done, total, label):
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(done)
        self.status_label.setText(f"已处理 {done}/{total}：{label}")

    def show_result(self, result, show_warning=True):
        self.set_busy(False)
        self.link_edit.setText(result["folder_link"])
        self.copy_button.setEnabled(True)
        failed = len(result["failures"])
        self.status_label.setText(
            f"{result['batch']}/{result['folder_name']}："
            f"本地上传 {result['uploaded']}，云端复制 {result.get('copied', 0)} 个文件，"
            f"直链转存 {result.get('url_imported', 0)}，"
            f"目录 {result.get('cloud_folders', 0)}，未变化 {result['skipped']}，"
            f"异常 {failed}。"
            + (f"\n{result['failures'][0]}" if failed else "")
        )
        if failed and show_warning:
            QtWidgets.QMessageBox.warning(
                self, "部分文件上传失败", "\n".join(result["failures"][:20])
            )
