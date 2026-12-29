"""模型会话内的提示注入记录，与持久化聊天和 QQ 回执分开。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Callable, Iterable

from ..context_policy import WindowTiming
from ..persona import EpisodeMark
from .base import LLMBackend, ReplyRequest


class WindowSwitchReason(StrEnum):
    """换窗原因标准枚举（有界、脱敏，不含用户标识或消息内容）。"""

    FIRST_CREATE = "first_create"
    PROCESS_RESTART = "process_restart"
    AGE_LIMIT = "age_limit"
    TURN_LIMIT = "turn_limit"
    TOKEN_LIMIT = "token_limit"
    MODEL_INCOMPATIBLE = "model_incompatible"
    PERSONA_OR_AUTH_CHANGE = "persona_or_auth_change"
    MEMORY_INVALIDATED = "memory_invalidated"
    MAINTENANCE_COMPACTION = "maintenance_compaction"
    ERROR_RECOVERY = "error_recovery"
    MANUAL_RESET = "manual_reset"
    UNKNOWN = "unknown"


_VALID_SWITCH_REASONS: frozenset[str] = frozenset(r.value for r in WindowSwitchReason)
_MAX_TRACKED_SCOPES = 128


def normalize_switch_reason(raw: object) -> WindowSwitchReason:
    """将任意输入安全规范为 WindowSwitchReason 枚举，无法识别时明确记为 unknown。"""
    if isinstance(raw, WindowSwitchReason):
        return raw
    if isinstance(raw, str):
        clean = raw.strip().lower()
        if clean in _VALID_SWITCH_REASONS:
            return WindowSwitchReason(clean)
    return WindowSwitchReason.UNKNOWN


@dataclass(slots=True)
class PrewarmCandidate:
    """隔离候选会话的静默预读快照，仅在原子校验全部一致后才可接管为正式热窗。"""

    scope_key: str
    session_id: str
    model_id: str
    generation: object
    process_token: object
    auth_fingerprint: str
    persona_hash: str
    persona_version_hash: str
    pinned_memories_hash: str
    content_digest: str
    recent_turns_digest: str
    injected_memory_ids: frozenset[int]
    memory_versions: dict[int, tuple[float, int, int]]
    created_at: float
    completed_at: float
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    tools_disabled_verified: bool = False
    succeeded: bool = False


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
    switch_reason: WindowSwitchReason = WindowSwitchReason.UNKNOWN
    prewarmed: bool = False
    prewarm_content_digest: str = ""
    prewarm_auth_fingerprint: str = ""
    prewarm_pinned_hash: str = ""
    prewarm_persona_version_hash: str = ""


class WindowBackend(LLMBackend):
    _session_meta: dict[str, SessionMeta]

    def _switch_state(self) -> tuple[dict[str, WindowSwitchReason], dict[str, WindowSwitchReason], dict[str, None]]:
        pending = getattr(self, "_pending_switch_reasons", None)
        if pending is None:
            pending = {}
            self._pending_switch_reasons = pending
        last = getattr(self, "_last_switch_reasons", None)
        if last is None:
            last = {}
            self._last_switch_reasons = last
        seen = getattr(self, "_seen_window_scopes", None)
        if seen is None:
            seen = {}
            self._seen_window_scopes = seen
        return pending, last, seen

    @staticmethod
    def _bound_dict(mapping: dict) -> None:
        while len(mapping) > _MAX_TRACKED_SCOPES:
            mapping.pop(next(iter(mapping)))

    def note_switch_reason(self, scope_key: str, reason: WindowSwitchReason | str) -> None:
        """登记某作用域下次重建窗口的原因（例如维护压缩、手动重置、错误恢复或进程重启）。"""
        if not scope_key:
            return
        pending, _, _ = self._switch_state()
        pending[scope_key] = normalize_switch_reason(reason)
        self._bound_dict(pending)

    def note_process_restart(self, scope_keys: Iterable[str] = ()) -> None:
        """底层常驻进程重启/异常退出时，为受影响的已存在作用域标记 process_restart。"""
        pending, _, seen = self._switch_state()
        targets = set(scope_keys) | set(getattr(self, "_session_meta", {}).keys())
        for sk in targets:
            if sk:
                if pending.get(sk) != WindowSwitchReason.MANUAL_RESET:
                    pending[sk] = WindowSwitchReason.PROCESS_RESTART
                seen[sk] = None
        self._bound_dict(pending)
        self._bound_dict(seen)

    def record_switch_reason(self, scope_key: str, reason: WindowSwitchReason | str) -> WindowSwitchReason:
        """确认并保存本次窗口切换原因，同时清除待消费标记。"""
        norm = normalize_switch_reason(reason)
        pending, last, seen = self._switch_state()
        pending.pop(scope_key, None)
        if scope_key:
            last[scope_key] = norm
            seen[scope_key] = None
            self._bound_dict(last)
            self._bound_dict(seen)
        meta = self._session_meta.get(scope_key)
        if meta is not None:
            meta.switch_reason = norm
        return norm

    def last_switch_reason(self, scope_key: str) -> WindowSwitchReason:
        """返回作用域最近一次记录的换窗原因（不可知时返回 unknown）。"""
        meta = self._session_meta.get(scope_key)
        if meta is not None and meta.switch_reason != WindowSwitchReason.UNKNOWN:
            return meta.switch_reason
        _, last, _ = self._switch_state()
        return last.get(scope_key, WindowSwitchReason.UNKNOWN)

    def diagnose_switch_reason(
        self,
        scope_key: str,
        *,
        proc_alive: bool = True,
        target_model: str = "",
        persona_hash: str = "",
        max_age_sec: float = 0.0,
        max_tokens: int = 0,
        max_turns: int = 0,
        memory_valid: bool = True,
        prompt_scope_matched: bool = True,
        early_rotation: bool = False,
        now_ts: float | None = None,
        same_family_fn: Callable[[str, str], bool] | None = None,
    ) -> WindowSwitchReason | None:
        """判定作用域是否需要换窗及精确原因；返回 None 表示当前热窗仍可复用。"""
        pending, _, seen = self._switch_state()
        explicit = pending.get(scope_key)
        meta = self._session_meta.get(scope_key)
        ts = time.time() if now_ts is None else float(now_ts)

        if explicit is not None:
            return explicit
        if not proc_alive:
            return WindowSwitchReason.PROCESS_RESTART if (meta is not None or scope_key in seen) else WindowSwitchReason.FIRST_CREATE
        if meta is None:
            return WindowSwitchReason.FIRST_CREATE if scope_key not in seen else WindowSwitchReason.UNKNOWN
        if not memory_valid:
            return WindowSwitchReason.MEMORY_INVALIDATED
        if not prompt_scope_matched:
            if meta.turns_in_window <= 0:
                return WindowSwitchReason.FIRST_CREATE
            return WindowSwitchReason.PERSONA_OR_AUTH_CHANGE
        if persona_hash and meta.persona_hash and meta.persona_hash != persona_hash:
            return WindowSwitchReason.PERSONA_OR_AUTH_CHANGE
        if target_model and meta.model_id and meta.model_id != target_model:
            same_fam = bool(same_family_fn(meta.model_id, target_model)) if same_family_fn else False
            if not same_fam:
                return WindowSwitchReason.MODEL_INCOMPATIBLE
        if max_tokens > 0 and meta.tokens >= max_tokens:
            return WindowSwitchReason.TOKEN_LIMIT
        if max_age_sec > 0 and (ts - meta.created_at) >= max_age_sec:
            return WindowSwitchReason.AGE_LIMIT
        in_image_grace = meta.last_image_at > 0 and (ts - meta.last_image_at) < 180.0
        eff_max_turns = max_turns + (2 if in_image_grace else 0)
        if max_turns > 0 and meta.turns_in_window >= eff_max_turns:
            return WindowSwitchReason.TURN_LIMIT
        if early_rotation:
            return WindowSwitchReason.MAINTENANCE_COMPACTION
        if meta.turns_in_window <= 0:
            return WindowSwitchReason.FIRST_CREATE
        return None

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

    def _candidates_store(self) -> dict[str, PrewarmCandidate]:
        store = getattr(self, "_prewarm_candidates", None)
        if store is None:
            store = {}
            self._prewarm_candidates = store
        return store

    def register_prewarm_candidate(self, candidate: PrewarmCandidate) -> bool:
        """仅登记已完成、禁工具验证通过且摘要非空的候选会话；绝不触碰正式热窗表。"""
        if (
            not isinstance(candidate, PrewarmCandidate)
            or not candidate.succeeded
            or not candidate.tools_disabled_verified
            or not candidate.scope_key
            or not candidate.session_id
            or not candidate.model_id
            or not candidate.persona_hash
            or not candidate.content_digest
            or not candidate.auth_fingerprint
        ):
            return False
        self._candidates_store()[candidate.scope_key] = candidate
        return True

    def get_prewarm_candidate(self, scope_key: str) -> PrewarmCandidate | None:
        return self._candidates_store().get(scope_key)

    def discard_prewarm_candidate(self, scope_key: str) -> PrewarmCandidate | None:
        return self._candidates_store().pop(scope_key, None)

    def discard_all_prewarm_candidates(self) -> int:
        store = self._candidates_store()
        count = len(store)
        store.clear()
        return count

    def validate_prewarm_candidate(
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
        expected_generation: object | None = None,
        expected_process_token: object | None = None,
        max_age_sec: float = 0.0,
        now_ts: float | None = None,
    ) -> tuple[bool, str, PrewarmCandidate | None]:
        """严格逐项校验隔离候选会话，禁止伪造热窗标志或放行过时指纹。"""
        cand = self._candidates_store().get(scope_key)
        if cand is None:
            return False, "missing", None
        if not cand.succeeded:
            return False, "not_succeeded", cand
        if not cand.tools_disabled_verified:
            return False, "tools_not_disabled", cand
        if cand.scope_key != scope_key:
            return False, "scope_mismatch", cand
        if expected_process_token is not None and cand.process_token is not expected_process_token:
            return False, "process_restarted", cand
        if expected_generation is not None and cand.generation is not expected_generation:
            return False, "generation_mismatch", cand
        if not expected_model or cand.model_id != expected_model:
            return False, "model_mismatch", cand
        if not expected_auth_fingerprint or cand.auth_fingerprint != expected_auth_fingerprint:
            return False, "auth_mismatch", cand
        if not expected_persona_version_hash or cand.persona_version_hash != expected_persona_version_hash:
            return False, "persona_version_mismatch", cand
        if not expected_pinned_hash or cand.pinned_memories_hash != expected_pinned_hash:
            return False, "pinned_memories_mismatch", cand
        if not expected_persona_hash or cand.persona_hash != expected_persona_hash:
            return False, "persona_hash_mismatch", cand
        if cand.recent_turns_digest != expected_recent_turns_digest:
            return False, "recent_turns_mismatch", cand
        if not expected_content_digest or cand.content_digest != expected_content_digest:
            return False, "content_digest_mismatch", cand
        ts = time.time() if now_ts is None else float(now_ts)
        if max_age_sec > 0 and (ts - cand.created_at) >= max_age_sec:
            return False, "candidate_expired", cand
        return True, "ok", cand
