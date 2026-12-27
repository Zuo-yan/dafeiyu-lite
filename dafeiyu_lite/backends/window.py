"""模型会话内的提示注入记录，与持久化聊天和 QQ 回执分开。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Iterable

from ..context_policy import WindowTiming
from ..persona import EpisodeMark
from .base import LLMBackend, ReplyRequest


@dataclass(slots=True)
class SessionMeta:
    """每次创建底层会话都重新分配，代次标识只在本地进程内比较。"""

    session_id: str
    model_id: str
    generation: object = field(default_factory=object, init=False)
    episode_marks: dict[int, EpisodeMark] = field(default_factory=dict, init=False)
    tokens: int = 0
    turns_in_window: int = 0
    timing: WindowTiming = field(default_factory=WindowTiming, init=False)
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    last_image_at: float = 0.0
    persona_hash: str = ""
    memory_versions: dict[int, tuple[float, int, int]] = field(default_factory=dict, init=False)
    injected_memory_ids: set[int] = field(default_factory=set)
    injected_episode_ids: set[int] = field(default_factory=set)
    last_life_hash: str = ""
    last_stickers_sig: str = ""
    last_spacetime_date: str = ""
    last_runtime_sig: str = ""


class WindowBackend(LLMBackend):
    _session_meta: dict[str, SessionMeta]

    def session_marker(self, scope_key: str) -> object | None:
        meta = self._session_meta.get(scope_key)
        return meta.generation if meta else None

    def window_metrics(self, scope_key: str) -> dict:
        """按发包前的会话位置分桶，未上报用量时不推算。"""
        meta = self._session_meta.get(scope_key)
        if not meta:
            return {}
        return {"generation_index": meta.turns_in_window + 1,
                "last_reported_tokens": meta.tokens or None}

    def observe_draft(self, scope_key: str, model: str, call: dict) -> None:
        meta = self._session_meta.get(scope_key)
        if meta is not None and meta.model_id == model:
            meta.timing.observe(model, call, now=time.monotonic())

    def should_rotate_early(self, scope_key: str, model: str, *, max_turns: int, max_tokens: int) -> bool:
        meta = self._session_meta.get(scope_key)
        if (not meta or meta.model_id != model or time.time() - meta.last_image_at < 180
                or (meta.turns_in_window * 2 < max_turns and meta.tokens * 2 < max_tokens)):
            return False
        return meta.timing.slowing(model, now=time.monotonic())

    def window_changed(self, req: ReplyRequest) -> bool:
        return req.expected_window is not None and self.session_marker(req.scope_key) is not req.expected_window

    def memory_versions(self, scope_key: str) -> dict[int, tuple[float, int, int]]:
        meta = self._session_meta.get(scope_key)
        return dict(meta.memory_versions) if meta else {}

    def episode_coverage(self, scope_key: str) -> dict[int, EpisodeMark]:
        meta = self._session_meta.get(scope_key)
        return dict(meta.episode_marks) if meta else {}

    def record_session_injection(
        self,
        scope_key: str,
        *,
        persona_hash: str,
        memory_ids: Iterable[int] = (),
        episode_ids: Iterable[int] = (),
        episode_marks: dict[int, EpisodeMark] | None = None,
        memory_versions: dict[int, tuple[float, int, int]] | None = None,
        has_images: bool = False,
        life_hash: str = "",
        stickers_sig: str = "",
        spacetime_date: str = "",
        runtime_sig: str = "",
    ) -> None:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return
        if persona_hash:
            meta.persona_hash = persona_hash
        meta.injected_memory_ids.update(int(mid) for mid in memory_ids)
        meta.injected_episode_ids.update(int(eid) for eid in episode_ids)
        if memory_versions:
            meta.memory_versions.update(memory_versions)
        if episode_marks:
            meta.episode_marks.update(episode_marks)
        if life_hash:
            meta.last_life_hash = life_hash
        if stickers_sig:
            meta.last_stickers_sig = stickers_sig
        if spacetime_date:
            meta.last_spacetime_date = spacetime_date
        if runtime_sig:
            meta.last_runtime_sig = runtime_sig
        if has_images:
            meta.last_image_at = time.time()

    def get_session_injected_ids(self, scope_key: str) -> tuple[set[int], set[int]]:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return set(), set()
        return set(meta.injected_memory_ids), set(meta.injected_episode_ids)

    def get_session_delta_state(self, scope_key: str) -> dict[str, str]:
        meta = self._session_meta.get(scope_key)
        if meta is None:
            return {}
        return {
            "life_hash": meta.last_life_hash,
            "stickers_sig": meta.last_stickers_sig,
            "spacetime_date": meta.last_spacetime_date,
            "runtime_sig": meta.last_runtime_sig,
        }
