"""轻量只读联网查证模块：仅做纯 HTTPS 只读检索（Google Search Grounding 优先、Tavily 兜底），100% 禁文件与命令。"""

from __future__ import annotations

import time
from dataclasses import dataclass

import aiohttp

from .api_secrets import GeminiApiCredentials
from .config import AppConfig

GEMINI_GEN_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
TAVILY_ENDPOINT = "https://api.tavily.com/search"
_GEMINI_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.5-flash-lite", "gemini-3-flash-preview")


def _grounding_urls(creds: GeminiApiCredentials, model_id: str) -> list[str]:
    """根据 AI Studio / Vertex AI（Express Mode 或标准项目模式）构造 generateContent 端点。"""
    if creds.provider == "vertex_ai":
        if creds.vertex_project:
            loc = (creds.vertex_location or "global").strip() or "global"
            host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
            return [
                f"https://{host}/v1/projects/{creds.vertex_project}/locations/{loc}/publishers/google/models/{model_id}:generateContent",
                f"https://{host}/v1beta1/projects/{creds.vertex_project}/locations/{loc}/publishers/google/models/{model_id}:generateContent",
            ]
        return [
            f"https://aiplatform.googleapis.com/v1/publishers/google/models/{model_id}:generateContent",
            f"https://aiplatform.googleapis.com/v1beta1/publishers/google/models/{model_id}:generateContent",
        ]
    return [f"{GEMINI_GEN_BASE}/{model_id}:generateContent"]


@dataclass(slots=True)
class SearchResult:
    """只读联网检索结果。"""

    ok: bool
    summary: str = ""
    sources: tuple[str, ...] = ()
    provider: str = ""
    latency_ms: float = 0.0
    error: str = ""

    def format_prompt_note(self, *, max_chars: int = 650) -> str:
        """格式化为适合注入主/重答 Prompt 的紧凑参考摘要。"""
        clean = (self.summary or "").strip()
        if not self.ok or not clean:
            return ""
        if len(clean) > max_chars - 80:
            clean = clean[: max_chars - 81].rstrip() + "…"
        src_part = f"\n参考来源：{'、'.join(self.sources[:4])}" if self.sources else ""
        return f"{clean}{src_part}"[:max_chars]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "sources": list(self.sources[:4]),
            "latency_ms": round(self.latency_ms, 1),
            "error": self.error,
        }


