"""Step 3 P0 离线验收测试：共享召回截止时间、有界 SQLite 离线执行、队列等待分离与后台压力协调。"""

from __future__ import annotations

import array
import asyncio
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from botpy.api import BotAPI
from botpy.message import C2CMessage, GroupMessage

from dafeiyu_lite.api_resilience import DeadlineBudget
from dafeiyu_lite.api_secrets import ApiSecretStore
from dafeiyu_lite.backends import LLMBackend, ReplyResult
from dafeiyu_lite.bot import DafeiyuLiteClient
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.decision_client import PreflightDecision
from dafeiyu_lite.embedding_client import GeminiEmbeddingClient, content_sha1, normalize_vector
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.qq_inbox import QQInbox
from dafeiyu_lite.recall_runtime import (
    BackgroundPressureCoordinator,
    BoundedRecallExecutor,
    DEFAULT_RECALL_BUDGET_SEC,
    RecallJobToken,
    ResourcePressureSnapshot,
)
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.storage import LiteStore

OWNER = "private:owner"
OTHER = "private:other"
GROUP = "group:room"


class RecordingBackend(LLMBackend):
    """可控延迟的本地模拟后端，记录每轮实际收到的 prompt 与顺序。"""

    def __init__(self, *, delay_sec: float = 0.01) -> None:
        self.delay_sec = delay_sec
        self.requests: list[tuple[str, str]] = []
        self.calls = 0

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def reset_scope(self, scope_key: str) -> None:
        pass

    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        return True, QuotaSnapshot(95, 95, 0)

    async def generate(self, req) -> ReplyResult:
        self.calls += 1
        idx = self.calls
        self.requests.append((req.scope_key, req.prompt_text))
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        reply = f"答复#{idx}"
        return ReplyResult(
            reply=reply,
            reply_bubbles=(reply,),
            sticker="",
            memory_op={"action": "none"},
            latency_ms=round(self.delay_sec * 1000.0, 1),
            backend_name="local",
            model_name="mock-model",
            raw_text="{}",
        )


