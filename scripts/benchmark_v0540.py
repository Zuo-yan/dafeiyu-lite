"""Offline reproducible benchmark harness for dafeiyu-lite v0.54.0 optimization plan.

Covers all 6 scenarios with deterministic synthetic data, controllable clock,
loopback aiohttp embedding server, and mock ACP/QQ fixtures:
  1. Idle & window lifecycle (15m, 1h, 8h, 49h; valid vs lost window + limits)
  2. Quota command 30s hang (cold cache, stale >3600s, exhausted 0%, concurrent, cooldown, subprocess)
  3. Recall timeout (hung embedding, dual-channel fail, HTTP 503, slow SQLite read)
  4. 4 consecutive same-session messages + cross-session concurrency (images, quotes, replay, cancel)
  5. Small-host load batch (>=20 iterations per group; median/P95/max/failures + Windows RSS/IO/pagefaults)
  6. Status & RSI endpoint SQLite connection/query/DDL and Git subprocess counts

Zero heavy dependencies (stdlib + aiohttp already in project venv).
Never sends real QQ messages, never touches production DB/configs/secrets.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import datetime
import json
import math
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from aiohttp import web
import botpy

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import dafeiyu_lite
from dafeiyu_lite.api_secrets import ApiSecretStore
from dafeiyu_lite.backends.agy_acp import AgyAcpBackend
from dafeiyu_lite.bot import DafeiyuLiteClient
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaGuard, QuotaPool, QuotaSnapshot
from dafeiyu_lite.qq_delivery import Receipt
from dafeiyu_lite.qq_health import QQHealth
from dafeiyu_lite.rsi.ledger import RsiLedger
from dafeiyu_lite.rsi.models import CandidateRecord, CandidateState
from dafeiyu_lite.rsi.webui_service import RsiWebService
from dafeiyu_lite.runtime_hub import RuntimeHub

BASE_WALL_TS = 1_798_500_000.0  # Fixed deterministic UTC epoch for synthetic clock
# Minimal valid 1x1 transparent PNG (67 bytes)
TINY_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _git_head_info(repo: Path) -> dict[str, str]:
    info = {"commit": "unknown", "branch": "unknown"}
    try:
        info["commit"] = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
        info["branch"] = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        pass
    return info


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 2)


def _summarize_samples(samples_ms: list[float], *, failures: int = 0) -> dict[str, Any]:
    if not samples_ms:
        return {
            "n": 0,
            "failures": failures,
            "min_ms": 0.0,
            "median_ms": 0.0,
            "mean_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
        }
    return {
        "n": len(samples_ms),
        "failures": failures,
        "min_ms": round(min(samples_ms), 2),
        "median_ms": round(statistics.median(samples_ms), 2),
        "mean_ms": round(statistics.fmean(samples_ms), 2),
        "p95_ms": _percentile(samples_ms, 95.0),
        "max_ms": round(max(samples_ms), 2),
    }


def _read_windows_process_counters() -> dict[str, Any]:
    """Read Windows process memory, page-fault, and I/O counters via ctypes (zero third-party deps)."""
    if os.name != "nt":
        return {"available": False, "platform": platform.system()}

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    kernel32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.GetProcessIoCounters.restype = ctypes.c_int
    handle = kernel32.GetCurrentProcess()
    mem = PROCESS_MEMORY_COUNTERS()
    mem.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    mem_ok = bool(psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb))
    io = IO_COUNTERS()
    io_ok = bool(kernel32.GetProcessIoCounters(handle, ctypes.byref(io)))
    return {
        "available": mem_ok or io_ok,
        "platform": "windows_ctypes",
        "working_set_bytes": int(mem.WorkingSetSize) if mem_ok else 0,
        "peak_working_set_bytes": int(mem.PeakWorkingSetSize) if mem_ok else 0,
        "pagefile_bytes": int(mem.PagefileUsage) if mem_ok else 0,
        "page_fault_count": int(mem.PageFaultCount) if mem_ok else 0,
        "io_read_ops": int(io.ReadOperationCount) if io_ok else 0,
        "io_write_ops": int(io.WriteOperationCount) if io_ok else 0,
        "io_read_bytes": int(io.ReadTransferCount) if io_ok else 0,
        "io_write_bytes": int(io.WriteTransferCount) if io_ok else 0,
    }


class ControlledWallClock:
    """Deterministic controllable wall-clock for simulating 15m/1h/8h/49h idle intervals."""

    def __init__(self, start_ts: float = BASE_WALL_TS) -> None:
        self.now_ts = float(start_ts)

    def time(self) -> float:
        return self.now_ts

    def advance(self, seconds: float) -> float:
        self.now_ts += float(seconds)
        return self.now_ts

    def utc_datetime(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.now_ts, tz=datetime.timezone.utc)


def _make_config(
    root: Path,
    *,
    embedding_enabled: bool = False,
    decision_enabled: bool = False,
    incremental: bool = True,
) -> AppConfig:
    root.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig(
        backend="agy_acp",
        agy_bin="mock-agy",
        agy_model="gemini-4-neon-low",
        fallback_model_1="gemini-4-carbon-low",
        fallback_model_2="claude-sonnet-4-6-low",
        runtime_dir=root,
        db_path=root / "bench.sqlite3",
        settings_path=root / "settings.json",
        stickers_manifest_path=root / "empty_stickers.json",
        stickers_dir=root / "stickers",
        extensions_local_dir=root / "extensions",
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
        incremental_window_enabled=incremental,
        continuation_delta_enabled=True,
        adaptive_window_enabled=False,
        decision_enabled=decision_enabled,
        decision_memory_rerank=False,
        embedding_enabled=embedding_enabled,
        embedding_dim=16,
        sticker_vector_enabled=False,
        post_review_mode="off",
        web_search_enabled=False,
        dynamic_routing_mode="fixed",
        dynamic_effort_enabled=False,
        strict_tos_mode=False,
        qq_private_merge_ms=10,
        qq_group_merge_ms=10,
        max_requests_per_hour=5000,
    )
    cfg.persona_path.write_text("# 合成测试人设\n你是一条简洁友好的测试大肥鱼。\n", encoding="utf-8")
    return cfg


def _healthy_quota_snapshot() -> QuotaSnapshot:
    pools = (
        QuotaPool("gemini", "Gemini 模型池", 85.0, 90.0),
        QuotaPool("claude", "Claude & GPT 模型池", 80.0, 88.0),
    )
    return QuotaSnapshot(
        five_hour_remaining_pct=85.0,
        weekly_remaining_pct=90.0,
        checked_at=time.monotonic(),
        raw_summary="Gemini 模型池: 5h=85% / 周=90% · Claude & GPT 模型池: 5h=80% / 周=88%",
        active_pool="gemini",
        pools=pools,
    )


def _install_mock_acp(
    hub: RuntimeHub,
    *,
    session_new_ms: float = 40.0,
    set_model_ms: float = 15.0,
    draft_full_ms: float = 35.0,
    draft_delta_ms: float = 15.0,
    tokens_per_turn: int = 800,
) -> dict[str, Any]:
    """Attach a deterministic mock ACP transport to an AgyAcpBackend."""
    backend = hub.backend
    assert isinstance(backend, AgyAcpBackend)
    state: dict[str, Any] = {
        "session_counter": 0,
        "rpc_calls": [],
        "open_count": 0,
        "set_model_count": 0,
        "prompt_count": 0,
        "tokens_by_sid": {},
        "reply_seq": 0,
    }
    backend._proc = SimpleNamespace(returncode=None)
    backend.model_catalog = {
        "gemini-4-neon-low": "Gemini 4 Neon (Low)",
        "gemini-4-carbon-low": "Gemini 4 Carbon (Low)",
        "claude-sonnet-4-6-low": "Claude Sonnet 4.6 (Low)",
    }
    hub.agy_model_catalog = dict(backend.model_catalog)
    backend.check_quota = AsyncMock(return_value=(True, _healthy_quota_snapshot()))
    backend.schedule_deferred_quota_refresh = lambda **kw: False
    hub.schedule_vector_sync = lambda **kw: False
    hub.schedule_scope_compaction = lambda *a, **kw: False
    hub._split_cognition_and_life_notes = lambda **kw: ("合成测试认知", "心情平静")
    hub.life.tick = lambda **kw: None

    async def fake_ensure_started() -> None:
        if backend._proc is None or backend._proc.returncode is not None:
            backend._proc = SimpleNamespace(returncode=None)
            backend._sessions.clear()
            backend._session_models.clear()
            backend._session_tokens.clear()
            backend._session_meta.clear()
            if hasattr(backend, "_prewarm_candidates"):
                backend._prewarm_candidates.clear()
            if hasattr(backend, "_proc_token"):
                backend._proc_token = object()

    async def fake_rpc_call(
        method: str,
        params: dict,
        *,
        timeout: float = 45.0,
        expected_session_id: str | None = None,
        search_queries_out: list[str] | None = None,
        **_extra: Any,
    ) -> tuple[dict, str]:
        state["rpc_calls"].append(method)
        if method == "session/new":
            if session_new_ms > 0:
                await asyncio.sleep(session_new_ms / 1000.0)
            state["session_counter"] += 1
            state["open_count"] += 1
            sid = f"mock-sid-{state['session_counter']}"
            state["tokens_by_sid"][sid] = 0
            return (
                {
                    "sessionId": sid,
                    "models": {
                        "availableModels": [
                            {"modelId": k, "name": v} for k, v in backend.model_catalog.items()
                        ]
                    },
                },
                "",
            )
        if method == "session/set_model":
            if set_model_ms > 0:
                await asyncio.sleep(set_model_ms / 1000.0)
            state["set_model_count"] += 1
            return {}, ""
        if method == "session/prompt":
            state["prompt_count"] += 1
            state["reply_seq"] += 1
            sid = str(params.get("sessionId") or "")
            blocks = params.get("prompt") or []
            prompt_text = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
            prev_tokens = state["tokens_by_sid"].get(sid, 0)
            is_full = prev_tokens == 0
            delay_ms = draft_full_ms if is_full else draft_delta_ms
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
            from dafeiyu_lite.inference_metrics import first_text

            reply_text = f"合成回复#{state['reply_seq']}"
            raw = json.dumps({"reply": [reply_text], "memory_op": {"action": "none"}}, ensure_ascii=False)
            first_text(raw[:16])
            inp = max(120, len(prompt_text) // 2)
            cached = prev_tokens if prev_tokens > 0 else 0
            total_tokens = prev_tokens + tokens_per_turn
            state["tokens_by_sid"][sid] = total_tokens
            usage = {
                "inputTokens": inp,
                "outputTokens": 24,
                "cachedReadTokens": cached,
                "totalTokens": total_tokens,
            }
            return {"usage": usage}, raw
        return {}, ""

    backend._ensure_started = fake_ensure_started  # type: ignore[method-assign]
    backend._rpc_call = fake_rpc_call  # type: ignore[method-assign]
    return state


def _seed_synthetic_corpus(hub: RuntimeHub, scope_key: str, *, num_memories: int = 36, num_turns: int = 40) -> None:
    hub.store.add_memory(scope_key, "主人养了一只叫奶盖的橘猫，最喜欢在窗台晒太阳。", pinned=True, tier=1, importance=5)
    hub.store.add_memory(scope_key, "主人喝咖啡不加糖，喜欢冰美式和燕麦拿铁。", pinned=True, tier=1, importance=5)
    hub.store.add_memory(scope_key, "主人常在周末去公园慢跑五公里。", pinned=True, tier=1, importance=4)
    hub.store.add_memory(scope_key, "主人对海鲜轻微过敏，外食通常避开虾蟹。", pinned=True, tier=1, importance=5)
    topics = [
        ("帆布鞋", "上次下大雨回家时白色帆布鞋全湿透了，烘干机吹了两个小时。"),
        ("图书馆", "周末去市区图书馆借了分布式系统与操作系统导论两本书。"),
        ("键盘", "换了静音红轴机械键盘，晚上打字声音小了很多。"),
        ("咖啡机", "办公室新装了意式半自动咖啡机，中午拉花练习了三次。"),
        ("旅行", "计划秋天去京都看红叶，提前查好了岚山小火车时刻表。"),
        ("电影", "昨晚重温了星际穿越，配乐依然非常震撼。"),
    ]
    for i in range(num_memories):
        tag, body = topics[i % len(topics)]
        hub.store.add_memory(
            scope_key,
            f"合成记忆#{i + 1}: {body}",
            trigger_tags=f"{tag},记忆{i + 1}",
            tier=2 if i % 3 == 0 else 3,
            importance=3 + (i % 2),
        )
    for i in range(num_turns):
        role = "user" if i % 2 == 0 else "assistant"
        content = (
            "上次下大雨帆布鞋湿透的事情你还记得吗？"
            if i == 2
            else f"合成历史对话轮次#{i + 1}：聊聊今天去图书馆看书和喝冰美式的日常。"
        )
        hub.store.append_turn(
            scope_key,
            role=role,
            sender_id="bench_owner" if role == "user" else "dafeiyu",
            sender_label="主人" if role == "user" else "大肥鱼",
            content=content,
        )


# ---------------------------------------------------------------------------
# Scenario 1: Idle & window lifecycle
# ---------------------------------------------------------------------------
async def run_scenario_1_idle_window_lifecycle(work_dir: Path) -> dict[str, Any]:
    intervals = [
        ("15m", 15 * 60),
        ("1h", 60 * 60),
        ("8h", 8 * 3600),
        ("49h", 49 * 3600),
    ]
    cases: list[dict[str, Any]] = []
    scope = "private:bench_idle"

    for label, idle_sec in intervals:
        for state_mode in ("valid_window", "lost_window"):
            clock = ControlledWallClock(BASE_WALL_TS)
            sub_dir = work_dir / f"s1_{label}_{state_mode}"
            cfg = _make_config(sub_dir, embedding_enabled=False, decision_enabled=False)
            with patch("time.time", side_effect=clock.time):
                hub = RuntimeHub(cfg, load_persisted=False)
                hub.get_user_now = lambda _c=clock, _h=hub: (
                    _c.utc_datetime().astimezone(datetime.timezone(datetime.timedelta(hours=8))),
                    _c.time() - 3600,
                )
                _seed_synthetic_corpus(hub, scope, num_memories=12, num_turns=10)
                acp_state = _install_mock_acp(
                    hub, session_new_ms=40.0, set_model_ms=15.0, draft_full_ms=35.0, draft_delta_ms=15.0
                )
                try:
                    # Turn 1 establishes warm window
                    t1_trace: dict[str, Any] = {}
                    await hub.chat_turn(
                        channel="qq_private",
                        scope_key=scope,
                        scope_type="private",
                        scope_name="合成私聊",
                        sender_id="bench_owner",
                        sender_label="主人",
                        is_owner=True,
                        text="先建立一个热窗口聊聊奶盖和咖啡。",
                        turn_trace=t1_trace,
                    )
                    opens_before = acp_state["open_count"]

                    # Advance synthetic clock by idle interval
                    clock.advance(idle_sec)
                    if state_mode == "lost_window":
                        # Simulate ACP process death / lost window
                        hub.backend._proc.returncode = 1

                    t2_trace: dict[str, Any] = {}
                    t0 = time.perf_counter()
                    res = await hub.chat_turn(
                        channel="qq_private",
                        scope_key=scope,
                        scope_type="private",
                        scope_name="合成私聊",
                        sender_id="bench_owner",
                        sender_label="主人",
                        is_owner=True,
                        text="闲置回来继续聊聊刚才的话题。",
                        turn_trace=t2_trace,
                    )
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    cases.append(
                        {
                            "interval": label,
                            "idle_sec": idle_sec,
                            "window_state": state_mode,
                            "window_mode": res["window"]["mode"],
                            "opened_new_session": acp_state["open_count"] > opens_before,
                            "prompt_chars": res["window"]["prompt_chars"],
                            "turns_in_window": res["window"]["turns_in_window"],
                            "total_ms": elapsed_ms,
                            "window_switch_reason": t2_trace.get("window_switch_reason", "uninstrumented"),
                        }
                    )
                finally:
                    hub.backend._proc = None
                    await hub.close()

    # Additional boundary checks: turn_limit, token_limit, persona_change, memory_invalidated
    boundary_cases: list[dict[str, Any]] = []
    for kind in ("turn_limit", "token_limit", "persona_change", "memory_invalidated"):
        clock = ControlledWallClock(BASE_WALL_TS)
        sub_dir = work_dir / f"s1_boundary_{kind}"
        cfg = _make_config(sub_dir, embedding_enabled=False, decision_enabled=False)
        cfg.window_max_turns = 4
        cfg.window_max_tokens = 2000
        with patch("time.time", side_effect=clock.time):
            hub = RuntimeHub(cfg, load_persisted=False)
            hub.get_user_now = lambda _c=clock: (
                _c.utc_datetime().astimezone(datetime.timezone(datetime.timedelta(hours=8))),
                _c.time() - 3600,
            )
            _seed_synthetic_corpus(hub, scope, num_memories=8, num_turns=6)
            acp_state = _install_mock_acp(
                hub, session_new_ms=20.0, set_model_ms=10.0, draft_full_ms=20.0, draft_delta_ms=10.0,
                tokens_per_turn=1100 if kind == "token_limit" else 300,
            )
            try:
                turns_before_trigger = 4 if kind == "turn_limit" else (2 if kind == "token_limit" else 1)
                for idx in range(turns_before_trigger):
                    await hub.chat_turn(
                        channel="qq_private",
                        scope_key=scope,
                        scope_type="private",
                        scope_name="合成私聊",
                        sender_id="bench_owner",
                        sender_label="主人",
                        is_owner=True,
                        text=f"第{idx + 1}轮聊聊帆布鞋和图书馆。",
                    )
                opens_before = acp_state["open_count"]
                if kind == "persona_change":
                    cfg.persona_path.write_text("# 合成测试人设 v2\n更新后的简洁测试人设。\n", encoding="utf-8")
                elif kind == "memory_invalidated":
                    mem_vers = hub.backend.memory_versions(scope)
                    if mem_vers:
                        target_id = next(iter(mem_vers))
                        clock.advance(10)
                        hub.store.update_memory(scope, target_id, "已更新的帆布鞋记忆内容")
                trace_b: dict[str, Any] = {}
                res = await hub.chat_turn(
                    channel="qq_private",
                    scope_key=scope,
                    scope_type="private",
                    scope_name="合成私聊",
                    sender_id="bench_owner",
                    sender_label="主人",
                    is_owner=True,
                    text="触发换窗检查的下一轮对话。",
                    turn_trace=trace_b,
                )
                boundary_cases.append(
                    {
                        "trigger": kind,
                        "window_mode": res["window"]["mode"],
                        "opened_new_session": acp_state["open_count"] > opens_before,
                        "window_switch_reason": trace_b.get("window_switch_reason", "uninstrumented"),
                    }
                )
            finally:
                hub.backend._proc = None
                await hub.close()

    return {
        "scenario": "idle_window_lifecycle",
        "idle_cases": cases,
        "boundary_cases": boundary_cases,
    }


# ---------------------------------------------------------------------------
# Scenario 2: Quota command 30s hang
# ---------------------------------------------------------------------------
async def run_scenario_2_quota_hang(work_dir: Path, *, quota_hang_sec: float = 0.6) -> dict[str, Any]:
    scale_to_30s = 30.0 / max(0.05, quota_hang_sec)

    # 2a. Cold cache 3 consecutive timeouts with defer_refresh=True
    guard_cold = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300)
    cold_calls = 0

    async def hanging_fetcher() -> QuotaSnapshot:
        nonlocal cold_calls
        cold_calls += 1
        await asyncio.sleep(quota_hang_sec)
        raise TimeoutError(f"simulated agy usage --json hang ({quota_hang_sec}s -> 30s)")

    cold_waits: list[float] = []
    cold_errors = 0
    for i in range(3):
        t0 = time.perf_counter()
        try:
            await guard_cold.check(hanging_fetcher, defer_refresh=True, now=1000.0 + i * 5.0)
        except Exception:
            cold_errors += 1
        cold_waits.append(round((time.perf_counter() - t0) * 1000.0, 2))

    # 2b. Stale >3600s cache hang with defer_refresh=True
    guard_stale = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300)
    seed_snap = _healthy_quota_snapshot()
    seed_snap.checked_at = 1000.0
    guard_stale._cache = seed_snap
    stale_calls = 0

    async def stale_hanging_fetcher() -> QuotaSnapshot:
        nonlocal stale_calls
        stale_calls += 1
        await asyncio.sleep(quota_hang_sec)
        raise TimeoutError("simulated stale >3600s hang")

    t0 = time.perf_counter()
    stale_degraded = False
    stale_error = ""
    try:
        ok, _ = await guard_stale.check(stale_hanging_fetcher, defer_refresh=True, now=4700.0)
        stale_degraded = bool(ok)
    except Exception as err:
        stale_error = type(err).__name__
    stale_wait_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    # 2c. Exhausted 0% cross-pool routing
    exhausted_snap = QuotaSnapshot(
        five_hour_remaining_pct=0.0,
        weekly_remaining_pct=50.0,
        checked_at=time.monotonic(),
        raw_summary="Gemini: 0% · Claude: 85%",
        active_pool="gemini",
        pools=(
            QuotaPool("gemini", "Gemini 模型池", 0.0, 50.0),
            QuotaPool("claude", "Claude & GPT 模型池", 85.0, 90.0),
        ),
    )
    sub_dir = work_dir / "s2_exhausted"
    cfg = _make_config(sub_dir)
    hub = RuntimeHub(cfg, load_persisted=False)
    try:
        gemini_healthy = hub.backend.quota_guard.is_pool_healthy(exhausted_snap, "gemini")
        claude_healthy = hub.backend.quota_guard.is_pool_healthy(exhausted_snap, "claude")
        candidates, skip_reasons = hub._build_candidate_models(exhausted_snap)
        exhausted_res = {
            "gemini_pool_healthy": gemini_healthy,
            "claude_pool_healthy": claude_healthy,
            "first_candidate_model": candidates[0] if candidates else "",
            "candidates": candidates,
            "skip_reasons": skip_reasons,
        }
    finally:
        hub.backend._proc = None
        await hub.close()

    # 2d. Concurrent refresh singleflight test (3 concurrent force=True calls)
    guard_conc = QuotaGuard(ttl_sec=300, stale_max_sec=3600, failure_cooldown_sec=300)
    in_flight = 0
    max_in_flight = 0
    conc_calls = 0

    async def slow_ok_fetcher() -> QuotaSnapshot:
        nonlocal in_flight, max_in_flight, conc_calls
        conc_calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(min(0.25, quota_hang_sec))
            return _healthy_quota_snapshot()
        finally:
            in_flight -= 1

    t0 = time.perf_counter()
    await asyncio.gather(
        guard_conc.check(slow_ok_fetcher, force=True),
        guard_conc.check(slow_ok_fetcher, force=True),
        guard_conc.check(slow_ok_fetcher, force=True),
    )
    conc_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    # 2e. Cooldown enforcement after failure (cold cache vs stale cache)
    cooldown_stale_calls = stale_calls
    t0 = time.perf_counter()
    try:
        await guard_stale.check(stale_hanging_fetcher, defer_refresh=True, now=4710.0)
        stale_cooldown_ok = True
    except Exception:
        stale_cooldown_ok = False
    stale_cooldown_wait_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    stale_cooldown_suppressed = stale_calls == cooldown_stale_calls

    # 2f. Subprocess timeout + cleanup + no second text fallback invocation
    sub_dir_proc = work_dir / "s2_subproc"
    sub_dir_proc.mkdir(parents=True, exist_ok=True)
    log_file = sub_dir_proc / "agy_invocations.log"
    stub_py = sub_dir_proc / "fake_agy.py"
    stub_py.write_text(
        "import os, sys, time\n"
        f"with open(r'{log_file}', 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{os.getpid()}|{\" \".join(sys.argv[1:])}\\n')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    # Wrapper cmd on Windows so create_subprocess_exec can run stub directly via sys.executable
    cfg_sub = _make_config(sub_dir_proc)
    cfg_sub.agy_bin = sys.executable
    backend_sub = AgyAcpBackend(cfg_sub)
    real_create_subproc = asyncio.create_subprocess_exec
    real_wait_for = asyncio.wait_for
    spawned_procs: list[asyncio.subprocess.Process] = []

    async def patched_subproc(prog, *args, **kwargs):
        proc = await real_create_subproc(sys.executable, str(stub_py), *args, **kwargs)
        spawned_procs.append(proc)
        return proc

    async def short_wait_for(coro, timeout=None):
        eff = min(float(timeout), 0.25) if timeout is not None else 0.25
        return await real_wait_for(coro, timeout=eff)

    subproc_timed_out = False
    t0 = time.perf_counter()
    with patch("asyncio.create_subprocess_exec", side_effect=patched_subproc), patch(
        "asyncio.wait_for", side_effect=short_wait_for
    ):
        try:
            await backend_sub._fetch_quota_snapshot()
        except TimeoutError:
            subproc_timed_out = True
    subproc_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    invocations = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()] if log_file.exists() else []
    orphan_count = sum(1 for p in spawned_procs if p.returncode is None)

    return {
        "scenario": "quota_30s_hang",
        "simulated_hang_sec": quota_hang_sec,
        "cold_cache_3x_timeout": {
            "fetcher_calls": cold_calls,
            "errors": cold_errors,
            "wait_ms_per_call": cold_waits,
            "total_wait_ms": round(sum(cold_waits), 2),
            "projected_30s_total_ms": round(sum(cold_waits) * scale_to_30s, 1),
        },
        "stale_over_3600s_hang": {
            "fetcher_calls": stale_calls,
            "wait_ms": stale_wait_ms,
            "projected_30s_wait_ms": round(stale_wait_ms * scale_to_30s, 1),
            "degraded_to_cache": stale_degraded,
            "error": stale_error,
        },
        "cooldown_after_failure": {
            "cold_cache_suppressed_on_retry": cold_calls < 3,
            "stale_cache_suppressed_on_retry": stale_cooldown_suppressed,
            "stale_cooldown_ok": stale_cooldown_ok,
            "stale_cooldown_wait_ms": stale_cooldown_wait_ms,
        },
        "exhausted_0pct_cross_pool": exhausted_res,
        "concurrent_refresh": {
            "callers": 3,
            "total_fetcher_calls": conc_calls,
            "max_in_flight": max_in_flight,
            "total_ms": conc_ms,
        },
        "subprocess_timeout_cleanup": {
            "timed_out_cleanly": subproc_timed_out,
            "invocations_count": len(invocations),
            "no_text_fallback_after_json_timeout": len(invocations) == 1,
            "orphan_processes": orphan_count,
            "elapsed_ms": subproc_ms,
        },
    }


# ---------------------------------------------------------------------------
# Scenario 3: Recall timeout (loopback embedding + dual-channel fail + slow SQLite)
# ---------------------------------------------------------------------------
class LoopbackEmbeddingServer:
    """Real loopback aiohttp HTTP server simulating Gemini Embedding 2 behavior."""

    def __init__(self, dim: int = 16) -> None:
        self.dim = dim
        self.mode = "ok"  # ok | hang | fail_503
        self.hang_sec = 6.0
        self.requests = 0
        self._runner: web.AppRunner | None = None
        self.url = ""

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests += 1
        _ = await request.read()
        if self.mode == "hang":
            await asyncio.sleep(self.hang_sec)
            return web.json_response({"error": {"message": "late"}}, status=504)
        if self.mode == "fail_503":
            return web.json_response({"error": {"message": "service unavailable"}}, status=503)
        vec = [1.0 / math.sqrt(self.dim)] * self.dim
        return web.json_response(
            {"embedding": {"values": vec}, "usageMetadata": {"promptTokenCount": 12}},
            status=200,
        )

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/embed", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}/embed"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


async def run_scenario_3_recall_timeout(work_dir: Path, *, recall_hang_sec: float = 6.0) -> dict[str, Any]:
    server = LoopbackEmbeddingServer(dim=16)
    url = await server.start()
    scope = "private:bench_recall"
    results: dict[str, Any] = {"scenario": "recall_timeout", "loopback_url": url}

    async def _run_subcase(
        name: str,
        *,
        mode: str,
        dual_channel: bool,
        slow_sqlite_ms: float = 0.0,
    ) -> dict[str, Any]:
        sub_dir = work_dir / f"s3_{name}"
        cfg = _make_config(sub_dir, embedding_enabled=True, decision_enabled=False)
        secret_store = ApiSecretStore(cfg.api_secrets_path)
        secret_store.update(
            ai_studio_api_key="test-ai-studio-synthetic-key-0001",
            vertex_api_key="test-vertex-synthetic-key-0002" if dual_channel else "",
        )
        server.mode = mode
        server.hang_sec = recall_hang_sec
        req_before = server.requests

        hub = RuntimeHub(cfg, load_persisted=False)
        hub.embedding_client.endpoint_override = url
        _seed_synthetic_corpus(hub, scope, num_memories=24, num_turns=20)
        _install_mock_acp(hub, session_new_ms=10.0, set_model_ms=5.0, draft_full_ms=15.0, draft_delta_ms=10.0)

        if slow_sqlite_ms > 0:
            orig_hybrid = hub.store.hybrid_search_memories
            orig_details = hub.store.search_turn_details

            def slow_hybrid(*args, **kwargs):
                time.sleep(slow_sqlite_ms / 1000.0)
                return orig_hybrid(*args, **kwargs)

            def slow_details(*args, **kwargs):
                time.sleep(slow_sqlite_ms / 1000.0)
                return orig_details(*args, **kwargs)

            hub.store.hybrid_search_memories = slow_hybrid  # type: ignore[method-assign]
            hub.store.search_turn_details = slow_details  # type: ignore[method-assign]

        health = QQHealth()
        health.INTERVAL = 0.05
        health.start()
        trace: dict[str, Any] = {}
        t0 = time.perf_counter()
        try:
            res = await hub.chat_turn(
                channel="qq_private",
                scope_key=scope,
                scope_type="private",
                scope_name="合成私聊",
                sender_id="bench_owner",
                sender_label="主人",
                is_owner=True,
                text="还记得上次下大雨帆布鞋湿透和图书馆借书的事吗？",
                turn_trace=trace,
            )
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            await asyncio.sleep(0.06)
            hsnap = health.snapshot()
            return {
                "recall_ms": trace.get("recall_ms", 0.0),
                "total_ms": total_ms,
                "embedding_http_requests": server.requests - req_before,
                "vector_used": res["vector_search"]["used"],
                "recalled_memories_count": res["recalled_memories"],
                "breaker_cooling": not hub.embedding_breaker.allow_request(),
                "event_loop_peak_ms": hsnap["peak_ms"],
                "reply_ok": bool(res["reply"]),
            }
        finally:
            health.stop()
            hub.backend._proc = None
            await hub.close()

    try:
        results["hung_embedding_single_channel"] = await _run_subcase(
            "hung_single", mode="hang", dual_channel=False
        )
        results["dual_channel_fail_hang"] = await _run_subcase(
            "dual_hang", mode="hang", dual_channel=True
        )
        results["dual_channel_http_503"] = await _run_subcase(
            "dual_503", mode="fail_503", dual_channel=True
        )
        results["slow_sqlite_read_250ms"] = await _run_subcase(
            "slow_sqlite", mode="ok", dual_channel=False, slow_sqlite_ms=250.0
        )
    finally:
        await server.stop()
    return results


# ---------------------------------------------------------------------------
# Scenario 4: 4 consecutive same-session + cross-session concurrency
# ---------------------------------------------------------------------------
async def run_scenario_4_consecutive_and_cross_session(work_dir: Path) -> dict[str, Any]:
    sub_dir = work_dir / "s4_consecutive"
    cfg = _make_config(sub_dir, embedding_enabled=False, decision_enabled=False)
    cfg.qq_private_merge_ms = 0  # Force distinct messages to be queued independently without collapsing all 4 into 1
    cfg.qq_group_merge_ms = 0
    hub = RuntimeHub(cfg, load_persisted=False)
    priv_scope = "private:bench_owner"
    grp_scope = "group:bench_group"
    _seed_synthetic_corpus(hub, priv_scope, num_memories=10, num_turns=6)
    hub.store.add_memory(grp_scope, "群聊话题：周末组织桌游活动。", pinned=True, tier=1, importance=4)
    _install_mock_acp(hub, session_new_ms=30.0, set_model_ms=10.0, draft_full_ms=35.0, draft_delta_ms=15.0)

    # Inject a deterministic slow first recall (350ms) on private message #1 to mirror queue amplification
    orig_hybrid = hub.store.hybrid_search_memories
    hybrid_calls = 0

    def slow_first_hybrid(*args, **kwargs):
        nonlocal hybrid_calls
        hybrid_calls += 1
        if hybrid_calls == 1:
            time.sleep(0.35)
        return orig_hybrid(*args, **kwargs)

    hub.store.hybrid_search_memories = slow_first_hybrid  # type: ignore[method-assign]

    # Track prompts sent per scope to verify strict cross-session isolation
    orig_rpc = hub.backend._rpc_call
    prompts_by_sid: dict[str, list[str]] = {}

    async def spying_rpc(method, params, **kwargs):
        if method == "session/prompt":
            sid = str(params.get("sessionId") or "")
            txt = "".join(str(b.get("text") or "") for b in (params.get("prompt") or []) if isinstance(b, dict))
            prompts_by_sid.setdefault(sid, []).append(txt)
        return await orig_rpc(method, params, **kwargs)

    hub.backend._rpc_call = spying_rpc  # type: ignore[method-assign]

    # Prepare local synthetic PNG for image turn
    img_path = sub_dir / "sample.png"
    img_path.write_bytes(TINY_PNG_BYTES)

    # Construct DafeiyuLiteClient without network login
    delivered_log: list[dict[str, Any]] = []
    sent_seq = 0

    async def fake_send_text(message, text, *, sequence=1, **kwargs):
        nonlocal sent_seq
        sent_seq += 1
        delivered_log.append({"msg_id": getattr(message, "id", ""), "text": text, "seq": sequence})
        return Receipt(content=text, msg_id=f"sent-{sent_seq}", ref_idx=f"idx-{sent_seq}")

    async def fake_download_images(_token, urls, folder: Path):
        out = []
        for idx, _u in enumerate(urls):
            p = folder / f"img_{idx}.png"
            p.write_bytes(TINY_PNG_BYTES)
            out.append(p)
        return out

    with patch.dict(
        os.environ,
        {
            "QQ_OWNER_PRIVATE_OPENID": "bench_owner",
            "QQ_OWNER_GROUP_OPENID": "bench_owner_grp",
            "QQ_GROUP_OPENID": "bench_group",
            "QQ_GROUP_NAME": "合成测试群",
        },
        clear=False,
    ):
        client = DafeiyuLiteClient(
            hub, intents=botpy.Intents(public_messages=True), bot_log=False, ext_handlers=False
        )
        client.hub.qq_ready = True

        def make_msg(mid: str, content: str, *, group: bool = False):
            ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
            author = SimpleNamespace(
                user_openid="" if group else "bench_owner",
                member_openid="peer_member_1" if group else "",
            )
            return SimpleNamespace(
                id=mid,
                content=content,
                timestamp=ts,
                author=author,
                group_openid="bench_group" if group else "",
            )

        with patch("dafeiyu_lite.bot.send_text", side_effect=fake_send_text), patch(
            "dafeiyu_lite.bot.download_images", side_effect=fake_download_images
        ):
            try:
                # Fire 4 consecutive same-session private messages + 1 duplicate replay + 1 cross-session group message
                t_start = time.perf_counter()
                m1 = make_msg("priv-1", "第1条：帮我回忆一下帆布鞋和图书馆的事")
                m2 = make_msg("priv-2", "第2条：另外咖啡机今天怎么样")
                m2_dup = make_msg("priv-2", "第2条：另外咖啡机今天怎么样")  # exact replay
                m3_quote = make_msg("priv-3", "第3条：引用刚才那句接着聊")
                m4_img = make_msg("priv-4", "第4条：看看这张图片")
                g1 = make_msg("grp-1", "群聊并发消息：周末桌游准备好了吗", group=True)

                t1 = asyncio.create_task(client.on_c2c_message_create(m1))
                await asyncio.sleep(0.03)
                t2 = asyncio.create_task(client.on_c2c_message_create(m2))
                t2_dup = asyncio.create_task(client.on_c2c_message_create(m2_dup))
                t_grp = asyncio.create_task(client.on_group_at_message_create(g1))
                await asyncio.sleep(0.03)
                t3 = asyncio.create_task(
                    client.on_c2c_message_create(m3_quote, quoted=True, ref_msg_id="priv-1", ref_raw_text="帆布鞋")
                )
                t4 = asyncio.create_task(
                    client.on_c2c_message_create(m4_img, image_urls=("https://example.invalid/1.png",))
                )
                await asyncio.gather(t1, t2, t2_dup, t_grp, t3, t4)
                # Wait for inbox tasks to drain
                while client._inbox.tasks:
                    await asyncio.gather(*list(client._inbox.tasks.keys()), return_exceptions=True)
                wall_total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

                # Inspect recorded metrics
                turn_rows = []
                for m in list(hub.metrics):
                    turn_rows.append(
                        {
                            "channel": m.channel,
                            "ok": m.ok,
                            "latency_ms": m.latency_ms,
                            "inbox_ms": m.trace.get("inbox_ms"),
                            "queue_ms": m.trace.get("queue_ms"),
                            "recall_ms": m.trace.get("recall_ms"),
                            "qq_total_ms": m.trace.get("qq_total_ms"),
                            "window": m.trace.get("window"),
                            "delivery": m.trace.get("delivery"),
                        }
                    )

                # Check cross-session isolation: group session prompts must NEVER contain private pinned secret ("奶盖")
                grp_sid = hub.backend._sessions.get(grp_scope, "")
                grp_prompts = prompts_by_sid.get(grp_sid, [])
                cross_session_isolated = bool(grp_prompts) and all("奶盖" not in p for p in grp_prompts)

                # Check cancel + clean recovery
                cancel_gate = asyncio.Event()
                orig_rpc_for_cancel = hub.backend._rpc_call

                async def cancellable_rpc(method, params, **kwargs):
                    if method == "session/prompt":
                        cancel_gate.set()
                        await asyncio.sleep(5.0)
                    return await orig_rpc_for_cancel(method, params, **kwargs)

                hub.backend._rpc_call = cancellable_rpc  # type: ignore[method-assign]
                cancel_task = asyncio.create_task(
                    hub.chat_turn(
                        channel="qq_private",
                        scope_key=priv_scope,
                        scope_type="private",
                        scope_name="合成私聊",
                        sender_id="bench_owner",
                        sender_label="主人",
                        is_owner=True,
                        text="将会被取消的一轮",
                    )
                )
                await asyncio.wait_for(cancel_gate.wait(), timeout=2.0)
                cancel_task.cancel()
                cancelled_cleanly = False
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    cancelled_cleanly = True

                # Restore RPC and verify recovery turn succeeds with full context
                hub.backend._rpc_call = orig_rpc_for_cancel  # type: ignore[method-assign]
                rec_res = await hub.chat_turn(
                    channel="qq_private",
                    scope_key=priv_scope,
                    scope_type="private",
                    scope_name="合成私聊",
                    sender_id="bench_owner",
                    sender_label="主人",
                    is_owner=True,
                    text="取消后恢复测试",
                )
                cancel_recovered = bool(cancelled_cleanly and rec_res["reply"] and not hub.limiter.lock.locked())

                return {
                    "scenario": "consecutive_4_and_cross_session",
                    "wall_total_ms": wall_total_ms,
                    "delivery_order_msg_ids": [d["msg_id"] for d in delivered_log],
                    "delivered_count": len(delivered_log),
                    "duplicates_ignored": hub.qq_health.counts.duplicates,
                    "cross_session_isolated": cross_session_isolated,
                    "cancel_recovered": cancel_recovered,
                    "cancel_recovery_window_mode": rec_res["window"]["mode"],
                    "turns": turn_rows,
                }
            finally:
                await client._inbox.close()
                hub.backend._proc = None
                await hub.close()


# ---------------------------------------------------------------------------
# Scenario 5: Small-host load batch (>=20 iterations per workload)
# ---------------------------------------------------------------------------
async def run_scenario_5_small_host_load_batch(work_dir: Path, *, iterations: int = 20) -> dict[str, Any]:
    iters = max(20, int(iterations))
    tracemalloc.start()
    counters_before = _read_windows_process_counters()

    # Group 1: warm_delta_turn
    warm_samples: list[float] = []
    warm_failures = 0
    scope = "private:bench_load"
    cfg_warm = _make_config(work_dir / "s5_warm", embedding_enabled=False, decision_enabled=False)
    cfg_warm.window_max_turns = 100
    cfg_warm.window_max_tokens = 60000
    hub_warm = RuntimeHub(cfg_warm, load_persisted=False)
    _seed_synthetic_corpus(hub_warm, scope, num_memories=36, num_turns=40)
    _install_mock_acp(hub_warm, session_new_ms=30.0, set_model_ms=10.0, draft_full_ms=30.0, draft_delta_ms=12.0, tokens_per_turn=200)
    try:
        # Warmup turn
        await hub_warm.chat_turn(
            channel="qq_private", scope_key=scope, scope_type="private", scope_name="合成私聊",
            sender_id="bench_owner", sender_label="主人", is_owner=True, text="预热首轮聊聊帆布鞋",
        )
        for i in range(iters):
            t0 = time.perf_counter()
            try:
                res = await hub_warm.chat_turn(
                    channel="qq_private", scope_key=scope, scope_type="private", scope_name="合成私聊",
                    sender_id="bench_owner", sender_label="主人", is_owner=True,
                    text=f"热窗测试#{i}: 聊聊图书馆和咖啡机",
                )
                assert res["window"]["mode"] == "delta"
            except Exception:
                warm_failures += 1
            warm_samples.append((time.perf_counter() - t0) * 1000.0)
    finally:
        hub_warm.backend._proc = None
        await hub_warm.close()

    # Group 2: cold_full_turn
    cold_samples: list[float] = []
    cold_failures = 0
    cfg_cold = _make_config(work_dir / "s5_cold", embedding_enabled=False, decision_enabled=False)
    hub_cold = RuntimeHub(cfg_cold, load_persisted=False)
    _seed_synthetic_corpus(hub_cold, scope, num_memories=36, num_turns=40)
    _install_mock_acp(hub_cold, session_new_ms=30.0, set_model_ms=10.0, draft_full_ms=30.0, draft_delta_ms=12.0)
    try:
        for i in range(iters):
            await hub_cold.backend.reset_scope(scope)
            t0 = time.perf_counter()
            try:
                res = await hub_cold.chat_turn(
                    channel="qq_private", scope_key=scope, scope_type="private", scope_name="合成私聊",
                    sender_id="bench_owner", sender_label="主人", is_owner=True,
                    text=f"冷窗测试#{i}: 聊聊帆布鞋和奶盖",
                )
                assert res["window"]["mode"] == "full"
            except Exception:
                cold_failures += 1
            cold_samples.append((time.perf_counter() - t0) * 1000.0)
    finally:
        hub_cold.backend._proc = None
        await hub_cold.close()

    # Group 3: recall_degraded_turn (loopback HTTP 503 + FTS5 + pinned fallback)
    server = LoopbackEmbeddingServer(dim=16)
    url = await server.start()
    server.mode = "fail_503"
    degraded_samples: list[float] = []
    degraded_failures = 0
    cfg_deg = _make_config(work_dir / "s5_degraded", embedding_enabled=True, decision_enabled=False)
    ApiSecretStore(cfg_deg.api_secrets_path).update(ai_studio_api_key="test-ai-studio-synthetic-key-0003")
    hub_deg = RuntimeHub(cfg_deg, load_persisted=False)
    hub_deg.embedding_client.endpoint_override = url
    _seed_synthetic_corpus(hub_deg, scope, num_memories=36, num_turns=40)
    _install_mock_acp(hub_deg, session_new_ms=20.0, set_model_ms=5.0, draft_full_ms=20.0, draft_delta_ms=10.0)
    try:
        for i in range(iters):
            hub_deg.embedding_breaker.record_success()
            t0 = time.perf_counter()
            try:
                res = await hub_deg.chat_turn(
                    channel="qq_private", scope_key=scope, scope_type="private", scope_name="合成私聊",
                    sender_id="bench_owner", sender_label="主人", is_owner=True,
                    text=f"降级召回#{i}: 下大雨帆布鞋图书馆",
                )
                assert res["recalled_memories"] > 0
            except Exception:
                degraded_failures += 1
            degraded_samples.append((time.perf_counter() - t0) * 1000.0)
    finally:
        hub_deg.backend._proc = None
        await hub_deg.close()
        await server.stop()

    # Group 4: burst_4msg_same_session (queue vs processing latency)
    burst_queue_samples: list[float] = []
    burst_proc_samples: list[float] = []
    burst_total_samples: list[float] = []
    burst_failures = 0
    cfg_burst = _make_config(work_dir / "s5_burst", embedding_enabled=False, decision_enabled=False)
    cfg_burst.window_max_turns = 100
    cfg_burst.window_max_tokens = 60000
    hub_burst = RuntimeHub(cfg_burst, load_persisted=False)
    _seed_synthetic_corpus(hub_burst, scope, num_memories=24, num_turns=20)
    _install_mock_acp(hub_burst, session_new_ms=20.0, set_model_ms=5.0, draft_full_ms=20.0, draft_delta_ms=10.0, tokens_per_turn=150)
    try:
        for b in range(iters):
            traces = [{} for _ in range(4)]

            async def _one(idx: int):
                t0 = time.perf_counter()
                await hub_burst.chat_turn(
                    channel="qq_private", scope_key=scope, scope_type="private", scope_name="合成私聊",
                    sender_id="bench_owner", sender_label="主人", is_owner=True,
                    text=f"连发批次{b}-消息{idx}: 聊聊咖啡机和旅行",
                    turn_trace=traces[idx],
                )
                return (time.perf_counter() - t0) * 1000.0

            try:
                totals = await asyncio.gather(*[_one(i) for i in range(4)])
                for i, tot in enumerate(totals):
                    q_ms = float(traces[i].get("queue_ms") or 0.0)
                    burst_queue_samples.append(q_ms)
                    burst_proc_samples.append(max(0.0, tot - q_ms))
                    burst_total_samples.append(tot)
            except Exception:
                burst_failures += 1
    finally:
        hub_burst.backend._proc = None
        await hub_burst.close()

    counters_after = _read_windows_process_counters()
    _curr_tm, peak_tm = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "scenario": "small_host_load_batch",
        "simulation_platform": "windows_offline_simulation",
        "platform_note": (
            "Windows offline simulation with synthetic corpus and mock ACP/embedding; "
            "not directly comparable to Linux e2-micro cgroup memory/major-pagefault telemetry. "
            "No outlier samples excluded."
        ),
        "iterations_per_group": iters,
        "groups": {
            "warm_delta_turn": _summarize_samples(warm_samples, failures=warm_failures),
            "cold_full_turn": _summarize_samples(cold_samples, failures=cold_failures),
            "recall_degraded_turn": _summarize_samples(degraded_samples, failures=degraded_failures),
            "burst_4msg_total": _summarize_samples(burst_total_samples, failures=burst_failures),
            "burst_4msg_queue_ms": _summarize_samples(burst_queue_samples, failures=burst_failures),
            "burst_4msg_processing_ms": _summarize_samples(burst_proc_samples, failures=burst_failures),
        },
        "process_resources": {
            "platform": counters_after.get("platform"),
            "working_set_mb": round(counters_after.get("working_set_bytes", 0) / (1024 * 1024), 2),
            "peak_working_set_mb": round(counters_after.get("peak_working_set_bytes", 0) / (1024 * 1024), 2),
            "pagefile_mb": round(counters_after.get("pagefile_bytes", 0) / (1024 * 1024), 2),
            "page_fault_delta": counters_after.get("page_fault_count", 0) - counters_before.get("page_fault_count", 0),
            "io_read_ops_delta": counters_after.get("io_read_ops", 0) - counters_before.get("io_read_ops", 0),
            "io_write_ops_delta": counters_after.get("io_write_ops", 0) - counters_before.get("io_write_ops", 0),
            "io_read_kb_delta": round((counters_after.get("io_read_bytes", 0) - counters_before.get("io_read_bytes", 0)) / 1024.0, 2),
            "io_write_kb_delta": round((counters_after.get("io_write_bytes", 0) - counters_before.get("io_write_bytes", 0)) / 1024.0, 2),
            "python_tracemalloc_peak_kb": round(peak_tm / 1024.0, 2),
        },
    }


# ---------------------------------------------------------------------------
# Scenario 6: Status & RSI endpoint SQLite & Git subprocess counts
# ---------------------------------------------------------------------------
@contextmanager
def _instrument_sqlite_and_git():
    counts: dict[str, int] = {
        "sqlite_connections": 0,
        "sql_total": 0,
        "sql_select": 0,
        "sql_ddl": 0,
        "sql_pragma": 0,
        "sql_write": 0,
        "git_subprocesses": 0,
    }
    real_connect = sqlite3.connect
    real_sub_popen = subprocess.Popen

    def _classify_sql(sql: str) -> None:
        counts["sql_total"] += 1
        head = " ".join((sql or "").strip().split()[:2]).upper()
        if head.startswith("SELECT") or head.startswith("WITH"):
            counts["sql_select"] += 1
        elif head.startswith("CREATE ") or head.startswith("ALTER ") or head.startswith("DROP "):
            counts["sql_ddl"] += 1
        elif head.startswith("PRAGMA"):
            counts["sql_pragma"] += 1
        elif head.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            counts["sql_write"] += 1

    def _is_git_cmd(args: Any) -> bool:
        if isinstance(args, (list, tuple)) and args:
            exe = str(args[0]).lower()
            return exe == "git" or exe.endswith("\\git.exe") or exe.endswith("/git")
        if isinstance(args, str):
            return args.strip().lower().startswith("git ")
        return False

    class CountingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            _classify_sql(sql)
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql, *args, **kwargs):
            _classify_sql(sql)
            return super().executemany(sql, *args, **kwargs)

        def executescript(self, sql_script):
            for stmt in (sql_script or "").split(";"):
                if stmt.strip():
                    _classify_sql(stmt)
            return super().executescript(sql_script)

    def wrapped_connect(*args, **kwargs):
        counts["sqlite_connections"] += 1
        kwargs.setdefault("factory", CountingConnection)
        return real_connect(*args, **kwargs)

    def wrapped_popen(args, *pargs, **kwargs):
        if _is_git_cmd(args):
            counts["git_subprocesses"] += 1
        return real_sub_popen(args, *pargs, **kwargs)

    with patch("sqlite3.connect", side_effect=wrapped_connect), patch(
        "subprocess.Popen", side_effect=wrapped_popen
    ):
        yield counts


async def run_scenario_6_status_and_rsi(work_dir: Path) -> dict[str, Any]:
    sub_dir = work_dir / "s6_status_rsi"
    cfg = _make_config(sub_dir, embedding_enabled=False, decision_enabled=False)
    hub = RuntimeHub(cfg, load_persisted=False)
    _seed_synthetic_corpus(hub, "private:bench_status", num_memories=20, num_turns=20)
    _install_mock_acp(hub)

    # Seed RSI ledger + service in isolated directory
    rsi_out = sub_dir / "rsi_lab"
    ledger = RsiLedger(rsi_out / "ledger.sqlite3")
    exp_id = ledger.start_experiment(
        ticket_id="ticket-bench-1",
        category="bugfix",
        title="Synthetic RSI experiment",
        base_sha="3dff4c0",
        model_id="gemini-4-neon-low",
        meta_policy_id="m1_structured_surgical",
    )
    cand = CandidateRecord(
        candidate_id="cand-bench-1",
        experiment_id=exp_id,
        ticket_id="ticket-bench-1",
        author_meta_policy_id="m1_structured_surgical",
        model_id="gemini-4-neon-low",
        round_index=1,
        patch_sha256="a" * 64,
        state=CandidateState.ACCEPTED,
        hypothesis="synthetic",
        rationale="synthetic",
        diff_text="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
        changed_files=("x.py",),
        diff_lines=2,
        eval_report=None,
    )
    ledger.record_candidate(cand)
    ledger.finish_experiment(experiment_id=exp_id, status="accepted", accepted_candidate_id="cand-bench-1", rounds_used=1)

    rsi_svc = RsiWebService(hub, repo_root=REPO_ROOT, out_dir=rsi_out)

    try:
        # Measure ordinary /api/status (get_status_snapshot)
        with _instrument_sqlite_and_git() as status_counts:
            t0 = time.perf_counter()
            snap = hub.get_status_snapshot()
            status_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Measure 5 consecutive calls to detect whether caching reduces repeated overhead
        with _instrument_sqlite_and_git() as status_5x_counts:
            t0 = time.perf_counter()
            for _ in range(5):
                hub.get_status_snapshot()
            status_5x_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Measure /api/rsi/status (rsi_svc.get_status)
        with _instrument_sqlite_and_git() as rsi_counts:
            t0 = time.perf_counter()
            rsi_snap = rsi_svc.get_status()
            rsi_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        with _instrument_sqlite_and_git() as rsi_5x_counts:
            t0 = time.perf_counter()
            for _ in range(5):
                rsi_svc.get_status()
            rsi_5x_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        return {
            "scenario": "status_and_rsi_overhead",
            "api_status_single": {
                "latency_ms": status_ms,
                "version": snap.get("version"),
                **status_counts,
            },
            "api_status_5x_total": {
                "latency_ms": status_5x_ms,
                **status_5x_counts,
            },
            "api_rsi_status_single": {
                "latency_ms": rsi_ms,
                "experiments_count": (rsi_snap.get("ledger") or {}).get("experiments_count", 0),
                **rsi_counts,
            },
            "api_rsi_status_5x_total": {
                "latency_ms": rsi_5x_ms,
                **rsi_5x_counts,
            },
        }
    finally:
        await rsi_svc.close()
        hub.backend._proc = None
        await hub.close()


async def run_scenario_7_window_prewarm_abc(iterations: int = 20) -> dict[str, Any]:
    """Compare Group A (P0 only), Group B (P0 + local prep), and Group C (P0 + silent prewarm)."""
    try:
        import dafeiyu_lite.context_prewarm  # noqa: F401
        from tests.test_context_prewarm import run_abc_window_experiment
    except Exception:
        return {
            "scenario": "window_prewarm_abc",
            "supported": False,
            "note": "context_prewarm module not present on this revision (baseline).",
        }
    n = max(20, int(iterations))
    groups = await run_abc_window_experiment(iterations=n, invalidation_rate=0.25)
    return {
        "scenario": "window_prewarm_abc",
        "supported": True,
        "iterations_per_group": n,
        "invalidation_rate": 0.25,
        "simulation_note": "Offline synthetic ACP A/B/C comparison; Group C remains default OFF until real-model cache benefit is verified.",
        "groups": groups,
    }


async def run_all(args: argparse.Namespace) -> dict[str, Any]:
    git_info = _git_head_info(REPO_ROOT)
    temp_base = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    Path(temp_base).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dafeiyu-bench-v0540-", dir=temp_base) as tmp:
        work_dir = Path(tmp)
        s1 = await run_scenario_1_idle_window_lifecycle(work_dir)
        s2 = await run_scenario_2_quota_hang(work_dir, quota_hang_sec=args.quota_hang_sec)
        s3 = await run_scenario_3_recall_timeout(work_dir, recall_hang_sec=args.recall_hang_sec)
        s4 = await run_scenario_4_consecutive_and_cross_session(work_dir)
        s5 = await run_scenario_5_small_host_load_batch(work_dir, iterations=args.iterations)
        s6 = await run_scenario_6_status_and_rsi(work_dir)
        s7 = await run_scenario_7_window_prewarm_abc(iterations=args.iterations)

    return {
        "schema_version": "v0.54.0-benchmark-1",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "app_version": dafeiyu_lite.__version__,
        "git": git_info,
        "environment": {
            "os": platform.platform(),
            "python": sys.version.split()[0],
            "simulation_mode": "windows_offline_simulation" if os.name == "nt" else "offline_simulation",
            "warning": "Offline synthetic benchmark using controllable clock and loopback/mock endpoints.",
        },
        "parameters": {
            "iterations": max(20, int(args.iterations)),
            "quota_hang_sec": float(args.quota_hang_sec),
            "recall_hang_sec": float(args.recall_hang_sec),
        },
        "scenarios": {
            "1_idle_window_lifecycle": s1,
            "2_quota_30s_hang": s2,
            "3_recall_timeout": s3,
            "4_consecutive_4_and_cross_session": s4,
            "5_small_host_load_batch": s5,
            "6_status_and_rsi_overhead": s6,
            "7_window_prewarm_abc": s7,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="dafeiyu-lite v0.54.0 offline benchmark harness")
    parser.add_argument("--output", "-o", type=str, default="", help="Write JSON report to this path")
    parser.add_argument("--iterations", type=int, default=20, help="Iterations per load-batch group (>=20)")
    parser.add_argument("--quota-hang-sec", type=float, default=0.6, help="Simulated quota hang duration in seconds")
    parser.add_argument("--recall-hang-sec", type=float, default=6.0, help="Loopback embedding hang duration in seconds")
    args = parser.parse_args()

    report = asyncio.run(run_all(args))
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8", newline="\n")
        print(f"Wrote benchmark report to {out_path}", flush=True)
    else:
        print(text, flush=True)


if __name__ == "__main__":
    main()
