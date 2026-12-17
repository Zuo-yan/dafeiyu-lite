"""通用后置审校与记忆一致网关：跨配额池对回答质量、人设自然度与长期记忆一致性做正向把关，并支持 Fail-Open 兜底。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable

from .backends import AgyAcpBackend, LLMBackend
from .backends.agy_acp import is_excluded_model, pool_key_for_model
from .config import AppConfig
from .guardrails import QuotaSnapshot
from .persona import _extract_json_object
from .storage import LiteStore, MemoryRecord, TurnRecord

VALID_REVIEW_MODES: tuple[str, ...] = ("off", "smart", "always")

REVIEW_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "ok": {"type": "boolean"},
        "reply": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["ok", "reply", "reason"],
}


@dataclass(slots=True)
class ReviewTriggerDecision:
    """审校触发判定结果。"""

    should_review: bool
    reasons: tuple[str, ...] = ()
    draft_missed_memories: tuple[MemoryRecord, ...] = ()


@dataclass(slots=True)
class ReviewOutcome:
    """单轮后置审校网关最终产出。"""

    triggered: bool
    revised: bool
    final_reply: str
    model_used: str = ""
    latency_ms: float = 0.0
    trigger_reasons: tuple[str, ...] = ()
    issue_reason: str = ""
    error: str = ""
    fallback_used: bool = False

    def to_dict(self) -> dict:
        return {
            "triggered": self.triggered,
            "revised": self.revised,
            "model_used": self.model_used,
            "latency_ms": round(self.latency_ms, 1),
            "trigger_reasons": list(self.trigger_reasons),
            "issue_reason": self.issue_reason,
            "error": self.error,
            "fallback_used": self.fallback_used,
        }

    def metric_badge(self) -> str:
        """返回适合总览观测表展示的短状态文本。"""
        if not self.triggered:
            return ""
        short_model = _short_model_tag(self.model_used)
        if self.error and not self.revised:
            return f"放行({self.error[:24]})"
        if self.revised:
            reason_part = f": {self.issue_reason[:32]}" if self.issue_reason else ""
            return f"微调({short_model}){reason_part}"
        return f"通过({short_model})"


def _short_model_tag(model_id: str) -> str:
    low = (model_id or "").lower()
    if "sonnet" in low:
        return "Sonnet"
    if "opus" in low:
        return "Opus"
    if "hydrogen" in low:
        return "Hydrogen"
    if "carbon" in low:
        return "Carbon"
    if "neon" in low:
        return "Neon"
    if "codex" in low:
        return "Codex"
    return model_id or "Review"


def evaluate_review_trigger(
    *,
    mode: str,
    user_text: str = "",
    draft_reply: str,
    draft_missed_memories: Iterable[MemoryRecord],
    routed_from: str = "",
) -> ReviewTriggerDecision:
    """通用、内容无关的审校门控：off 关闭，always 全量，smart 跳过极短寒暄其余全题材把关。"""
    missed = tuple(draft_missed_memories)
    clean_draft = (draft_reply or "").strip()
    clean_user = (user_text or "").strip()
    if mode == "off" or not clean_draft:
        return ReviewTriggerDecision(False, (), missed)
    if mode == "always":
        return ReviewTriggerDecision(True, ("全量审校",), missed)

    reasons: list[str] = []
    if missed:
        reasons.append("草稿反查命中记忆")
    if routed_from:
        reasons.append("容灾切换护航")
    if len(clean_draft) > 10 or len(clean_user) > 10:
        reasons.append("实质对话通用审校")
    return ReviewTriggerDecision(bool(reasons), tuple(reasons), missed)


def collect_review_memories(
    store: LiteStore,
    scope_key: str,
    *,
    pinned_memories: Iterable[MemoryRecord],
    recalled_memories: Iterable[MemoryRecord],
    draft_missed_memories: Iterable[MemoryRecord],
    max_full_count: int = 60,
    max_chars: int = 3200,
) -> list[MemoryRecord]:
    """收集送入审校网关的本作用域记忆（严格物理隔离、在预算内尽力全量覆盖）。"""
    all_active = store.list_memories(scope_key, status="active")
    if not all_active:
        return []

    ordered: list[MemoryRecord] = []
    seen: set[int] = set()

    def _push_all(items: Iterable[MemoryRecord]) -> None:
        for rec in items:
            if rec.scope_key != scope_key or rec.id in seen:
                continue
            seen.add(rec.id)
            ordered.append(rec)

    _push_all(pinned_memories)
    _push_all(draft_missed_memories)
    _push_all(recalled_memories)
    if len(all_active) <= max_full_count:
        _push_all(all_active)
    else:
        _push_all(all_active[:10])
        ordered = ordered[:35]

    result: list[MemoryRecord] = []
    used_chars = 0
    for rec in ordered:
        line_len = len(rec.content) + 16
        if result and used_chars + line_len > max_chars:
            break
        result.append(rec)
        used_chars += line_len
    return result


def _format_recent_context(recent_turns: Iterable[TurnRecord], *, limit: int = 4, max_turn_chars: int = 120) -> str:
    """提取最近几轮精简对话上下文，帮助审校模型准确理解语境与语音输入连贯性。"""
    turns = list(recent_turns)[-limit:]
    if not turns:
        return "（暂无最近对话）"
    lines: list[str] = []
    for t in turns:
        who = "大肥鱼" if t.role == "assistant" else (t.sender_label or "群友")
        snippet = (t.content or "").strip().replace("\n", " ")
        if len(snippet) > max_turn_chars:
            snippet = snippet[: max_turn_chars - 1].rstrip() + "…"
        lines.append(f"- {who}: {snippet}")
    return "\n".join(lines)


def build_review_prompt(
    *,
    scope_type: str,
    sender_label: str,
    user_text: str,
    draft_reply: str,
    spacetime_note: str,
    review_memories: Iterable[MemoryRecord],
    persona_text: str = "",
    recent_turns: Iterable[TurnRecord] = (),
    trigger_reasons: Iterable[str] = (),
) -> str:
    """构造通用四维正向审校 Prompt：融合人设、近期对话、长期记忆与时空事实。"""
    mem_lines = [
        f"- [#{m.id}{' · 置顶' if m.pinned else ''}] {m.content}"
        for m in review_memories
    ]
    mem_block = "\n".join(mem_lines) if mem_lines else "（当前作用域暂无持久化记忆）"
    recent_block = _format_recent_context(recent_turns)
    persona_block = persona_text.strip() or "你是「大肥鱼」，住在 QQ 里的蓝色小鲸鱼娘，性格可爱傲娇、嘴硬心软、像熟人一样自然口语聊天。"
    reasons_text = "、".join(trigger_reasons) or "通用审校"
    scope_desc = "主人私聊" if scope_type == "private" else "群聊"

    return (
        "你是「大肥鱼」回复发送前的最后一道通用质量与记忆一致性审校网关。\n"
        "你的职责不是机械挑刺，而是在保持高速放行的前提下，让最终发出的每条回复在准确性、人设灵气与贴心度上明显更好。\n\n"
        "## 角色灵魂（审校与微调必须严格贴合）\n"
        f"{persona_block}\n\n"
        "## 四维通用审校标准\n"
        "1. 记忆与事实一致：核对草稿是否与下方「长期记忆清单」「最近对话」或「时空事实」存在任何自相矛盾（包括个人习惯、偏好、称呼、设备、约定与近况）；注意对方常使用语音输入，若本轮消息有同音错别字或断句口误，应结合上下文与记忆顺着真实意图回答，不要抓错字硬杠。\n"
        "2. 切题共情与含金量：草稿是否真正接住了对方的情绪、痛点或梗点？如果答非所问、漏答关键点、空洞敷衍或用泛泛常识套用（忽略了已有事实），应主动补正。\n"
        "3. 活人感与人设自然度：去掉机械 AI 腔（如端水总结、官僚客套、死板分条说教、无意义重复），修正违规括号/星号动作旁白，保持大肥鱼嘴硬心软、生动亲切的熟人口吻。\n"
        "4. 隔离与边界底线：群聊绝对不能泄露任何私聊上下文；未收到原图时不编造画面细节。\n\n"
        "## 输出原则\n"
        "- 若草稿在以上四个维度都已经自然贴切、无记忆/事实冲突且有活人感：必须立即原样放行，输出 {\"ok\": true, \"reply\": \"\", \"reason\": \"\"}，严禁为改而改或越改越僵！\n"
        "- 若发现任何事实/记忆冲突，或通过轻量润色能让回复质量、共情度和人设灵气获得明显提升：输出 {\"ok\": false, \"reply\": \"优化后的大肥鱼回复\", \"reason\": \"简短说明提升/修正点\"}。\n"
        "- 微调时务必保留原草稿中有效信息与好梗，口语精炼不啰嗦，禁止添加括号/星号旁白。\n\n"
        f"当前会话：{scope_desc}（发言人：{sender_label}） · 触发信号：{reasons_text}\n"
        f"{spacetime_note}\n\n"
        "## 最近对话上下文\n"
        f"{recent_block}\n\n"
        "## 本作用域长期记忆清单\n"
        f"{mem_block}\n\n"
        f"## 对方本轮消息\n{user_text}\n\n"
        f"## 大肥鱼草稿回复\n{draft_reply}\n\n"
        "请只输出一个合法 JSON 对象：\n"
        "{\"ok\": true|false, \"reply\": \"\", \"reason\": \"\"}"
    )


def parse_review_output(
    raw_text: str,
    *,
    original_reply: str,
    max_reply_chars: int = 450,
) -> tuple[bool, str, str]:
    """解析审校模型 JSON 输出，返回 `(revised, final_reply, reason)`。"""
    data = _extract_json_object(raw_text)
    ok_val = data.get("ok")
    if isinstance(ok_val, str):
        is_ok = ok_val.strip().lower() in ("true", "1", "yes", "ok")
    else:
        is_ok = bool(ok_val)
    reason = str(data.get("reason") or "").strip()[:120]
    candidate = str(data.get("reply") or "").strip()

    if is_ok or not candidate or candidate == original_reply.strip():
        return False, original_reply, ""
    if len(candidate) > max_reply_chars:
        candidate = candidate[: max_reply_chars - 1].rstrip() + "…"
    return True, candidate, reason or "优化表达或修正记忆冲突"


def _pick_gemini_fallback(catalog: dict[str, str], exclude: set[str]) -> str:
    """当配置的兜底模型不在当前账号目录中时，自动挑选最轻量的 Gemini 模型。"""
    for preferred in ("gemini-4-hydrogen-low", "gemini-4-carbon-low", "gemini-4-neon-low"):
        if preferred in catalog and preferred not in exclude:
            return preferred
    for mid in catalog:
        if pool_key_for_model(mid) == "gemini" and mid not in exclude and not is_excluded_model(mid):
            return mid
    return ""


class PostReviewGateway:
    """跨池通用后置审校与记忆一致性网关，严格隔离会话并保证 Fail-Open 放行。"""

    def build_candidate_models(
        self,
        *,
        config: AppConfig,
        backend: LLMBackend,
        quota_snap: QuotaSnapshot | None,
        model_catalog: dict[str, str],
        model_cooldowns: dict[str, tuple[float, str]],
        now: float | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """构造「审校主模型 -> 跨池兜底模型」列表，自动跳过低于熔断线额度池并后置冷却模型。"""
        if config.backend != "agy_acp":
            return [""], {}

        catalog = model_catalog or (backend.model_catalog if isinstance(backend, AgyAcpBackend) else {})
        raw_chain: list[str] = []
        primary = (config.post_review_model or "").strip()
        fallback = (config.post_review_fallback_model or "").strip()
        for mid in (primary, fallback):
            if not mid or is_excluded_model(mid) or mid in raw_chain:
                continue
            if catalog and mid not in catalog:
                continue
            raw_chain.append(mid)

        if not any(pool_key_for_model(m) == "gemini" for m in raw_chain):
            auto_gemini = _pick_gemini_fallback(catalog, set(raw_chain)) if catalog else (fallback or "gemini-4-hydrogen-low")
            if auto_gemini and auto_gemini not in raw_chain and not is_excluded_model(auto_gemini):
                raw_chain.append(auto_gemini)

        ts = time.monotonic() if now is None else float(now)
        guard = getattr(backend, "quota_guard", None)
        skip_reasons: dict[str, str] = {}
        healthy: list[str] = []
        for mid in raw_chain:
            pool_key = pool_key_for_model(mid)
            if quota_snap is not None and guard is not None and hasattr(guard, "is_pool_healthy"):
                if not guard.is_pool_healthy(quota_snap, pool_key):
                    skip_reasons[mid] = f"{pool_key} 额度池低于熔断线"
                    continue
            healthy.append(mid)

        ready: list[str] = []
        cooling: list[str] = []
        for mid in healthy:
            cd = model_cooldowns.get(mid)
            if cd is not None and cd[0] > ts:
                cooling.append(mid)
            else:
                ready.append(mid)
        return (ready + cooling), skip_reasons

    async def review(
        self,
        *,
        config: AppConfig,
        backend: LLMBackend,
        store: LiteStore,
        quota_snap: QuotaSnapshot | None,
        model_catalog: dict[str, str],
        model_cooldowns: dict[str, tuple[float, str]],
        scope_key: str,
        scope_type: str,
        sender_label: str,
        user_text: str,
        draft_reply: str,
        spacetime_note: str,
        pinned_memories: Iterable[MemoryRecord],
        recalled_memories: Iterable[MemoryRecord],
        draft_missed_memories: Iterable[MemoryRecord],
        persona_text: str = "",
        recent_turns: Iterable[TurnRecord] = (),
        routed_from: str = "",
    ) -> ReviewOutcome:
        """执行通用审校门控与跨池正向微调；任何故障或超时均 Fail-Open 返回原稿。"""
        pinned_list = list(pinned_memories)
        recalled_list = list(recalled_memories)
        missed_list = list(draft_missed_memories)
        decision = evaluate_review_trigger(
            mode=config.post_review_mode,
            user_text=user_text,
            draft_reply=draft_reply,
            draft_missed_memories=missed_list,
            routed_from=routed_from,
        )
        if not decision.should_review:
            return ReviewOutcome(triggered=False, revised=False, final_reply=draft_reply)

        candidates, skip_reasons = self.build_candidate_models(
            config=config,
            backend=backend,
            quota_snap=quota_snap,
            model_catalog=model_catalog,
            model_cooldowns=model_cooldowns,
        )
        if not candidates:
            return ReviewOutcome(
                triggered=True,
                revised=False,
                final_reply=draft_reply,
                trigger_reasons=decision.reasons,
                error="额度池均低于熔断线",
            )

        review_memories = collect_review_memories(
            store,
            scope_key,
            pinned_memories=pinned_list,
            recalled_memories=recalled_list,
            draft_missed_memories=missed_list,
        )

        prompt_text = build_review_prompt(
            scope_type=scope_type,
            sender_label=sender_label,
            user_text=user_text,
            draft_reply=draft_reply,
            spacetime_note=spacetime_note,
            review_memories=review_memories,
            persona_text=persona_text,
            recent_turns=recent_turns,
            trigger_reasons=decision.reasons,
        )
        review_scope = f"review:{scope_key}"
        primary_cand = candidates[0]
        last_err = ""
        skipped_primary = bool(
            config.backend == "agy_acp"
            and config.post_review_model
            and primary_cand != config.post_review_model
            and config.post_review_model in skip_reasons
        )

        complete_fn = getattr(backend, "complete_text", None)
        if not callable(complete_fn):
            return ReviewOutcome(
                triggered=True,
                revised=False,
                final_reply=draft_reply,
                trigger_reasons=decision.reasons,
                error="后端暂不支持审校",
            )

        for idx, cand_model in enumerate(candidates):
            try:
                raw_text, used_model, lat_ms, _usage = await complete_fn(
                    scope_key=review_scope,
                    prompt_text=prompt_text,
                    schema=REVIEW_OUTPUT_SCHEMA,
                    model_override=cand_model,
                    timeout_sec=config.post_review_timeout_sec,
                )
                model_cooldowns.pop(cand_model, None)
                revised, final_reply, issue_reason = parse_review_output(
                    raw_text,
                    original_reply=draft_reply,
                )
                return ReviewOutcome(
                    triggered=True,
                    revised=revised,
                    final_reply=final_reply,
                    model_used=used_model or cand_model,
                    latency_ms=lat_ms,
                    trigger_reasons=decision.reasons,
                    issue_reason=issue_reason,
                    fallback_used=(idx > 0 or skipped_primary),
                )
            except NotImplementedError:
                return ReviewOutcome(
                    triggered=True,
                    revised=False,
                    final_reply=draft_reply,
                    trigger_reasons=decision.reasons,
                    error="后端暂不支持审校",
                )
            except Exception as err:
                err_brief = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
                last_err = err_brief[:120]
                if config.backend == "agy_acp" and cand_model and config.model_cooldown_sec > 0:
                    model_cooldowns[cand_model] = (
                        time.monotonic() + config.model_cooldown_sec,
                        f"审校失败: {last_err[:80]}",
                    )
                if idx + 1 < len(candidates):
                    print(
                        f"Post-review failover: {cand_model} failed ({last_err}), trying {candidates[idx + 1]}",
                        flush=True,
                    )
                    continue

        return ReviewOutcome(
            triggered=True,
            revised=False,
            final_reply=draft_reply,
            trigger_reasons=decision.reasons,
            error=last_err or "审校调用失败",
            fallback_used=len(candidates) > 1 or skipped_primary,
        )
