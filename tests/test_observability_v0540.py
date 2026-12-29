"""Step 1 观测性单测：验证单调时钟阶段埋点、换窗原因枚举、有界统计与零 PII/密钥泄露。"""
from __future__ import annotations

import asyncio
import datetime
import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import botpy

from dafeiyu_lite.backends.agy_acp import AgyAcpBackend
from dafeiyu_lite.backends.window import (
    SessionMeta,
    WindowBackend,
    WindowSwitchReason,
    normalize_switch_reason,
)
from dafeiyu_lite.bot import DafeiyuLiteClient
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.dynamic_router import same_model_family
from dafeiyu_lite.guardrails import QuotaPool, QuotaSnapshot
from dafeiyu_lite.inference_metrics import (
    ALL_OBSERVABILITY_STAGES,
    BoundedObservabilityStats,
    capture_calls,
    finalize_trace_stages,
    first_text,
    measure_call,
    measure_stage,
    record_stage_ms,
)
from dafeiyu_lite.qq_delivery import Receipt
from dafeiyu_lite.qq_health import QQHealth
from dafeiyu_lite.runtime_hub import RuntimeHub


class _DummyWindowBackend(WindowBackend):
    backend_name = "dummy"

    def __init__(self) -> None:
        self._session_meta: dict[str, SessionMeta] = {}

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def check_quota(self, *, force: bool = False):
        return True, QuotaSnapshot(90.0, 90.0, time.monotonic())

    async def reset_scope(self, scope_key: str) -> None:
        self._session_meta.pop(scope_key, None)

    async def generate(self, req):
        raise NotImplementedError


