"""Regression tests for SQLite migrations, process isolation, job queue pause/checkpoint, and plugin protocol."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from qt_compat import QtWidgets
from model.SqliteStore import Migration, SqliteStore
from model.BackgroundTasks import BackgroundTaskManager
from app_plugins.api import PluginManifest
from app_plugins.events import PluginEventBus


def _isolated_sum_runner(payload, context):
    context.report("子进程计算中", 40)
    context.save_checkpoint({"step": 1, "pid": os.getpid()})
    context.report_item("clip-1", 100)
    return {"pid": os.getpid(), "total": sum(payload["nums"]), "prev_ckpt": context.checkpoint}


def _isolated_crash_runner(_payload, context):
    context.save_checkpoint({"before_crash": True})
    os._exit(139)


class SqliteStoreTests(unittest.TestCase):
    def test_wal_versioned_migrations_backup_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "app_state.sqlite3"
            m1 = Migration(1, "init_items", lambda c: c.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
            store1 = SqliteStore(db_path, migrations=[m1])
            self.assertEqual(store1.ensure_migrated(), 1)
            with store1.transaction() as conn:
                conn.execute("INSERT INTO items (id, name) VALUES (1, 'alpha')")

            m2 = Migration(2, "add_tag", lambda c: c.execute("ALTER TABLE items ADD COLUMN tag TEXT DEFAULT ''"))
            store2 = SqliteStore(db_path, migrations=[m1, m2])
            self.assertEqual(store2.ensure_migrated(), 2)
            self.assertEqual(store2.schema_version(), 2)
            backups = list(Path(tmp).glob("app_state.sqlite3.bak-v1-*"))
            self.assertEqual(len(backups), 1)

            def broken_m3(conn):
                conn.execute("ALTER TABLE items ADD COLUMN extra TEXT")
                raise RuntimeError("boom")

            store3 = SqliteStore(db_path, migrations=[m1, m2, Migration(3, "broken", broken_m3)])
            with self.assertRaises(RuntimeError):
                store3.ensure_migrated()
            self.assertEqual(store3.schema_version(), 2)


class JobQueueAndIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait_until(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertTrue(predicate(), "condition timed out")

    def test_sqlite_history_and_legacy_json_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_json = Path(tmp) / "history.json"
            now = time.time()
            legacy_json.write_text(
                json.dumps([
                    {
                        "id": "legacy-1",
                        "owner": "batch_text_video",
                        "title": "旧版渲染记录",
                        "kind": "media",
                        "execution": "parallel",
                        "status": "succeeded",
                        "stage": "已完成",
                        "percent": 100,
                        "created_at": now - 60,
                        "finished_at": now - 30,
                        "paths": ["C:/out/a.mp4"],
                    }
                ], ensure_ascii=False),
                encoding="utf-8",
            )
            db_path = Path(tmp) / "history.sqlite3"
            manager = BackgroundTaskManager(history_path=db_path)
            try:
                rows = manager.records()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["id"], "legacy-1")
                self.assertTrue(legacy_json.is_file())
            finally:
                manager.shutdown()
                manager.deleteLater()

            reloaded = BackgroundTaskManager(history_path=db_path)
            try:
                self.assertEqual(len(reloaded.records()), 1)
                self.assertEqual(reloaded.records()[0]["title"], "旧版渲染记录")
            finally:
                reloaded.shutdown()
                reloaded.deleteLater()

    def test_queue_pause_task_pause_and_checkpoint_retry(self):
        manager = BackgroundTaskManager()
        try:
            manager.pause_queue()
            self.assertTrue(manager.is_queue_paused())
            attempts = []

            def flaky_runner(_payload, context):
                attempts.append(context.checkpoint)
                if context.checkpoint is None:
                    context.save_checkpoint({"done_index": 3})
                    raise RuntimeError("模拟中途失败")
                return {"resumed_from": context.checkpoint["done_index"]}

            h1 = manager.submit(owner="test", title="断点任务", runner=flaky_runner, retryable=True)
            self.assertTrue(manager.pause(h1.task_id))
            self.assertEqual(manager.get(h1.task_id)["status"], "paused")

            manager.resume_queue()
            self.app.processEvents()
            time.sleep(0.05)
            self.app.processEvents()
            self.assertEqual(manager.get(h1.task_id)["status"], "paused")

            self.assertTrue(manager.resume(h1.task_id))
            self.wait_until(lambda: manager.get(h1.task_id)["status"] == "failed")
            self.assertEqual(manager.get(h1.task_id)["checkpoint"], {"done_index": 3})

            results = []
            h2 = manager.retry(h1.task_id)
            h2.completed.connect(results.append)
            self.wait_until(lambda: manager.get(h2.task_id)["status"] == "succeeded")
            self.assertEqual(results, [{"resumed_from": 3}])
            self.assertEqual(attempts, [None, {"done_index": 3}])
        finally:
            manager.cancel_all()
            self.wait_until(lambda: not manager.is_busy())
            manager.shutdown()
            manager.deleteLater()

    def test_process_isolated_worker_runs_and_survives_child_crash(self):
        manager = BackgroundTaskManager()
        try:
            results = []
            h_ok = manager.submit(
                owner="test",
                title="隔离计算",
                runner="tests.test_architecture_upgrades:_isolated_sum_runner",
                payload={"nums": [10, 20, 12]},
                isolated=True,
            )
            h_ok.completed.connect(results.append)
            self.wait_until(lambda: manager.get(h_ok.task_id)["status"] == "succeeded", timeout=15.0)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["total"], 42)
            self.assertNotEqual(results[0]["pid"], os.getpid())

            errors = []
            h_crash = manager.submit(
                owner="test",
                title="崩溃隔离测试",
                runner="tests.test_architecture_upgrades:_isolated_crash_runner",
                payload={},
                isolated=True,
            )
            h_crash.failed.connect(errors.append)
            self.wait_until(lambda: manager.get(h_crash.task_id)["status"] == "failed", timeout=15.0)
            self.assertTrue(errors)
            self.assertIn("139", errors[0])
            self.assertEqual(manager.get(h_crash.task_id)["checkpoint"], {"before_crash": True})
        finally:
            manager.cancel_all()
            self.wait_until(lambda: not manager.is_busy())
            manager.shutdown()
            manager.deleteLater()


class PluginProtocolTests(unittest.TestCase):
    def test_manifest_validation_and_event_bus_isolation(self):
        manifest = PluginManifest(
            plugin_id="batch_text_video",
            name="批量文案视频",
            version="2.0.0",
            permissions=frozenset({"storage", "background_tasks", "events"}),
        )
        self.assertEqual(manifest.plugin_id, "batch_text_video")
        with self.assertRaises(ValueError):
            PluginManifest(plugin_id="bad", name="Bad", permissions=frozenset({"root_shell"}))

        bus = PluginEventBus()
        seen = []
        bus.subscribe("plugin_a", "task.*", lambda evt: seen.append((evt.source, evt.topic, evt.payload)))
        bus.subscribe("plugin_b", "task.done", lambda _evt: (_ for _ in ()).throw(RuntimeError("subscriber crash")))

        outcome = bus.publish("core", "task.done", {"id": "123"})
        self.assertEqual(outcome["delivered"], 1)
        self.assertEqual(len(outcome["errors"]), 1)
        self.assertEqual(seen, [("core", "task.done", {"id": "123"})])

        removed = bus.unsubscribe_owner("plugin_a")
        self.assertEqual(removed, 1)
        self.assertEqual(bus.subscriber_count("plugin_a"), 0)


if __name__ == "__main__":
    unittest.main()
