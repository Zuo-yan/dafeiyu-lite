"""Google Gemini Decision 2 专用决策模型客户端：单次前向 0 输出 Token 的毫秒级判别、记忆重排与三态审校门控。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable

import aiohttp

from .api_secrets import GeminiApiCredentials
from .config import AppConfig
from .storage import MemoryRecord, TurnRecord

DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"


def _decision_endpoints(creds: GeminiApiCredentials) -> list[str]:
    """根据 AI Studio / Vertex AI（Express Mode 或标准项目模式）构造 Decisions API 候选端点。"""
    if creds.provider == "vertex_ai":
        if creds.vertex_project:
            loc = (creds.vertex_location or "global").strip() or "global"
            host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
            return [
                f"https://{host}/v1beta1/projects/{creds.vertex_project}/locations/{loc}/decisions",
                "https://aiplatform.googleapis.com/v1beta1/decisions",
            ]
        return ["https://aiplatform.googleapis.com/v1beta1/decisions"]
    return [DECISIONS_ENDPOINT]


@dataclass(slots=True)
class DecisionResponse:
    """Decisions API 原始结构化响应。"""

    answers: dict[str, dict]
    latency_ms: float
    input_tokens: int
    model: str


@dataclass(slots=True)
class PreflightDecision:
    """前置决策结果：联网时效判定 + 记忆语义重排。"""

    used: bool
    need_web_search: bool = False
    search_prob: float = 0.0
    reranked_memory_ids: tuple[int, ...] = ()
    latency_ms: float = 0.0
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "used": self.used,
            "need_web_search": self.need_web_search,
            "search_prob": round(self.search_prob, 3),
            "reranked_count": len(self.reranked_memory_ids),
            "latency_ms": round(self.latency_ms, 1),
            "error": self.error,
        }


@dataclass(slots=True)
class PostflightDecision:
    """后置质检决策结果：校准概率 + 三态动作分级（pass / patch / rewrite）。"""

    used: bool
    action: str = "pass"  # "pass" | "patch" | "rewrite"
    memory_conflict: float = 0.0
    stale_risk: float = 0.0
    ai_slop: float = 0.0
    off_topic: float = 0.0
    severity_choice: str = "pass"
    severity_confidence: float = 0.0
    latency_ms: float = 0.0
    error: str = ""

    def scores_dict(self) -> dict:
        return {
            "memory_conflict": round(self.memory_conflict, 3),
            "stale_risk": round(self.stale_risk, 3),
            "ai_slop": round(self.ai_slop, 3),
            "off_topic": round(self.off_topic, 3),
            "severity": self.severity_choice,
            "severity_confidence": round(self.severity_confidence, 3),
        }

    def describe_risks(self) -> list[str]:
        """将高概率问题项转成简明中文诊断标签，供 patch/rewrite prompt 精准聚焦。"""
        items: list[str] = []
        if self.memory_conflict >= 0.55:
            items.append(f"记忆/上下文冲突风险({self.memory_conflict:.2f})")
        if self.stale_risk >= 0.55:
            items.append(f"时效过期/事实幻觉风险({self.stale_risk:.2f})")
        if self.ai_slop >= 0.55:
            items.append(f"AI腔/人设偏离/括号旁白风险({self.ai_slop:.2f})")
        if self.off_topic >= 0.55:
            items.append(f"答非所问/边界风险({self.off_topic:.2f})")
        if not items and self.severity_choice != "pass":
            items.append(f"综合分级={self.severity_choice}({self.severity_confidence:.2f})")
        return items


def _clamp01(value: object) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, num))


def _get_noul(answers: dict, key: str) -> float:
    item = answers.get(key)
    if not isinstance(item, dict):
        return 0.0
    return _clamp01(item.get("noul"))


def _get_choice(answers: dict, key: str) -> tuple[str, float, dict]:
    item = answers.get(key)
    if not isinstance(item, dict):
        return "pass", 0.0, {}
    choice = str(item.get("choice") or "pass").strip()
    conf = _clamp01(item.get("confidence"))
    probs = item.get("probabilities") if isinstance(item.get("probabilities"), dict) else {}
    return choice, conf, probs


def _format_recent_turns_brief(recent_turns: Iterable[TurnRecord], *, limit: int = 4, max_chars: int = 120) -> str:
    turns = list(recent_turns)[-limit:]
    if not turns:
        return "（暂无最近对话）"
    lines: list[str] = []
    for t in turns:
        who = "大肥鱼" if t.role == "assistant" else (t.sender_label or "群友")
        snippet = (t.content or "").strip().replace("\n", " ")
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1].rstrip() + "…"
        lines.append(f"- {who}: {snippet}")
    return "\n".join(lines)


class GeminiDecisionClient:
    """基于 aiohttp 的轻量 Gemini Decision 2 REST 客户端（零常驻进程，严格 Fail-Open）。"""

    def __init__(self, config: AppConfig, *, endpoint: str | None = None) -> None:
        self.config = config
        self.endpoint = endpoint
        self.last_error: str = ""

    def is_available(self) -> bool:
        return bool(self.config.decision_enabled and self.config.has_gemini_api_key())

    async def evaluate(
        self,
        *,
        input_text: str,
        questions: dict,
        timeout_sec: float = 6.0,
        credentials: GeminiApiCredentials | None = None,
    ) -> DecisionResponse | None:
        """发送单次并行多题判别请求；无 Key、超时或接口异常时安全返回 None。"""
        creds = credentials or self.config.resolve_gemini_credentials()
        api_key = creds.api_key
        if not api_key or not questions:
            return None
        if credentials is None and not self.config.decision_enabled:
            return None

        payload = {
            "model": (self.config.decision_model or "gemini-decision-2").strip(),
            "input": input_text,
            "questions": questions,
        }
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        endpoints = [self.endpoint] if self.endpoint else _decision_endpoints(creds)
        t0 = time.perf_counter()
        data = None
        try:
            timeout = aiohttp.ClientTimeout(total=max(1.5, float(timeout_sec)))
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for idx, url in enumerate(endpoints):
                    async with session.post(url, json=payload, headers=headers) as resp:
                        if resp.status == 404 and idx + 1 < len(endpoints):
                            continue
                        if resp.status != 200:
                            body = await resp.text()
                            self.last_error = f"HTTP {resp.status}: {body[:120].replace(api_key, '***')}"
                            return None
                        data = await resp.json()
                        break
        except Exception as err:
            msg = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
            self.last_error = msg.replace(api_key, "***")[:120]
            return None

        raw_answers = data.get("answers") if isinstance(data, dict) else None
        if not isinstance(raw_answers, dict):
            self.last_error = "响应缺少 answers 字段"
            return None
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_tokens = int(usage.get("total_input_tokens") or 0)
        self.last_error = ""
        return DecisionResponse(
            answers=raw_answers,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            input_tokens=in_tokens,
            model=payload["model"],
        )

    async def test_connection(self, *, provider: str | None = None) -> dict:
        """发送极简 1 题 noul 探测目标渠道（0 输出 Token），绝不回显 API Key。"""
        creds = self.config.resolve_gemini_credentials(provider=provider)
        if not creds.configured:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": 0.0,
                "detail": "该渠道尚未配置 API Key",
            }
        res = await self.evaluate(
            input_text="连通性探测：你好。",
            questions={
                "ping": {
                    "type": "noul",
                    "instructions": "这段文本是否包含中文问候语？",
                }
            },
            timeout_sec=8.0,
            credentials=creds,
        )
        if res is None:
            return {
                "ok": False,
                "provider": creds.provider,
                "endpoint_mode": creds.endpoint_mode,
                "latency_ms": 0.0,
                "detail": self.last_error or "请求失败",
            }
        return {
            "ok": True,
            "provider": creds.provider,
            "endpoint_mode": creds.endpoint_mode,
            "latency_ms": round(res.latency_ms, 1),
            "detail": f"决策端点连通成功（{res.model}，耗时 {round(res.latency_ms, 1)} ms）",
        }

    async def preflight(
        self,
        *,
        user_text: str,
        recent_turns: Iterable[TurnRecord],
        spacetime_note: str,
        candidate_memories: Iterable[MemoryRecord],
        top_k: int = 8,
    ) -> PreflightDecision:
        """前置决策：单次请求并行评估时效联网需求 + 候选用记忆语义重排。"""
        if not self.is_available():
            return PreflightDecision(used=False)

        cands = list(candidate_memories)[:40]
        questions: dict[str, dict] = {}
        if self.config.web_search_enabled:
            questions["need_web_search"] = {
                "type": "noul",
                "instructions": (
                    "回答当前用户消息是否需要查询最新/实时外部互联网信息"
                    "（如近期新闻、新发布产品/版本、实时价格、天气、赛果、当前事件或不熟悉的专有名词）"
                    "才能准确回答，而不仅是闲聊或已知记忆？"
                ),
            }
        if self.config.decision_memory_rerank and cands:
            for m in cands:
                snippet = (m.content or "").strip().replace("\n", " ")[:80]
                questions[f"mem_{m.id}"] = {
                    "type": "noul",
                    "instructions": (
                        f"记忆 [#{m.id}]（{snippet}）是否与理解或准确回应当前用户消息相关"
                        "（包括需避开的禁忌、个人习惯、设备或背景，即使对方有语音同音错别字）？"
                    ),
                }

        if not questions:
            return PreflightDecision(used=False)

        mem_lines = "\n".join(f"- [#{m.id}] {m.content}" for m in cands) or "（无候选记忆）"
        input_text = (
            f"{spacetime_note}\n\n"
            "## 最近对话\n"
            f"{_format_recent_turns_brief(recent_turns)}\n\n"
            "## 候选长期记忆\n"
            f"{mem_lines}\n\n"
            f"## 当前用户消息\n{user_text}"
        )
        res = await self.evaluate(input_text=input_text, questions=questions, timeout_sec=5.0)
        if res is None:
            return PreflightDecision(used=False, error=self.last_error)

        search_prob = _get_noul(res.answers, "need_web_search") if "need_web_search" in questions else 0.0
        need_search = bool(
            self.config.web_search_enabled and search_prob >= float(self.config.web_search_threshold)
        )

        scored_mems: list[tuple[float, int]] = []
        if self.config.decision_memory_rerank:
            for m in cands:
                prob = _get_noul(res.answers, f"mem_{m.id}")
                if prob >= 0.45:
                    scored_mems.append((prob, m.id))
            scored_mems.sort(key=lambda pair: (-pair[0], -pair[1]))
        reranked_ids = tuple(mid for _, mid in scored_mems[: max(1, int(top_k))])

        return PreflightDecision(
            used=True,
            need_web_search=need_search,
            search_prob=search_prob,
            reranked_memory_ids=reranked_ids,
            latency_ms=res.latency_ms,
        )

    async def postflight(
        self,
        *,
        persona_text: str,
        recent_turns: Iterable[TurnRecord],
        spacetime_note: str,
        review_memories: Iterable[MemoryRecord],
        user_text: str,
        draft_reply: str,
        scope_type: str,
        has_web_search: bool = False,
        has_images: bool = False,
    ) -> PostflightDecision:
        """后置质检决策：校准 4 项风险概率 + 三态严重度分级（pass / patch / rewrite）。"""
        if not self.is_available() or not (draft_reply or "").strip():
            return PostflightDecision(used=False)

        mem_lines = [
            f"- [#{m.id}{' · 置顶' if m.pinned else ''}] {m.content}"
            for m in review_memories
        ]
        mem_block = "\n".join(mem_lines) if mem_lines else "（当前作用域暂无持久化记忆）"
        scope_desc = "主人私聊" if scope_type == "private" else "群聊"
        stale_instruction = (
            "草稿是否与已附带的实时联网信息产生矛盾，或仍存在未核实的最新外部事实错误？"
            if has_web_search
            else "草稿是否可能因未查最新信息而出现时效过期、过时认知或编造外部事实的风险？"
        )
        questions = {
            "memory_conflict": {
                "type": "noul",
                "instructions": "大肥鱼草稿回复是否与长期记忆清单、最近对话或当前时空事实产生明确矛盾？",
            },
            "stale_risk": {
                "type": "noul",
                "instructions": stale_instruction,
            },
            "ai_slop": {
                "type": "noul",
                "instructions": (
                    "大肥鱼草稿回复是否存在明显机械 AI 腔、官僚模板说教、违规括号/星号动作旁白"
                    "或严重偏离大肥鱼口语人设？"
                ),
            },
            "off_topic": {
                "type": "noul",
                "instructions": (
                    "大肥鱼草稿回复是否严重答非所问、漏答核心诉求，或在群聊中泄露了私聊隔离边界？"
                ),
            },
            "severity": {
                "type": "choice",
                "instructions": "综合评估草稿回复应如何处理（目标是正常回复尽量直接 pass 放行）：",
                "criteria": {
                    "pass": "回复准确自然贴合人设，无明显硬伤，可直接发送",
                    "minor_patch": "大方向正确，仅存在局部记忆/事实小偏、轻微AI腔或括号旁白，适合就地微调",
                    "major_rewrite": "存在严重答非所问、核心事实/时效大错或严重违背核心设定，需要打回主模型重新作答",
                },
            },
        }
        input_text = (
            f"当前会话：{scope_desc} · 已附实时联网资料：{'是' if has_web_search else '否'} · "
            f"已附原图：{'是' if has_images else '否'}\n"
            f"{spacetime_note}\n\n"
            "## 角色人设\n"
            f"{(persona_text or '').strip()[:900]}\n\n"
            "## 最近对话\n"
            f"{_format_recent_turns_brief(recent_turns)}\n\n"
            "## 本作用域长期记忆清单\n"
            f"{mem_block}\n\n"
            f"## 用户本轮消息（可能含语音同音错别字）\n{user_text}\n\n"
            f"## 大肥鱼草稿回复\n{draft_reply}"
        )
        res = await self.evaluate(input_text=input_text, questions=questions, timeout_sec=6.0)
        if res is None:
            return PostflightDecision(used=False, error=self.last_error)

        mem_conflict = _get_noul(res.answers, "memory_conflict")
        stale_risk = _get_noul(res.answers, "stale_risk")
        ai_slop = _get_noul(res.answers, "ai_slop")
        off_topic = _get_noul(res.answers, "off_topic")
        sev_choice, sev_conf, _probs = _get_choice(res.answers, "severity")

        p_rewrite = float(self.config.decision_rewrite_threshold)
        p_patch = float(self.config.decision_patch_threshold)
        if (
            (sev_choice == "major_rewrite" and sev_conf >= 0.65)
            or off_topic >= p_rewrite
            or (stale_risk >= p_rewrite and not has_web_search)
        ):
            action = "rewrite"
        elif (
            (sev_choice == "minor_patch" and sev_conf >= 0.62)
            or mem_conflict >= p_patch
            or ai_slop >= p_patch
        ):
            action = "patch"
        else:
            action = "pass"

        return PostflightDecision(
            used=True,
            action=action,
            memory_conflict=mem_conflict,
            stale_risk=stale_risk,
            ai_slop=ai_slop,
            off_topic=off_topic,
            severity_choice=sev_choice,
            severity_confidence=sev_conf,
            latency_ms=res.latency_ms,
        )
