"""推理后端抽象基类与数据结构。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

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