class ReadOnlyWebSearch:
    """纯只读 HTTPS 实时信息查证器（严格超时与 Fail-Open，绝不泄露 API Key）。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def is_available(self) -> bool:
        return bool(
            self.config.web_search_enabled
            and (self.config.has_gemini_api_key() or self.config.has_tavily_api_key())
        )

    async def search(self, *, user_text: str, spacetime_note: str = "") -> SearchResult:
        """执行只读联网检索：优先 Gemini Google Search Grounding，次选 Tavily。"""
        query = (user_text or "").strip()
        if not self.config.web_search_enabled or not query:
            return SearchResult(ok=False, error="未开启联网查证或查询为空")

        errors: list[str] = []
        if self.config.has_gemini_api_key():
            gem_res = await self._search_gemini_grounding(query=query, spacetime_note=spacetime_note)
            if gem_res.ok:
                return gem_res
            if gem_res.error:
                errors.append(f"gemini:{gem_res.error}")

        if self.config.has_tavily_api_key():
            tav_res = await self._search_tavily(query=query)
            if tav_res.ok:
                return tav_res
            if tav_res.error:
                errors.append(f"tavily:{tav_res.error}")

        if not errors:
            return SearchResult(ok=False, error="未配置可用的联网搜索 API Key")
        return SearchResult(ok=False, error="; ".join(errors)[:160])

    async def _search_gemini_grounding(
        self,
        *,
        query: str,
        spacetime_note: str,
        provider: str | None = None,
    ) -> SearchResult:
        creds = self.config.resolve_gemini_credentials(provider=provider)
        api_key = creds.api_key
        if not api_key:
            return SearchResult(ok=False, error=f"缺少 {creds.provider} API Key")

        models: list[str] = []
        for mid in (self.config.web_search_model, *_GEMINI_FALLBACK_MODELS):
            m = (mid or "").strip()
            if m and m not in models:
                models.append(m)

        prompt = (
            "你是一个客观的实时信息检索摘要器。\n"
            f"{spacetime_note}\n"
            "请联网检索以下用户问题相关的最新事实、版本、日期、价格或赛果，"
            "仅输出 3~5 条极简中文要点，不要角色扮演、不要寒暄废话。\n"
            f"用户问题：{query}"
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 320},
        }
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=max(2.0, float(self.config.web_search_timeout_sec)))
        last_err = ""
        t0 = time.perf_counter()

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for model_id in models[:2]:
                    for url in _grounding_urls(creds, model_id):
                        async with session.post(url, json=payload, headers=headers) as resp:
                            if resp.status == 404:
                                last_err = f"HTTP 404 ({creds.provider}/{model_id})"
                                continue
                            if resp.status != 200:
                                body = await resp.text()
                                last_err = f"HTTP {resp.status}: {body[:100].replace(api_key, '***')}"
                                return SearchResult(
                                    ok=False,
                                    provider=f"google_search:{creds.provider}:{model_id}",
                                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                                    error=last_err,
                                )
                            data = await resp.json()
                            summary, sources = _extract_gemini_grounding(data)
                            if not summary:
                                last_err = "空摘要"
                                return SearchResult(
                                    ok=False,
                                    provider=f"google_search:{creds.provider}:{model_id}",
                                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                                    error=last_err,
                                )
                            return SearchResult(
                                ok=True,
                                summary=summary,
                                sources=sources,
                                provider=f"google_search:{creds.provider}:{model_id}",
                                latency_ms=(time.perf_counter() - t0) * 1000.0,
                            )
        except Exception as err:
            msg = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
            last_err = msg.replace(api_key, "***")[:120]

        return SearchResult(
            ok=False,
            provider=f"google_search:{creds.provider}",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=last_err or "检索失败",
        )

    async def _search_tavily(self, *, query: str) -> SearchResult:
        api_key = self.config.get_tavily_api_key()
        if not api_key:
            return SearchResult(ok=False, error="缺少 TAVILY_API_KEY")

        payload = {
            "api_key": api_key,
            "query": query[:240],
            "search_depth": "basic",
            "max_results": 4,
            "include_answer": True,
        }
        timeout = aiohttp.ClientTimeout(total=max(2.0, float(self.config.web_search_timeout_sec)))
        t0 = time.perf_counter()
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(TAVILY_ENDPOINT, json=payload) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        return SearchResult(
                            ok=False,
                            provider="tavily",
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                            error=f"HTTP {resp.status}: {body[:100].replace(api_key, '***')}",
                        )
                    data = await resp.json()
        except Exception as err:
            msg = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
            return SearchResult(
                ok=False,
                provider="tavily",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=msg.replace(api_key, "***")[:120],
            )

        answer = str(data.get("answer") or "").strip()
        results = data.get("results") if isinstance(data.get("results"), list) else []
        lines: list[str] = []
        sources: list[str] = []
        if answer:
            lines.append(answer)
        for item in results[:4]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("content") or "").strip().replace("\n", " ")[:120]
            if title:
                sources.append(title[:40])
            if not answer and snippet:
                lines.append(f"- {title}: {snippet}" if title else f"- {snippet}")

        summary = "\n".join(lines).strip()
        if not summary:
            return SearchResult(
                ok=False,
                provider="tavily",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error="空结果",
            )
        return SearchResult(
            ok=True,
            summary=summary,
            sources=tuple(dict.fromkeys(sources))[:4],
            provider="tavily",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


def _extract_gemini_grounding(data: dict) -> tuple[str, tuple[str, ...]]:
    candidates = data.get("candidates") if isinstance(data, dict) else None
    if not isinstance(candidates, list) or not candidates:
        return "", ()
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    text_parts = [str(p.get("text") or "").strip() for p in parts if isinstance(p, dict) and p.get("text")]
    summary = "\n".join(text_parts).strip()

    sources: list[str] = []
    gm = first.get("groundingMetadata") if isinstance(first.get("groundingMetadata"), dict) else {}
    chunks = gm.get("groundingChunks") if isinstance(gm.get("groundingChunks"), list) else []
    for ch in chunks:
        if not isinstance(ch, dict):
            continue
        web = ch.get("web") if isinstance(ch.get("web"), dict) else {}
        title = str(web.get("title") or "").strip()
        if title and title not in sources:
            sources.append(title[:40])
            if len(sources) >= 4:
                break
    return summary, tuple(sources)
