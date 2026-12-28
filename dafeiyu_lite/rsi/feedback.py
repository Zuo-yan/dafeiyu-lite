"""聊天改进建议收集器（零额外模型开销、默认仅收主人发言防群聊注入）。

在日常 QQ 私聊、QQ 群聊或网页试聊中，当主人自然提到 Bug、功能愿望或体验吐槽时，
以纯本地规则毫秒级捕获并落盘至 `runtime/rsi_lab/chat_feedback.json`，作为每 24 小时
（或手动点「立即进行改进」）有限自我改进的**首要输入来源**。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import unicodedata
from datetime import datetime
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from ..private_notebook import safe_private_text
from .guardrails import is_rsi_protected_path, normalize_rel_path

MAX_FEEDBACK_ITEMS = 80

FEEDBACK_CATEGORY_LABELS: dict[str, str] = {
    "bugfix": "Bug 反馈",
    "feature": "新功能需求",
    "improvement": "体验改进",
}

CHANNEL_LABELS: dict[str, str] = {
    "qq_private": "QQ 私聊",
    "qq_group": "QQ 群聊",
    "webui_sandbox": "网页试聊",
    "manual_note": "控制台补充",
}

# 明确表达 Bug / 故障 / 错乱的轻量规则
_BUG_RE = re.compile(
    r"(?:"
    r"修一下|修复(?:一下)?|有个?\s*bug|出\s*bug|报\s*bug|bug\s*了|"
    r"报错|崩溃|崩了|卡死了|乱码|漏发|重复发|没生效|失效了|不工作|"
    r"(?:提醒|时间|日程|记忆|表情|天气|搜索|插件|回复|引用|手账|日记|控制台|模型|路由).{0,10}(?:错了|不对|不准|失败|坏了|丢了|漏了|出问题|有毛病)|"
    r"(?:算错了|发错了|识别错了|解析错了|记错了|答非所问)"
    r")",
    re.IGNORECASE,
)

# 明确表达新功能愿望的轻量规则
_FEATURE_RE = re.compile(
    r"(?:"
    r"能不能(?:加|增加|新增|做|支持|搞|弄|实现)(?:一个|个|一下)?|"
    r"可以(?:加|增加|新增|支持)(?:一个|个|一下)?|"
    r"希望(?:你能|以后能|可以)?(?:支持|加上|增加|新增|实现)|"
    r"想要(?:一个|个)?.*(?:功能|能力|开关|命令|按钮|页面)|"
    r"(?:加|增加|新增)(?:一个|个).{1,24}(?:功能|支持|能力|模式|开关|命令|提示)|"
    r"帮我(?:做个|加个|写个|实现).{1,24}(?:功能|能力|工具)"
    r")",
    re.IGNORECASE,
)

# 明确表达体验优化 / 自我改进建议的轻量规则
_IMPROVE_RE = re.compile(
    r"(?:"
    r"改进(?:一下)?|优化(?:一下)?|自我改进|提个?(?:改进)?建议|记录(?:一下)?(?:建议|需求|bug)|"
    r"回头(?:改改|改一下|优化|修一下)|下次(?:改改|改进|优化)|"
    r"(?:回复|响应|速度|搜索|记忆|提醒|界面|页面|控制台|表情).{0,8}(?:太慢|好慢|延迟太高|不好用|太乱|太长|太啰嗦|不方便|改改|调整一下)"
    r")",
    re.IGNORECASE,
)

# 过滤明显纯闲聊或过短/过长噪音
_IGNORE_NOISE_RE = re.compile(
    r"^(?:哈哈+|呵呵+|哦+|嗯+|好吧|好的|收到|谢谢|晚安|早安|在吗|吃了吗|干嘛呢)[!！。.~～?？]*$"
)

# 关键词 -> 最可能关联的非受保护 dafeiyu_lite 源码文件
_TOPIC_FILE_HINTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"提醒|闹钟|定时|日程|倒计时|关心", re.I), ("dafeiyu_lite/reminder_text.py", "dafeiyu_lite/reminders.py")),
    (re.compile(r"记忆|记住|忘掉|图谱|回忆|摘要|上下文", re.I), ("dafeiyu_lite/memory_cues.py", "dafeiyu_lite/memory_graph.py", "dafeiyu_lite/context_budget.py")),
    (re.compile(r"手账|日记|黑话|口头禅|词典|称呼", re.I), ("dafeiyu_lite/private_notebook.py", "dafeiyu_lite/notebook_learner.py")),
    (re.compile(r"表情|贴纸|斗图|动图", re.I), ("dafeiyu_lite/stickers.py", "dafeiyu_lite/sticker_seed.py")),
    (re.compile(r"模型|路由|切换|超时|重试|限流|配额|慢", re.I), ("dafeiyu_lite/dynamic_router.py", "dafeiyu_lite/api_resilience.py", "dafeiyu_lite/guardrails.py")),
    (re.compile(r"天气|B站|bilibili|Steam|维基|萌娘|Spotify|拓展|插件|推文", re.I), ("dafeiyu_lite/integrations/manager.py",)),
    (re.compile(r"控制台|网页|界面|页面|按钮|前端|聊天记录|气泡|引用", re.I), ("dafeiyu_lite/webui.py", "dafeiyu_lite/qq_chat_display.py")),
    (re.compile(r"心情|精力|投喂|陪伴|生日|纪念日|节日|时区|时间", re.I), ("dafeiyu_lite/life_engine.py", "dafeiyu_lite/special_days.py", "dafeiyu_lite/spacetime.py")),
    (re.compile(r"人设|语气|性格|说话|提示词", re.I), ("dafeiyu_lite/persona.py",)),
)


_KNOWN_HINTS = frozenset(name for _, files in _TOPIC_FILE_HINTS for name in files)
_NO_CAPTURE = re.compile(
    r"(?:别|不[要用许能可想]?|勿|禁止|请勿).{0,12}(?:记录|记住|收集|留存|保存|上传|入库|收录|提交|写入|记下来)"
    r"|(?:donot|don['’]?t|never)(?:log|save|store|record|remember|collect|share)", re.I,
)
_SCOPE_DIGEST = re.compile(r"scope_[0-9a-f]{32}")


def safe_feedback_text(text: str) -> str:
    """先对全文检查拒绝记录的意图和敏感内容，再限制保存长度。"""
    raw = unicodedata.normalize("NFKC", text or "").strip()
    if not raw or len(raw) > 800 or _NO_CAPTURE.search(re.sub(r"\s+", "", raw)):
        return ""
    if not safe_private_text(raw):
        return ""
    return " ".join(raw.split())[:400]


def _scope_digest(scope: str) -> str:
    if not scope or _SCOPE_DIGEST.fullmatch(scope):
        return scope
    return "scope_" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]


@dataclass(slots=True)
class ChatFeedbackItem:
    """从日常聊天中收集的一条用户改进建议或 Bug 反馈。"""

    feedback_id: str
    category: str  # "bugfix" | "feature" | "improvement"
    user_text: str
    context_reply: str = ""
    channel: str = "qq_private"
    scope_key: str = ""
    sender_label: str = ""
    hint_files: list[str] = field(default_factory=list)
    status: str = "pending"  # "pending" | "addressed" | "ignored"
    linked_proposal_id: str = ""
    fingerprint: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("scope_key", "sender_label", "context_reply", "fingerprint"):
            data.pop(key, None)
        data["category_label"] = FEEDBACK_CATEGORY_LABELS.get(self.category, "体验改进")
        data["channel_label"] = CHANNEL_LABELS.get(self.channel, self.channel)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChatFeedbackItem":
        cat = str(raw.get("category") or "improvement").strip().lower()
        if cat not in FEEDBACK_CATEGORY_LABELS:
            cat = "improvement"
        channel = str(raw.get("channel") or "qq_private")
        scope = str(raw.get("scope_key") or "")
        text = safe_feedback_text(str(raw.get("user_text") or ""))
        # 旧试聊没有保存授权标识，避免把历史预览当成已授权建议。
        if channel == "webui_sandbox" and not _SCOPE_DIGEST.fullmatch(scope):
            text = ""
        return cls(
            feedback_id=str(raw.get("feedback_id") or ""),
            category=cat,
            user_text=text,
            channel=channel,
            scope_key=_scope_digest(scope),
            hint_files=[str(x) for x in (raw.get("hint_files") or []) if isinstance(x, str) and x in _KNOWN_HINTS],
            status=str(raw.get("status") or "pending") if text else "ignored",
            linked_proposal_id=str(raw.get("linked_proposal_id") or ""),
            fingerprint=_fingerprint(text),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


def feedback_batch(items: Sequence[ChatFeedbackItem], *, include_chat: bool = True) -> list[ChatFeedbackItem]:
    """每次只处理同一来源、同一会话的建议，手动建议独立成组。"""
    eligible = [
        item for item in items
        if item.status == "pending" and item.channel in CHANNEL_LABELS
        and (include_chat or item.channel == "manual_note") and safe_feedback_text(item.user_text)
    ]
    if not eligible:
        return []
    first = eligible[0]
    return [item for item in eligible
            if (item.channel, item.scope_key) == (first.channel, first.scope_key)][:6]


def infer_hint_files(text: str, repo_root: Path | None = None) -> list[str]:
    """根据用户描述的关键词推断最可能相关的非受保护源码文件。"""
    found: list[str] = []
    for pat, candidates in _TOPIC_FILE_HINTS:
        if pat.search(text or ""):
            for rel in candidates:
                norm = normalize_rel_path(rel)
                if is_rsi_protected_path(norm) or norm in found:
                    continue
                if repo_root is not None and not (repo_root / norm).is_file():
                    continue
                found.append(norm)
    return found[:4]


def detect_chat_feedback(user_text: str, *, repo_root: Path | None = None) -> tuple[str, list[str]] | None:
    """纯本地零延迟判定聊天消息是否包含 Bug 反馈、新功能需求或改进建议。

    返回 `(category, hint_files)` 或 `None`（普通闲聊不收集）。
    """
    clean = safe_feedback_text(user_text)
    if len(clean) < 5:
        return None
    if _IGNORE_NOISE_RE.fullmatch(clean):
        return None

    category = ""
    if _BUG_RE.search(clean):
        category = "bugfix"
    elif _FEATURE_RE.search(clean):
        category = "feature"
    elif _IMPROVE_RE.search(clean):
        category = "improvement"
    if not category:
        return None

    return category, infer_hint_files(clean, repo_root=repo_root)


def _fingerprint(text: str) -> str:
    norm = re.sub(r"[\s，。！？、,.!?~～]+", "", (text or "").lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class RsiFeedbackStore:
    """持久化存储从聊天中收集的改进建议队列。"""

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = Path(out_dir).resolve()
        self.path = self.out_dir / "chat_feedback.json"

    def _load(self) -> list[ChatFeedbackItem]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else []
            if not isinstance(items, list):
                return []
            out = [ChatFeedbackItem.from_dict(x) for x in items if isinstance(x, dict) and x.get("feedback_id")]
            out.sort(key=lambda x: x.created_at, reverse=True)
            return out
        except Exception:
            return []

    def _save(self, items: Sequence[ChatFeedbackItem]) -> None:
        trimmed = sorted(items, key=lambda x: x.created_at, reverse=True)[:MAX_FEEDBACK_ITEMS]
        _write_json_atomic(
            self.path,
            {"updated_at": time.time(), "items": [asdict(x) for x in trimmed]},
        )

    def list_items(self, *, status: str = "") -> list[ChatFeedbackItem]:
        items = self._load()
        if status:
            return [x for x in items if x.status == status]
        return items

    def get(self, feedback_id: str) -> ChatFeedbackItem | None:
        for item in self._load():
            if item.feedback_id == feedback_id:
                return item
        return None

    def add_item(
        self,
        *,
        category: str,
        user_text: str,
        context_reply: str = "",
        channel: str = "qq_private",
        scope_key: str = "",
        sender_label: str = "",
        hint_files: Sequence[str] = (),
    ) -> ChatFeedbackItem | None:
        clean_text = safe_feedback_text(user_text)
        if not clean_text or channel not in CHANNEL_LABELS:
            return None
        scope = _scope_digest(scope_key)
        fp = _fingerprint(clean_text)
        items = self._load()
        for existing in items:
            if (existing.fingerprint == fp and existing.status == "pending"
                    and (existing.channel, existing.scope_key) == (channel, scope)):
                return None

        now = time.time()
        cat = category if category in FEEDBACK_CATEGORY_LABELS else "improvement"
        item = ChatFeedbackItem(
            feedback_id=f"fb_{datetime.fromtimestamp(now, ZoneInfo('UTC')):%Y%m%d_%H%M%S}_{secrets.token_hex(3)}",
            category=cat,
            user_text=clean_text,
            channel=channel,
            scope_key=scope,
            hint_files=[f for f in hint_files if f in _KNOWN_HINTS and not is_rsi_protected_path(f)][:4],
            status="pending",
            fingerprint=fp,
            created_at=now,
            updated_at=now,
        )
        items.insert(0, item)
        self._save(items)
        return item

    def capture_from_chat(
        self,
        *,
        user_text: str,
        assistant_reply: str = "",
        channel: str = "qq_private",
        scope_key: str = "",
        sender_label: str = "",
        is_owner: bool = False,
        owner_only: bool = True,
        repo_root: Path | None = None,
    ) -> ChatFeedbackItem | None:
        """从聊天轮次自动捕获用户改进需求（默认仅主人发言生效，绝不抛异常影响主聊天）。"""
        if channel not in {"qq_private", "qq_group", "webui_sandbox"} or (owner_only and not is_owner):
            return None
        detected = detect_chat_feedback(user_text, repo_root=repo_root)
        if detected is None:
            return None
        category, hint_files = detected
        return self.add_item(
            category=category,
            user_text=user_text,
            channel=channel,
            scope_key=scope_key,
            hint_files=hint_files,
        )

    def mark_addressed(self, feedback_ids: Sequence[str], *, proposal_id: str) -> int:
        wanted = {str(x).strip() for x in feedback_ids if str(x).strip()}
        if not wanted:
            return 0
        items = self._load()
        changed = 0
        now = time.time()
        for item in items:
            if item.feedback_id in wanted and item.status == "pending":
                item.status = "addressed"
                item.linked_proposal_id = proposal_id
                item.updated_at = now
                changed += 1
        if changed:
            self._save(items)
        return changed

    def set_status(self, feedback_id: str, status: str) -> ChatFeedbackItem | None:
        items = self._load()
        target: ChatFeedbackItem | None = None
        now = time.time()
        for item in items:
            if item.feedback_id == feedback_id:
                item.status = status
                item.updated_at = now
                target = item
                break
        if target is not None:
            self._save(items)
        return target
