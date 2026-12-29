"""单轮推理账本与单调时钟阶段观测。只记录允许的数值与枚举阶段，不保存提示、用户标识、密钥或模型原始回复。"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import math
import statistics
import time
from typing import Any

_calls: ContextVar[tuple[int, list[dict]] | None] = ContextVar("inference_calls", default=None)
_stream: ContextVar[tuple[dict, float] | None] = ContextVar("inference_stream", default=None)
_trace_ctx: ContextVar[tuple[int, dict] | None] = ContextVar("inference_trace", default=None)

# 允许记录的阶段白名单（统一使用单调时钟毫秒值，杜绝任意自由文本进入账本）
MODEL_REQUEST_STAGES: frozenset[str] = frozenset({
    "vector_call",
    "session_new",
    "session_set_model",
    "generate",
    "preflight",
    "postflight",
})

LOCAL_SCHEDULING_STAGES: frozenset[str] = frozenset({
    "receive",
    "batch_wait",
    "chat_lock",
    "quota_wait",
    "sqlite_read",
    "fts_search",
    "episode_recall",
    "review",
    "send_confirm",
})

ALL_OBSERVABILITY_STAGES: frozenset[str] = (
    MODEL_REQUEST_STAGES | LOCAL_SCHEDULING_STAGES | frozenset({"first_text"})
)

# 与 backends.window.WindowSwitchReason 对齐的允许值集合（避免循环导入）
ALLOWED_SWITCH_REASONS: frozenset[str] = frozenset({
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
})


def _clean_ms(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        return None
    return round(f, 2)


def _current_task_id() -> int | None:
    try:
        return id(asyncio.current_task())
    except RuntimeError:
        return None


def _resolve_active_trace(trace: dict | None = None) -> dict | None:
    if trace is not None:
        return trace
    active = _trace_ctx.get()
    if active is None:
        return None
    tid = _current_task_id()
    if tid is not None and active[0] != tid:
        return None
    return active[1]


@asynccontextmanager
async def capture_calls(trace: dict):
    calls: list[dict] = []
    trace["calls"] = calls
    trace.setdefault("stages_ms", {})
    trace.setdefault("stage_counts", {})
    task_id = id(asyncio.current_task())
    token = _calls.set((task_id, calls))
    trace_token = _trace_ctx.set((task_id, trace))
    try:
        yield
    finally:
        _trace_ctx.reset(trace_token)
        _calls.reset(token)


def record_stage_ms(
    stage: str,
    ms: float,
    *,
    count: int = 1,
    trace: dict | None = None,
    replace: bool = False,
) -> None:
    """向当前轮次账本记录单调时钟阶段耗时（毫秒）。仅接受白名单阶段名与非负有限数值。"""
    if stage not in ALL_OBSERVABILITY_STAGES:
        return
    clean = _clean_ms(ms)
    if clean is None:
        return
    target = _resolve_active_trace(trace)
    if target is None:
        return
    stages = target.setdefault("stages_ms", {})
    counts = target.setdefault("stage_counts", {})
    if replace or stage not in stages:
        stages[stage] = clean
        counts[stage] = max(0, int(count))
    else:
        stages[stage] = round(float(stages[stage]) + clean, 2)
        counts[stage] = int(counts.get(stage, 0)) + max(0, int(count))


@contextmanager
def measure_stage(stage: str, *, trace: dict | None = None):
    """基于单调时钟 time.perf_counter() 的同步/异步通用阶段计时上下文。"""
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        record_stage_ms(stage, elapsed_ms, count=1, trace=trace)


def first_text(text: str) -> None:
    active = _stream.get()
    if active and text and active[0].get("first_text_ms") is None:
        active[0]["first_text_ms"] = round((time.perf_counter() - active[1]) * 1000, 2)


def token_counts(usage: dict, *, codex: bool = False) -> dict:
    # Codex total 是线程累计值；ACP 的 totalTokens 用于窗口水位，不能充当单次输入。
    raw = usage.get("last") if codex and isinstance(usage, dict) else usage
    raw = raw if isinstance(raw, dict) else {}

    def count(*keys):
        for key in keys:
            n = raw.get(key)
            if type(n) is int and n >= 0:
                return n
        return None

    return {
        "input": count("inputTokens", "input_tokens", "promptTokenCount", "total_input_tokens", "totalInputTokens"),
        "output": count("outputTokens", "output_tokens", "candidatesTokenCount"),
        "cached": count("cachedInputTokens", "cached_input_tokens", "cachedContentTokenCount", "cachedReadTokens"),
    }


@contextmanager
def measure_call(stage: str, *, mode: str = "", chars: int = 0, images: int = 0,
                 opened: bool = False, fallback: bool = False):
    """在客户端确定实际请求后计时。重试、失败分别占一行。"""
    row = {"stage": stage, "ok": False, "ms": None}
    if mode:
        row.update(mode=mode, chars=chars, images=images, opened=opened, fallback=fallback)
    calls = _calls.get()
    # 创建后台整理任务会继承 ContextVar，禁止它继续改写已完成的聊天账本。
    tid = _current_task_id()
    if calls is not None and (tid is None or calls[0] == tid):
        calls[1].append(row)
    start = time.perf_counter()
    token = _stream.set((row, start))
    try:
        yield row
        row["ok"] = row.get("status", 200) == 200
    finally:
        _stream.reset(token)
        row["ms"] = round((time.perf_counter() - start) * 1000, 2)


def summarize_calls(calls: list[dict]) -> dict:
    """任一次缺失就不给该列报总量。调用行仍保留可用的分项。"""
    totals = {}
    for group, stages in (("main", {"draft", "followup", "rewrite"}),
                          ("decision", {"preflight", "postflight"}),
                          ("embedding", {"query", "document"})):
        rows = [r for r in calls if r["stage"] in stages]
        data = {"requests": len(rows), "ms": round(sum(r["ms"] or 0 for r in rows), 2)}
        for field in ("input", "output", "cached") if group == "main" else ("input",):
            values = [r.get(field) for r in rows]
            data[field] = sum(values) if values and None not in values else None
        if group == "main":
            data["chars"] = sum(r["chars"] for r in rows)
        totals[group] = data
    return totals


def finalize_trace_stages(trace: dict) -> dict[str, Any]:
    """汇总单轮所有单调时钟阶段，并严格分离模型请求耗时与本机调度延迟。"""
    calls = trace.get("calls") if isinstance(trace.get("calls"), list) else []
    stages = trace.setdefault("stages_ms", {})
    counts = trace.setdefault("stage_counts", {})

    # 1. 模型调用明细（来自 measure_call）：生成、首字、向量调用与重试、前后决策
    main_calls = [c for c in calls if c.get("stage") in {"draft", "followup", "rewrite"}]
    emb_calls = [c for c in calls if c.get("stage") in {"query", "document"}]
    pre_calls = [c for c in calls if c.get("stage") == "preflight"]
    post_calls = [c for c in calls if c.get("stage") == "postflight"]

    if main_calls:
        gen_ms = round(sum(float(c.get("ms") or 0.0) for c in main_calls), 2)
        stages["generate"] = gen_ms
        counts["generate"] = len(main_calls)
        draft_first = next(
            (c.get("first_text_ms") for c in main_calls if c.get("stage") == "draft" and c.get("first_text_ms") is not None),
            None,
        )
        if draft_first is not None:
            clean_ft = _clean_ms(draft_first)
            if clean_ft is not None:
                stages["first_text"] = clean_ft
                counts["first_text"] = 1
                trace["first_text_ms"] = clean_ft

    if emb_calls:
        emb_ms = round(sum(float(c.get("ms") or 0.0) for c in emb_calls), 2)
        if "vector_call" not in stages:
            stages["vector_call"] = emb_ms
        counts["vector_call"] = len(emb_calls)
        trace["vector_retries"] = max(0, len(emb_calls) - 1)

    if pre_calls:
        stages["preflight"] = round(sum(float(c.get("ms") or 0.0) for c in pre_calls), 2)
        counts["preflight"] = len(pre_calls)
    if post_calls:
        stages["postflight"] = round(sum(float(c.get("ms") or 0.0) for c in post_calls), 2)
        counts["postflight"] = len(post_calls)

    # 2. 兼容已有 inbox_ms / queue_ms 字段，补齐 batch_wait 与 chat_lock 阶段
    if "batch_wait" not in stages and (bw := _clean_ms(trace.get("inbox_ms"))) is not None:
        stages["batch_wait"] = bw
        counts.setdefault("batch_wait", 1)
    if "chat_lock" not in stages and (ql := _clean_ms(trace.get("queue_ms"))) is not None:
        stages["chat_lock"] = ql
        counts.setdefault("chat_lock", 1)

    # 3. 严格分离：模型/外部网络请求耗时 vs 本机调度与本地 I/O 延迟
    model_request_ms = round(
        sum(float(stages.get(k) or 0.0) for k in ("session_new", "session_set_model", "generate", "vector_call", "preflight", "postflight")),
        2,
    )
    # review 阶段外层包裹可能包含 postflight 模型请求，计算本机调度耗时时扣除 postflight 避免重复归因
    review_local_ms = max(0.0, float(stages.get("review") or 0.0) - float(stages.get("postflight") or 0.0))
    local_scheduling_ms = round(
        sum(
            float(stages.get(k) or 0.0)
            for k in ("receive", "batch_wait", "chat_lock", "quota_wait", "sqlite_read", "fts_search", "episode_recall", "send_confirm")
        )
        + review_local_ms,
        2,
    )

    trace["model_request_ms"] = model_request_ms
    trace["local_scheduling_ms"] = local_scheduling_ms
    return {
        "stages_ms": dict(stages),
        "stage_counts": dict(counts),
        "model_request_ms": model_request_ms,
        "local_scheduling_ms": local_scheduling_ms,
        "first_text_ms": trace.get("first_text_ms"),
    }


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 2)


def _dist_summary(ring: deque[float]) -> dict[str, Any]:
    if not ring:
        return {"count": 0, "median_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    vals = list(ring)
    return {
        "count": len(vals),
        "median_ms": round(statistics.median(vals), 2),
        "p95_ms": _percentile(vals, 95.0),
        "max_ms": round(max(vals), 2),
    }


class BoundedObservabilityStats:
    """有界后台观测聚合器：固定内存上限，仅保存数值分布与白名单枚举计数，零 PII/零密钥。"""

    def __init__(self, *, max_samples: int = 200) -> None:
        self.max_samples = max(10, min(1000, int(max_samples)))
        self._turns_total: int = 0
        self._turns_ok: int = 0
        self._turns_failed: int = 0
        self._switch_reasons: dict[str, int] = {}
        self._stage_samples: dict[str, deque[float]] = {}
        self._model_request_samples: deque[float] = deque(maxlen=self.max_samples)
        self._local_scheduling_samples: deque[float] = deque(maxlen=self.max_samples)
        self._first_text_samples: deque[float] = deque(maxlen=self.max_samples)

    def record_switch_reason(self, reason: object) -> str:
        raw = str(reason.value if hasattr(reason, "value") else (reason or "")).strip().lower()
        key = raw if raw in ALLOWED_SWITCH_REASONS else "unknown"
        self._switch_reasons[key] = self._switch_reasons.get(key, 0) + 1
        return key

    def record_stage(self, stage: str, ms: float) -> None:
        if stage not in ALL_OBSERVABILITY_STAGES:
            return
        clean = _clean_ms(ms)
        if clean is None:
            return
        ring = self._stage_samples.get(stage)
        if ring is None:
            ring = deque(maxlen=self.max_samples)
            self._stage_samples[stage] = ring
        ring.append(clean)

    def record_turn(
        self,
        trace: dict[str, Any] | None,
        *,
        switch_reason: object = None,
        ok: bool = True,
    ) -> None:
        self._turns_total += 1
        if ok:
            self._turns_ok += 1
        else:
            self._turns_failed += 1

        if switch_reason is not None:
            self.record_switch_reason(switch_reason)
        elif isinstance(trace, dict) and trace.get("window_switch_reason") is not None:
            self.record_switch_reason(trace.get("window_switch_reason"))

        if not isinstance(trace, dict):
            return
        stages = trace.get("stages_ms")
        if isinstance(stages, dict):
            for k, v in stages.items():
                if k in ALL_OBSERVABILITY_STAGES:
                    clean = _clean_ms(v)
                    if clean is not None:
                        self.record_stage(k, clean)
        if (m_ms := _clean_ms(trace.get("model_request_ms"))) is not None:
            self._model_request_samples.append(m_ms)
        if (l_ms := _clean_ms(trace.get("local_scheduling_ms"))) is not None:
            self._local_scheduling_samples.append(l_ms)
        if (ft_ms := _clean_ms(trace.get("first_text_ms"))) is not None:
            self._first_text_samples.append(ft_ms)

    def snapshot(self) -> dict[str, Any]:
        return {
            "window_cap": self.max_samples,
            "turns_total": self._turns_total,
            "turns_ok": self._turns_ok,
            "turns_failed": self._turns_failed,
            "switch_reasons": dict(sorted(self._switch_reasons.items())),
            "model_request": _dist_summary(self._model_request_samples),
            "local_scheduling": _dist_summary(self._local_scheduling_samples),
            "first_text": _dist_summary(self._first_text_samples),
            "stages": {
                stage: _dist_summary(ring)
                for stage, ring in sorted(self._stage_samples.items())
            },
        }
