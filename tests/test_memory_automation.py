"""只用临时数据库、模拟模型与虚拟巡检时间检查自动记忆流程。"""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.embedding_client import content_sha1, normalize_vector
from dafeiyu_lite.memory_backup import export_memory_bundle, restore_memory_bundle
from dafeiyu_lite.runtime_hub import RuntimeHub

PRIVATE = "private:example"
GROUP = "group:sample"


def reply(**data):
    return json.dumps(data, ensure_ascii=False), "offline", 0, {}


class AutomaticMemory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(folder)
        self.cfg = AppConfig(runtime_dir=root, db_path=root / "test.db", settings_path=root / "settings.json",
                             stickers_manifest_path=root / "none", embedding_enabled=False, embedding_dim=4,
                             decision_enabled=False, memory_auto_backup_enabled=False)
        self.now = time.time()
        self.open_hub()

    def open_hub(self):
        self.hub = hub = RuntimeHub(self.cfg, load_persisted=False)
        self.db = hub.store
        hub._started = True
        hub.integrations.refresh_ambient_caches = AsyncMock()
        hub.backend.refresh_catalog = AsyncMock(return_value={})
        hub.backend.complete_text = AsyncMock(side_effect=AssertionError("unexpected model call"))
        hub.backend.reset_scope = AsyncMock()
        hub.cognition.is_impression_due = Mock(return_value=False)
        hub.life.claim_daily_enrichment = Mock(return_value=False)
        hub._maybe_auto_check_repo_update = AsyncMock()

    async def asyncTearDown(self):
        await self.hub.close()

    async def tick(self, offset=0):
        await self.hub._run_lifecycle_tick(now=self.now + offset)

    def status(self):
        return self.hub.get_memory_lifecycle_status(PRIVATE)["reconcile"]

    async def test_backlog_continues_after_busy_restart_and_retry_without_new_chat(self):
        ids = [self.db.add_memory(PRIVATE, f"偏好{i}") for i in range(10)]
        self.db.set_tier_classified_at(PRIVATE, self.now)
        async with self.hub.limiter.lock:
            for mid in ids:
                self.assertTrue(self.hub.schedule_memory_reconcile(PRIVATE, mid, delay_sec=0))
            await self.hub._reconcile_tasks[PRIVATE]
        self.assertEqual(self.status()["pending"], 10)
        await self.hub.close()
        self.open_hub()
        called = []

        async def run(hub, scope, mid):
            called.append(mid)
            if len(called) == 1:
                raise TimeoutError
            return {"decision": "keep"}

        self.hub.reconciler.reconcile_new_memory = run
        self.hub.update_guardrails({"memory_auto_reconcile_enabled": False})
        self.assertFalse(json.loads(self.cfg.settings_path.read_text())["memory_auto_reconcile_enabled"])
        await self.tick()
        self.assertFalse(called)
        self.hub.update_guardrails({"memory_auto_reconcile_enabled": True})
        await self.tick()
        self.assertEqual(self.status(), {"enabled": True, "pending": 8, "retrying": 1})
        for offset in (120, 240, 360):
            await self.tick(offset)
        self.assertEqual(called, ids)
        await self.tick(901)
        self.assertEqual(called, ids + [ids[0]])
        self.assertEqual(self.status()["pending"], 0)

    async def test_short_private_chat_is_extracted_then_reconciled_and_searchable(self):
        self.cfg.backend = "codex_app_server"
        old = self.db.add_memory(PRIVATE, "主人喜欢喝冰美式咖啡提神", subject="主人")
        self.db.add_memory(GROUP, "群里有人喜欢喝冰美式咖啡提神", subject="主人", tier_locked=True)
        self.db.append_turn(PRIVATE, role="user", sender_id="example", content="我下午的咖啡改成双份浓缩了",
                            created_at=self.now - 23000)
        self.db.append_turn(PRIVATE, role="user", sender_id="example", content="不可用于提炼的内容",
                            exclude_recall=True, created_at=self.now - 22000)
        self.db.set_tier_classified_at(PRIVATE, self.now)
        final = "主人每天下午喜欢喝双份浓缩冰美式咖啡提神"
        model = self.hub.backend.complete_text
        model.side_effect = [
            reply(rolling_summary="下午的咖啡换了口味", memories=[
                {"action": "add", "content": "主人每天下午喜欢喝冰美式咖啡提神加双份浓缩", "subject": "主人"}]),
            reply(decision="update", merge_ids=[old], content=final, trigger_tags="咖啡,下午"),
        ]
        await self.tick()
        self.assertEqual(self.status()["pending"], 1)
        self.assertNotIn("不可用于提炼", model.await_args.kwargs["prompt_text"])
        await self.tick(120)
        self.assertEqual(self.status()["pending"], 0)
        self.assertNotIn("群里有人", model.await_args.kwargs["prompt_text"])
        self.assertEqual([m.content for m in self.db.list_memories(PRIVATE)], [final])
        self.assertEqual(self.db.search_memories(PRIVATE, "下午喝咖啡")[0].content, final)
        self.assertEqual(len(self.db.list_memories(GROUP)), 1)
        self.assertEqual(len(self.db.list_consolidation_logs(PRIVATE)), 1)

    async def test_older_job_never_retires_newer_fact_and_reuses_vector(self):
        a = self.db.add_memory(PRIVATE, "主人日常饮品是冰美式咖啡")
        b = self.db.add_memory(PRIVATE, "主人日常饮品换成柠檬茶")
        emb = self.hub.embedding_client
        emb.is_available = lambda: True
        emb.embed_content = AsyncMock(side_effect=AssertionError("duplicate embedding"))
        vec = normalize_vector([1, 0, 0, 0])
        for mid in (a, b):
            text = self.db.memory_embed_text(self.db.get_memory_by_id(PRIVATE, mid))
            self.db.upsert_memory_vector(mid, model=emb.model, dim=4, content_hash=content_sha1(text), vec=vec)
        result = await self.hub.reconciler.reconcile_new_memory(self.hub, PRIVATE, a)
        self.assertTrue(result["skipped"])
        self.hub.backend.complete_text.assert_not_awaited()
        emb.embed_content.assert_not_awaited()
        self.assertFalse(self.db.enqueue_memory_reconcile(GROUP, b))
        self.assertTrue(self.db.enqueue_memory_reconcile(PRIVATE, b))
        self.db.archive_memory(PRIVATE, b)
        self.assertEqual(self.status()["pending"], 0)

    async def test_noop_consolidation_and_dossier_do_not_starve_classification(self):
        self.cfg.consolidate_min_memories = 4
        self.cfg.consolidate_min_delta = 1
        ids = [self.db.add_memory(PRIVATE, text * 5, subject="主人", now=self.now - 1000) for text in (
            "喜欢骑单车去公园看日落", "最爱喝青柠苏打水加冰", "工作时常用蓝牙耳机听雨声", "周末喜欢逛旧书店找画册")]
        model = self.hub.backend.complete_text
        model.side_effect = [reply(merges=[], archives=[]), reply(source_ids=[], content=""),
                             reply(items=[{"id": mid, "tier": "sonnet"} for mid in ids])]
        for offset in range(0, 601, 120):
            await self.tick(offset)
        self.assertEqual([call.kwargs["scope_key"].split(":")[0] for call in model.await_args_list],
                         ["consolidate", "dossier", "classify"])
        self.assertGreater(self.db.get_tier_classified_at(PRIVATE), 0)
        for m in self.db.list_memories(PRIVATE):
            self.assertEqual(m.tier_name.lower(), "sonnet")
            self.assertEqual(m.updated_at, self.now - 1000)

    async def test_invalid_results_retry_instead_of_advancing_cursors(self):
        self.db.append_turn(PRIVATE, role="user", content="我今天要出差", created_at=self.now - 22000)
        model = self.hub.backend.complete_text
        model.side_effect = [reply(), reply(rolling_summary="今天去出差", memories=[
            {"action": "add", "content": "主人今天要出差"}]), reply(items=[])]
        await self.tick()
        await self.tick(120)
        self.assertIsNone(self.db.get_session_summary(PRIVATE))
        self.assertEqual(model.await_count, 1)
        await self.tick(1801)
        self.assertEqual(self.db.get_session_summary(PRIVATE).turns_compacted, 1)
        self.assertGreater(self.db.list_memories(PRIVATE)[0].expires_at, self.now)
        await self.tick(1921)
        self.assertEqual(self.db.get_tier_classified_at(PRIVATE), 0)
        self.assertEqual(model.await_count, 3)

    async def test_failed_rollover_keeps_summary_and_pending_turns(self):
        self.db.save_session_summary(PRIVATE, summary="之前说好周末骑车", last_turn_id=0, turns_compacted=1,
                                     window_started_at=self.now - 72 * 3600, cooled=False)
        self.db.append_turn(PRIVATE, role="user", content="改成周末徒步吧", created_at=self.now - 3600)
        self.hub.backend.complete_text.side_effect = [reply(reply="非摘要响应")]
        await self.tick()
        await self.tick(120)
        self.hub.backend.complete_text.assert_awaited_once()
        self.hub.backend.reset_scope.assert_not_awaited()
        summary = self.db.get_session_summary(PRIVATE)
        self.assertEqual(summary.summary, "之前说好周末骑车")
        self.assertFalse(summary.cooled)
        self.assertEqual(summary.last_turn_id, 0)

    async def test_model_cannot_merge_locked_items_or_change_new_manual_choices(self):
        locked = self.db.add_memory(PRIVATE, "手动锁定的偏好", tier_locked=True)
        pin = self.db.add_memory(PRIVATE, "常驻称呼", pinned=True)
        a = self.db.add_memory(PRIVATE, "喜欢红色马克杯")
        b = self.db.add_memory(PRIVATE, "喜欢蓝色小茶杯")

        async def model(**kw):
            self.db.set_memory_pin(PRIVATE, a, tier_locked=True)
            return reply(merges=[{"source_ids": [a, b], "content": "合并后的偏好"}],
                         archives=[{"id": locked}, {"id": pin}])

        self.hub.backend.complete_text.side_effect = model
        await self.hub.trigger_scope_consolidation(PRIVATE)
        self.assertEqual(len(self.db.list_memories(PRIVATE)), 4)
        self.assertFalse(self.db.list_consolidation_logs(PRIVATE))

        async def classify(**kw):
            self.db.set_memory_pin(PRIVATE, b, tier_locked=True, importance=7)
            return reply(items=[{"id": key, "tier": "sonnet"} for key in (pin, locked, a, b)])

        self.hub.backend.complete_text.side_effect = classify
        await self.hub.consolidator.classify_scope_memories(self.hub, PRIVATE)
        self.assertTrue(self.db.get_memory_by_id(PRIVATE, pin).pinned)
        self.assertTrue(self.db.get_memory_by_id(PRIVATE, b).tier_locked)
        self.assertEqual(self.db.get_memory_by_id(PRIVATE, b).importance, 7)


    async def test_idle_embedding_repair_when_chat_stopped_and_breaker_recovers(self):
        self.db.add_memory(PRIVATE, "我喜欢去公园看日落")
        self.db.set_tier_classified_at(PRIVATE, self.now)
        emb = self.hub.embedding_client
        emb.is_available = lambda: True
        emb.embed_texts_batch = AsyncMock(return_value=[normalize_vector([1, 0, 0, 0])])
        emb.embed_content = AsyncMock(side_effect=AssertionError("no image uploads"))
        self.hub.embedding_breaker.allow_request = Mock(return_value=False)
        await self.tick()
        self.assertIsNone(self.hub._vector_sync_task)
        self.hub.embedding_breaker.allow_request.return_value = True
        await self.tick(120)
        await self.hub._vector_sync_task
        self.assertEqual(self.hub.get_vector_status()["memories_indexed"], 1)
        emb.embed_texts_batch.assert_awaited_once()
        emb.embed_content.assert_not_awaited()
        self.hub.backend.complete_text.assert_not_awaited()

    async def test_expiry_does_not_reset_bulk_scan_and_replace_clears_only_affected_progress(self):
        mid = self.db.add_memory(PRIVATE, "主人喜欢柠檬茶", now=self.now - 1000)
        self.db.add_memory(PRIVATE, "今天去体检", expires_at=self.now - 1)
        self.db.add_memory(GROUP, "周末去海边")
        self.db.sweep_expired_memories(now=self.now)
        self.assertEqual(self.db.scope_memory_volume(PRIVATE)["new_since_last"], 1)
        data = export_memory_bundle(self.db, scope_key=PRIVATE)
        for scope in (PRIVATE, GROUP):
            self.db.set_tier_classified_at(scope, self.now)
            self.db.set_kv("memory_bulk_scan_at:" + scope, str(self.now))
        self.db.enqueue_memory_reconcile(PRIVATE, mid)
        restore_memory_bundle(self.db, data, target_scope=PRIVATE, mode="replace")
        self.assertEqual(self.status()["pending"], 0)
        self.assertEqual(self.db.scope_memory_volume(PRIVATE)["new_since_last"], 1)
        self.assertEqual(self.db.get_tier_classified_at(PRIVATE), 0)
        self.assertGreater(self.db.get_tier_classified_at(GROUP), 0)
        self.assertIsNotNone(self.db.get_kv("memory_bulk_scan_at:" + GROUP))
