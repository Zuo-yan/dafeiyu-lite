"""合成私聊发包回放。只测提示字符与请求次数，无真实推理、缓存或计费数据。"""
from __future__ import annotations

import asyncio
import csv
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.integrations.base import ActionResult
from dafeiyu_lite.runtime_hub import RuntimeHub

SCOPE = "private:fixture"
CLOCK = datetime.datetime(2026, 6, 10, 2, tzinfo=datetime.timezone.utc)
MESSAGES = ["在吗", "猫咪今天又去窗边看鸟了", "它在等谁呢", "哈哈"] * 6
TOOL_TURNS = {6, 18}


async def replay(root: Path, backend: str, strategy: str) -> list[dict]:
    delta = strategy in {"delta", "delta+continuation"}
    config = AppConfig(
        runtime_dir=root, db_path=root / "fixture.db", settings_path=root / "settings.json",
        stickers_manifest_path=root / "empty.json", stickers_dir=root / "stickers",
        extensions_local_dir=root / "extensions", backend=backend,
        incremental_window_enabled=delta, codex_incremental_enabled=delta,
        continuation_delta_enabled=strategy == "delta+continuation",
        decision_enabled=False, embedding_enabled=False, post_review_mode="off",
        web_search_enabled=False, dynamic_routing_mode="fixed", dynamic_effort_enabled=False,
    )
    hub = RuntimeHub(config, load_persisted=False)
    hub.schedule_vector_sync = hub.schedule_scope_compaction = lambda *a, **kw: False
    hub._split_cognition_and_life_notes = lambda **kw: ("合成私聊", "心情平静")
    hub.life.tick = lambda **kw: None
    fixed_day = hub.get_user_now(CLOCK)
    hub.get_user_now = lambda: fixed_day
    hub.store.add_memory(SCOPE, "猫咪叫奶盖，最爱窗边的垫子", pinned=True)
    hub.integrations.execute_op = AsyncMock(return_value=ActionResult(True, "今天晴，二十度", needs_followup=True))
    client = hub.backend
    client._proc = SimpleNamespace(returncode=None)
    client.check_quota = AsyncMock(return_value=(True, QuotaSnapshot(90, 90, 0)))
    client.schedule_deferred_quota_refresh = lambda **kw: False
    frames = []
    for i in range(1, len(MESSAGES) + 1):
        if i in TOOL_TURNS:
            frames.append('{"reply":["我看看"],"integration_op":{"service":"fixture","action":"read"}}')
        frames.append(json.dumps({"reply": ["今天晴，二十度" if i in TOOL_TURNS else "在听呢"]}, ensure_ascii=False))
    if backend == "agy_acp":
        client._open_session = AsyncMock(side_effect=map(str, range(100)))
        client._rpc_call = AsyncMock(side_effect=[({}, text) for text in frames])
    else:
        client._rpc_simple = AsyncMock(side_effect=[{"threadId": str(i)} for i in range(100)])
        client._run_turn = AsyncMock(side_effect=[(text, {}) for text in frames])
    calls = []
    try:
        for i, text in enumerate(MESSAGES, 1):
            if strategy == "fresh":
                await client.reset_scope(SCOPE)
            trace = {}
            await hub.chat_turn(
                channel="qq_private", scope_key=SCOPE, scope_type="private", scope_name="测试",
                sender_id="sample", sender_label="主人", is_owner=True, turn_trace=trace,
                text="查一下模拟天气" if i in TOOL_TURNS else text,
            )
            calls.extend(trace["calls"])
        if len(calls) != len(frames) or hub.integrations.execute_op.await_count != len(TOOL_TURNS):
            raise RuntimeError("回放与预期请求数不符")
        # 按实际生成次数轮换，续答也占一次生成预算。
        cap = 25 if backend == "agy_acp" else 16
        if strategy != "fresh" and [c["generation_index"] for c in calls] != [
            1 + i % cap for i in range(len(frames))
        ]:
            raise RuntimeError("窗口轮换不符合预期")
        return calls
    finally:
        client._proc = None
        await hub.close()


async def main():
    writer = csv.writer(sys.stdout)
    writer.writerow(("backend", "strategy", "requests", "opened", "delta", "prompt_chars", "followup_chars"))
    with patch.dict(os.environ, {}, clear=True), patch("time.time", return_value=CLOCK.timestamp()):
        for backend in ("agy_acp", "codex_app_server"):
            for strategy in ("fresh", "reuse-full", "delta", "delta+continuation"):
                with tempfile.TemporaryDirectory() as root:
                    calls = await replay(Path(root), backend, strategy)
                    writer.writerow((backend, strategy, len(calls), sum(c["opened"] for c in calls),
                                     sum(c["mode"] == "delta" for c in calls), sum(c["chars"] for c in calls),
                                     sum(c["chars"] for c in calls if c["stage"] == "followup")))


if __name__ == "__main__":
    asyncio.run(main())
