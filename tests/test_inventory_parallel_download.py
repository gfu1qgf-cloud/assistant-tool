import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from model.InventoryBackground import _DownloadProgress
from model.InventoryManager import InventoryStore
from model.MaterialDriveSync import MaterialSyncStateStore, sync_material_drive_folder
from model.MaterialSourceDownloader import GOOGLE_FOLDER_MIME, download_google_drive_source


FOLDER = "https://drive.google.com/drive/folders/test-folder"


class Reply:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FixtureService:
    def __init__(self, items):
        self.items = items

    def files(self):
        return self

    def list(self, **_):
        return Reply({"files": [dict(item) for item in self.items]})

    def get(self, **_):
        return Reply({"id": "test-folder", "name": "库存", "mimeType": GOOGLE_FOLDER_MIME})

    def get_media(self, fileId, **_):
        from types import SimpleNamespace
        return SimpleNamespace(file_id=fileId, owner=self, http=object())


def fixture_items(names):
    items = []
    for index, name in enumerate(names):
        data = f"payload {index}".encode()
        items.append({"id": str(index), "name": name, "mimeType": "video/mp4", "size": str(len(data)),
                      "md5Checksum": hashlib.md5(data, usedforsecurity=False).hexdigest()})
    return items


class ParallelInventoryTests(unittest.TestCase):
    def test_folder_transfers_four_independent_clients_and_reports_every_completed_file(self):
        items = fixture_items([f"clip{n}.mp4" for n in range(7)])
        barrier = threading.Barrier(4, timeout=5)
        clients, progress = [], []
        class Media:
            def __init__(self, stream, request, chunksize):
                self.output, self.request = stream, request

            def next_chunk(self, num_retries):
                index = int(self.request.file_id)
                clients.append(self.request.owner)
                if index < 4:
                    barrier.wait()
                self.output.write(f"payload {index}".encode())
                return None, True

        with tempfile.TemporaryDirectory() as directory, patch("googleapiclient.http.MediaIoBaseDownload", Media):
            result = download_google_drive_source(FOLDER, directory, service_factory=lambda: FixtureService(items),
                reuse_existing=True, file_progress=lambda label, percent: progress.append((label, percent)))
            self.assertEqual(result.downloaded_files, 7)
            self.assertEqual(len(set(clients[:4])), 4)
            self.assertEqual(sum(path.suffix == ".mp4" for path in (Path(directory) / "库存").iterdir()), 7)
        self.assertEqual([label.rsplit(" ", 1)[1] for label, _ in progress], [f"{n}/7" for n in range(8)])
        self.assertEqual(progress[-1][1], 100)

    def test_parallel_imports_keep_source_order_for_final_names(self):
        ready = threading.Barrier(4, timeout=5)
        reports = []
        def download(url, output, *, workers, **_):
            self.assertEqual(workers, 1)
            ready.wait()
            (output / "sample.mp4").write_text(url, encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            stage.mkdir()
            store = InventoryStore(root / "state.json", root / "library",
                download_progress=lambda label, percent: reports.append((label, percent)))
            sources = [{"type": "google_drive", "value": f"link-{i}", "label": f"link-{i}"} for i in range(4)]
            with patch("model.InventoryManager.download_google_drive_source", side_effect=download):
                store._copy_material_sources(sources, stage, download_checkpoint=root / "checkpoint")
            self.assertEqual((stage / "sample.mp4").read_text(), "link-0")
            self.assertEqual((stage / "sample (4).mp4").read_text(), "link-3")
        self.assertEqual([percent for _, percent in reports], [0, 25, 50, 75, 100])

    def test_sync_has_file_total_does_not_overwrite_equal_names_and_skips_unchanged(self):
        items = fixture_items(["same.mp4", "SAME.mp4", "third.mp4", "last.mp4"])
        ready = threading.Barrier(4, timeout=5)
        reports = []
        def download(_service, item, stage, **_):
            ready.wait()
            target = stage.joinpath(*item["relative_parts"])
            target.write_text(item["id"], encoding="utf-8")
            return target
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = MaterialSyncStateStore(root / "state.json")
            settings = {"folder_url": FOLDER, "local_dir": str(root / "local")}
            with patch("model.MaterialDriveSync._download_item", side_effect=download) as transferred:
                result = sync_material_drive_folder(settings, state, service_factory=lambda: FixtureService(items),
                    file_progress=lambda label, percent: reports.append((label, percent)))
                again = sync_material_drive_folder(settings, state, service_factory=lambda: FixtureService(items))
            self.assertEqual(result["downloaded_count"], 4)
            self.assertEqual(len(set(result["downloaded"])), 4)
            self.assertEqual({Path(path).read_text() for path in result["downloaded"]}, {"0", "1", "2", "3"})
            self.assertEqual(again["downloaded_count"], 0)
            self.assertEqual(transferred.call_count, 4)
            self.assertFalse(list((root / "local").glob(".material-sync-*.tmp")))
        self.assertEqual(reports[0][1], 0)
        self.assertEqual(reports[-1][1], 100)
        self.assertIn("4/4", reports[-1][0])

    def test_per_file_logging_does_not_reset_progress_bar(self):
        from model.BackgroundTasks import TaskRunContext
        events = []
        progress = _DownloadProgress(TaskRunContext(threading.Event(), lambda *args: events.append(args),
                                                   lambda *_: None))
        progress.count("已处理 2/4", 50)
        progress.report("正在同步另一个文件")
        self.assertEqual(events[-1], ("已处理 2/4 · 正在同步另一个文件", 50))
