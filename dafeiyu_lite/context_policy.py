"""只依赖本地信号的上下文策略。保留原有硬限制，不推算远端缓存状态。"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field

from .memory_cues import wants_episode_detail

_DETAIL = re.compile(
    r"记住|别忘|更正|纠正|纠错|改成|换成|改为|不再|错了|不是|过敏|忌口|不能吃|"
    r"照旧|上回|老规矩|原来|平时|习惯|偏好|叫什么|生日|纪念日|约好|安排|计划|那家|常去|哪种"
)


@dataclass(frozen=True, slots=True)
class RecallBudget:
    mode: str
    items: int
    chars: int
    sonnets: int


def detail_topic(text: str) -> bool:
    """换窗和记忆预算各自可关闭，但应当对需要连续上下文的话题作出一致判断。"""
    return bool(_DETAIL.search(text) or wants_episode_detail(text) or len(text) > 72)


def recall_budget(text: str, *, items: int, chars: int, adaptive: bool, trivial: bool,
                  rich_input: bool, pressure: bool) -> RecallBudget:
    """置顶记忆与情景回忆另计。不会因窗口压力削减纠错与追问的检索结果。"""
    if trivial or items <= 0:
        return RecallBudget("skip", 0, 0, 0)
    if not adaptive:
        return RecallBudget("fixed", items, chars, min(2, max(0, items - 1)))
    if rich_input or detail_topic(text):
        return RecallBudget("detail", items, chars, min(2, items))
    if pressure or len(text.strip()) <= 8:
        return RecallBudget("compact", min(items, 3), max(180, chars // 2), 1)
    return RecallBudget("normal", min(items, 6), max(180, chars * 3 // 4), min(2, items))


@dataclass(slots=True)
class WindowTiming:
    """会话内相同模型、短增量首稿的首段观测。前 3 次作为基线，另存近 3 次。"""

    model: str = ""
    baseline: list[float] = field(default_factory=list)
    recent: list[float] = field(default_factory=list)
    last_at: float = 0.0

    def observe(self, model: str, call: dict, *, now: float) -> None:
        # 网络空闲过久、切换思考档位或模型时丢弃不再可比的基线。
        if model != self.model or now - self.last_at > 1800:
            self.model = model
            self.baseline.clear()
            self.recent.clear()
        ms = call.get("first_text_ms")
        if (call.get("stage") != "draft" or call.get("mode") != "delta" or not call.get("ok")
                or call.get("fallback") or call.get("images") or not 0 < call.get("chars", 0) <= 800
                or type(ms) not in (float, int) or not math.isfinite(ms) or ms <= 0):
            return
        self.last_at = now
        if len(self.baseline) < 3:
            self.baseline.append(ms)
        else:
            self.recent.append(ms)
            del self.recent[:-3]

    def slowing(self, model: str, *, now: float) -> bool:
        if (self.model != model or now - self.last_at > 1800
                or len(self.baseline) < 3 or len(self.recent) < 3):
            return False
        base = statistics.median(self.baseline)
        threshold = max(base * 2, base + 1000)
        return self.recent[-1] >= threshold and statistics.median(self.recent) >= threshold
