"""基于官方 Gemini CLI (`gemini --acp`) 的常驻推理后端。"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import time
from pathlib import Path

from .. import __version__
from ..config import AppConfig
from ..guardrails import QuotaGuard, QuotaSnapshot
from ..persona import parse_model_output
from .base import LLMBackend, ReplyRequest, ReplyResult


class GeminiCliAcpBackend(LLMBackend):
    """常驻未修改官方 `gemini --acp` 进程，通过标准 ACP JSON-RPC 2.0 驱动对话。"""

    backend_name = "gemini_cli_acp"

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.model_id = config.gemini_cli_model or "auto"
        self.quota_guard = QuotaGuard(
            ttl_sec=config.quota_cache_ttl_sec,
            min_five_hour_pct=config.min_five_hour_remaining_pct,
            min_weekly_pct=config.min_weekly_remaining_pct,
        )
        self._proc: asyncio.subprocess.Process | None = None
        self._io_lock = asyncio.Lock()
        self._next_id = 1
        self._sessions: dict[str, str] = {}
        self._session_tokens: dict[str, int] = {}

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    async def start(self) -> None:
        async with self._io_lock:
            await self._ensure_started()

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        if not self.config.gemini_cli_bin:
            raise FileNotFoundError("未找到官方 gemini CLI，请安装 @google/gemini-cli 或配置 GEMINI_CLI_BIN。")
        self.config.ensure_dirs()
        self._sessions.clear()
        self._session_tokens.clear()
        self._proc = await asyncio.create_subprocess_exec(
            self.config.gemini_cli_bin,
            "--acp",
            "--sandbox",
            cwd=str(self.config.gemini_sandbox_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=4 * 1024 * 1024,
        )
        await self._rpc_call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "dafeiyu-lite", "version": __version__},
            },
            timeout=20.0,
        )

    async def close(self) -> None:
        async with self._io_lock:
            await self._terminate_proc()

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._sessions.clear()
        self._session_tokens.clear()
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _write_json(self, payload: dict) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _rpc_call(self, method: str, params: dict, *, timeout: float = 45.0) -> tuple[dict, str]:
        assert self._proc is not None and self._proc.stdout is not None
        rid = self._alloc_id()
        await self._write_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})

        chunks: list[str] = []
        async with asyncio.timeout(timeout):
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    raise RuntimeError(f"gemini --acp 在等待 {method} 时退出")
                msg = json.loads(raw.decode("utf-8", errors="replace"))

                # 合规护栏：纯聊天会话拒绝任何权限申请
                if msg.get("method") == "session/request_permission" and "id" in msg:
                    await self._write_json(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
                    continue

                if msg.get("method") == "session/update":
                    update = (msg.get("params") or {}).get("update") or {}
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        content = update.get("content") or {}
                        if content.get("type") == "text" and isinstance(content.get("text"), str):
                            chunks.append(content["text"])
                    continue

                if msg.get("id") == rid:
                    if "error" in msg and msg["error"] is not None:
                        raise RuntimeError(f"gemini --acp {method} 返回错误: {msg['error']}")
                    return (msg.get("result") or {}), "".join(chunks)

    async def _get_or_create_session(self, scope_key: str, *, force_new: bool = False) -> str:
        tokens = self._session_tokens.get(scope_key, 0)
        if not force_new and scope_key in self._sessions and tokens < self.config.max_session_tokens:
            return self._sessions[scope_key]

        res, _ = await self._rpc_call(
            "session/new",
            {"cwd": str(self.config.gemini_sandbox_dir), "mcpServers": []},
            timeout=20.0,
        )
        sid = res.get("sessionId")
        if not sid:
            raise RuntimeError(f"gemini --acp session/new 未返回 sessionId: {res}")
        if self.model_id and self.model_id != "auto":
            await self._rpc_call(
                "session/set_model",
                {"sessionId": sid, "modelId": self.model_id},
                timeout=15.0,
            )
        self._sessions[scope_key] = sid
        self._session_tokens[scope_key] = 0
        return sid

    async def reset_scope(self, scope_key: str) -> None:
        async with self._io_lock:
            self._sessions.pop(scope_key, None)
            self._session_tokens.pop(scope_key, None)

    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        async def _fetch() -> QuotaSnapshot:
            # Gemini CLI ACP 无单独 usage 子命令，按官方个人配额就绪状态回报并受每小时 RateLimiter 保护
            return QuotaSnapshot(
                five_hour_remaining_pct=100.0,
                weekly_remaining_pct=100.0,
                checked_at=time.monotonic(),
                raw_summary="gemini-cli-acp(由每小时限流与官方配额响应保护)",
            )

        return await self.quota_guard.check(_fetch, force=force)

    @staticmethod
    def _encode_image_block(path: Path) -> dict:
        mime, _ = mimetypes.guess_type(str(path))
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            mime = "image/jpeg"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"type": "image", "data": b64, "mimeType": mime}

    async def generate(self, req: ReplyRequest) -> ReplyResult:
        async with self._io_lock:
            t0 = time.perf_counter()
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    await self._ensure_started()
                    sid = await self._get_or_create_session(
                        req.scope_key,
                        force_new=(req.reset_scope or attempt > 0),
                    )
                    prompt_blocks: list[dict] = [{"type": "text", "text": req.prompt_text}]
                    for img_path in req.images:
                        prompt_blocks.append(self._encode_image_block(Path(img_path)))

                    result, raw_text = await self._rpc_call(
                        "session/prompt",
                        {"sessionId": sid, "prompt": prompt_blocks},
                        timeout=self.config.request_timeout_sec,
                    )
                    usage = result.get("usage") or {}
                    if isinstance(usage.get("totalTokens"), int):
                        self._session_tokens[req.scope_key] = int(usage["totalTokens"])
                    reply, sticker, memory_op = parse_model_output(
                        raw_text,
                        valid_stickers=req.valid_stickers,
                        allow_memory=req.allow_memory,
                        allow_sticker_hint=req.allow_sticker_hint,
                    )
                    return ReplyResult(
                        reply=reply,
                        sticker=sticker,
                        memory_op=memory_op,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        backend_name=self.backend_name,
                        model_name=self.model_id,
                        raw_text=raw_text,
                        usage=usage,
                    )
                except Exception as err:
                    last_err = err
                    if self._proc is None or self._proc.returncode is not None:
                        await self._terminate_proc()
                        continue
                    if attempt == 0:
                        self._sessions.pop(req.scope_key, None)
                        continue
                    raise
            raise RuntimeError(f"gemini --acp 生成失败: {last_err}")
