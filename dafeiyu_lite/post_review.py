"""三态分级审校与记忆一致网关：支持 Gemini Decision 2 毫秒级门控、跨池外科微调、大错打回主模型重答与防低改高保护。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Iterable

from .backends import AgyAcpBackend, LLMBackend
from .backends.agy_acp import is_excluded_model, pool_key_for_model
from .config import AppConfig
from .decision_client import GeminiDecisionClient
from .guardrails import QuotaSnapshot
from .persona import _extract_json_object
from .storage import LiteStore, MemoryRecord, TurnRecord

VALID_REVIEW_MODES: tuple[str, ...] = ("off", "smart", "always")

REVIEW_OUTPUT_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["pass", "patch", "rewrite"]},
        "reply": {"type": "string"},
        "feedback": {"type": "string"},
        "need_search": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["action", "reply", "feedback", "need_search", "reason"],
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
    action: str = "pass"  # "pass" | "patch" | "rewrite"
    model_used: str = ""
    latency_ms: float = 0.0
    trigger_reasons: tuple[str, ...] = ()
    issue_reason: str = ""
    rewrite_feedback: str = ""
    need_search: bool = False
    decision_used: bool = False
    decision_latency_ms: float = 0.0
    decision_scores: dict = field(default_factory=dict)
    rewritten_by_primary: bool = False
    search_triggered: bool = False
    search_stage: str = ""
    error: str = ""
    fallback_used: bool = False

    def to_dict(self) -> dict:
        return {
            "triggered": self.triggered,
            "revised": self.revised,
            "action": self.action,
            "model_used": self.model_used,
            "latency_ms": round(self.latency_ms, 1),
            "trigger_reasons": list(self.trigger_reasons),
            "issue_reason": self.issue_reason,
            "need_search": self.need_search,
            "decision_used": self.decision_used,
            "decision_latency_ms": round(self.decision_latency_ms, 1),
            "decision_scores": self.decision_scores,
            "rewritten_by_primary": self.rewritten_by_primary,
            "search_triggered": self.search_triggered,
            "search_stage": self.search_stage,
            "error": self.error,
            "fallback_used": self.fallback_used,
        }

    def metric_badge(self) -> str:
        """返回适合总览观测表展示的短状态文本。"""
        if not self.triggered and not self.search_triggered:
            return ""
        search_suffix = "+联网" if self.search_triggered else ""
        if self.error and not self.revised and not self.rewritten_by_primary:
            return f"放行({self.error[:20]}){search_suffix}"
        if self.rewritten_by_primary:
            reason_part = f": {self.issue_reason[:26]}" if self.issue_reason else ""
            return f"重答(主模型{search_suffix}){reason_part}"
        if self.action == "rewrite" and not self.rewritten_by_primary:
            return f"重答待回(放行{search_suffix})"
        if self.revised:
            short_model = _short_model_tag(self.model_used)
            tag = f"D2→{short_model}" if self.decision_used else short_model
            reason_part = f": {self.issue_reason[:26]}" if self.issue_reason else ""
            return f"微调({tag}{search_suffix}){reason_part}"
        if self.decision_used:
            return f"放行(D2{search_suffix})"
        short_model = _short_model_tag(self.model_used)
        return f"通过({short_model}{search_suffix})"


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


def _model_tier_rank(model_id: str) -> int:
    """估算模型能力层级，用于防「弱审校模型自由改写强主模型」。"""
    low = (model_id or "").lower()
    if "claude-opus" in low:
        return 50
    if "claude-sonnet" in low:
        return 45
    if "gemini-4-neon" in low:
        return 40
    if "gemini-4-carbon" in low or "codex" in low:
        return 35
    if "gemini-4-hydrogen" in low:
        return 25
    return 20


def evaluate_review_trigger(
    *,
    mode: str,
    user_text: str = "",
    draft_reply: str,
    draft_missed_memories: Iterable[MemoryRecord],
    routed_from: str = "",
    decision_enabled: bool = False,
) -> ReviewTriggerDecision:
    """通用、内容无关的审校门控：off 关闭，always 全量，smart 在有 D2 时极速全审、无 D2 时跳过极简应声。"""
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
    if decision_enabled and (len(clean_draft) > 4 or len(clean_user) > 4):
        reasons.append("D2毫秒级质检")
    elif len(clean_draft) > 10 or len(clean_user) > 10:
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


def build_patch_prompt(
    *,
    scope_type: str,
    sender_label: str,
    user_text: str,
    draft_reply: str,
    spacetime_note: str,
    review_memories: Iterable[MemoryRecord],
    persona_text: str = "",
    recent_turns: Iterable[TurnRecord] = (),
    risk_hints: Iterable[str] = (),
    web_search_note: str = "",
    strict_defect_only: bool = False,
) -> str:
    """构造「D2 已检出风险后的精准外科微调」Prompt。"""
    mem_lines = [f"- [#{m.id}{' · 置顶' if m.pinned else ''}] {m.content}" for m in review_memories]
    mem_block = "\n".join(mem_lines) if mem_lines else "（当前作用域暂无持久化记忆）"
    recent_block = _format_recent_context(recent_turns)
    persona_block = persona_text.strip() or "你是「大肥鱼」，住在 QQ 里的蓝色小鲸鱼娘，可爱傲娇、嘴硬心软、自然口语聊天。"
    hints_text = "、".join(risk_hints) or "局部事实/记忆/人设微偏"
    scope_desc = "主人私聊" if scope_type == "private" else "群聊"
    strict_line = (
        "\n⚠️ 当前为轻量模型兜底模式：严禁改动原稿正常语气词或做自由文风润色，**仅修复明确的记忆/事实/边界硬伤或违规括号旁白**；若无硬伤直接输出 action=\"pass\"。\n"
        if strict_defect_only
        else ""
    )
    search_block = f"\n## 实时联网参考摘要\n{web_search_note}\n" if web_search_note else ""

    return (
        "你是「大肥鱼」回复发送前的精准外科微调器。\n"
        f"前置决策模型已标出本条草稿的风险点：{hints_text}。\n"
        f"{strict_line}\n"
        "## 角色灵魂\n"
        f"{persona_block}\n\n"
        "## 微调铁律\n"
        "1. 仅针对确有问题的部分做最小外科修正（例如修正记忆/事实冲突、去除明显 AI 腔或违规括号/星号动作旁白），尽量保留原话好梗与长度。\n"
        "2. 若核对后发现其实并无真实问题，直接返回 {\"action\": \"pass\", \"reply\": \"\", \"feedback\": \"\", \"need_search\": false, \"reason\": \"\"}。\n"
        "3. 若发现问题非常严重（完全答非所问、需要重看原图或补查最新联网资料才能重答），请返回 {\"action\": \"rewrite\", \"reply\": \"\", \"feedback\": \"具体纠偏要点\", \"need_search\": true|false, \"reason\": \"简短原因\"}，不要自己硬编。\n\n"
        f"当前会话：{scope_desc}（发言人：{sender_label}）\n"
        f"{spacetime_note}\n"
        f"{search_block}\n"
        "## 最近对话\n"
        f"{recent_block}\n\n"
        "## 本作用域长期记忆清单\n"
        f"{mem_block}\n\n"
        f"## 对方本轮消息\n{user_text}\n\n"
        f"## 大肥鱼草稿回复\n{draft_reply}\n\n"
        "请只输出一个合法 JSON 对象：\n"
        "{\"action\": \"pass|patch|rewrite\", \"reply\": \"\", \"feedback\": \"\", \"need_search\": false, \"reason\": \"\"}"
    )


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
    web_search_note: str = "",
    strict_defect_only: bool = False,
) -> str:
    """构造无 D2 降级时使用的「收紧门槛三态分级」审校 Prompt（目标放行率 80%+）。"""
    mem_lines = [f"- [#{m.id}{' · 置顶' if m.pinned else ''}] {m.content}" for m in review_memories]
    mem_block = "\n".join(mem_lines) if mem_lines else "（当前作用域暂无持久化记忆）"
    recent_block = _format_recent_context(recent_turns)
    persona_block = persona_text.strip() or "你是「大肥鱼」，住在 QQ 里的蓝色小鲸鱼娘，性格可爱傲娇、嘴硬心软、像熟人一样自然口语聊天。"
    reasons_text = "、".join(trigger_reasons) or "通用审校"
    scope_desc = "主人私聊" if scope_type == "private" else "群聊"
    search_block = f"\n## 实时联网参考摘要\n{web_search_note}\n" if web_search_note else ""
    polish_rule = (
        "- **防低改高严格模式**：当前审校模型轻于主模型，**严禁做主观文风润色或改写正常语气词**，只允许拦截明确的记忆/事实/时效/隔离硬伤。\n"
        if strict_defect_only
        else "- 禁止为了“换一种说法更俏皮”而强行改稿！目标放行率 80%+，只有出现明显瑕疵或严重僵硬 AI 腔时才微调。\n"
    )

    return (
        "你是「大肥鱼」回复发送前的最后一道三态分级审校网关。\n"
        "你的目标是用极高准确率拦截真问题，同时让绝大多数自然合格的回复零损耗快速放行。\n\n"
        "## 角色灵魂\n"
        f"{persona_block}\n\n"
        "## 四维审校标准\n"
        "1. 记忆与事实一致：草稿是否与「长期记忆清单」「最近对话」「实时联网参考」或「时空事实」存在明确冲突（兼容语音输入的同音错别字理解）。\n"
        "2. 切题与时效：是否严重答非所问，或涉及最新新闻/版本/价格/赛果却在用过期知识瞎编？\n"
        "3. 人设底线：是否出现严重机械 AI 腔/官僚模板说教，或违规括号/星号动作旁白。\n"
        "4. 隔离边界：群聊绝不泄露私聊内容；未收到原图绝不编造画面细节。\n\n"
        "## 三态输出决策（严格二选一或放行）\n"
        f"{polish_rule}"
        "- `pass`（默认首选）：无明确硬伤 → {\"action\": \"pass\", \"reply\": \"\", \"feedback\": \"\", \"need_search\": false, \"reason\": \"\"}\n"
        "- `patch`（局部小错）：大方向正确，仅需小幅修正一两处记忆/称呼/括号/明显AI腔 → 填 `reply`（保持原口吻与篇幅）和简短 `reason`。\n"
        "- `rewrite`（罕见方向性大错）：完全答非所问、严重事实/时效错误（需要补联网查证时设 `need_search: true`）或核心人设崩坏 → 不自己写回复，把诊断要点写入 `feedback` 退回主模型重答！\n\n"
        f"当前会话：{scope_desc}（发言人：{sender_label}） · 触发信号：{reasons_text}\n"
        f"{spacetime_note}\n"
        f"{search_block}\n"
        "## 最近对话上下文\n"
        f"{recent_block}\n\n"
        "## 本作用域长期记忆清单\n"
        f"{mem_block}\n\n"
        f"## 对方本轮消息\n{user_text}\n\n"
        f"## 大肥鱼草稿回复\n{draft_reply}\n\n"
        "请只输出一个合法 JSON 对象：\n"
        "{\"action\": \"pass|patch|rewrite\", \"reply\": \"\", \"feedback\": \"\", \"need_search\": false, \"reason\": \"\"}"
    )


def parse_review_output(
    raw_text: str,
    *,
    original_reply: str,
    max_reply_chars: int = 450,
) -> tuple[str, str, str, bool, str]:
    """解析三态审校 JSON（兼容旧版 ok/reply 结构）。

    返回 `(action, final_reply, feedback, need_search, reason)`。
    """
    data = _extract_json_object(raw_text)
    reason = str(data.get("reason") or "").strip()[:120]
    feedback = str(data.get("feedback") or "").strip()[:240]
    need_search = bool(data.get("need_search", False))
    candidate = str(data.get("reply") or "").strip()

    raw_action = str(data.get("action") or "").strip().lower()
    if raw_action in ("pass", "patch", "rewrite"):
        action = raw_action
    else:
        # 兼容旧版 {"ok": true|false, "reply": "..."} 格式
        ok_val = data.get("ok")
        if isinstance(ok_val, str):
            is_ok = ok_val.strip().lower() in ("true", "1", "yes", "ok")
        else:
            is_ok = bool(ok_val)
        action = "pass" if is_ok else "patch"

    if action == "pass":
        return "pass", original_reply, "", False, ""
    if action == "rewrite":
        return "rewrite", original_reply, (feedback or reason or "草稿存在较大偏差，请结合记忆与事实重新作答"), need_search, (reason or "方向性偏差")

    # action == "patch"
    if not candidate or candidate == original_reply.strip():
        return "pass", original_reply, "", False, ""
    if len(candidate) > max_reply_chars:
        candidate = candidate[: max_reply_chars - 1].rstrip() + "…"
    return "patch", candidate, "", need_search, (reason or "修正局部记忆或表达")


def _pick_gemini_fallback(catalog: dict[str, str], exclude: set[str]) -> str:
    for preferred in ("gemini-4-hydrogen-low", "gemini-4-carbon-low", "gemini-4-neon-low"):
        if preferred in catalog and preferred not in exclude:
            return preferred
    for mid in catalog:
        if pool_key_for_model(mid) == "gemini" and mid not in exclude and not is_excluded_model(mid):
            return mid
    return ""


class PostReviewGateway:
    """跨池三态分级审校网关：D2 毫秒级判别 + Sonnet/Gemini 精准微调 + 大错退回主模型重答 + Fail-Open。"""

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
        primary_model: str = "",
        decision_client: GeminiDecisionClient | None = None,
        web_search_note: str = "",
        has_web_search: bool = False,
        has_images: bool = False,
    ) -> ReviewOutcome:
        """执行 D2 优先的三态分级审校；任何异常或超时均 Fail-Open 放行原稿。"""
        pinned_list = list(pinned_memories)
        recalled_list = list(recalled_memories)
        missed_list = list(draft_missed_memories)
        d2_available = bool(decision_client is not None and decision_client.is_available())
        decision = evaluate_review_trigger(
            mode=config.post_review_mode,
            user_text=user_text,
            draft_reply=draft_reply,
            draft_missed_memories=missed_list,
            routed_from=routed_from,
            decision_enabled=d2_available,
        )
        if not decision.should_review:
            return ReviewOutcome(triggered=False, revised=False, final_reply=draft_reply, action="pass")

        review_memories = collect_review_memories(
            store,
            scope_key,
            pinned_memories=pinned_list,
            recalled_memories=recalled_list,
            draft_missed_memories=missed_list,
        )

        # 路径 A：Gemini Decision 2 毫秒级门控
        d2_used = False
        d2_lat = 0.0
        d2_scores: dict = {}
        d2_risks: list[str] = []
        if d2_available and decision_client is not None:
            post_dec = await decision_client.postflight(
                persona_text=persona_text,
                recent_turns=recent_turns,
                spacetime_note=spacetime_note,
                review_memories=review_memories,
                user_text=user_text,
                draft_reply=draft_reply,
                scope_type=scope_type,
                has_web_search=has_web_search,
                has_images=has_images,
            )
            if post_dec.used:
                d2_used = True
                d2_lat = post_dec.latency_ms
                d2_scores = post_dec.scores_dict()
                d2_risks = post_dec.describe_risks()
                if post_dec.action == "pass":
                    return ReviewOutcome(
                        triggered=True,
                        revised=False,
                        final_reply=draft_reply,
                        action="pass",
                        model_used=config.decision_model,
                        latency_ms=d2_lat,
                        trigger_reasons=decision.reasons,
                        decision_used=True,
                        decision_latency_ms=d2_lat,
                        decision_scores=d2_scores,
                    )
                if post_dec.action == "rewrite":
                    need_search = bool(
                        config.web_search_enabled
                        and not has_web_search
                        and post_dec.stale_risk >= float(config.web_search_threshold)
                    )
                    fb_items = d2_risks or ["上版草稿偏离核心诉求或事实，请结合上下文与记忆重新作答"]
                    return ReviewOutcome(
                        triggered=True,
                        revised=False,
                        final_reply=draft_reply,
                        action="rewrite",
                        model_used=config.decision_model,
                        latency_ms=d2_lat,
                        trigger_reasons=decision.reasons,
                        issue_reason="、".join(fb_items)[:100],
                        rewrite_feedback="；".join(fb_items),
                        need_search=need_search,
                        decision_used=True,
                        decision_latency_ms=d2_lat,
                        decision_scores=d2_scores,
                    )
                # post_dec.action == "patch" → 继续走下方生成模型做精准外科微调

        # 路径 B（或 D2 判定 patch）：选择跨池审校/微调模型并附防低改高保护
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
                action="pass",
                latency_ms=d2_lat,
                trigger_reasons=decision.reasons,
                decision_used=d2_used,
                decision_latency_ms=d2_lat,
                decision_scores=d2_scores,
                error="额度池均低于熔断线",
            )

        complete_fn = getattr(backend, "complete_text", None)
        if not callable(complete_fn):
            return ReviewOutcome(
                triggered=True,
                revised=False,
                final_reply=draft_reply,
                action="pass",
                latency_ms=d2_lat,
                trigger_reasons=decision.reasons,
                decision_used=d2_used,
                decision_latency_ms=d2_lat,
                decision_scores=d2_scores,
                error="后端暂不支持审校",
            )

        review_scope = f"review:{scope_key}"
        primary_cand = candidates[0]
        primary_rank = _model_tier_rank(primary_model) if primary_model else 0
        last_err = ""
        skipped_primary = bool(
            config.backend == "agy_acp"
            and config.post_review_model
            and primary_cand != config.post_review_model
            and config.post_review_model in skip_reasons
        )

        for idx, cand_model in enumerate(candidates):
            strict_defect_only = bool(primary_rank > 0 and _model_tier_rank(cand_model) < primary_rank)
            if d2_used:
                prompt_text = build_patch_prompt(
                    scope_type=scope_type,
                    sender_label=sender_label,
                    user_text=user_text,
                    draft_reply=draft_reply,
                    spacetime_note=spacetime_note,
                    review_memories=review_memories,
                    persona_text=persona_text,
                    recent_turns=recent_turns,
                    risk_hints=d2_risks,
                    web_search_note=web_search_note,
                    strict_defect_only=strict_defect_only,
                )
            else:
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
                    web_search_note=web_search_note,
                    strict_defect_only=strict_defect_only,
                )

            try:
                raw_text, used_model, lat_ms, _usage = await complete_fn(
                    scope_key=review_scope,
                    prompt_text=prompt_text,
                    schema=REVIEW_OUTPUT_SCHEMA,
                    model_override=cand_model,
                    timeout_sec=config.post_review_timeout_sec,
                )
                model_cooldowns.pop(cand_model, None)
                action, final_reply, feedback, need_search, issue_reason = parse_review_output(
                    raw_text,
                    original_reply=draft_reply,
                )
                return ReviewOutcome(
                    triggered=True,
                    revised=(action == "patch"),
                    final_reply=final_reply,
                    action=action,
                    model_used=used_model or cand_model,
                    latency_ms=d2_lat + lat_ms,
                    trigger_reasons=decision.reasons,
                    issue_reason=issue_reason,
                    rewrite_feedback=feedback,
                    need_search=need_search,
                    decision_used=d2_used,
                    decision_latency_ms=d2_lat,
                    decision_scores=d2_scores,
                    fallback_used=(idx > 0 or skipped_primary),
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
            action="pass",
            latency_ms=d2_lat,
            trigger_reasons=decision.reasons,
            decision_used=d2_used,
            decision_latency_ms=d2_lat,
            decision_scores=d2_scores,
            error=last_err or "审校调用失败",
            fallback_used=len(candidates) > 1 or skipped_primary,
        )
