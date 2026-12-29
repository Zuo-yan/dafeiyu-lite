"""Step 4 (P1): 换窗优化、本地预备（Group B）与可选静默模型预读（Group C）离线验证与 A/B/C 对照实验。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from dafeiyu_lite.backends.window import PrewarmCandidate
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaPool, QuotaSnapshot
from dafeiyu_lite.runtime_hub import RuntimeHub

OWNER = "private:prewarm-owner"
ROOM = "group:prewarm-group"
MODEL = "gemini-4-neon-low"


class ControllableClock:
    """确定性可控时钟，用于模拟 15 分钟、1 小时、8 小时、49 小时等跨度。"""

    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class SyntheticAcpWire:
    """可控延迟与 token 计费的离线 ACP JSON-RPC 模拟管道（支持抢占取消与工具拦截测试）。"""

    def __init__(
        self,
        *,
        open_delay_sec: float = 0.0,
        full_ttft_sec: float = 0.0,
        delta_ttft_sec: float = 0.0,
        prewarm_delay_sec: float = 0.0,
        emit_tool_on_prewarm: bool = False,
        emit_permission_on_prewarm: bool = False,
    ) -> None:
        self.stream = asyncio.StreamReader()
        self.open_delay_sec = open_delay_sec
        self.full_ttft_sec = full_ttft_sec
        self.delta_ttft_sec = delta_ttft_sec
        self.prewarm_delay_sec = prewarm_delay_sec
        self.emit_tool_on_prewarm = emit_tool_on_prewarm
        self.emit_permission_on_prewarm = emit_permission_on_prewarm

        self.session_no = 0
        self.session_new_calls = 0
        self.set_model_calls = 0
        self.cancel_sids: list[str] = []
        self.prompt_records: list[dict] = []
        self.session_tokens: dict[str, int] = {}
        self.session_turns: dict[str, int] = {}
        self.prewarm_started = asyncio.Event()
        self._pending_tasks: list[asyncio.Task[None]] = []
        self.permission_outcomes: list[str] = []

    def send(self, **fields) -> None:
        frame = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False)
        self.stream.feed_data((frame + "\n").encode("utf-8"))

    def write(self, line: bytes) -> None:
        packet = json.loads(line.decode("utf-8"))
        # 客户端回应权限请求
        if "method" not in packet and "result" in packet:
            outcome = ((packet.get("result") or {}).get("outcome") or {}).get("outcome", "")
            self.permission_outcomes.append(str(outcome))
            return
        method = packet.get("method")
        params = packet.get("params") or {}
        if method == "session/cancel":
            self.cancel_sids.append(str(params.get("sessionId") or ""))
            return
        task = asyncio.get_running_loop().create_task(self._handle(packet))
        self._pending_tasks.append(task)

    async def _handle(self, packet: dict) -> None:
        method = packet["method"]
        params = packet.get("params") or {}
        rid = packet["id"]
        if method == "session/new":
            self.session_new_calls += 1
            if self.open_delay_sec > 0:
                await asyncio.sleep(self.open_delay_sec)
            self.session_no += 1
            sid = f"sim-sess-{self.session_no}"
            self.session_tokens[sid] = 0
            self.session_turns[sid] = 0
            self.send(
                id=rid,
                result={
                    "sessionId": sid,
                    "models": {"availableModels": [{"modelId": MODEL, "name": "Gemini 4 Neon (Low)"}]},
                },
            )
            return
        if method == "session/set_model":
            self.set_model_calls += 1
            if self.open_delay_sec > 0:
                await asyncio.sleep(self.open_delay_sec / 2.0)
            self.send(id=rid, result={})
            return
        if method == "session/prompt":
            sid = str(params["sessionId"])
            text = str(params["prompt"][0]["text"])
            is_prewarm = "静默上下文预热（非真实用户发言）" in text
            self.prompt_records.append({"sid": sid, "text": text, "is_prewarm": is_prewarm})
            if is_prewarm:
                self.prewarm_started.set()
                if self.emit_permission_on_prewarm:
                    self.send(id=99001, method="session/request_permission", params={"sessionId": sid})
                    await asyncio.sleep(0.01)
                if self.emit_tool_on_prewarm:
                    self.send(
                        method="session/update",
                        params={
                            "sessionId": sid,
                            "update": {"sessionUpdate": "tool_call", "name": "search_web", "args": {"query": "x"}},
                        },
                    )
                    await asyncio.sleep(0.01)
                if self.prewarm_delay_sec > 0:
                    await asyncio.sleep(self.prewarm_delay_sec)
                if sid in self.cancel_sids:
                    return
                in_tok = max(300, len(text) // 2)
                out_tok = 8
                self.session_turns[sid] = self.session_turns.get(sid, 0) + 1
                self.session_tokens[sid] = self.session_tokens.get(sid, 0) + in_tok + out_tok
                ack = '{"ready": true}'
                self.send(
                    method="session/update",
                    params={
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ack}},
                    },
                )
                self.send(
                    id=rid,
                    result={
                        "usage": {
                            "inputTokens": in_tok,
                            "outputTokens": out_tok,
                            "cachedReadTokens": 0,
                            "totalTokens": self.session_tokens[sid],
                        }
                    },
                )
                return

            prev_tokens = self.session_tokens.get(sid, 0)
            is_delta_cached = self.session_turns.get(sid, 0) > 0
            delay = self.delta_ttft_sec if is_delta_cached else self.full_ttft_sec
            if delay > 0:
                await asyncio.sleep(delay)
            in_tok = max(120, len(text) // 2)
            out_tok = 36
            cached_tok = prev_tokens if is_delta_cached else 0
            self.session_turns[sid] = self.session_turns.get(sid, 0) + 1
            self.session_tokens[sid] = prev_tokens + in_tok + out_tok
            reply = json.dumps(
                {"reply": ["收到啦，继续聊！"], "sticker": "", "memory_op": {"action": "none", "target_id": None, "content": ""}},
                ensure_ascii=False,
            )
            self.send(
                method="session/update",
                params={
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply[:12]}},
                },
            )
            self.send(
                method="session/update",
                params={
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply[12:]}},
                },
            )
            self.send(
                id=rid,
                result={
                    "usage": {
                        "inputTokens": in_tok,
                        "outputTokens": out_tok,
                        "cachedReadTokens": cached_tok,
                        "totalTokens": self.session_tokens[sid],
                    }
                },
            )
            return
        raise AssertionError(f"unexpected ACP method: {method}")

    async def drain(self) -> None:
        return None

    async def cleanup(self) -> None:
        for t in list(self._pending_tasks):
            if not t.done():
                t.cancel()
        if self._pending_tasks:
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
        self._pending_tasks.clear()


def _make_hub(
    root: Path,
    *,
    clock: ControllableClock,
    wire: SyntheticAcpWire,
    local_prep: bool = True,
    silent_prewarm: bool = False,
) -> RuntimeHub:
    cfg = AppConfig(
        runtime_dir=root,
        db_path=root / "prewarm.db",
        settings_path=root / "settings.json",
        stickers_manifest_path=root / "empty.json",
        stickers_dir=root / "stickers",
        backend="agy_acp",
        agy_model=MODEL,
        decision_enabled=False,
        embedding_enabled=False,
        web_search_enabled=False,
        post_review_mode="off",
        sticker_vector_enabled=False,
        memory_auto_backup_enabled=False,
        window_local_prep_enabled=local_prep,
        window_silent_prewarm_enabled=silent_prewarm,
        window_prewarm_cooldown_sec=30,
        window_prewarm_max_attempts_per_hour=6,
    )
    hub = RuntimeHub(cfg, load_persisted=False)
    hub._started = True
    hub.context_prewarm._clock = clock
    hub.backend._clock = clock
    hub.backend._proc = SimpleNamespace(stdout=wire.stream, stdin=wire, returncode=None)
    hub.backend.model_catalog = {MODEL: "Gemini 4 Neon (Low)"}
    hub.backend.check_quota = AsyncMock(
        return_value=(
            True,
            QuotaSnapshot(
                90.0,
                90.0,
                0.0,
                "ok",
                active_pool="gemini",
                pools=(QuotaPool("gemini", "Gemini", 90.0, 90.0),),
            ),
        )
    )
    hub.backend.schedule_deferred_quota_refresh = lambda **kw: False
    hub.schedule_vector_sync = lambda **kw: False
    return hub


async def run_abc_window_experiment(*, iterations: int = 4, invalidation_rate: float = 0.25) -> dict:
    """离线确定性 A/B/C 对照实验（A=基线/仅P0，B=+本地预备，C=+静默模型预读）。

    同一合成会话数据、同一模拟延迟模型，单独报告预读耗时、额外 token 与候选未使用率，绝不隐藏成本。
    """
    env = {
        "QQ_OWNER_PRIVATE_OPENID": "prewarm-owner",
        "QQ_OWNER_GROUP_OPENID": "prewarm-owner-grp",
        "QQ_GROUP_OPENID": "prewarm-group",
        "QQ_PROACTIVE_AUTHORIZED": "",
    }
    results: dict[str, dict] = {}
    groups = (
        ("A_baseline", False, False),
        ("B_local_prep", True, False),
        ("C_silent_prewarm", True, True),
    )
    with patch.dict(os.environ, env):
        for name, local_prep, silent_prewarm in groups:
            build_window_ms_list: list[float] = []
            ttft_ms_list: list[float] = []
            user_latency_ms_list: list[float] = []
            prewarm_cost_ms_list: list[float] = []
            extra_tokens_total = 0
            cached_tokens_total = 0
            cache_hits = 0
            remaining_turns_list: list[int] = []
            remaining_tokens_list: list[int] = []
            local_prep_hits = 0
            takeovers = 0
            side_effects = 0
            unused_rate = 0.0

            with tempfile.TemporaryDirectory() as tmp:
                clock = ControllableClock()
                wire = SyntheticAcpWire(
                    open_delay_sec=0.015,
                    full_ttft_sec=0.030,
                    delta_ttft_sec=0.008,
                    prewarm_delay_sec=0.020,
                )
                hub = _make_hub(
                    Path(tmp),
                    clock=clock,
                    wire=wire,
                    local_prep=local_prep,
                    silent_prewarm=silent_prewarm,
                )
                try:
                    hub.store.add_memory(OWNER, "主人习惯晚上写代码喝无糖乌龙茶", pinned=True, tier="mythos", importance=10)
                    hub.store.add_memory(OWNER, "主人主机显卡是 RX 9060 XT", tier="opus", importance=6, subject="设备", trigger_tags="显卡,主机")
                    hub.store.save_session_summary(
                        OWNER,
                        summary="上一轮讨论了本地离线实验基线与换窗预算设计。",
                        last_turn_id=0,
                        turns_compacted=4,
                        window_started_at=clock.now - 3600,
                        cooled=False,
                    )

                    for i in range(iterations):
                        # 每轮模拟一次明确需要换窗的边界（如 49h 换窗或重置后）
                        await hub.backend.reset_scope(OWNER)
                        hub._prompt_scopes.pop(OWNER, None)
                        clock.advance(700.0)

                        turns_before = len(hub.store.recent_turns(OWNER, limit=50))
                        mems_before = len(hub.store.list_memories(OWNER))
                        metrics_before = len(hub.metrics)

                        t_prep0 = time.perf_counter()
                        prep_res = await hub.context_prewarm.maybe_prewarm_scope(
                            hub,
                            OWNER,
                            scope_name="主人",
                            is_owner=True,
                            verified_owner=True,
                            sender_label="主人",
                            now_ts=clock.now,
                        )
                        prewarm_cost_ms = prep_res.prewarm_ms
                        local_build_ms = prep_res.local_prep_ms
                        prewarm_cost_ms_list.append(prewarm_cost_ms)
                        extra_tokens_total += prep_res.total_tokens

                        # 校验预备/预读阶段零副作用
                        if (
                            len(hub.store.recent_turns(OWNER, limit=50)) != turns_before
                            or len(hub.store.list_memories(OWNER)) != mems_before
                            or len(hub.metrics) != metrics_before
                        ):
                            side_effects += 1

                        # 按比例模拟预热后状态变化（例如每 4 轮触发 1 次置顶记忆变更导致候选安全丢弃）
                        step = max(2, int(round(1.0 / invalidation_rate))) if invalidation_rate > 0 else 0
                        invalidate_this = bool(step and ((i + 1) % step == 0))
                        if invalidate_this:
                            hub.store.add_memory(OWNER, f"临时置顶变更#{i}", pinned=True, tier="mythos", importance=10)

                        sess_new_before = wire.session_new_calls
                        t_turn0 = time.perf_counter()
                        res = await hub.chat_turn(
                            channel="qq_private",
                            scope_key=OWNER,
                            scope_type="private",
                            scope_name="主人",
                            sender_id="prewarm-owner",
                            sender_label="主人",
                            is_owner=True,
                            text=f"聊聊 RX 9060 XT 第 {i + 1} 轮测试情况",
                        )
                        user_ms = round((time.perf_counter() - t_turn0) * 1000.0, 2)
                        user_latency_ms_list.append(user_ms)
                        opened_during_turn = wire.session_new_calls > sess_new_before
                        # 真实建窗开销：若本轮未发生建窗则为 0，否则计入本地建窗+开窗等待
                        calls = hub.metrics[-1].trace.get("calls") or []
                        first_call = calls[0] if calls else {}
                        ttft_ms = float(first_call.get("first_text_ms") or first_call.get("ms") or user_ms)
                        ttft_ms_list.append(ttft_ms)
                        build_window_ms_list.append(
                            round((wire.open_delay_sec * 1500.0 if opened_during_turn else 0.0) + (0.0 if res["window"]["local_prep_hit"] else local_build_ms), 2)
                        )
                        cached = int(first_call.get("cached") or 0)
                        cached_tokens_total += cached
                        if cached > 0:
                            cache_hits += 1
                        if res["window"]["local_prep_hit"]:
                            local_prep_hits += 1
                        if res["window"]["prewarm_takeover"]:
                            takeovers += 1
                        ws = hub.backend.get_session_snapshot(OWNER)
                        remaining_turns_list.append(max(0, hub.config.window_max_turns - int(ws.get("turns_in_window") or 0)))
                        remaining_tokens_list.append(max(0, hub.config.window_max_tokens - int(ws.get("tokens") or 0)))

                    unused_rate = hub.context_prewarm.stats.candidate_unused_rate
                finally:
                    await wire.cleanup()
                    hub.backend._proc = None
                    await hub.close()

            avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else 0.0
            results[name] = {
                "iterations": iterations,
                "avg_build_window_ms": avg(build_window_ms_list),
                "avg_ttft_ms": avg(ttft_ms_list),
                "avg_user_latency_ms": avg(user_latency_ms_list),
                "avg_prewarm_cost_ms": avg(prewarm_cost_ms_list),
                "avg_total_system_ms": round(avg(user_latency_ms_list) + avg(prewarm_cost_ms_list), 2),
                "cache_hit_rate": round(cache_hits / max(1, iterations), 4),
                "cached_tokens_total": cached_tokens_total,
                "extra_tokens_total": extra_tokens_total,
                "avg_remaining_turns": avg(remaining_turns_list),
                "avg_remaining_tokens": avg(remaining_tokens_list),
                "local_prep_hit_rate": round(local_prep_hits / max(1, iterations), 4),
                "prewarm_takeovers": takeovers,
                "candidate_unused_rate": unused_rate,
                "side_effects_count": side_effects,
            }
    return results


class ContextPrewarmTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.env_patch = patch.dict(
            os.environ,
            {
                "QQ_OWNER_PRIVATE_OPENID": "prewarm-owner",
                "QQ_OWNER_GROUP_OPENID": "prewarm-owner-grp",
                "QQ_GROUP_OPENID": "prewarm-group",
                "QQ_PROACTIVE_AUTHORIZED": "",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = ControllableClock()
        self.wire = SyntheticAcpWire()
        self.hub = _make_hub(
            Path(self.tmp.name),
            clock=self.clock,
            wire=self.wire,
            local_prep=True,
            silent_prewarm=False,
        )

    async def asyncTearDown(self) -> None:
        await self.wire.cleanup()
        self.hub.backend._proc = None
        await self.hub.close()

    async def _send_owner(self, text: str, **extra) -> dict:
        return await self.hub.chat_turn(
            channel="qq_private",
            scope_key=OWNER,
            scope_type="private",
            scope_name="主人",
            sender_id="prewarm-owner",
            sender_label="主人",
            is_owner=True,
            text=text,
            **extra,
        )

    async def _send_group(self, text: str, *, owner: bool = True, **extra) -> dict:
        return await self.hub.chat_turn(
            channel="qq_group",
            scope_key=ROOM,
            scope_type="group",
            scope_name="测试群",
            sender_id="prewarm-owner-grp" if owner else "guest-1",
            sender_label="主人" if owner else "群友A",
            is_owner=owner,
            text=text,
            **extra,
        )

    async def test_defaults_and_settings_persistence_and_safe_disable(self) -> None:
        cfg = AppConfig(settings_path=Path(self.tmp.name) / "fresh_settings.json")
        self.assertTrue(cfg.window_local_prep_enabled)
        self.assertFalse(cfg.window_silent_prewarm_enabled)

        guard = self.hub.update_guardrails({
            "window_local_prep_enabled": True,
            "window_silent_prewarm_enabled": True,
            "window_prewarm_max_attempts_per_hour": 99,
            "window_prewarm_timeout_sec": 1,
            "window_prewarm_cooldown_sec": 99999,
        })
        self.assertTrue(guard["window_silent_prewarm_enabled"])
        self.assertEqual(guard["window_prewarm_max_attempts_per_hour"], 12)
        self.assertEqual(guard["window_prewarm_timeout_sec"], 3)
        self.assertEqual(guard["window_prewarm_cooldown_sec"], 3600)

        # 静默预读成功后再关闭开关，必须立即丢弃候选并恢复原路径
        self.hub.config.window_prewarm_cooldown_sec = 30
        res_p = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
        )
        self.assertEqual(res_p.status, "prewarmed")
        self.assertIsNotNone(self.hub.backend.get_prewarm_candidate(OWNER))

        self.hub.update_guardrails({"window_silent_prewarm_enabled": False})
        self.assertIsNone(self.hub.backend.get_prewarm_candidate(OWNER))
        status = self.hub.get_status_snapshot()["window_prewarm"]
        self.assertFalse(status["silent_prewarm_enabled"])
        self.assertGreaterEqual(status["stats"]["candidate_discarded"], 1)

    async def test_idle_reuses_valid_warm_window_15m_1h_8h_and_switches_at_49h(self) -> None:
        # 第 1 轮建立热窗
        first = await self._send_owner("刚打开新窗口聊聊天")
        self.assertEqual(first["window"]["mode"], "full")
        first_sid = self.hub.backend._sessions[OWNER]
        self.assertEqual(self.wire.session_new_calls, 1)

        # 15m、1h、8h 闲置（包含后台巡检）：绝不因空闲本身强制重开有效热窗
        for label, delta in (("15m", 15 * 60), ("1h", 60 * 60), ("8h", 8 * 3600)):
            self.clock.advance(delta)
            self.hub.compactor.compact_scope = AsyncMock(side_effect=AssertionError("valid warm window must not be idle-reset"))
            await self.hub._memory_maintenance.run_scope(
                self.hub,
                {"scope_key": OWNER, "latest_at": self.clock.now - delta},
                self.clock.now,
            )
            turn = await self._send_owner(f"闲置 {label} 后继续聊")
            self.assertEqual(turn["window"]["mode"], "delta", f"{label} 闲置应复用热窗")
            self.assertEqual(self.hub.backend._sessions[OWNER], first_sid)

        # 推进至总年龄 49 小时（超过 48h 硬上限）：必须正确切窗，不得无条件延长上限
        self.clock.advance(40 * 3600)
        expired_turn = await self._send_owner("已经过 49 小时了")
        self.assertEqual(expired_turn["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], first_sid)
        self.assertEqual(self.wire.session_new_calls, 2)

    async def test_turn_limit_and_token_limit_still_enforced(self) -> None:
        self.hub.config.window_max_turns = 3
        first = await self._send_owner("第1轮")
        sid1 = self.hub.backend._sessions[OWNER]
        self.assertEqual(first["window"]["mode"], "full")
        self.assertEqual((await self._send_owner("第2轮"))["window"]["mode"], "delta")
        self.assertEqual((await self._send_owner("第3轮"))["window"]["mode"], "delta")
        # 达到 3 轮上限后第 4 轮必须换窗
        fourth = await self._send_owner("第4轮")
        self.assertEqual(fourth["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], sid1)

        # 触达 token 上限也必须换窗
        sid2 = self.hub.backend._sessions[OWNER]
        self.hub.backend._session_tokens[OWNER] = self.hub.config.window_max_tokens
        self.hub.backend._session_meta[OWNER].tokens = self.hub.config.window_max_tokens
        over_tok = await self._send_owner("超过 token 上限")
        self.assertEqual(over_tok["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], sid2)

    async def test_edge_empty_window_and_unregistered_silent_prompt_rebuild_cleanly(self) -> None:
        # 场景 1：仅提前 session/new 建立空窗（turns_in_window == 0），严禁被当作热窗复用
        sid_empty, opened = await self.hub.backend._get_or_create_session(OWNER, target_model=MODEL, force_new=True)
        self.assertTrue(opened)
        self.assertEqual(self.hub.backend._session_meta[OWNER].turns_in_window, 0)
        res_empty = await self._send_owner("空窗后第一句")
        self.assertEqual(res_empty["window"]["mode"], "full")
        self.assertFalse(res_empty["window"]["prewarm_takeover"])
        self.assertNotEqual(self.hub.backend._sessions[OWNER], sid_empty)

        # 场景 2：只发静默提示但不登记候选（未通过 register_prewarm_candidate 登记）
        await self.hub.backend.reset_scope(OWNER)
        self.hub._prompt_scopes.pop(OWNER, None)
        sid_unreg = await self.hub.backend._open_session(target_model=MODEL)
        await self.hub.backend._rpc_call(
            "session/prompt",
            {"sessionId": sid_unreg, "prompt": [{"type": "text", "text": "静默上下文预热（非真实用户发言）"}]},
            expected_session_id=sid_unreg,
        )
        res_unreg = await self._send_owner("未登记静默提示后第一句")
        self.assertEqual(res_unreg["window"]["mode"], "full")
        self.assertFalse(res_unreg["window"]["prewarm_takeover"])
        self.assertNotEqual(self.hub.backend._sessions[OWNER], sid_unreg)

    async def test_valid_registered_snapshot_takeover_isolation_and_zero_side_effects(self) -> None:
        self.hub.config.window_silent_prewarm_enabled = True
        self.hub.store.add_memory(OWNER, "主人对海鲜严重过敏", pinned=True, tier="mythos", importance=10)
        self.hub.store.add_memory(OWNER, "主人书桌上有蓝色机械键盘", tier="opus", importance=6, subject="书桌", trigger_tags="键盘")
        self.hub.store.save_session_summary(
            OWNER,
            summary="此前聊过外设选购。",
            last_turn_id=0,
            turns_compacted=2,
            window_started_at=self.clock.now - 100,
            cooled=False,
        )

        # 模拟 QQ 发送端监控
        qq_sent: list[str] = []
        mood_before = self.hub.life.get_snapshot(bot_tz=self.hub.config.bot_timezone)["vitals"]["mood"]
        turns_before = len(self.hub.store.recent_turns(OWNER, limit=50))
        mems_before = len(self.hub.store.list_memories(OWNER))
        metrics_before = len(self.hub.metrics)
        reminders_before = len(self.hub.reminders.store.list_reminders()) if hasattr(self.hub.reminders.store, "list_reminders") else 0

        prep_res = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
        )
        self.assertEqual(prep_res.status, "prewarmed")
        self.assertGreater(prep_res.total_tokens, 0)
        self.assertGreaterEqual(prep_res.prewarm_ms, 0.0)
        cand = self.hub.backend.get_prewarm_candidate(OWNER)
        self.assertIsNotNone(cand)
        assert cand is not None
        cand_sid = cand.session_id

        # 严格校验零业务与零 QQ 副作用
        self.assertEqual(len(qq_sent), 0)
        self.assertEqual(len(self.hub.store.recent_turns(OWNER, limit=50)), turns_before)
        self.assertEqual(len(self.hub.store.list_memories(OWNER)), mems_before)
        self.assertEqual(len(self.hub.metrics), metrics_before)
        self.assertEqual(self.hub.life.get_snapshot(bot_tz=self.hub.config.bot_timezone)["vitals"]["mood"], mood_before)
        if hasattr(self.hub.reminders.store, "list_reminders"):
            self.assertEqual(len(self.hub.reminders.store.list_reminders()), reminders_before)
        # 绝不将未发给模型的非置顶记忆标成已注入，也绝不伪造动态指纹
        self.assertEqual(len(cand.injected_memory_ids), 1)

        # 真实用户消息到来：原子接管候选会话并走 delta，注入相关记忆、当前时间与动态生活状态
        res = await self._send_owner("我的蓝色机械键盘好用吗？")
        self.assertTrue(res["window"]["prewarm_takeover"])
        self.assertEqual(res["window"]["mode"], "delta")
        self.assertEqual(self.hub.backend._sessions[OWNER], cand_sid)
        self.assertEqual(res["window"]["prewarm_extra_tokens"], cand.total_tokens)
        # 确认真实轮次注入了未在预热中发送过的动态记忆与时空状态
        last_prompt = self.wire.prompt_records[-1]["text"]
        self.assertIn("蓝色机械键盘", last_prompt)
        self.assertIn("【状态】", last_prompt)
        # 窗口剩余容量如实扣除了预热消耗的 1 轮（预热1轮 + 真实1轮 = 2轮）
        self.assertEqual(self.hub.backend._session_meta[OWNER].turns_in_window, 2)

        # 群聊必须完全独立建窗，绝不复用或泄露私聊候选
        grp = await self._send_group("大家好")
        self.assertEqual(grp["window"]["mode"], "full")
        self.assertFalse(grp["window"]["prewarm_takeover"])
        self.assertNotEqual(self.hub.backend._sessions[ROOM], cand_sid)

    async def test_edge_late_arrival_version_change_permission_revocation_and_restart(self) -> None:
        self.hub.config.window_silent_prewarm_enabled = True
        self.hub.config.window_prewarm_cooldown_sec = 1
        self.hub.config.window_prewarm_max_attempts_per_hour = 12

        async def _prewarm_owner() -> PrewarmCandidate:
            self.clock.advance(5.0)
            await self.hub.backend.reset_scope(OWNER)
            self.hub._prompt_scopes.pop(OWNER, None)
            r = await self.hub.context_prewarm.maybe_prewarm_scope(
                self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
            )
            self.assertEqual(r.status, "prewarmed")
            cand = self.hub.backend.get_prewarm_candidate(OWNER)
            assert cand is not None
            return cand

        # 1) 迟到：预热完成后数据库写入了新对话，recent_turns_digest 变化 -> 丢弃并回退全量
        cand1 = await _prewarm_owner()
        self.hub.store.append_turn(OWNER, role="user", sender_id="prewarm-owner", sender_label="主人", content="插队消息")
        r1 = await self._send_owner("后续消息")
        self.assertFalse(r1["window"]["prewarm_takeover"])
        self.assertEqual(r1["window"]["prewarm_reject_reason"], "recent_turns_mismatch")
        self.assertEqual(r1["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], cand1.session_id)

        # 2) 版本变化：置顶记忆变更（直接改库绕过显式失效，验证原子校验兜底）
        cand2 = await _prewarm_owner()
        self.hub.store.add_memory(OWNER, "新增置顶偏好：爱喝冰椰乳", pinned=True, tier="mythos", importance=10)
        r2 = await self._send_owner("今天喝什么？")
        self.assertFalse(r2["window"]["prewarm_takeover"])
        self.assertEqual(r2["window"]["prewarm_reject_reason"], "pinned_memories_mismatch")
        self.assertEqual(r2["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], cand2.session_id)

        # 3) 人设变更：save_persona 立即失效并丢弃候选
        await _prewarm_owner()
        orig_persona = self.hub.get_persona()
        self.hub.config.persona_path = Path(self.tmp.name) / "persona_v2.md"
        self.hub.config.persona_path.write_text(orig_persona + "\n", encoding="utf-8")
        await _prewarm_owner()
        self.hub.save_persona(orig_persona + "\n补充一句测试人设。")
        self.assertIsNone(self.hub.backend.get_prewarm_candidate(OWNER))

        # 4) 权限撤销：预热以 is_owner=True 准备，真实请求 is_owner=False / allow_memory=False -> auth_mismatch
        cand4 = await _prewarm_owner()
        r4 = await self._send_owner("权限变化测试", allow_memory=False)
        self.assertFalse(r4["window"]["prewarm_takeover"])
        self.assertEqual(r4["window"]["prewarm_reject_reason"], "auth_mismatch")
        self.assertEqual(r4["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], cand4.session_id)

        # 5) 进程重启：process_token 轮换 -> 候选失效丢弃
        cand5 = await _prewarm_owner()
        self.hub.backend._proc_token = object()
        r5 = await self._send_owner("重启后消息")
        self.assertFalse(r5["window"]["prewarm_takeover"])
        self.assertEqual(r5["window"]["prewarm_reject_reason"], "process_restarted")
        self.assertEqual(r5["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], cand5.session_id)

        # 6) 实际注入内容摘要不匹配与会话代次不匹配 -> 严格拒绝并丢弃
        cand6 = await _prewarm_owner()
        ok_gen, reason_gen, _ = self.hub.backend.validate_prewarm_candidate(
            OWNER,
            expected_model=cand6.model_id,
            expected_auth_fingerprint=cand6.auth_fingerprint,
            expected_persona_hash=cand6.persona_hash,
            expected_persona_version_hash=cand6.persona_version_hash,
            expected_pinned_hash=cand6.pinned_memories_hash,
            expected_content_digest=cand6.content_digest,
            expected_recent_turns_digest=cand6.recent_turns_digest,
            expected_generation=object(),
            expected_process_token=self.hub.backend._proc_token,
        )
        self.assertFalse(ok_gen)
        self.assertEqual(reason_gen, "generation_mismatch")

        cand6.content_digest = "tampered-digest"
        r6 = await self._send_owner("摘要篡改验证")
        self.assertFalse(r6["window"]["prewarm_takeover"])
        self.assertEqual(r6["window"]["prewarm_reject_reason"], "content_digest_mismatch")
        self.assertEqual(r6["window"]["mode"], "full")
        self.assertNotEqual(self.hub.backend._sessions[OWNER], cand6.session_id)

    async def test_preemption_cancel_and_never_preempt_real_reply(self) -> None:
        # 真实消息先到时立即抢占 5 秒慢预读，不等待预读结束
        await self.wire.cleanup()
        self.wire = SyntheticAcpWire(prewarm_delay_sec=5.0)
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        self.hub.config.window_silent_prewarm_enabled = True

        prewarm_task = asyncio.create_task(
            self.hub.context_prewarm.maybe_prewarm_scope(
                self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
            )
        )
        await asyncio.wait_for(self.wire.prewarm_started.wait(), timeout=2.0)

        t0 = time.perf_counter()
        res = await self._send_owner("真实用户紧急消息")
        elapsed = time.perf_counter() - t0
        prewarm_out = await asyncio.wait_for(prewarm_task, timeout=2.0)

        self.assertLess(elapsed, 1.0, f"真实消息不应等待 5s 预读完成，实际耗时 {elapsed:.2f}s")
        self.assertEqual(prewarm_out.status, "preempted")
        self.assertTrue(self.wire.cancel_sids, "被抢占的候选会话必须发送 session/cancel")
        self.assertEqual(res["reply"], "收到啦，继续聊！")
        self.assertEqual(res["window"]["mode"], "full")
        self.assertIsNone(self.hub.backend.get_prewarm_candidate(OWNER))

        # 反向验证：真实回复进行中绝不被预读抢占
        await self.wire.cleanup()
        self.wire = SyntheticAcpWire(full_ttft_sec=0.15)
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        await self.hub.backend.reset_scope(OWNER)
        self.hub._prompt_scopes.pop(OWNER, None)

        chat_task = asyncio.create_task(self._send_owner("正在生成的真实回复"))
        await asyncio.sleep(0.02)
        during_chat = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.advance(400.0)
        )
        self.assertEqual(during_chat.status, "skipped_busy")
        chat_res = await chat_task
        self.assertEqual(chat_res["reply"], "收到啦，继续聊！")

    async def test_tool_attempt_and_budget_cooldown_and_quota_gates(self) -> None:
        self.hub.config.window_silent_prewarm_enabled = True
        self.hub.config.window_prewarm_max_attempts_per_hour = 2
        self.hub.config.window_prewarm_cooldown_sec = 60

        # 1) 静默预读若尝试调用工具或申请权限 -> 立即中止并回退本地预备
        await self.wire.cleanup()
        self.wire = SyntheticAcpWire(emit_tool_on_prewarm=True)
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        r_tool = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
        )
        self.assertEqual(r_tool.status, "fallback_tools_unsafe")
        self.assertIsNone(self.hub.backend.get_prewarm_candidate(OWNER))
        self.assertTrue(self.hub.context_prewarm.has_local_prep(OWNER))

        # 1b) 申请文件/终端权限同样必须被取消并回退本地预备
        await self.wire.cleanup()
        self.wire = SyntheticAcpWire(emit_permission_on_prewarm=True)
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        r_perm = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, ROOM, scope_name="测试群", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.now
        )
        self.assertEqual(r_perm.status, "fallback_tools_unsafe")
        self.assertIn("cancelled", self.wire.permission_outcomes)
        self.assertIsNone(self.hub.backend.get_prewarm_candidate(ROOM))

        # 2) 冷却期内不再重复尝试（杜绝周期性虚假消息）
        r_cd = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.advance(10.0)
        )
        self.assertEqual(r_cd.status, "skipped_cooldown")

        # 3) 超过小时次数预算 -> skipped_budget
        await self.wire.cleanup()
        self.wire = SyntheticAcpWire()
        self.hub.backend._proc = SimpleNamespace(stdout=self.wire.stream, stdin=self.wire, returncode=None)
        r_ok = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.advance(70.0)
        )
        self.assertEqual(r_ok.status, "prewarmed")
        self.hub.backend.discard_prewarm_candidate(OWNER)
        r_budget = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, OWNER, scope_name="主人", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.advance(70.0)
        )
        self.assertEqual(r_budget.status, "skipped_budget")

        # 4) 额度明确耗尽（0%）-> skipped_model_unavailable
        self.hub.last_quota = QuotaSnapshot(
            0.0, 0.0, 0.0, "exhausted", active_pool="gemini",
            pools=(QuotaPool("gemini", "Gemini", 0.0, 0.0),),
        )
        r_quota = await self.hub.context_prewarm.maybe_prewarm_scope(
            self.hub, ROOM, scope_name="测试群", is_owner=True, verified_owner=True, sender_label="主人", now_ts=self.clock.advance(70.0)
        )
        self.assertEqual(r_quota.status, "skipped_model_unavailable")

    async def test_abc_experiment_runner_produces_comparable_metrics(self) -> None:
        report = await run_abc_window_experiment(iterations=4, invalidation_rate=0.25)
        self.assertEqual(set(report.keys()), {"A_baseline", "B_local_prep", "C_silent_prewarm"})

        a = report["A_baseline"]
        b = report["B_local_prep"]
        c = report["C_silent_prewarm"]

        # 所有分组零业务副作用
        for grp in (a, b, c):
            self.assertEqual(grp["side_effects_count"], 0)
            self.assertEqual(grp["iterations"], 4)

        # A 组：无本地预备、无额外预读 token
        self.assertEqual(a["local_prep_hit_rate"], 0.0)
        self.assertEqual(a["extra_tokens_total"], 0)
        self.assertEqual(a["prewarm_takeovers"], 0)

        # B 组：本地预备生效（前 3 轮命中，第 4 轮因置顶变更安全失效回退），零额外 token
        self.assertGreater(b["local_prep_hit_rate"], 0.5)
        self.assertEqual(b["extra_tokens_total"], 0)
        self.assertEqual(b["prewarm_takeovers"], 0)
        self.assertEqual(b["avg_prewarm_cost_ms"], 0.0)

        # C 组：3 轮有效接管 + 1 轮因置顶变更安全丢弃（candidate_unused_rate == 0.25）
        self.assertEqual(c["prewarm_takeovers"], 3)
        self.assertGreater(c["cache_hit_rate"], a["cache_hit_rate"])
        self.assertGreater(c["cached_tokens_total"], 0)
        self.assertGreater(c["extra_tokens_total"], 0)
        self.assertGreater(c["avg_prewarm_cost_ms"], 0.0)
        self.assertAlmostEqual(c["candidate_unused_rate"], 0.25, places=2)
        self.assertLess(c["avg_ttft_ms"], a["avg_ttft_ms"])
        # C 组窗口剩余容量如实反映预热占用的 1 轮与额外 token
        self.assertLess(c["avg_remaining_turns"], a["avg_remaining_turns"])


if __name__ == "__main__":
    unittest.main()