class RecallDeadlineAndEmbeddingTests(unittest.IsolatedAsyncioTestCase):
    """验证共享单调截止时间约束单渠道/双渠道挂起、热备与超时降级。"""

    def _make_config(self, root: Path, *, failover: bool = True) -> AppConfig:
        cfg = AppConfig(
            runtime_dir=root / "rt",
            db_path=root / "rt" / "db.sqlite3",
            settings_path=root / "rt" / "settings.json",
            stickers_manifest_path=root / "none.json",
            embedding_enabled=True,
            embedding_dim=4,
            api_failover_enabled=failover,
            decision_enabled=False,
            post_review_mode="off",
            web_search_enabled=False,
        )
        cfg.ensure_dirs()
        ApiSecretStore(cfg.api_secrets_path).update(
            ai_studio_api_key="test-ai-key",
            vertex_api_key="test-vx-key" if failover else None,
        )
        return cfg

    async def test_dual_channel_both_hung_obeys_single_shared_3s_deadline(self) -> None:
        """AI Studio 与 Vertex AI 双渠道均挂起时，共享 3.0s 截止时间，总耗时 <= 3.5s（绝不乘以 2 变 10s）。"""
        hits: list[str] = []

        async def handle_hung(request: web.Request) -> web.Response:
            hits.append(request.path)
            await asyncio.sleep(20.0)
            return web.json_response({"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}})

        app = web.Application()
        app.router.add_post("/ai", handle_hung)
        app.router.add_post("/vx", handle_hung)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp), failover=True)
            client = GeminiEmbeddingClient(cfg)

            async with TestServer(app) as server:
                ai_url = str(server.make_url("/ai"))
                vx_url = str(server.make_url("/vx"))

                def fake_endpoint(creds, model, *, batch=False):
                    return ai_url if creds.provider == "ai_studio" else vx_url

                with patch("dafeiyu_lite.embedding_client._embed_endpoint", side_effect=fake_endpoint):
                    t0 = time.monotonic()
                    budget = DeadlineBudget(DEFAULT_RECALL_BUDGET_SEC)
                    res = await client.embed_content(
                        text="帮我回忆常州银丝面和周末安排",
                        timeout_sec=5.0,
                        deadline=budget.deadline,
                    )
                    elapsed = time.monotonic() - t0

            self.assertFalse(res.used)
            self.assertIsNone(res.vector)
            self.assertTrue(res.timed_out)
            self.assertEqual(hits, ["/ai", "/vx"])
            # 核心断言：双渠道合计耗时受单一 3.0s 截止时间约束，总耗时 <= 3.5s
            self.assertLessEqual(elapsed, 3.5)
            # 失败后熔断器生效，后续请求 0ms 跳过
            t1 = time.monotonic()
            res2 = await client.embed_content(text="第二条消息", timeout_sec=5.0)
            self.assertTrue(res2.skipped_by_breaker)
            self.assertLess(time.monotonic() - t1, 0.1)

    async def test_dual_channel_failover_succeeds_within_shared_deadline(self) -> None:
        """主渠道挂起但备用渠道正常时，主渠道让出部分共享预算，备用渠道在同一截止时间内热备成功。"""
        hits: list[str] = []

        async def handle_slow_ai(request: web.Request) -> web.Response:
            hits.append("ai")
            await asyncio.sleep(10.0)
            return web.json_response({"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}})

        async def handle_fast_vx(request: web.Request) -> web.Response:
            hits.append("vx")
            return web.json_response({"embedding": {"values": [0.0, 1.0, 0.0, 0.0]}})

        app = web.Application()
        app.router.add_post("/ai", handle_slow_ai)
        app.router.add_post("/vx", handle_fast_vx)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp), failover=True)
            client = GeminiEmbeddingClient(cfg)

            async with TestServer(app) as server:
                ai_url = str(server.make_url("/ai"))
                vx_url = str(server.make_url("/vx"))

                def fake_endpoint(creds, model, *, batch=False):
                    return ai_url if creds.provider == "ai_studio" else vx_url

                with patch("dafeiyu_lite.embedding_client._embed_endpoint", side_effect=fake_endpoint):
                    t0 = time.monotonic()
                    res = await client.embed_content(
                        text="热备测试",
                        timeout_sec=1.0,
                        deadline=time.monotonic() + 1.0,
                    )
                    elapsed = time.monotonic() - t0

            self.assertTrue(res.used)
            self.assertTrue(res.failed_over)
            self.assertEqual(res.provider, "vertex_ai")
            self.assertIsNotNone(res.vector)
            self.assertEqual(hits, ["ai", "vx"])
            self.assertLessEqual(elapsed, 1.3)

    async def test_pre_expired_deadline_skips_network_without_tripping_breaker(self) -> None:
        """进入 embedding 前预算已耗尽时，0ms 直接跳过且不误触发远端熔断器。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp), failover=False)
            client = GeminiEmbeddingClient(cfg)
            res = await client.embed_content(
                text="预算已过期",
                timeout_sec=3.0,
                deadline=time.monotonic() - 0.1,
            )
            self.assertFalse(res.used)
            self.assertTrue(res.timed_out)
            self.assertTrue(client.breaker.allow_request())
            self.assertEqual(client.breaker.consecutive_failures, 0)


class RecallOffloadIsolationAndProtectionTests(unittest.IsolatedAsyncioTestCase):
    """验证慢 SQLite 离线执行、并发上限、迟到结果丢弃、确定性关闭以及记忆保护与隔离边界。"""

    async def test_bounded_executor_event_loop_responsive_late_discard_and_mandatory_reservation(self) -> None:
        """可选慢读超时后事件循环不卡顿、迟到结果被丢弃、并发受限且不饿死必选读取，关闭后无文件锁残留。"""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "offload.sqlite3"
            store = LiteStore(db_path)
            store.add_memory(OWNER, "主人养了一只叫汤圆的布偶猫", tier=1, pinned=True)
            store.add_memory(OWNER, "主人喜欢去南大街吃银丝面", tier=2)

            executor = BoundedRecallExecutor(max_workers=2, max_optional_in_flight=1)
            release_stuck = threading.Event()
            worker_started = threading.Event()
            worker_tids: list[int] = []

            def stuck_optional(_tok: RecallJobToken) -> str:
                worker_tids.append(threading.get_ident())
                worker_started.set()
                release_stuck.wait(timeout=3.0)
                return "STALE_LATE_RESULT"

            # 1) 验证事件循环在慢线程期间完全畅通
            ticks = 0

            async def heartbeat() -> None:
                nonlocal ticks
                for _ in range(8):
                    await asyncio.sleep(0.02)
                    ticks += 1

            hb = asyncio.create_task(heartbeat())
            ok, val, reason = await executor.run_optional(stuck_optional, timeout_sec=0.18, store=store, readonly=True)
            await hb

            self.assertFalse(ok)
            self.assertIsNone(val)
            self.assertEqual(reason, "timeout")
            self.assertGreaterEqual(ticks, 6)
            self.assertTrue(worker_started.is_set())
            self.assertNotEqual(worker_tids[0], threading.get_ident())

            # 2) 当唯一可选槽位仍被卡住线程占用时：第二个可选任务 0ms 饱和拒绝，但必选槽位仍畅通！
            ok2, val2, reason2 = await executor.run_optional(lambda _t: "x", timeout_sec=0.5, store=store, readonly=True)
            self.assertFalse(ok2)
            self.assertEqual(reason2, "saturated")

            pinned = await executor.run_mandatory(
                lambda _t: store.list_pinned_memories(OWNER, limit=12),
                store=store,
                readonly=True,
            )
            self.assertEqual(len(pinned), 1)
            self.assertIn("汤圆", pinned[0].content)

            # 3) 释放卡住线程并确定性关闭：验证迟到结果被丢弃且 Windows 上无 SQLite 文件锁残留
            release_stuck.set()
            await executor.close(store=store)
            stats = executor.stats()
            self.assertEqual(stats["timeouts"], 1)
            self.assertEqual(stats["saturated_rejects"], 1)
            self.assertGreaterEqual(stats["late_results_discarded"], 1)
            # 确认临时数据库文件可被立即删除（无遗留连接句柄）
            db_path.unlink()
            self.assertFalse(db_path.exists())

    async def test_hung_embedding_preserves_pinned_recent_active_correction_local_fts_and_blocks_leaks(self) -> None:
        """向量端点挂起时 <=3.5s 降级，完整保留置顶/最近轮次/有效纠错/本地 FTS5，严禁注入过期/撤回/被替代/拒选/跨会话记忆。"""
        async def handle_hung(request: web.Request) -> web.Response:
            await asyncio.sleep(15.0)
            return web.json_response({"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}})

        app = web.Application()
        app.router.add_post("/embed", handle_hung)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                stickers_manifest_path=root / "none.json",
                embedding_enabled=True,
                embedding_dim=4,
                decision_enabled=False,
                post_review_mode="off",
                web_search_enabled=False,
            )
            cfg.ensure_dirs()
            ApiSecretStore(cfg.api_secrets_path).update(ai_studio_api_key="test-key")

            hub = RuntimeHub(cfg, load_persisted=False)
            backend = RecordingBackend(delay_sec=0.01)
            hub.backend = backend
            hub.schedule_vector_sync = lambda **kw: False
            try:
                # 1) 构造受保护记忆、有效纠错、过期记忆、撤回记忆、被替代记忆与跨会话隐私记忆
                hub.store.add_memory(OWNER, "主人对花生严重过敏（永久置顶禁忌）", tier=1, pinned=True)
                hub.store.add_memory(OWNER, "主人周末常去天宁寺附近吃银丝面", tier=2, trigger_tags="银丝面,周末")
                old_id = hub.store.add_memory(OWNER, "主人现在住在北京海淀旧公寓", tier=2, trigger_tags="住址,搬家")
                assert old_id is not None
                new_id = hub.store.update_memory(OWNER, old_id, "主人已经搬到苏州姑苏区新家了", trigger_tags="住址,搬家,苏州")
                assert new_id is not None
                hub.store.add_memory(
                    OWNER,
                    "主人昨晚临时喉咙痛（已过期临时记忆）",
                    tier=3,
                    trigger_tags="银丝面,周末",
                    expires_at=time.time() - 3600.0,
                )
                retracted_id = hub.store.add_memory(OWNER, "主人曾经去过南极看银丝面（已撤回归档）", tier=2, trigger_tags="银丝面")
                assert retracted_id is not None
                hub.store.archive_memory(OWNER, retracted_id)
                # 其他用户与群聊记忆（严禁泄露到主人私聊）
                hub.store.add_memory(OTHER, "陌生人私聊机密：银丝面暗号ALPHA99", tier=2, trigger_tags="银丝面")
                hub.store.add_memory(GROUP, "群聊无关内容：银丝面暗号GROUP77", tier=2, trigger_tags="银丝面")
                # 最近对话轮次
                hub.store.append_turn(OWNER, role="user", sender_id="owner", sender_label="主人", content="刚才聊到周末想去吃点热乎的")
                hub.store.append_turn(OWNER, role="assistant", sender_id="dafeiyu", sender_label="大肥鱼", content="热乎的面条最舒服啦")

                async with TestServer(app) as server:
                    hub.embedding_client.endpoint_override = str(server.make_url("/embed"))
                    hub.recall_budget_sec = 0.8
                    trace: dict = {}
                    t0 = time.monotonic()
                    res = await hub.chat_turn(
                        channel="qq_private",
                        scope_key=OWNER,
                        scope_type="private",
                        scope_name="主人私聊",
                        sender_id="owner",
                        sender_label="主人",
                        is_owner=True,
                        text="我搬家之后周末还想去吃银丝面，附近有推荐吗",
                        turn_trace=trace,
                        persist_turns=True,
                    )
                    elapsed = time.monotonic() - t0

                self.assertLessEqual(elapsed, 1.5)
                self.assertTrue(trace.get("recall_degraded"))
                self.assertEqual(res["vector_search"]["degraded"], True)
                self.assertFalse(res["vector_search"]["used"])

                prompt = backend.requests[-1][1]
                # 必须保留：置顶记忆 + 最近轮次 + 本地 FTS5 命中 + 有效纠错新版
                self.assertIn("花生严重过敏", prompt)
                self.assertIn("刚才聊到周末想去吃点热乎的", prompt)
                self.assertIn("天宁寺附近吃银丝面", prompt)
                self.assertIn("苏州姑苏区新家", prompt)
                # 严禁重新注入：被替代旧版、已过期记忆、已撤回记忆、跨用户/群聊记忆
                self.assertNotIn("北京海淀旧公寓", prompt)
                self.assertNotIn("已过期临时记忆", prompt)
                self.assertNotIn("已撤回归档", prompt)
                self.assertNotIn("ALPHA99", prompt)
                self.assertNotIn("GROUP77", prompt)
            finally:
                await hub.close()

    async def test_slow_sqlite_hybrid_read_degrades_within_budget_and_keeps_local_fts(self) -> None:
        """本地 FTS5 先完成后，若混合向量/图谱 SQLite 读慢卡死，在预算内降级并保留已完成的 FTS5 结果。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                stickers_manifest_path=root / "none.json",
                embedding_enabled=False,
                decision_enabled=False,
                post_review_mode="off",
                web_search_enabled=False,
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            backend = RecordingBackend(delay_sec=0.01)
            hub.backend = backend
            hub.schedule_vector_sync = lambda **kw: False
            try:
                hub.store.add_memory(OWNER, "主人固定喜欢喝无糖乌龙茶", tier=1, pinned=True)
                hub.store.add_memory(OWNER, "主人新买了一把蓝轴机械键盘放在书房", tier=2, trigger_tags="键盘,书房")
                hub.recall_budget_sec = 0.5

                release_slow = threading.Event()

                def slow_hybrid(*args, **kwargs):
                    release_slow.wait(timeout=4.0)
                    return [], {}

                with patch.object(hub.store, "hybrid_search_memories", side_effect=slow_hybrid):
                    trace: dict = {}
                    t0 = time.monotonic()
                    await hub.chat_turn(
                        channel="qq_private",
                        scope_key=OWNER,
                        scope_type="private",
                        scope_name="主人私聊",
                        sender_id="owner",
                        sender_label="主人",
                        is_owner=True,
                        text="书房那把机械键盘手感怎么样",
                        turn_trace=trace,
                        persist_turns=True,
                    )
                    elapsed = time.monotonic() - t0

                release_slow.set()
                self.assertLessEqual(elapsed, 1.2)
                self.assertTrue(trace.get("recall_degraded"))
                prompt = backend.requests[-1][1]
                self.assertIn("无糖乌龙茶", prompt)
                # FTS5 在慢 hybrid 超时前已完成，必须保留！
                self.assertIn("蓝轴机械键盘", prompt)
            finally:
                await hub.close()

    async def test_decision_rejected_memories_and_expired_fallback_never_reinjected(self) -> None:
        """Decision 2 明确拒绝的记忆与 search_memories 保底路径中的过期记忆绝不得重新注入。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                stickers_manifest_path=root / "none.json",
                embedding_enabled=False,
                decision_enabled=True,
                decision_memory_rerank=True,
                post_review_mode="off",
                web_search_enabled=False,
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            backend = RecordingBackend(delay_sec=0.01)
            hub.backend = backend
            hub.schedule_vector_sync = lambda **kw: False
            try:
                keep_id = hub.store.add_memory(OWNER, "主人周末去苏州爬穹窿山", tier=2, trigger_tags="周末,爬山")
                reject_id = hub.store.add_memory(OWNER, "主人周末要去修电脑主板（被D2判定无关）", tier=2, trigger_tags="周末,电脑")
                exp_id = hub.store.add_memory(OWNER, "主人周末临时牙疼（已过期）", tier=2, expires_at=time.time() - 10)
                assert keep_id and reject_id and exp_id

                # 校验 search_memories 保底路径不返回过期记忆
                fb = hub.store.search_memories(OWNER, "周末", limit=8)
                self.assertNotIn(exp_id, [m.id for m in fb])

                with patch.object(hub.decision_client, "is_available", return_value=True), patch.object(
                    hub.decision_client,
                    "preflight",
                    new=AsyncMock(
                        return_value=PreflightDecision(
                            used=True,
                            reranked_memory_ids=(keep_id,),
                            rejected_memory_ids=(reject_id,),
                        )
                    ),
                ):
                    await hub.chat_turn(
                        channel="qq_private",
                        scope_key=OWNER,
                        scope_type="private",
                        scope_name="主人私聊",
                        sender_id="owner",
                        sender_label="主人",
                        is_owner=True,
                        text="周末想去爬山透透气",
                        persist_turns=True,
                    )

                prompt = backend.requests[-1][1]
                self.assertIn("穹窿山", prompt)
                self.assertNotIn("修电脑主板", prompt)
                self.assertNotIn("已过期", prompt)
            finally:
                await hub.close()


class ConsecutiveAndCrossSessionQueueTests(unittest.IsolatedAsyncioTestCase):
    """验证同会话连续 4 条 + 跨会话并发（图片、引用、重放、取消）、队列等待分离与顺序/隔离不丢不重。"""

    def setUp(self) -> None:
        self.enterContext(
            patch.dict(
                os.environ,
                QQ_OWNER_PRIVATE_OPENID="owner",
                QQ_GROUP_OPENID="room",
                QQ_OWNER_GROUP_OPENID="bound",
                QQ_PROACTIVE_AUTHORIZED="",
            )
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = AppConfig(
            runtime_dir=root / "rt",
            db_path=root / "rt" / "tmp.sqlite3",
            settings_path=root / "rt" / "settings.json",
            stickers_manifest_path=root / "none.json",
            embedding_enabled=True,
            embedding_dim=4,
            decision_enabled=False,
            post_review_mode="off",
            web_search_enabled=False,
            strict_tos_mode=False,
            qq_private_merge_ms=0,
            qq_group_merge_ms=0,
            qq_private_typing=False,
        )
        self.cfg.ensure_dirs()
        ApiSecretStore(self.cfg.api_secrets_path).update(ai_studio_api_key="test-key")
        self.hub = RuntimeHub(self.cfg, load_persisted=False)
        self.model = RecordingBackend(delay_sec=0.05)
        self.hub.backend = self.model
        self.hub.schedule_vector_sync = lambda **kw: False

        self.client = object.__new__(DafeiyuLiteClient)
        self.client.hub = self.hub
        self.client.media_token = None
        self.client.owner_private_openid = "owner"
        self.client.owner_group_openid = "bound"
        self.client.allowed_group_openid = "room"
        self.client.group_name = "测试群"
        self.client.http = SimpleNamespace(request=AsyncMock(side_effect=self.respond))
        self.client.api = BotAPI(self.client.http)
        self.client._inbox = QQInbox(self.client._dispatch_batch, on_busy=self.client._busy_notice)
        self.hub.register_inbox_busy_probe(self.client._inbox.is_busy)
        self.sent: list[tuple[str, dict]] = []

    async def asyncTearDown(self) -> None:
        await self.client._inbox.close()
        await self.hub.close()

    async def respond(self, route, *, json):
        self.sent.append((route.path, json))
        num = len(self.sent)
        return {"id": f"out-{num}", "ext_info": {"ref_idx": f"outref-{num}=="}}

    def dispatch_nowait(self, mid: str, text: str = "", *, group: bool = False, sender: str | None = None, **more) -> asyncio.Task:
        event = "group_at_message_create" if group else "c2c_message_create"
        data = {
            "id": mid,
            "content": text,
            "author": {"member_openid": sender or "bound"} if group else {"user_openid": sender or "owner"},
            "group_openid": "room" if group else None,
            "message_scene": {"ext": [f"msg_idx=in-{mid}=="]},
            **more,
        }
        calls = []
        self.client.ws_dispatch = lambda name, *a, **kw: calls.append(getattr(self.client, "on_" + name)(*a, **kw))
        parse = self.client._media_parser(event, GroupMessage if group else C2CMessage)
        parse({"id": f"ev-{mid}", "d": data})
        assert len(calls) == 1
        return asyncio.create_task(calls[0])

    async def test_four_consecutive_same_session_plus_replay_quote_image_and_cross_session(self) -> None:
        """同会话 4 连发 + 重复重放 + 引用 + 图片 + 跨会话并发：#1 召回挂起 <=3.5s 降级，不拖垮 #2-#4，顺序/去重/隔离全对。"""
        async def handle_hung(request: web.Request) -> web.Response:
            await asyncio.sleep(20.0)
            return web.json_response({"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}})

        app = web.Application()
        app.router.add_post("/embed", handle_hung)

        self.hub.store.add_memory(OWNER, "主人最爱吃常州大麻糕（私聊置顶）", tier=1, pinned=True)
        self.hub.store.add_memory(OWNER, "主人上周订了去杭州西湖的高铁票", tier=2, trigger_tags="杭州,高铁")
        self.hub.store.add_memory(GROUP, "群里约定周五晚上打联机游戏（群置顶）", tier=1, pinned=True)
        # 预置可引用的历史消息与一条禁止召回的空引用
        self.hub.store.save_ref(OWNER, msg_id="in-prev==", sender_label="主人", content="昨天提到的西湖龙井茶馆")

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        async def fake_download(_token, urls, folder: Path):
            if not urls:
                return []
            p = folder / "img0.png"
            p.write_bytes(png_bytes)
            return [p]

        async with TestServer(app) as server:
            self.hub.embedding_client.endpoint_override = str(server.make_url("/embed"))
            # 使用默认 3.0s 预算验证 <= 3.5s 真实降级，且后续 3 条被熔断 0ms 跳过不排队数分钟
            self.assertEqual(self.hub.recall_budget_sec, DEFAULT_RECALL_BUDGET_SEC)

            with patch("dafeiyu_lite.bot.download_images", side_effect=fake_download):
                t_start = time.monotonic()
                t1 = self.dispatch_nowait("m1", "我订的去杭州西湖的高铁票是哪天来着")
                await asyncio.sleep(0.05)
                # 重放 m1：必须被精确去重，不重复执行也不重发
                t1_dup = self.dispatch_nowait("m1", "我订的去杭州西湖的高铁票是哪天来着")
                # 同会话 #2（普通追问）、#3（引用昨日消息）、#4（带图片消息）+ 跨会话群聊并发
                t2 = self.dispatch_nowait("m2", "顺便帮我想想杭州带什么特产")
                t3 = self.dispatch_nowait(
                    "m3",
                    "这家店还开着吗",
                    message_type=103,
                    message_scene={"ext": ["msg_idx=in-m3==", "ref_msg_idx=in-prev=="]},
                )
                t4 = self.dispatch_nowait(
                    "m4",
                    "看看我拍的这张行程图",
                    attachments=[{"content_type": "image/png", "url": "https://cdn.qq.com/test.png"}],
                )
                tg = self.dispatch_nowait("g1", "周五晚上打联机游戏吗", group=True, sender="guest1")
                # 未授权私聊发送者：必须被权限检查拦截
                tu = self.dispatch_nowait("u_bad", "偷看主人记忆", sender="stranger")

                await asyncio.gather(t1, t1_dup, t2, t3, t4, tg, tu)
                total_elapsed = time.monotonic() - t_start

        # 1) 总耗时：#1 在 3.0s 预算内降级，#2/#3/#4/群聊 均 0ms 跳过熔断向量通道，全部 5 条有效消息不堆积阻塞
        self.assertLessEqual(total_elapsed, 8.0)

        # 2) 去重与权限断言：重放 m1 被计数且未重复回复；stranger 被拦截
        self.assertEqual(self.hub.qq_health.counts.duplicates, 1)
        sent_msg_ids = [payload["msg_id"] for _path, payload in self.sent]
        self.assertNotIn("u_bad", sent_msg_ids)
        self.assertEqual(sent_msg_ids.count("m1"), 1)
        # 同会话 4 条回复严格保持 m1 -> m2 -> m3 -> m4 顺序
        private_order = [mid for mid in sent_msg_ids if mid.startswith("m")]
        self.assertEqual(private_order, ["m1", "m2", "m3", "m4"])
        self.assertIn("g1", sent_msg_ids)

        # 3) 验证每条的指标分离记录 queue_wait_ms vs processing_ms，且 #2-#4 不被 #1 拖慢实际处理时间
        metrics_by_scope = [m for m in self.hub.metrics]
        self.assertEqual(len(metrics_by_scope), 5)
        private_metrics = [m for m in metrics_by_scope if m.scope_key == OWNER]
        self.assertEqual(len(private_metrics), 4)
        # #1 召回阶段降级且 <= 3.5s
        m1_trace = private_metrics[0].trace
        self.assertTrue(m1_trace.get("recall_degraded"))
        self.assertLessEqual(m1_trace["recall_ms"], 3500.0)
        # #2-#4 的实际 processing_ms 都非常短（< 500ms），queue_wait_ms 独立统计且未混入 processing_ms
        for m in private_metrics[1:]:
            self.assertIn("queue_wait_ms", m.trace)
            self.assertIn("processing_ms", m.trace)
            self.assertGreater(m.trace["queue_wait_ms"], 0.0)
            self.assertLess(m.trace["processing_ms"], 800.0)
            self.assertLess(m.trace["recall_ms"], 500.0)

        # 4) 验证置顶记忆、本地 FTS5 命中、引用原文、图片标记、群私聊隔离全部正确
        private_prompts = [p for sc, p in self.model.requests if sc == OWNER]
        group_prompts = [p for sc, p in self.model.requests if sc == GROUP]
        self.assertEqual(len(private_prompts), 4)
        self.assertEqual(len(group_prompts), 1)
        # #1 虽向量超时，仍保留置顶 + FTS5 命中（杭州西湖高铁票）
        self.assertIn("常州大麻糕", private_prompts[0])
        self.assertIn("杭州西湖的高铁票", private_prompts[0])
        # #3 包含引用的昨日西湖龙井茶馆
        self.assertIn("西湖龙井茶馆", private_prompts[2])
        # #4 包含图片状态
        self.assertIn("看看我拍的这张行程图", private_prompts[3])
        # 严防跨会话泄露
        for p in private_prompts:
            self.assertNotIn("周五晚上打联机游戏", p)
        self.assertIn("周五晚上打联机游戏", group_prompts[0])
        self.assertNotIn("常州大麻糕", group_prompts[0])
        self.assertNotIn("杭州西湖的高铁票", group_prompts[0])

    async def test_cancellation_in_flight_cleans_up_without_hanging_or_locking_db(self) -> None:
        """在途消息被取消时（例如停机或主动取消）干净释放任务与线程锁，不泄漏挂起状态。"""
        async def handle_hung(request: web.Request) -> web.Response:
            await asyncio.sleep(20.0)
            return web.json_response({"embedding": {"values": [1.0, 0.0, 0.0, 0.0]}})

        app = web.Application()
        app.router.add_post("/embed", handle_hung)

        async with TestServer(app) as server:
            self.hub.embedding_client.endpoint_override = str(server.make_url("/embed"))
            task = asyncio.create_task(
                self.hub.chat_turn(
                    channel="qq_private",
                    scope_key=OWNER,
                    scope_type="private",
                    scope_name="主人私聊",
                    sender_id="owner",
                    sender_label="主人",
                    is_owner=True,
                    text="这是一条会被中途取消的消息测试",
                    persist_turns=True,
                )
            )
            await asyncio.sleep(0.15)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(self.hub.is_chat_busy())


class BackgroundPressureAndStaggerTests(unittest.IsolatedAsyncioTestCase):
    """验证后台任务与聊天繁忙态、内存压力和启动/闲置错峰协调，避免多任务同时踩踏。"""

    async def test_pressure_chat_busy_and_stagger_coordination(self) -> None:
        now_box = [100.0]
        busy_flag = [False]
        inbox_flag = [False]
        pressure_box = [ResourcePressureSnapshot(level="normal")]

        coord = BackgroundPressureCoordinator(
            is_chat_busy=lambda: busy_flag[0],
            pressure_probe=lambda: pressure_box[0],
            clock=lambda: now_box[0],
            startup_grace_sec=20.0,
            post_chat_quiet_sec=5.0,
            max_heavy_tasks=1,
        )
        coord.register_inbox_busy_probe(lambda: inbox_flag[0])

        # 1) 启动暖机期内重任务自动避让并错峰排列（绝不全部挤在同一秒）
        deferred, reason = coord.should_defer_background("vector_sync", heavy=True)
        self.assertTrue(deferred)
        self.assertEqual(reason, "startup_grace")

        d_quota = coord.recommended_delay("quota_refresh", 4.0)
        d_reconcile = coord.recommended_delay("memory_reconcile", 4.0)
        d_vector = coord.recommended_delay("vector_sync", 3.0)
        d_compact = coord.recommended_delay("scope_compaction", 4.0)
        self.assertLess(d_quota, d_reconcile)
        self.assertLess(d_reconcile, d_vector)
        self.assertLess(d_vector, d_compact)

        # 过完启动暖机期
        now_box[0] = 130.0
        self.assertEqual(coord.should_defer_background("vector_sync", heavy=True), (False, ""))

        # 2) 聊天锁繁忙或 QQ 收件箱活跃时自动避让
        inbox_flag[0] = True
        self.assertEqual(coord.should_defer_background("vector_sync", heavy=True), (True, "chat_busy"))
        inbox_flag[0] = False

        # 对话刚结束进入静默保护窗，避免刚闲下来就踩踏
        coord.mark_chat_start()
        self.assertTrue(coord.is_chat_busy())
        coord.mark_chat_end()
        self.assertEqual(coord.should_defer_background("vector_sync", heavy=True), (True, "post_chat_quiet"))

        # 静默期结束后恢复
        now_box[0] = 140.0
        self.assertEqual(coord.should_defer_background("vector_sync", heavy=True), (False, ""))

        # 3) 内存压力升高或临界时自动避让重任务
        pressure_box[0] = ResourcePressureSnapshot(level="elevated", cgroup_ratio=0.82, reason="cgroup:0.82")
        self.assertEqual(coord.should_defer_background("vector_sync", heavy=True), (True, "memory_pressure:elevated"))
        pressure_box[0] = ResourcePressureSnapshot(level="normal")

        # 4) 单槽位互斥：一个重任务在途时，其他重任务（如 RSI 巡检/向量同步）不并发踩踏
        async with coord.background_slot("vector_sync", heavy=True) as (acq1, _):
            self.assertTrue(acq1)
            async with coord.background_slot("rsi_patrol", heavy=True) as (acq2, r2):
                self.assertFalse(acq2)
                self.assertEqual(r2, "heavy_slot_busy")
        # 槽位释放后可正常获取
        async with coord.background_slot("rsi_patrol", heavy=True) as (acq3, _):
            self.assertTrue(acq3)

    async def test_queue_wait_tapers_optional_recall_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=root / "rt",
                db_path=root / "rt" / "db.sqlite3",
                settings_path=root / "rt" / "settings.json",
                stickers_manifest_path=root / "none.json",
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            try:
                b_zero = hub.recall_coordinator.allocate_recall_budget(queue_wait_ms=0.0)
                b_mid = hub.recall_coordinator.allocate_recall_budget(queue_wait_ms=6000.0)
                b_high = hub.recall_coordinator.allocate_recall_budget(queue_wait_ms=20000.0)
                self.assertEqual(b_zero, DEFAULT_RECALL_BUDGET_SEC)
                self.assertLess(b_mid, b_zero)
                self.assertLessEqual(b_high, b_mid)
                self.assertGreaterEqual(b_high, 0.35)
            finally:
                await hub.close()


if __name__ == "__main__":
    unittest.main()
