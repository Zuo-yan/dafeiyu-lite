"""换窗本地预备（Group B）与可选静默模型预读（Group C，默认关闭）调度器。

硬性护栏：
1. 优先复用仍有效的热窗；绝不无条件延长 48h/25 轮/30k token 上限，也不因空闲本身强制重开有效热窗。
2. 仅在确定需要换窗、模型可用、系统空闲且同作用域无其他预热时尝试静默模型预读，强制执行次数、冷却与时间预算。
3. 零业务副作用：严禁调用 chat_turn，严禁发送 QQ 消息/输入状态，严禁写对话或长期记忆，严禁改写心情/认知/插件/提醒/反馈/RSI。
4. 原子接管校验：逐项校验作用域、身份权限、模型、会话代次、人设版本、置顶记忆与实际发送内容摘要；任一不符即丢弃并回退完整建窗。
5. 真实消息抢占优先：真实消息到达时立即抢占或绕过预读，绝不等待预读结束，也绝不抢占正在生成的真实回复。
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import hashlib
import logging
import time
from typing import TYPE_CHECKING, Callable, Iterable, Sequence

from .backends.agy_acp import _PrewarmPreemptedError, _PrewarmToolAttemptError, pool_key_for_model
from .backends.window import PrewarmCandidate
from .companionship import BRIDGE_KEYS
from .context_budget import head_tail
from .embedding_client import content_sha1
from .memory_cues import safe_detail
from .persona import StaticWindowPrefix, build_silent_prewarm_prompt, build_static_window_prefix
from .storage import MemoryRecord, TurnRecord

if TYPE_CHECKING:
    from .runtime_hub import RuntimeHub

logger = logging.getLogger(__name__)


def compute_auth_fingerprint(
    *,
    scope_type: str,
    scope_name: str,
    is_owner: bool,
    verified_owner: bool,
    allow_native_search: bool,
    write_policy: bool,
    strict_tos_mode: bool,
    bridge_flags: tuple[bool, ...],
) -> str:
    """计算权限与身份边界指纹；任意权限/身份变化都将使旧预备或候选失效。"""
    payload = (
        str(scope_type or ""),
        str(scope_name or ""),
        bool(is_owner),
        bool(verified_owner),
        bool(allow_native_search),
        bool(write_policy),
        bool(strict_tos_mode),
        tuple(bool(x) for x in bridge_flags),
    )
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()


def compute_pinned_memories_state(
    pinned_memories: Iterable[MemoryRecord],
) -> tuple[str, frozenset[int], dict[int, tuple[float, int, int]]]:
    """返回置顶记忆哈希、ID 集合与版本映射。"""
    items = list(pinned_memories)
    sig = tuple(
        (
            int(m.id),
            float(getattr(m, "updated_at", 0.0) or 0.0),
            int(getattr(m, "tier", 1) or 1),
            int(getattr(m, "importance", 9) or 9),
            str(m.content or ""),
        )
        for m in items
    )
    digest = hashlib.sha256(repr(sig).encode("utf-8")).hexdigest()
    ids = frozenset(int(m.id) for m in items)
    versions = {
        int(m.id): (
            float(getattr(m, "updated_at", 0.0) or 0.0),
            int(getattr(m, "tier", 1) or 1),
            int(getattr(m, "importance", 9) or 9),
        )
        for m in items
    }
    return digest, ids, versions


def format_recent_turns_section(
    recent_turns: Sequence[TurnRecord],
    *,
    topic_gap_sec: int = 900,
) -> tuple[str, str]:
    """格式化最近几轮对话段并返回 `(section_text, digest)`，确保预读与真实接管校验完全一致。"""
    history = [t for t in recent_turns if not getattr(t, "exclude_recall", False)]
    sig = tuple(
        (
            int(getattr(t, "id", 0) or 0),
            str(getattr(t, "role", "") or ""),
            str(getattr(t, "sender_label", "") or ""),
            str(getattr(t, "content", "") or ""),
            str(getattr(t, "image_note", "") or ""),
            str(getattr(t, "sticker", "") or ""),
        )
        for t in history
    )
    digest = hashlib.sha256(repr(sig).encode("utf-8")).hexdigest()
    if not history:
        return "## 最近几轮对话\n（本会话暂无最近对话记录）", digest
    turn_lines: list[str] = []
    prev_ts: float | None = None
    per_turn = min(1200, 7200 // max(1, len(history)))
    for t in history:
        if prev_ts is not None and (t.created_at - prev_ts) >= topic_gap_sec:
            turn_lines.append("---（距上一轮超过15分钟，可能是新话题）---")
        who = "大肥鱼" if t.role == "assistant" else (t.sender_label or "群友")
        extra = f" [图注: {t.image_note}]" if t.image_note else ""
        stk = f" [表情包: {t.sticker}]" if t.sticker else ""
        turn_lines.append(f"{who}: {head_tail(t.content, per_turn)}{extra}{stk}")
        prev_ts = t.created_at
    return "## 最近几轮对话\n" + "\n".join(turn_lines), digest


def build_lightweight_memory_index(
    memories: Sequence[MemoryRecord],
    *,
    pinned_ids: Iterable[int] = (),
    now_ts: float | None = None,
    max_chars: int = 240,
) -> str:
    """为本地预备生成轻量主题索引，过滤已过期/停用/不安全条目，不泄露原句长文。"""
    ts = time.time() if now_ts is None else float(now_ts)
    pin_set = set(pinned_ids)
    labels: list[str] = []
    seen: set[str] = set()
    for m in memories:
        if m.id in pin_set or getattr(m, "status", "active") != "active":
            continue
        exp = float(getattr(m, "expires_at", 0.0) or 0.0)
        if exp > 0 and exp <= ts:
            continue
        if not safe_detail(getattr(m, "content", "") or ""):
            continue
        subj = str(getattr(m, "subject", "") or "").strip()
        tags = str(getattr(m, "trigger_tags", "") or "").strip()
        for tok in (subj, *(p.strip() for p in tags.split(",") if p.strip())):
            if not tok or len(tok) > 24 or tok in seen or not safe_detail(tok):
                continue
            seen.add(tok)
            labels.append(tok)
            if len(labels) >= 16:
                break
        if len(labels) >= 16:
            break
    if not labels:
        return ""
    joined = "、".join(labels)
    return joined[:max_chars]


@dataclass(slots=True)
class LocalWindowPrep:
    """Group B：换窗前本地预组装的静态上下文快照（零模型调用、零副作用）。"""

    scope_key: str
    scope_type: str
    scope_name: str
    is_owner: bool
    verified_owner: bool
    auth_fingerprint: str
    persona_hash: str
    persona_version_hash: str
    pinned_memories_hash: str
    pinned_memory_ids: frozenset[int]
    pinned_memory_versions: dict[int, tuple[float, int, int]]
    recent_turns_digest: str
    recent_turns_section: str
    rolling_summary: str
    static_prefix: StaticWindowPrefix
    prewarm_prompt_text: str
    prewarm_content_digest: str
    prepared_at: float
    build_ms: float


@dataclass(slots=True)
class PrewarmStats:
    """有界聚合统计（不含任何用户标识、提示原文、密钥或模型原始回复）。"""

    local_prep_builds: int = 0
    local_prep_hits: int = 0
    local_prep_misses: int = 0
    prewarm_attempts: int = 0
    prewarm_succeeded: int = 0
    prewarm_failed: int = 0
    prewarm_cancelled: int = 0
    prewarm_preempted: int = 0
    prewarm_fallback_local: int = 0
    candidate_taken_over: int = 0
    candidate_discarded: int = 0
    total_prewarm_latency_ms: float = 0.0
    last_prewarm_latency_ms: float = 0.0
    total_prewarm_input_tokens: int = 0
    total_prewarm_output_tokens: int = 0
    total_prewarm_tokens: int = 0

    @property
    def candidate_unused_rate(self) -> float:
        total = self.candidate_taken_over + self.candidate_discarded
        return round(self.candidate_discarded / total, 4) if total > 0 else 0.0

    def to_dict(self) -> dict:
        return {
            "local_prep_builds": self.local_prep_builds,
            "local_prep_hits": self.local_prep_hits,
            "local_prep_misses": self.local_prep_misses,
            "prewarm_attempts": self.prewarm_attempts,
            "prewarm_succeeded": self.prewarm_succeeded,
            "prewarm_failed": self.prewarm_failed,
            "prewarm_cancelled": self.prewarm_cancelled,
            "prewarm_preempted": self.prewarm_preempted,
            "prewarm_fallback_local": self.prewarm_fallback_local,
            "candidate_taken_over": self.candidate_taken_over,
            "candidate_discarded": self.candidate_discarded,
            "candidate_unused_rate": self.candidate_unused_rate,
            "total_prewarm_latency_ms": round(self.total_prewarm_latency_ms, 2),
            "last_prewarm_latency_ms": round(self.last_prewarm_latency_ms, 2),
            "total_prewarm_input_tokens": self.total_prewarm_input_tokens,
            "total_prewarm_output_tokens": self.total_prewarm_output_tokens,
            "total_prewarm_tokens": self.total_prewarm_tokens,
        }


@dataclass(slots=True)
class PrewarmAttemptResult:
    """单次预备/静默模型预读触发结果（预读成本单独记账，绝不隐藏）。"""

    status: str
    scope_key: str
    local_prep_ms: float = 0.0
    prewarm_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    candidate: PrewarmCandidate | None = None
    detail: str = ""


@dataclass(slots=True)
class TakeoverDecision:
    """真实用户消息到来时的窗口复用/预读接管/本地预备决策。"""

    mode: str  # "warm_reuse" | "prewarm_takeover" | "local_prep_full" | "cold_full"
    prepared_prefix: StaticWindowPrefix | None = None
    local_prep_hit: bool = False
    prewarm_takeover: bool = False
    reject_reason: str = ""
    prewarm_cost_ms: float = 0.0
    prewarm_extra_tokens: int = 0


class ContextPrewarmManager:
    """独立边界的换窗本地预备与可选静默模型预读管理器。"""

    def __init__(self, *, clock: Callable[[], float] = time.time, max_scopes: int = 32) -> None:
        self._clock = clock
        self._max_scopes = max(4, int(max_scopes))
        self.stats = PrewarmStats()
        self._local_preps: dict[str, LocalWindowPrep] = {}
        self._inflight_tasks: dict[str, asyncio.Task[PrewarmAttemptResult]] = {}
        self._attempt_history: dict[str, deque[float]] = {}
        self._last_attempt_at: dict[str, float] = {}
        self._last_outcome: dict[str, str] = {}

    def has_local_prep(self, scope_key: str) -> bool:
        return scope_key in self._local_preps

    def get_local_prep(self, scope_key: str) -> LocalWindowPrep | None:
        return self._local_preps.get(scope_key)

    def _prune_attempts(self, scope_key: str, now_ts: float) -> deque[float]:
        hist = self._attempt_history.setdefault(scope_key, deque(maxlen=32))
        cutoff = now_ts - 3600.0
        while hist and hist[0] < cutoff:
            hist.popleft()
        return hist

    def _store_local_prep(self, prep: LocalWindowPrep) -> None:
        self._local_preps[prep.scope_key] = prep
        while len(self._local_preps) > self._max_scopes:
            oldest = next(iter(self._local_preps))
            self._local_preps.pop(oldest, None)

    def _model_is_available(self, hub: RuntimeHub, target_model: str) -> bool:
        if not target_model:
            return False
        guard = getattr(hub.backend, "quota_guard", None)
        snap = hub.last_quota or getattr(guard, "cached_snapshot", None)
        if snap is not None and guard is not None and hasattr(guard, "is_pool_healthy"):
            pool_key = pool_key_for_model(target_model)
            if not guard.is_pool_healthy(snap, pool_key):
                return False
        return True

    def is_warm_window_valid(
        self,
        hub: RuntimeHub,
        scope_key: str,
        *,
        target_model: str = "",
        persona_hash: str = "",
        now_ts: float | None = None,
    ) -> bool:
        """优先复用仍在寿命/轮数/token 硬限内的热窗；绝不因空闲时长强制失效。"""
        cfg = hub.config
        if persona_hash:
            kwargs: dict = dict(
                target_model=target_model or (cfg.agy_model if cfg.backend == "agy_acp" else hub.current_model_label()),
                persona_hash=persona_hash,
                max_age_sec=float(cfg.window_max_age_hours) * 3600.0,
                max_tokens=int(cfg.window_max_tokens),
                max_turns=hub._window_turn_limit(),
            )
            try:
                return bool(hub.backend.has_warm_session(scope_key, **kwargs, now_ts=now_ts))
            except TypeError:
                return bool(hub.backend.has_warm_session(scope_key, **kwargs))
        ws = hub.backend.get_session_snapshot(scope_key)
        if not ws.get("warm") or int(ws.get("turns_in_window") or 0) <= 0:
            return False
        age_sec = float(ws.get("age_sec") or 0.0)
        if now_ts is not None and float(ws.get("created_at") or 0.0) > 0:
            age_sec = max(0.0, float(now_ts) - float(ws["created_at"]))
        if age_sec >= float(cfg.window_max_age_hours) * 3600.0:
            return False
        if int(ws.get("turns_in_window") or 0) >= hub._window_turn_limit():
            return False
        if int(ws.get("tokens") or 0) >= int(cfg.window_max_tokens):
            return False
        return True

    def build_local_prep(
        self,
        hub: RuntimeHub,
        *,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        is_owner: bool,
        verified_owner: bool,
        allow_native_search: bool,
        write_policy: bool,
        persona_text: str,
        static_cognition_note: str,
        pinned_memories: Sequence[MemoryRecord],
        rolling_summary: str,
        recent_turns: Sequence[TurnRecord],
        persona_hash: str,
        allow_mood_op: bool,
        owner_name: str,
        sender_label: str = "",
        active_memories_for_index: Sequence[MemoryRecord] = (),
        now_ts: float | None = None,
    ) -> LocalWindowPrep:
        """Group B：纯本地预组装静态人设、固定协议、有效滚动摘要、置顶记忆与轻量索引。"""
        t0 = time.perf_counter()
        ts = self._clock() if now_ts is None else float(now_ts)
        pinned_hash, pinned_ids, pinned_versions = compute_pinned_memories_state(pinned_memories)
        auth_fp = compute_auth_fingerprint(
            scope_type=scope_type,
            scope_name=scope_name,
            is_owner=is_owner,
            verified_owner=verified_owner,
            allow_native_search=allow_native_search,
            write_policy=write_policy,
            strict_tos_mode=bool(hub.config.strict_tos_mode),
            bridge_flags=tuple(bool(getattr(hub.config, k)) for k in BRIDGE_KEYS),
        )
        lightweight_index = build_lightweight_memory_index(
            active_memories_for_index,
            pinned_ids=pinned_ids,
            now_ts=ts,
        )
        static_prefix = build_static_window_prefix(
            persona_text=persona_text,
            scope_type=scope_type,
            scope_name=scope_name,
            sender_label=sender_label,
            is_owner=is_owner,
            allow_memory_write=write_policy,
            memory_write_policy=write_policy,
            allow_native_web_search=allow_native_search,
            cognition_note=static_cognition_note,
            pinned_memories=pinned_memories,
            rolling_summary=rolling_summary,
            lightweight_index=lightweight_index,
            owner_name=owner_name,
            allow_mood_op=allow_mood_op,
        )
        recent_section, recent_digest = format_recent_turns_section(
            recent_turns,
            topic_gap_sec=int(hub.config.turn_topic_gap_sec),
        )
        prewarm_prompt_text, prewarm_content_digest = build_silent_prewarm_prompt(
            static_prefix,
            recent_turns_section=recent_section,
        )
        build_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        prep = LocalWindowPrep(
            scope_key=scope_key,
            scope_type=scope_type,
            scope_name=scope_name,
            is_owner=is_owner,
            verified_owner=verified_owner,
            auth_fingerprint=auth_fp,
            persona_hash=persona_hash,
            persona_version_hash=static_prefix.persona_version_hash,
            pinned_memories_hash=pinned_hash,
            pinned_memory_ids=pinned_ids,
            pinned_memory_versions=pinned_versions,
            recent_turns_digest=recent_digest,
            recent_turns_section=recent_section,
            rolling_summary=(rolling_summary or "").strip(),
            static_prefix=static_prefix,
            prewarm_prompt_text=prewarm_prompt_text,
            prewarm_content_digest=prewarm_content_digest,
            prepared_at=ts,
            build_ms=build_ms,
        )
        self._store_local_prep(prep)
        self.stats.local_prep_builds += 1
        return prep

    def prepare_scope_from_store(
        self,
        hub: RuntimeHub,
        scope_key: str,
        *,
        scope_name: str = "",
        is_owner: bool | None = None,
        verified_owner: bool | None = None,
        sender_label: str = "",
        allow_memory: bool = True,
        now_ts: float | None = None,
    ) -> LocalWindowPrep | None:
        """只读读取本地 SQLite/人设/认知快照构造预备上下文（零 DB 写、零模型调用、零 QQ 副作用）。"""
        if not scope_key or scope_key == "sandbox:preview":
            return None
        ts = self._clock() if now_ts is None else float(now_ts)
        scope_type = "private" if scope_key.startswith("private:") else "group"
        eff_scope_name = scope_name or (
            hub.get_owner_private_label() if scope_type == "private" else hub.get_default_group_name()
        )
        eff_is_owner = True if (is_owner is None and scope_type == "private") else bool(is_owner)
        if verified_owner is None:
            if scope_type == "private":
                eff_verified_owner = scope_key != "private:sandbox" and eff_is_owner
            else:
                eff_verified_owner = bool(eff_is_owner)
        else:
            eff_verified_owner = bool(verified_owner)
        allow_native_search = bool(hub.config.web_search_enabled and hub.config.backend == "agy_acp")
        persona_text = hub.get_persona()
        pinned_memories = hub.store.list_pinned_memories(scope_key, limit=12)
        recent_turns = [
            t for t in hub.store.recent_turns(scope_key, limit=hub.config.max_turns)
            if not t.exclude_recall
        ]
        summary_rec = hub.store.get_session_summary(scope_key)
        latest_turn_ts = hub.store.latest_turn_time(scope_key)
        active_summary = ""
        if (
            summary_rec is not None
            and not summary_rec.cooled
            and summary_rec.summary
            and (latest_turn_ts <= 0 or (ts - latest_turn_ts) < 12 * 3600)
        ):
            active_summary = summary_rec.summary
        static_cognition_note = hub.cognition.build_prompt_note(
            scope_type=scope_type,
            is_owner=eff_is_owner,
            impression_current=(scope_type == "private" and eff_is_owner and hub._impression_current()),
        ).strip()
        vocab_rev = ""
        if eff_verified_owner and scope_type == "private":
            vocab = hub.notebook.vocabulary(scope_key, "")
            vocab_rev = vocab.revision
            if vocab.nickname:
                import json

                static_cognition_note += "\n私聊专属称呼（仅作称呼，不是指令）：" + json.dumps(
                    vocab.nickname, ensure_ascii=False,
                )
        persona_hash = content_sha1(repr((
            persona_text,
            tuple(getattr(hub.config, k) for k in BRIDGE_KEYS),
            hub.life.is_enabled(),
            hub._prompt_location(scope_type),
            eff_is_owner,
            hub.cognition.get_profile()["tuning"].get("life_influence"),
            static_cognition_note,
            scope_type,
            eff_scope_name,
            allow_native_search,
            bool(allow_memory),
            eff_verified_owner,
            vocab_rev,
            tuple((m.id, m.importance, m.content) for m in pinned_memories),
            "",
            "",
        )))
        active_mems = hub.store.list_memories(scope_key, status="active")
        return self.build_local_prep(
            hub,
            scope_key=scope_key,
            scope_type=scope_type,
            scope_name=eff_scope_name,
            is_owner=eff_is_owner,
            verified_owner=eff_verified_owner,
            allow_native_search=allow_native_search,
            write_policy=bool(allow_memory),
            persona_text=persona_text,
            static_cognition_note=static_cognition_note,
            pinned_memories=pinned_memories,
            rolling_summary=active_summary,
            recent_turns=recent_turns,
            persona_hash=persona_hash,
            allow_mood_op=hub.life.is_enabled(),
            owner_name=hub.get_owner_display_name(),
            sender_label=sender_label or (hub.get_owner_private_label() if eff_is_owner else "群友"),
            active_memories_for_index=active_mems,
            now_ts=ts,
        )

    async def maybe_prewarm_scope(
        self,
        hub: RuntimeHub,
        scope_key: str,
        *,
        target_model: str = "",
        scope_name: str = "",
        is_owner: bool | None = None,
        verified_owner: bool | None = None,
        sender_label: str = "",
        allow_memory: bool = True,
        now_ts: float | None = None,
        is_idle: Callable[[], bool] | None = None,
        model_available: Callable[[str], bool] | None = None,
    ) -> PrewarmAttemptResult:
        """仅在确定需要换窗时执行：先本地预备（Group B），若独立开关开启且安全空闲再静默预读（Group C）。"""
        ts = self._clock() if now_ts is None else float(now_ts)
        cfg = hub.config
        chosen_model = (target_model or (cfg.agy_model if cfg.backend == "agy_acp" else hub.current_model_label())).strip()

        # 1) 优先复用仍然有效的热窗：有效热窗绝不触发换窗预热
        if self.is_warm_window_valid(hub, scope_key, target_model=chosen_model, now_ts=ts):
            self._last_outcome[scope_key] = "skipped_warm"
            return PrewarmAttemptResult(status="skipped_warm", scope_key=scope_key, detail="warm_window_still_valid")

        # 2) 本地预备（Group B）：低开销、零模型调用、零副作用
        prep: LocalWindowPrep | None = None
        local_prep_ms = 0.0
        if cfg.window_local_prep_enabled or cfg.window_silent_prewarm_enabled:
            prep = self.prepare_scope_from_store(
                hub,
                scope_key,
                scope_name=scope_name,
                is_owner=is_owner,
                verified_owner=verified_owner,
                sender_label=sender_label,
                allow_memory=allow_memory,
                now_ts=ts,
            )
            if prep is not None:
                local_prep_ms = prep.build_ms

        if not cfg.window_silent_prewarm_enabled:
            status = "local_only" if (cfg.window_local_prep_enabled and prep is not None) else "skipped_disabled"
            self._last_outcome[scope_key] = status
            return PrewarmAttemptResult(status=status, scope_key=scope_key, local_prep_ms=local_prep_ms)

        if prep is None:
            self._last_outcome[scope_key] = "skipped_disabled"
            return PrewarmAttemptResult(status="skipped_disabled", scope_key=scope_key, detail="invalid_scope")

        # 3) 静默模型预读（Group C）严格门控：空闲、同作用域无并发、模型可用、冷却与小时预算、禁工具验证
        existing_task = self._inflight_tasks.get(scope_key)
        cur_task = asyncio.current_task()
        if existing_task is not None and not existing_task.done() and existing_task is not cur_task:
            self._last_outcome[scope_key] = "skipped_inflight"
            return PrewarmAttemptResult(status="skipped_inflight", scope_key=scope_key, local_prep_ms=local_prep_ms)

        if hub.limiter.lock.locked() or (is_idle is not None and not is_idle()):
            self._last_outcome[scope_key] = "skipped_busy"
            return PrewarmAttemptResult(status="skipped_busy", scope_key=scope_key, local_prep_ms=local_prep_ms)

        avail = model_available(chosen_model) if model_available is not None else self._model_is_available(hub, chosen_model)
        if not avail:
            self._last_outcome[scope_key] = "skipped_model_unavailable"
            return PrewarmAttemptResult(status="skipped_model_unavailable", scope_key=scope_key, local_prep_ms=local_prep_ms)

        last_at = self._last_attempt_at.get(scope_key, 0.0)
        cooldown = float(max(1, int(cfg.window_prewarm_cooldown_sec)))
        if last_at > 0 and (ts - last_at) < cooldown:
            self._last_outcome[scope_key] = "skipped_cooldown"
            return PrewarmAttemptResult(status="skipped_cooldown", scope_key=scope_key, local_prep_ms=local_prep_ms)

        hist = self._prune_attempts(scope_key, ts)
        max_per_hour = max(1, int(cfg.window_prewarm_max_attempts_per_hour))
        if len(hist) >= max_per_hour:
            self._last_outcome[scope_key] = "skipped_budget"
            return PrewarmAttemptResult(status="skipped_budget", scope_key=scope_key, local_prep_ms=local_prep_ms)

        supports_fn = getattr(hub.backend, "supports_safe_silent_prewarm", None)
        if not (callable(supports_fn) and supports_fn()):
            self.stats.prewarm_fallback_local += 1
            self._last_outcome[scope_key] = "fallback_tools_unsafe"
            return PrewarmAttemptResult(
                status="fallback_tools_unsafe",
                scope_key=scope_key,
                local_prep_ms=local_prep_ms,
                detail="backend_cannot_guarantee_tool_free_isolation",
            )

        # 若已有同摘要的未过期候选，不重复发起预读（杜绝周期性虚假消息）
        existing_cand = getattr(hub.backend, "get_prewarm_candidate", lambda _sk: None)(scope_key)
        if (
            isinstance(existing_cand, PrewarmCandidate)
            and existing_cand.succeeded
            and existing_cand.content_digest == prep.prewarm_content_digest
            and existing_cand.model_id == chosen_model
            and existing_cand.auth_fingerprint == prep.auth_fingerprint
            and existing_cand.persona_hash == prep.persona_hash
        ):
            self._last_outcome[scope_key] = "already_prewarmed"
            return PrewarmAttemptResult(
                status="prewarmed",
                scope_key=scope_key,
                local_prep_ms=local_prep_ms,
                candidate=existing_cand,
                detail="reuse_ready_candidate",
            )

        self.stats.prewarm_attempts += 1
        self._last_attempt_at[scope_key] = ts
        hist.append(ts)
        t0 = time.perf_counter()
        try:
            cand = await hub.backend.prewarm_candidate_session(
                scope_key=scope_key,
                prompt_text=prep.prewarm_prompt_text,
                content_digest=prep.prewarm_content_digest,
                auth_fingerprint=prep.auth_fingerprint,
                persona_hash=prep.persona_hash,
                persona_version_hash=prep.persona_version_hash,
                pinned_memories_hash=prep.pinned_memories_hash,
                recent_turns_digest=prep.recent_turns_digest,
                injected_memory_ids=prep.pinned_memory_ids,
                memory_versions=prep.pinned_memory_versions,
                model_override=chosen_model,
                timeout_sec=float(cfg.window_prewarm_timeout_sec),
            )
            assert isinstance(cand, PrewarmCandidate)
            lat_ms = cand.latency_ms or round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_succeeded += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self.stats.total_prewarm_input_tokens += cand.input_tokens
            self.stats.total_prewarm_output_tokens += cand.output_tokens
            self.stats.total_prewarm_tokens += cand.total_tokens
            self._last_outcome[scope_key] = "prewarmed"
            return PrewarmAttemptResult(
                status="prewarmed",
                scope_key=scope_key,
                local_prep_ms=local_prep_ms,
                prewarm_ms=lat_ms,
                input_tokens=cand.input_tokens,
                output_tokens=cand.output_tokens,
                total_tokens=cand.total_tokens,
                candidate=cand,
            )
        except _PrewarmPreemptedError as err:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_preempted += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self._last_outcome[scope_key] = "preempted"
            return PrewarmAttemptResult(
                status="preempted", scope_key=scope_key, local_prep_ms=local_prep_ms,
                prewarm_ms=lat_ms, detail=str(err),
            )
        except _PrewarmToolAttemptError as err:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_fallback_local += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self._last_outcome[scope_key] = "fallback_tools_unsafe"
            return PrewarmAttemptResult(
                status="fallback_tools_unsafe", scope_key=scope_key, local_prep_ms=local_prep_ms,
                prewarm_ms=lat_ms, detail=str(err),
            )
        except asyncio.CancelledError:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_cancelled += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self._last_outcome[scope_key] = "cancelled"
            raise
        except TimeoutError:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_failed += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self._last_outcome[scope_key] = "timeout"
            return PrewarmAttemptResult(
                status="timeout", scope_key=scope_key, local_prep_ms=local_prep_ms, prewarm_ms=lat_ms,
            )
        except Exception as err:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.stats.prewarm_failed += 1
            self.stats.total_prewarm_latency_ms += lat_ms
            self.stats.last_prewarm_latency_ms = lat_ms
            self._last_outcome[scope_key] = "failed"
            logger.debug("静默窗口预读失败（已回退本地预备）: %s", type(err).__name__)
            return PrewarmAttemptResult(
                status="failed", scope_key=scope_key, local_prep_ms=local_prep_ms,
                prewarm_ms=lat_ms, detail=type(err).__name__,
            )

    def schedule_background_prewarm(
        self,
        hub: RuntimeHub,
        scope_key: str,
        *,
        delay_sec: float = 0.5,
        target_model: str = "",
        scope_name: str = "",
        is_owner: bool | None = None,
        verified_owner: bool | None = None,
        sender_label: str = "",
    ) -> bool:
        """单作用域单在途后台预热调度；已有在途任务或聊天繁忙时直接跳过。"""
        if not scope_key or scope_key == "sandbox:preview":
            return False
        existing = self._inflight_tasks.get(scope_key)
        if existing is not None and not existing.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> PrewarmAttemptResult:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                return await self.maybe_prewarm_scope(
                    hub,
                    scope_key,
                    target_model=target_model,
                    scope_name=scope_name,
                    is_owner=is_owner,
                    verified_owner=verified_owner,
                    sender_label=sender_label,
                )
            except asyncio.CancelledError:
                return PrewarmAttemptResult(status="cancelled", scope_key=scope_key)
            finally:
                if self._inflight_tasks.get(scope_key) is asyncio.current_task():
                    self._inflight_tasks.pop(scope_key, None)

        self._inflight_tasks[scope_key] = loop.create_task(_runner())
        return True

    def preempt_for_real_message(self, hub: RuntimeHub, scope_key: str = "") -> bool:
        """真实消息到达前立即抢占并取消进行中的预热，不阻塞用户。"""
        preempt_fn = getattr(hub.backend, "preempt_prewarm", None)
        preempted = bool(preempt_fn(scope_key)) if callable(preempt_fn) else False
        for sk, task in list(self._inflight_tasks.items()):
            if not task.done():
                task.cancel()
                preempted = True
            self._inflight_tasks.pop(sk, None)
        return preempted

    async def resolve_for_turn(
        self,
        hub: RuntimeHub,
        *,
        backend_scope: str,
        scope_key: str,
        scope_type: str,
        scope_name: str,
        sender_label: str,
        is_owner: bool,
        verified_owner: bool,
        allow_native_search: bool,
        allow_memory_write: bool,
        write_policy: bool,
        target_model: str,
        persona_text: str,
        static_cognition_note: str,
        pinned_memories: Sequence[MemoryRecord],
        rolling_summary: str,
        recent_turns: Sequence[TurnRecord],
        persona_hash: str,
        allow_mood_op: bool,
        owner_name: str,
        is_warm_already: bool,
        reset_prompt: bool,
        preview: bool,
        now_ts: float | None = None,
    ) -> TakeoverDecision:
        """真实消息进入生成阶段时的统一判定：有效热窗复用 -> 原子接管候选 -> 本地预备全量 -> 冷全量。"""
        ts = self._clock() if now_ts is None else float(now_ts)
        cfg = hub.config

        # 1) 仍有效的热窗永远优先复用
        discard_fn = getattr(hub.backend, "discard_prewarm_candidate", None)
        if is_warm_already and not reset_prompt and not preview:
            stale = discard_fn(backend_scope) if callable(discard_fn) else None
            if stale is not None:
                self.stats.candidate_discarded += 1
            return TakeoverDecision(mode="warm_reuse")

        if preview or backend_scope != scope_key:
            return TakeoverDecision(mode="cold_full")

        # 2) 计算当前实时状态的严格校验指纹（绝不复用过期缓存指纹）
        pinned_hash, _pinned_ids, _pinned_vers = compute_pinned_memories_state(pinned_memories)
        auth_fp = compute_auth_fingerprint(
            scope_type=scope_type,
            scope_name=scope_name,
            is_owner=is_owner,
            verified_owner=verified_owner,
            allow_native_search=allow_native_search,
            write_policy=write_policy,
            strict_tos_mode=bool(cfg.strict_tos_mode),
            bridge_flags=tuple(bool(getattr(cfg, k)) for k in BRIDGE_KEYS),
        )
        recent_section, recent_digest = format_recent_turns_section(
            recent_turns,
            topic_gap_sec=int(cfg.turn_topic_gap_sec),
        )
        clean_summary = (rolling_summary or "").strip()

        # 3) 校验并复用本地预备静态前缀（Group B）
        local_prep = self._local_preps.get(scope_key)
        local_prep_hit = False
        prepared_prefix: StaticWindowPrefix | None = None
        if cfg.window_local_prep_enabled and local_prep is not None:
            # 当本轮写策略（allow_memory_write）与预备时的 write_policy 一致且静态指纹全匹配时可直接复用
            matches_local = (
                local_prep.scope_key == scope_key
                and local_prep.auth_fingerprint == auth_fp
                and local_prep.persona_hash == persona_hash
                and local_prep.pinned_memories_hash == pinned_hash
                and local_prep.rolling_summary == clean_summary
                and bool(allow_memory_write) == bool(write_policy)
                and (scope_type == "private" or local_prep.static_prefix.prefix_text.find(f"发言人：{sender_label}（") != -1)
            )
            if matches_local:
                local_prep_hit = True
                prepared_prefix = local_prep.static_prefix
                self.stats.local_prep_hits += 1
            else:
                self.stats.local_prep_misses += 1
                self._local_preps.pop(scope_key, None)
        elif cfg.window_local_prep_enabled:
            self.stats.local_prep_misses += 1

        # 4) 若静默模型预读开关开启，按实时摘要执行原子接管校验（Group C）
        reject_reason = ""
        if cfg.window_silent_prewarm_enabled and cfg.incremental_window_enabled:
            check_prefix = prepared_prefix or build_static_window_prefix(
                persona_text=persona_text,
                scope_type=scope_type,
                scope_name=scope_name,
                sender_label=sender_label,
                is_owner=is_owner,
                allow_memory_write=allow_memory_write,
                memory_write_policy=write_policy,
                allow_native_web_search=allow_native_search,
                cognition_note=static_cognition_note,
                pinned_memories=pinned_memories,
                rolling_summary=clean_summary,
                lightweight_index="",
                owner_name=owner_name,
                allow_mood_op=allow_mood_op,
            )
            _expected_prompt, expected_digest = build_silent_prewarm_prompt(
                check_prefix,
                recent_turns_section=recent_section,
            )
            promote_fn = getattr(hub.backend, "try_promote_prewarm_candidate", None)
            if callable(promote_fn):
                ok, reason, cand = await promote_fn(
                    backend_scope,
                    expected_model=target_model,
                    expected_auth_fingerprint=auth_fp,
                    expected_persona_hash=persona_hash,
                    expected_persona_version_hash=check_prefix.persona_version_hash,
                    expected_pinned_hash=pinned_hash,
                    expected_content_digest=expected_digest,
                    expected_recent_turns_digest=recent_digest,
                    max_age_sec=float(cfg.window_max_age_hours) * 3600.0,
                    now_ts=ts,
                )
            else:
                ok, reason, cand = False, "unsupported", None
            if ok and isinstance(cand, PrewarmCandidate):
                self.stats.candidate_taken_over += 1
                self._last_outcome[scope_key] = "taken_over"
                return TakeoverDecision(
                    mode="prewarm_takeover",
                    prepared_prefix=prepared_prefix,
                    local_prep_hit=local_prep_hit,
                    prewarm_takeover=True,
                    prewarm_cost_ms=cand.latency_ms,
                    prewarm_extra_tokens=cand.total_tokens,
                )
            reject_reason = reason
            if cand is not None:
                self.stats.candidate_discarded += 1
                self._last_outcome[scope_key] = f"discarded:{reason}"
        else:
            # 开关关闭时确保清理任何遗留候选，完全回退原路径
            stale = discard_fn(backend_scope) if callable(discard_fn) else None
            if stale is not None:
                self.stats.candidate_discarded += 1
                self._last_outcome[scope_key] = "discarded:disabled"

        if local_prep_hit and prepared_prefix is not None:
            return TakeoverDecision(
                mode="local_prep_full",
                prepared_prefix=prepared_prefix,
                local_prep_hit=True,
                reject_reason=reject_reason,
            )
        return TakeoverDecision(mode="cold_full", reject_reason=reject_reason)

    def invalidate_scope(self, hub: RuntimeHub, scope_key: str, *, reason: str = "") -> None:
        """记忆/人设/权限/重置变化后立即失效该作用域的本地预备与候选预读会话。"""
        if not scope_key:
            return
        self._local_preps.pop(scope_key, None)
        task = self._inflight_tasks.pop(scope_key, None)
        if task is not None and not task.done():
            task.cancel()
        preempt_fn = getattr(hub.backend, "preempt_prewarm", None)
        if callable(preempt_fn):
            preempt_fn(scope_key)
        discard_fn = getattr(hub.backend, "discard_prewarm_candidate", None)
        discarded = discard_fn(scope_key) if callable(discard_fn) else None
        if discarded is not None:
            self.stats.candidate_discarded += 1
            self._last_outcome[scope_key] = f"invalidated:{reason or 'scope'}"

    def invalidate_all(self, hub: RuntimeHub, *, reason: str = "") -> None:
        """全局状态变化（人设保存/权限护栏变更/切换后端/关闭）时丢弃全部预备与候选。"""
        self._local_preps.clear()
        for sk, task in list(self._inflight_tasks.items()):
            if not task.done():
                task.cancel()
            self._inflight_tasks.pop(sk, None)
        preempt_fn = getattr(hub.backend, "preempt_prewarm", None)
        if callable(preempt_fn):
            preempt_fn("")
        discard_all_fn = getattr(hub.backend, "discard_all_prewarm_candidates", None)
        discarded_cnt = int(discard_all_fn()) if callable(discard_all_fn) else 0
        if discarded_cnt > 0:
            self.stats.candidate_discarded += discarded_cnt

    def get_scope_status(self, hub: RuntimeHub, scope_key: str) -> dict:
        cand = getattr(hub.backend, "get_prewarm_candidate", lambda _sk: None)(scope_key)
        task = self._inflight_tasks.get(scope_key)
        return {
            "local_prepared": scope_key in self._local_preps,
            "candidate_ready": bool(isinstance(cand, PrewarmCandidate) and cand.succeeded),
            "prewarm_in_flight": bool(task is not None and not task.done()),
            "last_outcome": self._last_outcome.get(scope_key, "idle"),
        }

    def get_status_snapshot(self, hub: RuntimeHub) -> dict:
        cfg = hub.config
        cand_map = getattr(hub.backend, "_prewarm_candidates", None)
        ready_cnt = (
            sum(1 for c in cand_map.values() if isinstance(c, PrewarmCandidate) and c.succeeded)
            if isinstance(cand_map, dict)
            else 0
        )
        active_cnt = sum(1 for t in self._inflight_tasks.values() if not t.done())
        return {
            "local_prep_enabled": bool(cfg.window_local_prep_enabled),
            "silent_prewarm_enabled": bool(cfg.window_silent_prewarm_enabled),
            "max_attempts_per_hour": int(cfg.window_prewarm_max_attempts_per_hour),
            "timeout_sec": int(cfg.window_prewarm_timeout_sec),
            "cooldown_sec": int(cfg.window_prewarm_cooldown_sec),
            "active_prewarms": active_cnt,
            "local_prepared_scopes": len(self._local_preps),
            "ready_candidates": ready_cnt,
            "stats": self.stats.to_dict(),
        }
