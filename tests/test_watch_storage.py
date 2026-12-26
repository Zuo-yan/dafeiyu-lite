"""验证盯梢存储不会依赖垃圾回收释放 SQLite 文件。"""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from dafeiyu_lite.storage import LiteStore


class WatchStorage(unittest.TestCase):
    def test_connections_close_after_reads_writes_and_rollback(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "watch.db"
            store = LiteStore(path)
            opened = []
            connect = store._connect

            def capture():
                db = connect()
                opened.append(db)
                return db

            try:
                with patch.object(store, "_connect", side_effect=capture):
                    task = store.upsert_watch_task(plugin_id="local", task_type="feed",
                                                   target_key="sea", target_label="Sea")
                    tid = task["id"]
                    self.assertEqual(store.get_watch_task(tid), task)
                    self.assertEqual(store.get_watch_task_by_target("local", "feed", "sea"), task)
                    self.assertEqual(len(store.list_watch_tasks()), 1)
                    store.update_watch_task_state(tid, status="paused")
                    with self.assertRaises(ValueError):
                        store.insert_watch_events(task_id=tid, plugin_id="local", events=[
                            {"event_uid": "first", "summary": "应回滚"},
                            {"event_uid": "bad", "summary": "时间无效", "created_at": "invalid"},
                        ])
                    self.assertFalse(store.list_watch_events())
                    rows = store.insert_watch_events(task_id=tid, plugin_id="local", events=[
                        {"event_uid": "first", "summary": "已提交"}])
                    ids = [rows[0]["id"]]
                    self.assertEqual(store.count_unread_watch_events(), 1)
                    self.assertEqual(len(store.get_unread_watch_events(set(ids))), 1)
                    self.assertEqual(store.mark_watch_events_delivered(ids), 1)
                    self.assertTrue(store.delete_watch_task(tid))
                self.assertGreaterEqual(len(opened), 11)
                for db in opened:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute("SELECT 1")
                path.unlink()
            finally:
                for db in opened:
                    db.close()
