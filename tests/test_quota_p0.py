"""Step 2 (P0): 配额查询退出聊天关键路径、单飞冷却、进程回收与启动/恢复就绪分离离线测试。"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dafeiyu_lite import __version__, update_recovery
from dafeiyu_lite.backends.agy_acp import AgyAcpBackend
from dafeiyu_lite.backends.base import ReplyResult
from dafeiyu_lite.bot import DafeiyuLiteClient
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaCooldownError, QuotaGuard, QuotaPool, QuotaSnapshot
from dafeiyu_lite.runtime_hub import RuntimeHub


def _copy_persona(dest: Path) -> None:
    src = AppConfig().persona_path
    if not src.is_file():
        src = src.with_name(f"{src.stem}.example{src.suffix}")
    shutil.copy2(src, dest)


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += float(delta)
        return self.now


class _StubAcpBackend(AgyAcpBackend):
    """不启动真实外部 CLI 的 AgyAcpBackend 离线替身，复用真实配额守卫与路由逻辑。"""

    def __init__(self, config: AppConfig, *, start_error: Exception | None = None) -> None:
        super().__init__(config)
        self._start_error = start_error
        self.start_calls = 0
        self.generated_models: list[str] = []
        self.model_catalog = {
            "gemini-4-neon-low": "Gemini 4 Neon (Low)",
            "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
            "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
        }

    async def start(self) -> None:
        self.start_calls += 1
        if self._start_error is not None:
            raise self._start_error
        self._proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]

    async def _terminate_proc(self) -> None:
        self._proc = None

    async def refresh_catalog(self) -> dict[str, str]:
        return dict(self.model_catalog)

    async def generate(self, req):
        chosen = req.model_override or self.model_id
        self.generated_models.append(chosen)
        return ReplyResult(
            reply=f"ok:{chosen}",
            sticker="",
            memory_op={"action": "none", "target_id": None, "content": ""},
            latency_ms=8.0,
            backend_name=self.backend_name,
            model_name=chosen,
            raw_text='{"reply":"ok","sticker":"","memory_op":{"action":"none","target_id":null,"content":""}}',
        )


def _make_hub(root: Path, *, backend_obj: _StubAcpBackend | None = None) -> RuntimeHub:
    cfg = AppConfig(
        backend="agy_acp",
        agy_model="gemini-4-neon-low",
        fallback_model_1="claude-sonnet-5-5-low",
        fallback_model_2="gemini-4-carbon-low",
        model_routing_enabled=True,
        decision_enabled=False,
        embedding_enabled=False,
        post_review_mode="off",
        web_search_enabled=False,
        sticker_vector_enabled=False,
        runtime_dir=root / "runtime",
        db_path=root / "runtime" / "quota_p0.sqlite3",
        persona_path=root / "persona.md",
        persona_backup_dir=root / "runtime" / "backups",
        settings_path=root / "runtime" / "settings.json",
        stickers_dir=root / "stickers",
        stickers_manifest_path=root / "empty.json",
        agy_sandbox_dir=root / "runtime" / "agy",
        codex_sandbox_dir=root / "runtime" / "codex",
    )
    _copy_persona(cfg.persona_path)
    hub = RuntimeHub(cfg, load_persisted=False)
    bk = backend_obj or _StubAcpBackend(cfg)
    hub.backend = bk
    hub.agy_model_catalog = dict(bk.model_catalog)
    hub.schedule_vector_sync = lambda **kw: False  # type: ignore[method-assign]
    return hub


class QuotaGuardP0Tests(unittest.IsolatedAsyncioTestCase):
    async def test_defer_refresh_cold_and_very_stale_never_call_fetcher_synchronously(self) -> None:
        clock = _ManualClock(1000.0)
        guard = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300, clock=clock)
        calls = 0

        async def hung_30s_fetch() -> QuotaSnapshot:
            nonlocal calls
            calls += 1
            await asyncio.sleep(30.0)
            raise AssertionError("should never be awaited synchronously on defer_refresh=True")

        # 连续 3 次冷缓存 chat 关键路径检查：0 次同步调用、不阻塞、不伪造 100% 额度
        t0 = time.perf_counter()
        for _ in range(3):
            ok, snap = await guard.check(hung_30s_fetch, defer_refresh=True)
            self.assertTrue(ok)
            self.assertIsNone(snap)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5)
        self.assertEqual(calls, 0)
        self.assertTrue(guard.has_pending_refresh)
        self.assertEqual(guard.state(), "unknown")
        self.assertFalse(guard.status()["known"])

        # 缓存超过 stale_max_sec (>3600s)：defer_refresh=True 仍绝不前台同步调用 fetcher
        guard._cache = QuotaSnapshot(
            five_hour_remaining_pct=65.0,
            weekly_remaining_pct=40.0,
            checked_at=100.0,
            active_pool="gemini",
            pools=(
                QuotaPool("gemini", "Gemini 模型池", 65.0, 40.0),
                QuotaPool("claude", "Claude & GPT 模型池", 90.0, 80.0),
            ),
        )
        clock.advance(5000.0)  # age = 5900s > 3600s
        t1 = time.perf_counter()
        ok_stale, snap_stale = await guard.check(hung_30s_fetch, defer_refresh=True)
        self.assertLess(time.perf_counter() - t1, 0.5)
        self.assertTrue(ok_stale)
        self.assertIsNotNone(snap_stale)
        self.assertEqual(snap_stale.five_hour_remaining_pct, 65.0)
        self.assertEqual(calls, 0)
        self.assertEqual(guard.state(), "stale")
        self.assertTrue(guard.has_pending_refresh)
        await guard.aclose()

    async def test_failure_cooldown_starts_after_completion_and_applies_to_cold_cache(self) -> None:
        clock = _ManualClock(100.0)
        guard = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300, clock=clock)
        calls = 0

        async def slow_fail_fetch() -> QuotaSnapshot:
            nonlocal calls
            calls += 1
            # 模拟 30 秒挂起后才超时结束
            clock.advance(30.0)
            raise TimeoutError("agy usage --json 查询超时（>30s）")

        with self.assertRaises(TimeoutError):
            await guard.check(slow_fail_fetch, defer_refresh=False)
        self.assertEqual(calls, 1)
        self.assertIsNone(guard.cached_snapshot)  # 严禁伪造 100%
        self.assertEqual(guard.state(), "unknown")
        self.assertTrue(guard.in_failure_cooldown())

        # 失败开始于 t=100、结束于 t=130；在 t=410（距开始 310s，但距结束仅 280s < 300s）必须仍在冷却期
        clock.now = 410.0
        self.assertTrue(guard.in_failure_cooldown())
        with self.assertRaises(QuotaCooldownError):
            await guard.check(slow_fail_fetch, defer_refresh=False)
        self.assertEqual(calls, 1)

        # 冷缓存冷却期内 defer_refresh=True 也不标记待刷新，不触发后台/延迟刷新
        ok, snap = await guard.check(slow_fail_fetch, defer_refresh=True)
        self.assertTrue(ok)
        self.assertIsNone(snap)
        self.assertFalse(guard.has_pending_refresh)
        self.assertIsNone(guard.start_background_refresh(slow_fail_fetch))
        self.assertFalse(guard.schedule_deferred_refresh(slow_fail_fetch, delay_sec=0.0, force_pending=True))
        self.assertEqual(calls, 1)

        # t=431（距失败结束 301s > 300s）：冷却解除，允许恢复查询
        clock.now = 431.0
        self.assertFalse(guard.in_failure_cooldown())

        async def ok_fetch() -> QuotaSnapshot:
            nonlocal calls
            calls += 1
            return QuotaSnapshot(five_hour_remaining_pct=72.0, weekly_remaining_pct=55.0, checked_at=0.0)

        ok2, snap2 = await guard.check(ok_fetch, defer_refresh=False)
        self.assertTrue(ok2)
        self.assertIsNotNone(snap2)
        self.assertEqual(snap2.five_hour_remaining_pct, 72.0)
        self.assertEqual(calls, 2)
        self.assertEqual(guard.state(), "fresh")
        await guard.aclose()

    async def test_single_flight_coalesces_concurrent_triggers(self) -> None:
        guard = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def shared_fetch() -> QuotaSnapshot:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return QuotaSnapshot(
                five_hour_remaining_pct=84.0,
                weekly_remaining_pct=66.0,
                checked_at=0.0,
                active_pool="gemini",
                pools=(QuotaPool("gemini", "Gemini 模型池", 84.0, 66.0),),
            )

        # 同时触发启动、定时、延迟和手动刷新：在途查询始终最多 1 个
        bg1 = guard.start_background_refresh(shared_fetch)
        self.assertIsNotNone(bg1)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        bg2 = guard.start_background_refresh(shared_fetch)
        self.assertIs(bg1, bg2)
        self.assertFalse(guard.schedule_deferred_refresh(shared_fetch, delay_sec=0.0, force_pending=True))

        manual1 = asyncio.create_task(guard.check(shared_fetch, force=True))
        manual2 = asyncio.create_task(guard.check(shared_fetch, force=True))
        await asyncio.sleep(0.02)
        self.assertEqual(calls, 1)
        self.assertTrue(guard.in_flight)

        release.set()
        (_, s1), (_, s2), s_bg = await asyncio.gather(manual1, manual2, bg1)  # type: ignore[arg-type]
        self.assertEqual(calls, 1)
        self.assertEqual(s1.five_hour_remaining_pct, 84.0)  # type: ignore[union-attr]
        self.assertEqual(s2.five_hour_remaining_pct, 84.0)  # type: ignore[union-attr]
        self.assertEqual(s_bg.five_hour_remaining_pct, 84.0)
        await guard.aclose()

    async def test_generation_guard_prevents_cancelled_old_task_clobbering_new_task(self) -> None:
        guard = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300)
        t1_started = asyncio.Event()
        t1_cleanup_gate = asyncio.Event()
        t2_started = asyncio.Event()
        t2_release = asyncio.Event()

        async def old_fetcher() -> QuotaSnapshot:
            t1_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                # 模拟旧任务清理耗时，在新任务已启动之后才退出 finally
                await t1_cleanup_gate.wait()
                raise
            raise AssertionError("unreachable")

        async def new_fetcher() -> QuotaSnapshot:
            t2_started.set()
            await t2_release.wait()
            return QuotaSnapshot(five_hour_remaining_pct=50.0, weekly_remaining_pct=45.0, checked_at=0.0)

        t1 = guard.start_background_refresh(old_fetcher)
        self.assertIsNotNone(t1)
        await asyncio.wait_for(t1_started.wait(), timeout=2.0)

        # 真实消息到来让出资源 -> 取消旧任务（代次+1），随后立刻启动新任务（代次+2）
        self.assertTrue(guard.yield_to_chat())
        t2 = guard.start_background_refresh(new_fetcher)
        self.assertIsNotNone(t2)
        self.assertIsNot(t1, t2)
        await asyncio.wait_for(t2_started.wait(), timeout=2.0)

        # 放行旧任务清理完成：绝不能把新任务的 _inflight_task 清空或写入失败冷却
        t1_cleanup_gate.set()
        await asyncio.gather(t1, return_exceptions=True)  # type: ignore[arg-type]
        self.assertTrue(guard.in_flight)
        self.assertIs(guard._inflight_task, t2)
        self.assertFalse(guard.in_failure_cooldown())

        t2_release.set()
        snap = await t2  # type: ignore[misc]
        self.assertEqual(snap.five_hour_remaining_pct, 50.0)
        self.assertIsNotNone(guard.cached_snapshot)
        self.assertEqual(guard.cached_snapshot.five_hour_remaining_pct, 50.0)
        await guard.aclose()


class AgyUsageSubprocessP0Tests(unittest.IsolatedAsyncioTestCase):
    async def test_json_timeout_reaps_real_subprocess_and_never_runs_text_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(agy_bin=sys.executable, runtime_dir=Path(td), agy_sandbox_dir=Path(td))
            backend = AgyAcpBackend(cfg)
            backend.quota_timeout_sec = 0.2
            spawned_args: list[tuple[str, ...]] = []
            spawned_pids: list[int] = []
            real_exec = asyncio.create_subprocess_exec

            async def fake_exec(program, *args, **kwargs):
                spawned_args.append(tuple(str(a) for a in args))
                proc = await real_exec(
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                    stdout=kwargs.get("stdout"),
                    stderr=kwargs.get("stderr"),
                )
                spawned_pids.append(proc.pid)
                return proc

            with patch("dafeiyu_lite.backends.agy_acp.asyncio.create_subprocess_exec", side_effect=fake_exec):
                with self.assertRaises(TimeoutError):
                    await backend._fetch_quota_snapshot()

            # 严禁在 --json 超时后立刻再跑文本版 `agy usage`
            self.assertEqual(spawned_args, [("usage", "--json")])
            self.assertEqual(len(backend._usage_procs), 0)
            self.assertEqual(len(spawned_pids), 1)
            await asyncio.sleep(0.05)
            self.assertFalse(_pid_exists(spawned_pids[0]))
            await backend.close()

    async def test_yield_on_real_message_reaps_usage_subprocess_without_killing_acp_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(
                agy_bin=sys.executable,
                backend="agy_acp",
                agy_model="gemini-4-neon-low",
                fallback_model_1="claude-sonnet-5-5-low",
                decision_enabled=False,
                embedding_enabled=False,
                post_review_mode="off",
                web_search_enabled=False,
                sticker_vector_enabled=False,
                runtime_dir=root / "runtime",
                db_path=root / "runtime" / "yield.sqlite3",
                persona_path=root / "persona.md",
                persona_backup_dir=root / "runtime" / "backups",
                settings_path=root / "runtime" / "settings.json",
                stickers_dir=root / "stickers",
                stickers_manifest_path=root / "empty.json",
                agy_sandbox_dir=root / "runtime" / "agy",
                codex_sandbox_dir=root / "runtime" / "codex",
            )
            _copy_persona(cfg.persona_path)
            hub = RuntimeHub(cfg, load_persisted=False)
            backend = _StubAcpBackend(cfg)
            hub.backend = backend
            hub.agy_model_catalog = dict(backend.model_catalog)
            hub.schedule_vector_sync = lambda **kw: False  # type: ignore[method-assign]

            real_exec = asyncio.create_subprocess_exec
            # 启动一个真实的常驻“假 ACP 进程”，验证取消 usage 子进程绝不误杀它
            acp_proc = await real_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(30)",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            backend._proc = acp_proc

            usage_started = asyncio.Event()
            usage_procs: list[asyncio.subprocess.Process] = []

            async def fake_usage_exec(program, *args, **kwargs):
                proc = await real_exec(
                    sys.executable,
                    "-c",
                    "import time; time.sleep(30)",
                    stdout=kwargs.get("stdout"),
                    stderr=kwargs.get("stderr"),
                )
                usage_procs.append(proc)
                usage_started.set()
                return proc

            try:
                with patch("dafeiyu_lite.backends.agy_acp.asyncio.create_subprocess_exec", side_effect=fake_usage_exec):
                    bg_task = backend.start_background_quota_refresh()
                    self.assertIsNotNone(bg_task)
                    await asyncio.wait_for(usage_started.wait(), timeout=3.0)
                    self.assertEqual(len(usage_procs), 1)
                    usage_pid = usage_procs[0].pid
                    self.assertTrue(_pid_exists(usage_pid))

                    # 真实消息到来：立即让出并取消后台 usage 查询，且对话本身不阻塞 (<0.5s)
                    t0 = time.perf_counter()
                    res = await hub.chat_turn(
                        channel="qq_private",
                        scope_key="private:owner",
                        scope_type="private",
                        scope_name="主人私聊",
                        sender_id="owner",
                        sender_label="主人",
                        is_owner=True,
                        text="在吗",
                        persist_turns=True,
                    )
                    elapsed = time.perf_counter() - t0
                    self.assertLess(elapsed, 0.5)
                    self.assertEqual(res["reply"], "ok:gemini-4-neon-low")
                    self.assertLess(hub.metrics[-1].trace.get("quota_ms", 999.0), 500.0)

                    await backend.quota_guard.await_draining()
                    self.assertIsNotNone(usage_procs[0].returncode)
                    self.assertEqual(len(backend._usage_procs), 0)
                    self.assertFalse(_pid_exists(usage_pid))

                    # 常驻 ACP 守护进程必须完好存活
                    self.assertIsNone(acp_proc.returncode)
                    self.assertTrue(_pid_exists(acp_proc.pid))
                    self.assertTrue(backend.is_usable())
            finally:
                # 清理测试创建的假 ACP 进程与 hub
                await hub.close()
                if acp_proc.returncode is None:
                    acp_proc.kill()
                    await acp_proc.wait()


class CrossPoolFailoverAndStartupP0Tests(unittest.IsolatedAsyncioTestCase):
    async def test_cross_pool_failover_on_zero_percent_and_no_10pct_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hub = _make_hub(Path(td))
            backend = hub.backend
            assert isinstance(backend, _StubAcpBackend)
            backend._proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]

            # 即使缓存已过期超过 3600s，明确 0% 耗尽的池子仍不能被当成可用，应立即跨池切到 Claude
            backend.quota_guard._cache = QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                weekly_remaining_pct=50.0,
                checked_at=time.monotonic() - 5000.0,
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 0.0, 50.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 100.0, 80.0),
                ),
            )
            fetch_called = 0

            async def hung_fetch() -> QuotaSnapshot:
                nonlocal fetch_called
                fetch_called += 1
                await asyncio.sleep(30.0)
                raise AssertionError("must not run synchronously")

            backend._fetch_quota_snapshot = hung_fetch  # type: ignore[method-assign]
            backend.schedule_deferred_quota_refresh = lambda **kw: False  # type: ignore[method-assign]

            t0 = time.perf_counter()
            r1 = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:owner",
                scope_type="private",
                scope_name="主人私聊",
                sender_id="owner",
                sender_label="主人",
                is_owner=True,
                text="测试零额度跨池容灾",
                persist_turns=True,
            )
            self.assertLess(time.perf_counter() - t0, 0.5)
            self.assertEqual(fetch_called, 0)
            self.assertEqual(r1["model"], "claude-sonnet-5-5-low")
            self.assertEqual(hub.get_quota_status_snapshot()["state"], "exhausted")

            # 非 0% 低额度（例如 5% / 12%）严禁触发 10%/15% 熔断红线，仍优先走主池 Gemini
            backend.quota_guard._cache = QuotaSnapshot(
                five_hour_remaining_pct=5.0,
                weekly_remaining_pct=12.0,
                checked_at=time.monotonic(),
                active_pool="gemini",
                pools=(
                    QuotaPool("gemini", "Gemini 模型池", 5.0, 12.0),
                    QuotaPool("claude", "Claude & GPT 模型池", 100.0, 80.0),
                ),
            )
            r2 = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:owner",
                scope_type="private",
                scope_name="主人私聊",
                sender_id="owner",
                sender_label="主人",
                is_owner=True,
                text="测试低额度不提前熔断",
                persist_turns=True,
            )
            self.assertEqual(r2["model"], "gemini-4-neon-low")
            self.assertEqual(hub.get_quota_status_snapshot()["state"], "fresh")
            await hub.close()

    async def test_startup_and_on_ready_separate_readiness_and_never_block_on_quota(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hub = _make_hub(Path(td))
            backend = hub.backend
            assert isinstance(backend, _StubAcpBackend)
            quota_started = asyncio.Event()

            async def hung_quota() -> QuotaSnapshot:
                quota_started.set()
                await asyncio.sleep(30.0)
                raise TimeoutError("30s timeout")

            backend._fetch_quota_snapshot = hung_quota  # type: ignore[method-assign]

            # 1) 启动前：绝不提前伪造就绪
            pre = hub.get_readiness_snapshot()
            self.assertTrue(pre["process_alive"])
            self.assertFalse(pre["hub_started"])
            self.assertFalse(pre["qq_connected"])
            self.assertFalse(pre["model_usable"])
            self.assertEqual(pre["quota_state"], "unknown")
            self.assertFalse(pre["quota_known"])

            # 2) bot.on_ready：先完成 hub.start（含必要 backend.start），再开 WebUI，绝不因 30s 额度挂起阻塞
            events: list[str] = []
            client = DafeiyuLiteClient(hub, intents=SimpleNamespace(value=0), bot_log=False, ext_handlers=False)  # type: ignore[arg-type]

            async def fake_webui_start() -> int:
                events.append(f"webui_start:hub_started={hub._started}:qq_ready={hub.qq_ready}:usable={hub.is_model_usable()}")
                return 18080

            orig_start = hub.start

            async def wrapped_hub_start(*, warmup_backend: bool = False, quota_retry_delays=(15.0, 45.0)):
                events.append("hub_start_enter")
                await orig_start(warmup_backend=warmup_backend, quota_retry_delays=(60.0,))
                events.append("hub_start_done")

            hub.start = wrapped_hub_start  # type: ignore[method-assign]
            client.webui.start = fake_webui_start  # type: ignore[method-assign]

            t0 = time.perf_counter()
            await client.on_ready()
            self.assertLess(time.perf_counter() - t0, 0.5)

            self.assertEqual(backend.start_calls, 1)
            self.assertEqual(
                events,
                ["hub_start_enter", "hub_start_done", "webui_start:hub_started=True:qq_ready=True:usable=True"],
            )
            post = hub.get_readiness_snapshot()
            self.assertTrue(post["process_alive"])
            self.assertTrue(post["hub_started"])
            self.assertTrue(post["startup_complete"])
            self.assertTrue(post["qq_connected"])
            self.assertTrue(post["model_usable"])
            self.assertTrue(post["chat_ready"])
            self.assertEqual(post["quota_state"], "unknown")
            self.assertFalse(post["quota_known"])
            self.assertIsNone(hub.last_quota)

            # 3) 即使手动刷新配额正在挂起，聊天也不被 limiter.lock 阻断
            manual_task = asyncio.create_task(hub.refresh_quota())
            await asyncio.wait_for(quota_started.wait(), timeout=2.0)
            t_chat = time.perf_counter()
            res = await hub.chat_turn(
                channel="qq_private",
                scope_key="private:owner",
                scope_type="private",
                scope_name="主人私聊",
                sender_id="owner",
                sender_label="主人",
                is_owner=True,
                text="手动查额度期间也能立刻回复",
                persist_turns=True,
            )
            self.assertLess(time.perf_counter() - t_chat, 0.5)
            self.assertEqual(res["reply"], "ok:gemini-4-neon-low")

            manual_task.cancel()
            await asyncio.gather(manual_task, return_exceptions=True)
            await hub.close()

    async def test_failed_backend_start_never_fakes_model_usable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(runtime_dir=root / "runtime", db_path=root / "runtime" / "fail.sqlite3")
            broken = _StubAcpBackend(cfg, start_error=RuntimeError("acp init failed"))
            hub = _make_hub(root, backend_obj=broken)

            await hub.start(warmup_backend=True, quota_retry_delays=())
            rd = hub.get_readiness_snapshot()
            self.assertTrue(rd["process_alive"])
            self.assertTrue(rd["hub_started"])
            self.assertFalse(rd["model_usable"])
            self.assertFalse(rd["chat_ready"])
            self.assertEqual(rd["backend_error"], "RuntimeError: acp init failed")
            await hub.close()

    async def test_three_consecutive_cold_cache_chats_and_four_trigger_coalescing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hub = _make_hub(Path(td))
            backend = hub.backend
            assert isinstance(backend, _StubAcpBackend)
            backend._proc = SimpleNamespace(returncode=None)  # type: ignore[assignment]

            fetch_calls = 0
            fetch_started = asyncio.Event()
            fetch_release = asyncio.Event()

            async def slow_quota() -> QuotaSnapshot:
                nonlocal fetch_calls
                fetch_calls += 1
                fetch_started.set()
                await fetch_release.wait()
                return QuotaSnapshot(
                    five_hour_remaining_pct=77.0,
                    weekly_remaining_pct=61.0,
                    checked_at=0.0,
                    active_pool="gemini",
                    pools=(
                        QuotaPool("gemini", "Gemini 模型池", 77.0, 61.0),
                        QuotaPool("claude", "Claude & GPT 模型池", 95.0, 90.0),
                    ),
                )

            backend._fetch_quota_snapshot = slow_quota  # type: ignore[method-assign]
            await hub.start(warmup_backend=True, quota_retry_delays=())

            # 1) 连续 3 轮冷缓存对话：每轮 quota_ms 均远低于 500ms，前台 0 次调用 slow_quota，不伪造 100%
            for idx in range(3):
                t0 = time.perf_counter()
                res = await hub.chat_turn(
                    channel="qq_private",
                    scope_key="private:owner",
                    scope_type="private",
                    scope_name="主人私聊",
                    sender_id="owner",
                    sender_label="主人",
                    is_owner=True,
                    text=f"冷缓存连续消息 {idx}",
                    persist_turns=True,
                )
                self.assertLess(time.perf_counter() - t0, 0.5)
                self.assertLess(hub.metrics[-1].trace.get("quota_ms", 999.0), 500.0)
                self.assertEqual(res["reply"], "ok:gemini-4-neon-low")
                self.assertIsNone(hub.last_quota)
            self.assertEqual(fetch_calls, 0)

            # 2) 启动、定时、聊天延迟与手动刷新并发汇流：全链路单飞合并为 1 次查询
            hub._schedule_startup_quota_retry(delays=(0.0,))
            await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
            # 定时巡检触发
            self.assertIsNotNone(hub._trigger_idle_quota_refresh())
            # 聊天延迟刷新触发
            self.assertFalse(backend.schedule_deferred_quota_refresh(delay_sec=0.0, is_busy=hub.is_chat_busy))
            # 手动刷新触发
            manual = asyncio.create_task(hub.refresh_quota())
            await asyncio.sleep(0.02)
            self.assertEqual(fetch_calls, 1)

            fetch_release.set()
            snap = await manual
            self.assertEqual(fetch_calls, 1)
            self.assertEqual(snap.five_hour_remaining_pct, 77.0)
            self.assertIsNotNone(hub.last_quota)
            self.assertEqual(hub.get_quota_status_snapshot()["state"], "fresh")
            await hub.close()


class UpdateRecoveryReadinessTests(unittest.TestCase):
    def _serve(self, health_payload: dict, status_payload: dict | None):
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path == "/api/self-updater/health":
                    body = json.dumps(health_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/status":
                    if status_payload is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    body = json.dumps(status_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                return

        server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port, thread

    def test_poll_health_rejects_bare_port_open_but_accepts_quota_unknown(self) -> None:
        # 1) 仅端口开放但模型不可用 / 未完成启动 -> 绝不误判就绪
        s1, p1, th1 = self._serve(
            {"version": __version__, "boot": "new-boot-1"},
            {
                "version": __version__,
                "quota": None,
                "readiness": {
                    "process_alive": True,
                    "hub_started": True,
                    "startup_complete": True,
                    "qq_required": True,
                    "qq_connected": True,
                    "model_usable": False,
                    "chat_ready": False,
                    "quota_state": "unknown",
                    "quota_known": False,
                },
            },
        )
        try:
            self.assertFalse(update_recovery.poll_health(p1, __version__, "old-boot", timeout=0.25, interval=0.05))
        finally:
            s1.shutdown()
            s1.server_close()
            th1.join(timeout=2.0)

        # 2) 模型与 QQ 均就绪，但额度未知/冷却中（短暂额度不可用）-> 判定健康，不触发无谓回滚与重启循环
        s2, p2, th2 = self._serve(
            {"version": __version__, "boot": "new-boot-2"},
            {
                "version": __version__,
                "quota": None,
                "readiness": {
                    "process_alive": True,
                    "hub_started": True,
                    "startup_complete": True,
                    "qq_required": True,
                    "qq_connected": True,
                    "model_usable": True,
                    "chat_ready": True,
                    "quota_state": "unknown",
                    "quota_known": False,
                    "quota_in_cooldown": True,
                    "quota_last_error": "TimeoutError: agy usage --json 查询超时（>30s）",
                },
            },
        )
        try:
            self.assertTrue(update_recovery.poll_health(p2, __version__, "old-boot", timeout=1.0, interval=0.05))
        finally:
            s2.shutdown()
            s2.server_close()
            th2.join(timeout=2.0)

        # 3) 兼容仅提供 /api/self-updater/health 的旧最小端点（/api/status 返回 404）
        s3, p3, th3 = self._serve({"version": __version__, "boot": "new-boot-3"}, None)
        try:
            self.assertTrue(update_recovery.poll_health(p3, __version__, "old-boot", timeout=1.0, interval=0.05))
        finally:
            s3.shutdown()
            s3.server_close()
            th3.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