class WindowSwitchReasonTests(unittest.TestCase):
    def test_enum_contains_all_required_reasons(self) -> None:
        expected = {
            "first_create",
            "process_restart",
            "age_limit",
            "turn_limit",
            "token_limit",
            "model_incompatible",
            "persona_or_auth_change",
            "memory_invalidated",
            "maintenance_compaction",
            "error_recovery",
            "manual_reset",
            "unknown",
        }
        self.assertEqual({r.value for r in WindowSwitchReason}, expected)
        self.assertEqual(normalize_switch_reason("AGE_LIMIT"), WindowSwitchReason.AGE_LIMIT)
        self.assertEqual(normalize_switch_reason("user_secret_text"), WindowSwitchReason.UNKNOWN)
        self.assertEqual(normalize_switch_reason(None), WindowSwitchReason.UNKNOWN)

    def test_diagnose_all_switch_reasons_and_reusable_none(self) -> None:
        backend = _DummyWindowBackend()
        scope = "private:u1"
        t0 = 1_700_000_000.0

        # 1. first_create
        self.assertEqual(
            backend.diagnose_switch_reason(scope, proc_alive=True, now_ts=t0),
            WindowSwitchReason.FIRST_CREATE,
        )

        # Install warm session
        meta = SessionMeta(
            session_id="s1",
            model_id="gemini-4-neon-low",
            tokens=1000,
            turns_in_window=3,
            created_at=t0,
            last_used_at=t0,
            persona_hash="hash_v1",
        )
        backend._session_meta[scope] = meta
        backend.record_switch_reason(scope, WindowSwitchReason.FIRST_CREATE)

        # Reusable -> None (including same-family effort switch)
        self.assertIsNone(
            backend.diagnose_switch_reason(
                scope,
                proc_alive=True,
                target_model="gemini-4-neon-medium",
                persona_hash="hash_v1",
                max_age_sec=48 * 3600,
                max_tokens=30000,
                max_turns=25,
                memory_valid=True,
                prompt_scope_matched=True,
                now_ts=t0 + 3600,
                same_family_fn=same_model_family,
            )
        )

        # 2. process_restart
        self.assertEqual(
            backend.diagnose_switch_reason(scope, proc_alive=False, now_ts=t0 + 10),
            WindowSwitchReason.PROCESS_RESTART,
        )

        # 3. age_limit
        self.assertEqual(
            backend.diagnose_switch_reason(
                scope,
                proc_alive=True,
                target_model="gemini-4-neon-low",
                persona_hash="hash_v1",
                max_age_sec=48 * 3600,
                max_tokens=30000,
                max_turns=25,
                now_ts=t0 + 49 * 3600,
            ),
            WindowSwitchReason.AGE_LIMIT,
        )

        # 4. turn_limit (and image grace +2 turns)
        meta.turns_in_window = 25
        self.assertEqual(
            backend.diagnose_switch_reason(scope, max_turns=25, now_ts=t0 + 500),
            WindowSwitchReason.TURN_LIMIT,
        )
        meta.last_image_at = t0 + 450
        self.assertIsNone(backend.diagnose_switch_reason(scope, max_turns=25, now_ts=t0 + 500))
        meta.turns_in_window = 27
        self.assertEqual(
            backend.diagnose_switch_reason(scope, max_turns=25, now_ts=t0 + 500),
            WindowSwitchReason.TURN_LIMIT,
        )
        meta.turns_in_window = 3
        meta.last_image_at = 0.0

        # 5. token_limit
        meta.tokens = 30000
        self.assertEqual(
            backend.diagnose_switch_reason(scope, max_tokens=30000, now_ts=t0 + 10),
            WindowSwitchReason.TOKEN_LIMIT,
        )
        meta.tokens = 1000

        # 6. model_incompatible
        self.assertEqual(
            backend.diagnose_switch_reason(
                scope,
                target_model="claude-sonnet-4-6-low",
                persona_hash="hash_v1",
                same_family_fn=same_model_family,
                now_ts=t0 + 10,
            ),
            WindowSwitchReason.MODEL_INCOMPATIBLE,
        )

        # 7. persona_or_auth_change
        self.assertEqual(
            backend.diagnose_switch_reason(scope, persona_hash="hash_v2", now_ts=t0 + 10),
            WindowSwitchReason.PERSONA_OR_AUTH_CHANGE,
        )
        self.assertEqual(
            backend.diagnose_switch_reason(scope, prompt_scope_matched=False, now_ts=t0 + 10),
            WindowSwitchReason.PERSONA_OR_AUTH_CHANGE,
        )

        # 8. memory_invalidated
        self.assertEqual(
            backend.diagnose_switch_reason(scope, memory_valid=False, now_ts=t0 + 10),
            WindowSwitchReason.MEMORY_INVALIDATED,
        )

        # 9. maintenance_compaction (early rotation or explicit note)
        self.assertEqual(
            backend.diagnose_switch_reason(scope, early_rotation=True, now_ts=t0 + 10),
            WindowSwitchReason.MAINTENANCE_COMPACTION,
        )
        backend.note_switch_reason(scope, WindowSwitchReason.MAINTENANCE_COMPACTION)
        self.assertEqual(
            backend.diagnose_switch_reason(scope, now_ts=t0 + 10),
            WindowSwitchReason.MAINTENANCE_COMPACTION,
        )

        # 10. error_recovery
        backend.note_switch_reason(scope, WindowSwitchReason.ERROR_RECOVERY)
        self.assertEqual(
            backend.diagnose_switch_reason(scope, now_ts=t0 + 10),
            WindowSwitchReason.ERROR_RECOVERY,
        )

        # 11. manual_reset (preserved even if note_process_restart runs during close)
        backend.note_switch_reason(scope, WindowSwitchReason.MANUAL_RESET)
        backend.note_process_restart([scope])
        self.assertEqual(
            backend.diagnose_switch_reason(scope, proc_alive=False, now_ts=t0 + 10),
            WindowSwitchReason.MANUAL_RESET,
        )

        # 12. unknown (scope previously seen, meta vanished without pending reason)
        backend.record_switch_reason(scope, WindowSwitchReason.MANUAL_RESET)
        backend._session_meta.pop(scope, None)
        self.assertEqual(
            backend.diagnose_switch_reason(scope, proc_alive=True, now_ts=t0 + 10),
            WindowSwitchReason.UNKNOWN,
        )


class MonotonicStagesAndBoundedStatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_monotonic_stages_separate_model_vs_local_and_ignore_wall_jump(self) -> None:
        trace: dict = {}
        # Simulate monotonic clock advancing cleanly while wall clock jumps backwards by 3600s
        mono_ticks = iter([100.0, 100.02, 100.02, 100.07, 100.07, 100.10, 100.10, 100.18])
        with patch("time.time", side_effect=[2000000.0, 1996400.0, 1990000.0]):
            async with capture_calls(trace):
                record_stage_ms("receive", 1.5)
                record_stage_ms("batch_wait", 12.0)
                record_stage_ms("chat_lock", 45.0)
                with patch("time.perf_counter", side_effect=mono_ticks):
                    with measure_stage("quota_wait"):
                        pass  # 20ms
                    with measure_stage("sqlite_read"):
                        pass  # 50ms
                    with measure_stage("session_new"):
                        pass  # 30ms
                    with measure_stage("review"):
                        pass  # 80ms
                # Simulate model calls: 2 embedding attempts (1 retry), 1 draft with first_text, 1 postflight (55ms inside 80ms review)
                with measure_call("query") as q1:
                    q1["status"] = 503
                with measure_call("query") as q2:
                    q2["status"] = 200
                with measure_call("draft", mode="full", chars=1200, opened=True):
                    first_text("你好")
                with measure_call("postflight") as pf:
                    pf["status"] = 200
                # Override exact deterministic call durations for exact arithmetic verification
                trace["calls"][0]["ms"] = 100.0
                trace["calls"][1]["ms"] = 40.0
                trace["calls"][2]["ms"] = 200.0
                trace["calls"][2]["first_text_ms"] = 60.0
                trace["calls"][3]["ms"] = 55.0
                record_stage_ms("fts_search", 15.0)
                record_stage_ms("episode_recall", 10.0)
                record_stage_ms("session_set_model", 18.0)
                record_stage_ms("send_confirm", 22.0)
                # Invalid / non-allowlisted / NaN inputs must be ignored
                record_stage_ms("arbitrary_user_text_pii", 99.0)
                record_stage_ms("sqlite_read", -5.0)
                record_stage_ms("sqlite_read", math.nan)
                record_stage_ms("sqlite_read", True)  # type: ignore[arg-type]

                # Background task inheriting ContextVar must NOT mutate parent trace
                async def _bg_worker() -> None:
                    record_stage_ms("sqlite_read", 9999.0)

                bg = asyncio.create_task(_bg_worker())
                await bg

                summary = finalize_trace_stages(trace)

        self.assertNotIn("arbitrary_user_text_pii", summary["stages_ms"])
        self.assertEqual(summary["stages_ms"]["quota_wait"], 20.0)
        self.assertEqual(summary["stages_ms"]["sqlite_read"], 50.0)
        self.assertEqual(summary["stages_ms"]["session_new"], 30.0)
        self.assertEqual(summary["stages_ms"]["session_set_model"], 18.0)
        self.assertEqual(summary["stages_ms"]["generate"], 200.0)
        self.assertEqual(summary["stages_ms"]["first_text"], 60.0)
        self.assertEqual(summary["stages_ms"]["vector_call"], 140.0)
        self.assertEqual(trace["vector_retries"], 1)
        self.assertEqual(summary["stages_ms"]["postflight"], 55.0)
        # model_request_ms = session_new(30) + session_set_model(18) + generate(200) + vector_call(140) + postflight(55) = 443.0
        self.assertAlmostEqual(summary["model_request_ms"], 443.0, places=2)
        # local_scheduling_ms = receive(1.5) + batch_wait(12) + chat_lock(45) + quota_wait(20)
        #   + sqlite_read(50) + fts_search(15) + episode_recall(10) + send_confirm(22) + (review 80 - postflight 55 = 25) = 200.5
        self.assertAlmostEqual(summary["local_scheduling_ms"], 200.5, places=2)

    def test_bounded_observability_stats_caps_memory_and_strips_pii(self) -> None:
        stats = BoundedObservabilityStats(max_samples=20)
        for i in range(150):
            stats.record_turn(
                {
                    "stages_ms": {
                        "sqlite_read": float(i + 1),
                        "generate": float((i + 1) * 2),
                        "secret_prompt_text": 123.0,
                    },
                    "model_request_ms": float((i + 1) * 2),
                    "local_scheduling_ms": float(i + 1),
                    "first_text_ms": float(i + 0.5),
                    "user_openid": "OPENID_SHOULD_NEVER_BE_STORED",
                    "raw_reply": "SECRET_MODEL_REPLY_TEXT",
                },
                switch_reason="age_limit" if i % 2 == 0 else "injected_secret_reason",
                ok=(i % 10 != 0),
            )
        snap = stats.snapshot()
        self.assertEqual(snap["window_cap"], 20)
        self.assertEqual(snap["turns_total"], 150)
        self.assertEqual(snap["turns_failed"], 15)
        self.assertEqual(snap["turns_ok"], 135)
        # Ring buffers bounded strictly at 20 samples
        self.assertEqual(snap["stages"]["sqlite_read"]["count"], 20)
        self.assertEqual(snap["model_request"]["count"], 20)
        self.assertEqual(snap["local_scheduling"]["count"], 20)
        self.assertEqual(snap["first_text"]["count"], 20)
        # Unknown/arbitrary switch reasons coerced to "unknown"
        self.assertEqual(set(snap["switch_reasons"].keys()), {"age_limit", "unknown"})
        self.assertEqual(snap["switch_reasons"]["age_limit"], 75)
        self.assertEqual(snap["switch_reasons"]["unknown"], 75)
        serialized = json.dumps(snap, ensure_ascii=False)
        for forbidden in ("OPENID_SHOULD_NEVER_BE_STORED", "SECRET_MODEL_REPLY_TEXT", "injected_secret_reason", "secret_prompt_text"):
            self.assertNotIn(forbidden, serialized)

    def test_qq_health_snapshot_includes_bounded_observability(self) -> None:
        health = QQHealth(max_observability_samples=25)
        health.record_stage("receive", 2.5)
        health.record_turn(
            {"stages_ms": {"chat_lock": 10.0, "generate": 50.0}, "model_request_ms": 50.0, "local_scheduling_ms": 10.0},
            switch_reason=WindowSwitchReason.FIRST_CREATE,
            ok=True,
        )
        snap = health.snapshot()
        self.assertIn("lag_ms", snap)
        self.assertIn("p95_lag_ms", snap)
        self.assertIn("uptime_sec", snap)
        self.assertEqual(snap["observability"]["turns_total"], 1)
        self.assertEqual(snap["observability"]["switch_reasons"], {"first_create": 1})
        self.assertEqual(snap["observability"]["stages"]["receive"]["count"], 1)


class EndToEndObservabilityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_e2e_turn_stages_switch_reasons_and_zero_pii_leakage(self) -> None:
        secret_openid = "SECRET_OWNER_OPENID_987654"
        secret_user_text = "我的秘密银行卡口令是XYZZY_998877"
        secret_reply = "收到你的机密口令REPLY_SECRET_112233"
        scope = f"private:{secret_openid}"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                backend="agy_acp",
                agy_bin="mock-agy",
                agy_model="gemini-4-neon-low",
                runtime_dir=root,
                db_path=root / "obs.sqlite3",
                settings_path=root / "settings.json",
                stickers_manifest_path=root / "empty.json",
                stickers_dir=root / "stickers",
                extensions_local_dir=root / "ext",
                plugins_dir=root / "plugins",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "persona_backups",
                owner_profile_path=root / "owner_profile.json",
                cognition_secrets_path=root / "cognition_secrets.json",
                life_state_path=root / "life_state.json",
                memory_backup_dir=root / "memory_backups",
                integrations_config_path=root / "integrations.json",
                integrations_secrets_path=root / "integrations_secrets.json",
                api_secrets_path=root / "api_secrets.json",
                turn_media_dir=root / "turn_media",
                agy_sandbox_dir=root / "sandbox",
                incremental_window_enabled=True,
                decision_enabled=False,
                embedding_enabled=False,
                post_review_mode="off",
                web_search_enabled=False,
                dynamic_routing_mode="fixed",
                strict_tos_mode=False,
                qq_private_merge_ms=0,
            )
            cfg.persona_path.write_text("# 测试人设\n简洁测试。\n", encoding="utf-8")
            hub = RuntimeHub(cfg, load_persisted=False)
            hub.schedule_vector_sync = lambda **kw: False
            hub.schedule_scope_compaction = lambda *a, **kw: False
            hub._split_cognition_and_life_notes = lambda **kw: ("认知", "平静")
            hub.life.tick = lambda **kw: None
            backend = hub.backend
            assert isinstance(backend, AgyAcpBackend)
            backend._proc = SimpleNamespace(returncode=None)
            backend.model_catalog = {"gemini-4-neon-low": "Gemini 4 Neon (Low)"}
            hub.agy_model_catalog = dict(backend.model_catalog)
            backend.check_quota = AsyncMock(
                return_value=(
                    True,
                    QuotaSnapshot(85.0, 90.0, time.monotonic(), "ok", "gemini", (QuotaPool("gemini", "G", 85.0, 90.0),)),
                )
            )
            backend.schedule_deferred_quota_refresh = lambda **kw: False
            sid_seq = 0

            async def fake_ensure_started() -> None:
                if backend._proc is None or backend._proc.returncode is not None:
                    if backend._sessions or backend._session_meta:
                        backend.note_process_restart(backend._sessions.keys())
                    backend._proc = SimpleNamespace(returncode=None)
                    backend._sessions.clear()
                    backend._session_models.clear()
                    backend._session_tokens.clear()
                    backend._session_meta.clear()

            reply_counter = 0

            async def fake_rpc(method: str, params: dict, **kwargs):
                nonlocal sid_seq, reply_counter
                if method == "session/new":
                    sid_seq += 1
                    return (
                        {"sessionId": f"sid-{sid_seq}", "models": {"availableModels": [{"modelId": "gemini-4-neon-low", "name": "G"}]}},
                        "",
                    )
                if method == "session/set_model":
                    return {}, ""
                if method == "session/prompt":
                    reply_counter += 1
                    body = secret_reply if reply_counter == 3 else f"常规测试回复#{reply_counter}"
                    raw = json.dumps({"reply": [body], "memory_op": {"action": "none"}}, ensure_ascii=False)
                    first_text(raw[:10])
                    return {"usage": {"inputTokens": 200, "outputTokens": 20, "cachedReadTokens": 0, "totalTokens": 500}}, raw
                return {}, ""

            backend._ensure_started = fake_ensure_started  # type: ignore[method-assign]
            backend._rpc_call = fake_rpc  # type: ignore[method-assign]

            async def fake_send_text(_message, text, *, sequence=1, **kwargs):
                return Receipt(content=text, msg_id=f"sent-{sequence}", ref_idx=f"ref-{sequence}")

            try:
                with patch.dict(os.environ, {"QQ_OWNER_PRIVATE_OPENID": secret_openid}, clear=False):
                    client = DafeiyuLiteClient(
                        hub, intents=botpy.Intents(public_messages=True), bot_log=False, ext_handlers=False
                    )
                    client.hub.qq_ready = True
                    msg1 = SimpleNamespace(
                        id="m-obs-1",
                        content="第一条普通热窗建立测试消息",
                        timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        author=SimpleNamespace(user_openid=secret_openid),
                    )
                    msg2 = SimpleNamespace(
                        id="m-obs-2",
                        content="第二条测试热窗复用消息",
                        timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        author=SimpleNamespace(user_openid=secret_openid),
                    )
                    msg3_secret = SimpleNamespace(
                        id="m-obs-3",
                        content=secret_user_text,
                        timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        author=SimpleNamespace(user_openid=secret_openid),
                    )
                    with patch("dafeiyu_lite.bot.send_text", side_effect=fake_send_text):
                        await client.on_c2c_message_create(msg1)
                        while client._inbox.tasks:
                            await asyncio.gather(*list(client._inbox.tasks.keys()))

                        # Turn 1 must record first_create + all key monotonic stages including send_confirm
                        m1_trace = hub.metrics[-1].trace
                        self.assertEqual(m1_trace["window_switch_reason"], WindowSwitchReason.FIRST_CREATE.value)
                        stages1 = m1_trace["stages_ms"]
                        for expected_stage in (
                            "receive",
                            "batch_wait",
                            "chat_lock",
                            "quota_wait",
                            "sqlite_read",
                            "fts_search",
                            "episode_recall",
                            "session_new",
                            "session_set_model",
                            "first_text",
                            "generate",
                            "review",
                            "send_confirm",
                        ):
                            self.assertIn(expected_stage, stages1, f"missing stage {expected_stage}")
                        self.assertGreaterEqual(m1_trace["model_request_ms"], 0.0)
                        self.assertGreaterEqual(m1_trace["local_scheduling_ms"], 0.0)

                        # Turn 2 reuses warm window -> switch_reason is None
                        await client.on_c2c_message_create(msg2)
                        while client._inbox.tasks:
                            await asyncio.gather(*list(client._inbox.tasks.keys()))
                        self.assertIsNone(hub.metrics[-1].trace["window_switch_reason"])
                        self.assertEqual(hub.metrics[-1].trace["window"], "delta")

                        # Turn 3 carries synthetic sensitive text/reply to verify zero PII/secret leakage
                        await client.on_c2c_message_create(msg3_secret)
                        while client._inbox.tasks:
                            await asyncio.gather(*list(client._inbox.tasks.keys()))

                        # Simulate process restart -> next turn records process_restart
                        backend._proc.returncode = 1
                        res3 = await hub.chat_turn(
                            channel="qq_private",
                            scope_key=scope,
                            scope_type="private",
                            scope_name="主人私聊",
                            sender_id=secret_openid,
                            sender_label="主人",
                            is_owner=True,
                            text="重启后恢复",
                        )
                        self.assertEqual(res3["window"]["switch_reason"], WindowSwitchReason.PROCESS_RESTART.value)

                        # Manual reset -> Turn 4 records manual_reset
                        await hub.reset_sessions(scope)
                        res4 = await hub.chat_turn(
                            channel="qq_private",
                            scope_key=scope,
                            scope_type="private",
                            scope_name="主人私聊",
                            sender_id=secret_openid,
                            sender_label="主人",
                            is_owner=True,
                            text="手动重置后",
                        )
                        self.assertEqual(res4["window"]["switch_reason"], WindowSwitchReason.MANUAL_RESET.value)

                    await client._inbox.close()

                # Strict zero-PII & zero-secret check across status snapshot, qq_health, and turn traces
                status = hub.get_status_snapshot()
                public_blob = json.dumps(
                    {
                        "qq_health": status["guardrails"]["qq_health"],
                        "recent_metrics": status["recent_metrics"],
                    },
                    ensure_ascii=False,
                )
                for sensitive in (secret_openid, secret_user_text, secret_reply, "XYZZY_998877", "REPLY_SECRET_112233"):
                    self.assertNotIn(sensitive, public_blob)

                obs_reasons = status["guardrails"]["qq_health"]["observability"]["switch_reasons"]
                self.assertEqual(obs_reasons.get("first_create"), 1)
                self.assertEqual(obs_reasons.get("process_restart"), 1)
                self.assertEqual(obs_reasons.get("manual_reset"), 1)
            finally:
                backend._proc = None
                await hub.close()


if __name__ == "__main__":
    unittest.main()
