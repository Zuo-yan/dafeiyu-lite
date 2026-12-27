"""单轮推理账本。只记录允许的数值与阶段，不保存提示、会话标识或响应。"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar


_calls: ContextVar[tuple[int, list[dict]] | None] = ContextVar("inference_calls", default=None)
_stream: ContextVar[tuple[dict, float] | None] = ContextVar("inference_stream", default=None)


@asynccontextmanager
async def capture_calls(trace: dict):
    calls = []
    trace["calls"] = calls
    token = _calls.set((id(asyncio.current_task()), calls))
    try:
        yield
    finally:
        _calls.reset(token)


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
    if calls is not None and calls[0] == id(asyncio.current_task()):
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
