"""推理后端抽象基类与数据结构。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from ..guardrails import QuotaSnapshot


@dataclass(slots=True)
class ReplyRequest:
    """单次生成请求。"""

    scope_key: str
    prompt_text: str
    schema: dict
    images: tuple[Path, ...] = ()
    valid_stickers: tuple[str, ...] = ()
    allow_memory: bool = True
    allow_sticker_hint: bool = False
    reset_scope: bool = False
    model_override: str = ""
    full_prompt_fallback: str = ""
    stage: str = "draft"
    used_fallback: bool = False
    expected_window: object | None = None
    full_prompt_factory: Callable[[], str] | None = field(default=None, repr=False)

    def resolve(self, opened: bool) -> tuple[str, tuple[Path, ...], str]:
        """在 I/O 锁内确认会话代次后再决定正文。只有同轮续答可以省略原图。"""
        delta = bool(self.full_prompt_fallback or self.full_prompt_factory)
        self.used_fallback = opened and delta
        if self.used_fallback:
            text = self.full_prompt_factory() if self.full_prompt_factory else self.full_prompt_fallback
            return text, self.images, "full"
        if delta:
            return self.prompt_text, self.images if self.stage == "draft" else (), "delta"
        return self.prompt_text, self.images, "full"


@dataclass(slots=True)
class ReplyResult:
    """统一结构化回复结果。"""

    reply: str
    sticker: str
    memory_op: dict
    latency_ms: float
    backend_name: str
    model_name: str
    raw_text: str
    usage: dict = field(default_factory=dict)
    web_search_queries: tuple[str, ...] = ()
    reply_bubbles: tuple[str, ...] = ()
    integration_op: dict | None = None


class LLMBackend(ABC):
    """官方 CLI 常驻协议后端接口。"""

    backend_name: str = "base"

    @abstractmethod
    async def start(self) -> None:
        """启动或预热常驻后端进程。"""

    @abstractmethod
    async def close(self) -> None:
        """优雅关闭常驻后端进程。"""

    @abstractmethod
    async def check_quota(self, *, force: bool = False) -> tuple[bool, QuotaSnapshot]:
        """检查当前订阅配额是否健康。"""

    @abstractmethod
    async def reset_scope(self, scope_key: str) -> None:
        """重置指定会话上下文（例如模拟重启或上下文过长轮换）。"""

    @abstractmethod
    async def generate(self, req: ReplyRequest) -> ReplyResult:
        """执行单轮推理并返回清洗后的结构化回复。"""

    async def complete_text(
        self,
        *,
        scope_key: str,
        prompt_text: str,
        schema: dict | None = None,
        model_override: str = "",
        timeout_sec: float | None = None,
        reset_scope: bool = False,
    ) -> tuple[str, str, float, dict]:
        """执行独立轻量文本补全（供后置复核等旁路任务复用常驻后端，默认未实现）。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 complete_text")

    def has_warm_session(
        self,
        scope_key: str,
        *,
        target_model: str,
        persona_hash: str,
        max_age_sec: float,
        max_tokens: int,
        max_turns: int,
    ) -> bool:
        """判断指定作用域是否已存在可安全复用的热窗口（默认不支持增量模式）。"""
        return False

    def get_session_snapshot(self, scope_key: str) -> dict:
        """返回指定作用域当前会话窗口的非敏感状态快照。"""
        return {"warm": False}

    def record_session_injection(
        self,
        scope_key: str,
        *,
        persona_hash: str,
        memory_ids: Iterable[int] = (),
        episode_ids: Iterable[int] = (),
        has_images: bool = False,
        life_hash: str = "",
        stickers_sig: str = "",
        spacetime_date: str = "",
        runtime_sig: str = "",
    ) -> None:
        """记录本轮已成功注入热窗口的记忆/情景 ID 与增量状态指纹，供后续去重。"""
        return None

    def get_session_injected_ids(self, scope_key: str) -> tuple[set[int], set[int]]:
        """返回指定作用域当前热窗口已注入过的 (memory_ids, episode_ids)。"""
        return set(), set()

    def get_session_delta_state(self, scope_key: str) -> dict[str, str]:
        """返回指定作用域当前热窗口最近一次注入的状态指纹（life_hash/stickers_sig/spacetime_date）。"""
        return {}

    def supports_safe_silent_prewarm(self) -> bool:
        """当前后端是否支持在常驻进程内以隔离候选会话执行禁工具零副作用静默预读。"""
        return False

    def preempt_prewarm(self, scope_key: str = "") -> bool:
        """真实用户消息到达时立即抢占或放弃进行中的静默预读（绝不抢占正常回复）。"""
        return False

    def discard_prewarm_candidate(self, scope_key: str) -> object | None:
        """丢弃指定作用域尚未接管的候选预读会话。"""
        return None

    def discard_all_prewarm_candidates(self) -> int:
        """丢弃全部尚未接管的候选预读会话。"""
        return 0

    async def prewarm_candidate_session(
        self,
        *,
        scope_key: str,
        prompt_text: str,
        content_digest: str,
        auth_fingerprint: str,
        persona_hash: str,
        persona_version_hash: str,
        pinned_memories_hash: str,
        recent_turns_digest: str,
        injected_memory_ids: Iterable[int] = (),
        memory_versions: dict[int, tuple[float, int, int]] | None = None,
        model_override: str = "",
        timeout_sec: float = 12.0,
    ) -> object:
        """在隔离候选会话中执行静默预读，默认后端不支持。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现安全静默预读")

    async def try_promote_prewarm_candidate(
        self,
        scope_key: str,
        *,
        expected_model: str,
        expected_auth_fingerprint: str,
        expected_persona_hash: str,
        expected_persona_version_hash: str,
        expected_pinned_hash: str,
        expected_content_digest: str,
        expected_recent_turns_digest: str,
        max_age_sec: float = 0.0,
        now_ts: float | None = None,
    ) -> tuple[bool, str, object | None]:
        """原子校验并接管已完成的隔离候选预读会话；任一条件不符时丢弃并返回原因。"""
        return False, "unsupported", None
