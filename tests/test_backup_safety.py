"""备份还原的破坏性边界和小内存保护。"""
import asyncio
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import gzip
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.companionship import calendar_snapshot, initialize_dates, record_meeting
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.memory_backup import (
    MemoryBackupManager, create_sqlite_hot_backup, export_memory_bundle, parse_backup_bytes, restore_memory_bundle,
)
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.storage import LiteStore
from dafeiyu_lite.webui import WebUIServer


class BackupSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = LiteStore(self.root / "src.db")
        self.store.add_memory("private:self", "记得今天买了可可", source="manual")

    def test_invalid_target_malformed_and_checksum_fail_without_deletion(self):
        signed = export_memory_bundle(self.store)
        signed["memories"][0]["content"] = "内容被篡改"
        for data in (signed, {"memories": []}, {"schema_version": 123, "memories": []},
                     {"memories": [None]}, {"memories": [{"content": "a", "scope_key": "group:q"}]},
                     {"memories": [{"content": "b", "scope_key": "private:self", "status": "typo"}]},
                     {"memories": [{"content": "c", "scope_key": "private:self", "tier": "a"}]}):
            with self.assertRaises(ValueError):
                restore_memory_bundle(self.store, data, mode="replace", target_scope="private:self")
        self.assertEqual(self.store.list_memories("private:self")[0].content, "记得今天买了可可")

    def test_parallel_snapshots_do_not_overwrite_each_other(self):
        mgr = MemoryBackupManager(self.root / "backups")
        now = dt.datetime(2026, 3, 10, 0, 0, tzinfo=dt.timezone.utc)
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(mgr.create_snapshot, self.store, now_utc=now) for _ in range(3)]
        names = {job.result()["name"] for job in jobs}
        self.assertEqual(len(names), 3)
        self.assertEqual(names, {it["name"] for it in mgr.list_snapshots()})
        for name in names:
            self.assertEqual(mgr.read_snapshot_payload(name)["counts"]["memories"], 1)

    def test_bounded_gzip_truncation_and_symlink(self):
        good = gzip.compress(b'{"memories": []}')
        with patch("dafeiyu_lite.memory_backup.MAX_BACKUP_BYTES", 1024):
            for data in (good[:-3], gzip.compress(b" " * 2048), good + gzip.compress(b" " * 1040), b" " * 1025):
                with self.assertRaises(ValueError):
                    parse_backup_bytes(data)
        mgr = MemoryBackupManager(self.root)
        path = self.root / "outside.json"
        path.symlink_to(self.root / "src.db")
        with self.assertRaises(ValueError):
            mgr.read_snapshot_payload(path.name)
        self.assertFalse(mgr.list_snapshots())
        with self.assertRaises(ValueError):
            create_sqlite_hot_backup(self.root / "src.db", self.root / "src.db")

    def test_hot_backup_nonpositive_timeout_never_starts(self):
        dst = self.root / "already.db"
        dst.write_bytes(b"original")
        for timeout in (0, -1):
            with self.subTest(timeout=timeout), patch("dafeiyu_lite.memory_backup.time") as clock, \
                    patch("dafeiyu_lite.memory_backup.NamedTemporaryFile", wraps=tempfile.NamedTemporaryFile) as temp:
                # 模拟同一系统时钟刻度内开始和结束的快速复制。
                clock.monotonic.return_value = 100.0
                with self.assertRaises(TimeoutError):
                    create_sqlite_hot_backup(self.root / "src.db", dst, timeout=timeout)
                temp.assert_not_called()
                self.assertEqual(dst.read_bytes(), b"original")

    def test_hot_backup_deadline_during_copy_and_after_close(self):
        dst = self.root / "already.db"
        dst.write_bytes(b"original")
        before = set(self.root.iterdir())
        for stage in ("progress", "closed"):
            with self.subTest(stage=stage), patch("dafeiyu_lite.memory_backup.time") as clock:
                # 无论 SQLite 分多少批复制，第二种场景都在源和目标连接关闭后才到期。
                closed = 0

                class TimedClosing(closing):
                    def __exit__(self, *args):
                        nonlocal closed
                        super().__exit__(*args)
                        closed += 1
                        if closed == 2:
                            clock.monotonic.return_value = 101.0

                clock.monotonic.return_value = 100.0
                if stage == "progress":
                    clock.monotonic.side_effect = [100.0, 101.0]
                with patch("dafeiyu_lite.memory_backup.closing", TimedClosing), self.assertRaises(TimeoutError):
                    create_sqlite_hot_backup(self.root / "src.db", dst, timeout=1)
                self.assertEqual(closed, 2)
                self.assertEqual(dst.read_bytes(), b"original")
                self.assertEqual(set(self.root.iterdir()), before)

    def test_qq_indices_round_trip_only_with_history_and_never_unhide_private_content(self):
        sk = "private:self"
        self.store.append_turn(sk, role="user", sender_id="self", msg_id="b", content="第一句\\n第二句",
                               message_refs=(("a", "第一句", ""), ("a==", "第一句", ""),
                                             ("b", "第二句", ""), ("b==", "第二句", "")))
        self.store.append_turn(sk, role="assistant", sender_id="bot", content="私密内容", exclude_recall=True,
                               message_refs=(("x", "私密内容", "图片"), ("x==", "私密内容", "图片")))
        self.assertFalse(export_memory_bundle(self.store)["turns"])
        bundle = export_memory_bundle(self.store, include_turns=True)
        self.assertNotIn("第一句", bundle["turns"][0]["qq_refs"])
        data = parse_backup_bytes(json.dumps(bundle).encode())
        dst = LiteStore(self.root / "refs.db")
        dst.append_turn("group:test", role="user", sender_id="other", content="群内消息", msg_id="a")
        for mode in ("replace", "merge"):
            restore_memory_bundle(dst, data, mode=mode, restore_turns=True)
            self.assertEqual(dst.lookup_ref(sk, "a==").content, "第一句")
            self.assertEqual(dst.lookup_ref(sk, "b").content, "第二句")
            self.assertEqual(dst.lookup_ref(sk, "x==").content, "")
            self.assertEqual(dst.lookup_ref(sk, "x").image_note, "")
            self.assertEqual(dst.lookup_ref("group:test", "a").content, "群内消息")
        data.pop("sha256")
        data["turns"][0]["qq_refs"] = '[["a",0,9999,""]]'
        with self.assertRaises(ValueError):
            restore_memory_bundle(dst, data, mode="replace", restore_turns=True)
        self.assertEqual(dst.lookup_ref(sk, "a").content, "第一句")

    def test_single_qq_ref_preserves_image_only_and_blank_body(self):
        sk = "private:self"
        dst = LiteStore(self.root / "refs.db")
        for mid, note in (("pic", "配图"), ("blank", "")):
            self.store.append_turn(sk, role="assistant", sender_id="bot", content="[配图]", msg_id=mid,
                                   message_refs=((mid, "", note),))
        restore_memory_bundle(dst, export_memory_bundle(self.store, include_turns=True), restore_turns=True)
        for mid in ("pic", "blank"):
            self.assertEqual(dst.lookup_ref(sk, mid), self.store.lookup_ref(sk, mid))

    def test_merge_keeps_stricter_recall_rule_in_both_directions(self):
        sk = "private:self"
        dst = LiteStore(self.root / "merge.db")
        text = "我点咖啡要杏仁奶"
        for store, hidden in ((self.store, True), (dst, False)):
            store.append_turn(sk, role="user", sender_id="self", content=text, msg_id="a", created_at=123,
                              message_refs=(("a", text, ""), ("alias", text, "图片")), exclude_recall=hidden)
        dst.append_turn("group:test", role="user", sender_id="self", content="群聊", msg_id="a")
        with closing(dst._connect()) as db, db:
            db.execute("INSERT INTO session_summaries(scope_key,summary,last_turn_id) VALUES(?,?,?)", (sk, text, 1))
            db.execute("INSERT INTO turn_episodes(scope_key,start_turn_id,end_turn_id,started_at,ended_at,"
                       "turn_count,content,content_hash,updated_at) VALUES(?,1,1,123,123,1,?,'xx',123)", (sk, text))
        self.assertTrue(dst.search_turn_details(sk, "咖啡", before_id=99))
        previous = export_memory_bundle(dst, include_turns=True)
        for data in (export_memory_bundle(self.store, include_turns=True), previous):
            restore_memory_bundle(dst, data, mode="merge", restore_turns=True)
            self.assertTrue(dst.recent_turns(sk)[0].exclude_recall)
            self.assertEqual(dst.lookup_ref(sk, "a").content, "")
            self.assertEqual(dst.lookup_ref(sk, "alias").image_note, "")
            self.assertEqual(dst.lookup_ref("group:test", "a").content, "群聊")
            self.assertFalse(dst.search_turn_details(sk, "咖啡", before_id=99))
            with closing(dst._connect()) as db:
                for table in ("turn_episodes", "session_summaries"):
                    self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE scope_key=?", (sk,)).fetchone())

    def test_backup_includes_dates_only_in_all_and_turn_ids_remap(self):
        private = "private:self"
        now = dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)
        initialize_dates(self.store, now)
        record_meeting(self.store, now.date())
        for idx in range(2):
            self.store.append_turn(private, role="user", sender_id="self", content="我点咖啡要杏仁奶",
                                   msg_id=f"msg{idx}", created_at=now.timestamp())
        with closing(self.store._connect()) as db, db:
            db.execute("INSERT INTO session_summaries(scope_key,summary,last_turn_id) VALUES(?,?,?)",
                       (private, "上次喝了咖啡", 2))
        self.assertNotIn("companion_dates", export_memory_bundle(self.store, scope_key=private))
        bundle = export_memory_bundle(self.store, include_turns=True)
        dst = LiteStore(self.root / "dst.db")
        dst.add_memory("group:test", "其他会话", source="manual")
        dst.append_turn("group:test", role="user", sender_id="guest", content="不相关")
        dst.append_turn(private, role="user", sender_id="self", content="旧轮次", msg_id="expired")
        with closing(dst._connect()) as db, db:
            db.execute("INSERT INTO consolidation_logs(scope_key,action,source_ids_json,created_at) VALUES(?,?,?,?)",
                       (private, "merge", "[91,92]", 1))
        result = restore_memory_bundle(dst, bundle, mode="replace", restore_turns=True)
        self.assertTrue(result["companion_restored"])
        self.assertEqual(calendar_snapshot(dst, now.date())["together_day"], 1)
        self.assertEqual(result["turns_imported"], 2)
        self.assertIsNone(dst.lookup_ref(private, "expired"))
        self.assertTrue(dst.lookup_ref(private, "msg1"))
        self.assertTrue(dst.search_turn_details(private, "咖啡", before_id=999))
        self.assertEqual(dst.get_session_summary(private).last_turn_id, dst.recent_turns(private)[-1].id)
        self.assertEqual(len(dst.recent_turns("group:test")), 1)
        self.assertEqual(restore_memory_bundle(dst, bundle, restore_turns=True)["turns_imported"], 0)
        with closing(dst._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM consolidation_logs").fetchone()[0], 0)

    def test_turn_scope_does_not_clear_unrelated_history(self):
        self.store.append_turn("private:self", role="user", content="私聊历史", sender_id="self")
        bundle = {"memories": [{"scope_key": "private:self", "content": "更正"}],
                  "turns": [{"scope_key": "group:g", "role": "user", "content": "新轮次", "created_at": 123}]}
        restore_memory_bundle(self.store, bundle, mode="replace", restore_turns=True)
        self.assertEqual(self.store.recent_turns("private:self")[0].content, "私聊历史")


class BackupWeb(unittest.IsolatedAsyncioTestCase):
    async def test_restore_excludes_stale_writes_even_after_disconnect(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hub = RuntimeHub(AppConfig(runtime_dir=root, db_path=root / "test.db",
                                   settings_path=root / "cfg.json", embedding_enabled=False,
                                   stickers_manifest_path=root / "none"), load_persisted=False)
        self.addAsyncCleanup(hub.close)
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def worker(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=5):
                raise TimeoutError("测试未释放写入")
            return {"mode": "replace"}

        with patch.object(hub, "import_memories_from_bytes", side_effect=worker), \
             patch.object(hub, "schedule_vector_sync") as schedule:
            async with hub._vector_sync_lock:
                task = asyncio.create_task(hub.restore_memories(
                    b"{}", mode="replace", target_scope="", restore_turns=True,
                ))
                await asyncio.sleep(0)
                self.assertFalse(started.is_set())
                self.assertFalse(hub.limiter.lock.locked())
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertTrue(hub.limiter.lock.locked())
                self.assertTrue(hub._lifecycle_lock.locked())
                self.assertTrue(hub._vector_sync_lock.locked())
                schedule.assert_not_called()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            self.assertFalse(hub.limiter.lock.locked())
            self.assertFalse(hub._lifecycle_lock.locked())
            self.assertFalse(hub._vector_sync_lock.locked())
            schedule.assert_called_once()

    async def test_multipart_limit_and_pre_restore_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp)
            hub = RuntimeHub(AppConfig(runtime_dir=rt, db_path=rt / "mem.db", settings_path=rt / "cfg.json",
                                       embedding_enabled=False, stickers_manifest_path=rt / "none"),
                             load_persisted=False)
            hub.store.append_turn("private:self", role="user", content="珍贵的旧聊天", sender_id="self")
            data = {"memories": [], "turns": [{"scope_key": "private:self", "role": "user",
                                               "sender_id": "self", "content": "新的对话", "created_at": 123}]}
            async with TestClient(TestServer(WebUIServer(hub).app)) as client:
                with patch("dafeiyu_lite.webui.MAX_UPLOAD_BYTES", 512):
                    fd = FormData()
                    fd.add_field("file", b" " * 2048, filename="too-large.json")
                    self.assertEqual((await client.post("/api/memories/import", data=fd)).status, 413)
                self.assertEqual((await client.get("/api/memories/export?format=sqlite&scope=group:g")).status, 400)
                for query in ("mode=invalid", "target_scope=group:g", "mode=replace"):
                    response = await client.post("/api/memories/import?" + query, data=json.dumps(data).encode())
                    self.assertEqual(response.status, 400)
                self.assertFalse(hub.memory_backup.list_snapshots())
                response = await client.post("/api/memories/import?mode=replace&restore_turns=1",
                                             data=json.dumps(data).encode())
                self.assertEqual(response.status, 200)
                result = (await response.json())["result"]
                snap = hub.memory_backup.read_snapshot_payload(result["pre_restore_backup"])
                self.assertEqual(snap["turns"][0]["content"], "珍贵的旧聊天")
                self.assertEqual(hub.store.recent_turns("private:self")[0].content, "新的对话")
