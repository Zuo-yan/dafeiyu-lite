"""轻量 SQLite 存储引擎：短期上下文、FTS5 中文记忆召回、REFIDX 引用索引与 30 秒图文聚合。"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(slots=True)
class TurnRecord:
    """单轮对话记录。"""

    role: str
    sender_id: str
    sender_label: str
    msg_id: str
    reply_to_msg_id: str
    content: str
    image_note: str
    sticker: str
    created_at: float


@dataclass(slots=True)
class MemoryRecord:
    """持久化记忆条目。"""

    id: int
    scope_key: str
    source: str
    category: str
    content: str
    status: str
    supersedes_id: int | None
    created_at: float
    updated_at: float
    pinned: bool = False
    trigger_tags: str = ""


@dataclass(slots=True)
class RefEntry:
    """消息引用缓存条目。"""

    scope_key: str
    msg_id: str
    sender_label: str
    content: str
    image_note: str
    created_at: float


@dataclass(slots=True)
class StickerRecord:
    """表情包库条目。"""

    id: int
    legacy_id: int | None
    alias: str
    file_name: str
    fmt: str
    is_exclusive: bool
    tags: str
    scene: str
    description: str
    enabled: bool
    usage_count: int
    last_used_at: float
    created_at: float


@dataclass(slots=True)
class PendingMediaEntry:
    """同群同人 30 秒窗口内的挂起图片/文本请求。"""

    kind: str  # "images" | "question"
    urls: tuple[str, ...]
    text: str
    created_at: float


def _tokenize_zh(text: str) -> str:
    """为中文和英文混合文本生成适合 unicode61 FTS5 的 2-gram + 词元串。"""
    cleaned = text.strip()
    if not cleaned:
        return ""
    tokens: list[str] = []
    # 提取连续英文/数字词元
    for word in re.findall(r"[A-Za-z0-9_.-]+", cleaned):
        tokens.append(word.lower())
    # 对汉字片段生成 2-gram 与单字词元，提升中文短语召回率
    for seq in re.findall(r"[\u4e00-\u9fff]+", cleaned):
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq) - 1):
                tokens.append(seq[i : i + 2])
    # 去重保序
    return " ".join(dict.fromkeys(tokens))


def _extract_query_terms(query_text: str) -> list[str]:
    """从用户输入提取检索词元（英文词 + 中文 2-gram）。"""
    terms: list[str] = []
    for word in re.findall(r"[A-Za-z0-9_.-]+", query_text):
        if len(word) >= 2 or word.isdigit():
            terms.append(word.lower())
    for seq in re.findall(r"[\u4e00-\u9fff]+", query_text):
        if len(seq) == 1:
            terms.append(seq)
        else:
            for i in range(len(seq) - 1):
                terms.append(seq[i : i + 2])
    return list(dict.fromkeys(terms))


class LiteStore:
    """负责单库隔离存储与 30 秒同群同人图文聚合。"""

    def __init__(self, db_path: Path, *, media_window_sec: int = 30) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_window_sec = media_window_sec
        self._pending_media: dict[tuple[str, str], PendingMediaEntry] = {}
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS binding (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    group_id TEXT NOT NULL,
                    sender TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender_id TEXT NOT NULL DEFAULT '',
                    sender_label TEXT NOT NULL DEFAULT '',
                    msg_id TEXT NOT NULL DEFAULT '',
                    reply_to_msg_id TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    image_note TEXT NOT NULL DEFAULT '',
                    sticker TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turns_scope_id ON turns(scope_key, id DESC);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    tokens TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    supersedes_id INTEGER REFERENCES memories(id),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope_status ON memories(scope_key, status, id DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_scope_active_content
                    ON memories(scope_key, content) WHERE status = 'active';

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    scope_key UNINDEXED,
                    tokens,
                    tokenize = 'unicode61'
                );

                CREATE TABLE IF NOT EXISTS ref_index (
                    scope_key TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    sender_label TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    image_note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    PRIMARY KEY (scope_key, msg_id)
                );

                CREATE TABLE IF NOT EXISTS stickers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    legacy_id INTEGER,
                    alias TEXT NOT NULL UNIQUE,
                    file_name TEXT NOT NULL,
                    fmt TEXT NOT NULL,
                    is_exclusive INTEGER NOT NULL DEFAULT 1,
                    tags TEXT NOT NULL DEFAULT '',
                    scene TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    tokens TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    usage_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stickers_enabled_usage
                    ON stickers(enabled, is_exclusive DESC, usage_count DESC, id ASC);

                CREATE VIRTUAL TABLE IF NOT EXISTS stickers_fts USING fts5(
                    sticker_id UNINDEXED,
                    tokens,
                    tokenize = 'unicode61'
                );
                """
            )
            cols = {row["name"] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
            if "pinned" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            if "trigger_tags" not in cols:
                db.execute("ALTER TABLE memories ADD COLUMN trigger_tags TEXT NOT NULL DEFAULT ''")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_pinned "
                "ON memories(scope_key, status, pinned DESC, updated_at DESC, id DESC)"
            )

    # ---------- 绑定与简单键值状态 ----------

    def get_group_target(self) -> tuple[str, str] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT group_id, sender FROM binding WHERE slot = 1").fetchone()
            return (row["group_id"], row["sender"]) if row else None

    def set_group_target(self, group_id: str, sender: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO binding VALUES (1, ?, ?)", (group_id, sender))

    def get_kv(self, key: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO kv_state (key, value) VALUES (?, ?)", (key, value))

    # ---------- 短期上下文轮次 ----------

    def append_turn(
        self,
        scope_key: str,
        *,
        role: str,
        content: str,
        sender_id: str = "",
        sender_label: str = "",
        msg_id: str = "",
        reply_to_msg_id: str = "",
        image_note: str = "",
        sticker: str = "",
        created_at: float | None = None,
    ) -> None:
        ts = time.time() if created_at is None else float(created_at)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO turns (
                    scope_key, role, sender_id, sender_label, msg_id,
                    reply_to_msg_id, content, image_note, sticker, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scope_key, role, sender_id, sender_label, msg_id, reply_to_msg_id, content, image_note, sticker, ts),
            )
            if msg_id:
                db.execute(
                    """
                    INSERT OR REPLACE INTO ref_index (
                        scope_key, msg_id, sender_label, content, image_note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (scope_key, msg_id, sender_label or role, content, image_note, ts),
                )

    def recent_turns(self, scope_key: str, limit: int = 12) -> list[TurnRecord]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT role, sender_id, sender_label, msg_id, reply_to_msg_id,
                       content, image_note, sticker, created_at
                FROM turns
                WHERE scope_key = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, limit),
            ).fetchall()
        return [
            TurnRecord(
                role=r["role"],
                sender_id=r["sender_id"],
                sender_label=r["sender_label"],
                msg_id=r["msg_id"],
                reply_to_msg_id=r["reply_to_msg_id"],
                content=r["content"],
                image_note=r["image_note"],
                sticker=r["sticker"],
                created_at=r["created_at"],
            )
            for r in reversed(rows)
        ]

    def turns_since_last_sticker(self, scope_key: str, *, scan_limit: int = 20) -> int | None:
        """统计该作用域最近连续多少次助手回复未发送表情包（从未发过返回 None）。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT sticker
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, scan_limit),
            ).fetchall()
        gap = 0
        for r in rows:
            if (r["sticker"] or "").strip():
                return gap
            gap += 1
        return None

    def consecutive_sticker_turns(self, scope_key: str, *, scan_limit: int = 10) -> int:
        """统计该作用域最近连续多少次助手回复都发送了表情包，用于防连续刷屏硬保险。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT sticker
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, scan_limit),
            ).fetchall()
        streak = 0
        for r in rows:
            if (r["sticker"] or "").strip():
                streak += 1
            else:
                break
        return streak

    def mark_last_assistant_undelivered(self, scope_key: str) -> bool:
        """当 QQ 网关发消息多次重试仍超时失败时，将最近一条助手轮次标注为未送达，避免上下文误以为已发成功。"""
        with closing(self._connect()) as db, db:
            row = db.execute(
                """
                SELECT id, content
                FROM turns
                WHERE scope_key = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT 1
                """,
                (scope_key,),
            ).fetchone()
            if not row:
                return False
            content = str(row["content"] or "")
            tag = "[QQ发送超时未送达] "
            if content.startswith(tag):
                return True
            db.execute(
                "UPDATE turns SET content = ?, sticker = '' WHERE id = ?",
                (tag + content, row["id"]),
            )
            return True

    # ---------- REFIDX 双向引用索引 ----------

    def save_ref(
        self,
        scope_key: str,
        *,
        msg_id: str,
        sender_label: str,
        content: str,
        image_note: str = "",
        created_at: float | None = None,
    ) -> None:
        if not msg_id:
            return
        ts = time.time() if created_at is None else float(created_at)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO ref_index (
                    scope_key, msg_id, sender_label, content, image_note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (scope_key, msg_id, sender_label, content, image_note, ts),
            )

    def lookup_ref(self, scope_key: str, msg_id: str) -> RefEntry | None:
        if not msg_id:
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                """
                SELECT scope_key, msg_id, sender_label, content, image_note, created_at
                FROM ref_index
                WHERE scope_key = ? AND msg_id = ?
                """,
                (scope_key, msg_id),
            ).fetchone()
        if not row:
            return None
        return RefEntry(
            scope_key=row["scope_key"],
            msg_id=row["msg_id"],
            sender_label=row["sender_label"],
            content=row["content"],
            image_note=row["image_note"],
            created_at=row["created_at"],
        )

    # ---------- 30 秒同群同人图文聚合 ----------

    def link_pending_media(
        self,
        scope_key: str,
        sender_id: str,
        *,
        text: str,
        image_urls: tuple[str, ...],
        now: float | None = None,
    ) -> tuple[str, tuple[str, ...], str]:
        """处理同群同人在 30 秒内分开发送的图片与提问。

        返回值 `(mode, merged_urls, merged_text)`:
        - `mode == "defer_image"`：纯发图且无挂起问题，先缓存图片等用户下一句提问。
        - `mode == "ready"`：可立即推理，已合并挂起图片或挂起问题。
        """
        ts = time.monotonic() if now is None else float(now)
        # 清理所有过期挂起项
        expired = [k for k, v in self._pending_media.items() if ts - v.created_at > self.media_window_sec]
        for k in expired:
            del self._pending_media[k]

        key = (scope_key, sender_id)
        pending = self._pending_media.get(key)
        clean_text = text.strip()

        # 情况 1：本条只有图片（没有明确文字提问）
        if image_urls and not clean_text:
            if pending and pending.kind == "question":
                del self._pending_media[key]
                return "ready", image_urls, pending.text
            self._pending_media[key] = PendingMediaEntry(
                kind="images", urls=image_urls, text="", created_at=ts
            )
            return "defer_image", (), ""

        # 情况 2：本条有文字，且没有自带图片，但同群同人在窗口内刚发过纯图
        if clean_text and not image_urls and pending and pending.kind == "images":
            del self._pending_media[key]
            return "ready", pending.urls, clean_text

        # 情况 3：本条带图片又带文字，直接消费并清理旧挂起项
        if image_urls and clean_text:
            self._pending_media.pop(key, None)
            return "ready", image_urls, clean_text

        # 情况 4：本条是纯文字提问且有看图请求信号（例如“帮我看看刚才发的图”）但当前无图：
        # 不盲目拿别人的图，仅返回文本；若后续 30 秒内同人补发纯图，可接续。
        if clean_text and any(k in clean_text for k in ("看图", "看看图", "这张图", "刚才那张图", "上面的图", "我发的图")):
            self._pending_media[key] = PendingMediaEntry(
                kind="question", urls=(), text=clean_text, created_at=ts
            )
        return "ready", image_urls, clean_text

    # ---------- 长期记忆（FTS5 + 中文 2-gram + 纠错） ----------

    def add_memory(
        self,
        scope_key: str,
        content: str,
        *,
        source: str = "learned",
        category: str = "group_note",
        supersedes_id: int | None = None,
        now: float | None = None,
        pinned: bool = False,
        trigger_tags: str = "",
    ) -> int | None:
        text = content.strip()
        if not text:
            return None
        clean_tags = (trigger_tags or "").strip()[:160]
        pin_flag = int(bool(pinned))
        ts = time.time() if now is None else float(now)
        toks = _tokenize_zh(f"{text} {clean_tags}".strip())
        tok_set = set(_tokenize_zh(text).split())
        with closing(self._connect()) as db, db:
            dup = db.execute(
                "SELECT id FROM memories WHERE scope_key = ? AND status = 'active' AND content = ?",
                (scope_key, text),
            ).fetchone()
            if dup:
                return None
            # 近重复词元检测：防止自主学习反复写入高度雷同的记忆
            if len(text) >= 6 and tok_set:
                existing_rows = db.execute(
                    "SELECT content, tokens FROM memories WHERE scope_key = ? AND status = 'active' ORDER BY id DESC LIMIT 120",
                    (scope_key,),
                ).fetchall()
                for row in existing_rows:
                    existing_text = str(row["content"] or "").strip()
                    if len(existing_text) < 6:
                        continue
                    if (len(text) >= 8 and len(existing_text) >= 8) and (
                        text in existing_text or existing_text in text
                    ):
                        return None
                    other_toks_str = _tokenize_zh(existing_text)
                    other_set = set(other_toks_str.split())
                    if not other_set:
                        continue
                    union_len = len(tok_set | other_set)
                    if union_len and (len(tok_set & other_set) / union_len) >= 0.78:
                        return None
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, trigger_tags, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                """,
                (scope_key, source, category, text, toks, supersedes_id, pin_flag, clean_tags, ts, ts),
            )
            mem_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (mem_id, scope_key, toks),
            )
            return mem_id

    def update_memory(
        self,
        scope_key: str,
        target_id: int,
        new_content: str,
        *,
        source: str = "learned",
        now: float | None = None,
        pinned: bool | None = None,
        trigger_tags: str | None = None,
    ) -> int | None:
        """将旧记忆标记为 superseded 并写入更正后的新记忆，绝不跨作用域修改。"""
        text = new_content.strip()
        if not text:
            return None
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as db, db:
            old = db.execute(
                "SELECT id, category, pinned, trigger_tags FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'",
                (target_id, scope_key),
            ).fetchone()
            if not old:
                return None
            next_pin = int(bool(old["pinned"])) if pinned is None else int(bool(pinned))
            next_tags = (
                str(old["trigger_tags"] or "")
                if trigger_tags is None
                else trigger_tags.strip()[:160]
            )
            db.execute(
                "UPDATE memories SET status = 'superseded', updated_at = ? WHERE id = ?",
                (ts, target_id),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (target_id,))
            toks = _tokenize_zh(f"{text} {next_tags}".strip())
            cur = db.execute(
                """
                INSERT INTO memories (
                    scope_key, source, category, content, tokens, status, supersedes_id,
                    pinned, trigger_tags, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                """,
                (scope_key, source, old["category"], text, toks, target_id, next_pin, next_tags, ts, ts),
            )
            mem_id = int(cur.lastrowid)
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (mem_id, scope_key, toks),
            )
            return mem_id

    def set_memory_pin(
        self,
        scope_key: str,
        memory_id: int,
        *,
        pinned: bool | None = None,
        trigger_tags: str | None = None,
    ) -> MemoryRecord | None:
        """原地更新活跃记忆的置顶状态或触发词，不产生 superseded 历史版本。"""
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM memories WHERE id = ? AND scope_key = ? AND status = 'active'",
                (memory_id, scope_key),
            ).fetchone()
            if not row:
                return None
            next_pin = int(bool(row["pinned"])) if pinned is None else int(bool(pinned))
            next_tags = (
                str(row["trigger_tags"] or "")
                if trigger_tags is None
                else trigger_tags.strip()[:160]
            )
            toks = _tokenize_zh(f"{row['content']} {next_tags}".strip())
            ts = time.time()
            db.execute(
                "UPDATE memories SET pinned = ?, trigger_tags = ?, tokens = ?, updated_at = ? WHERE id = ?",
                (next_pin, next_tags, toks, ts, memory_id),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            db.execute(
                "INSERT INTO memories_fts (memory_id, scope_key, tokens) VALUES (?, ?, ?)",
                (memory_id, scope_key, toks),
            )
            updated = db.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row_to_memory(updated) if updated else None

    def list_pinned_memories(self, scope_key: str, *, limit: int = 12) -> list[MemoryRecord]:
        """列出指定作用域的高优先级常驻置顶记忆。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active' AND pinned = 1
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_key, limit),
            ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_pinned_memories(self, scope_key: str, *, status: str = "active") -> int:
        """统计指定作用域常驻置顶记忆条数。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status = ? AND pinned = 1",
                (scope_key, status),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def apply_memory_op(self, scope_key: str, op: dict) -> int | None:
        action = (op or {}).get("action", "none")
        content = str((op or {}).get("content", "")).strip()
        target_id = (op or {}).get("target_id")
        if action == "add" and content:
            return self.add_memory(scope_key, content, source="learned", category="group_note")
        if action == "update" and content and isinstance(target_id, int):
            updated = self.update_memory(scope_key, target_id, content, source="learned")
            if updated is not None:
                return updated
            return self.add_memory(scope_key, content, source="learned", category="group_note")
        return None

    def import_legacy(self, scope_key: str, items: Iterable[tuple[str, str]]) -> int:
        """幂等导入历史记忆列表 `[(category, content), ...]`。"""
        inserted = 0
        for category, content in items:
            if self.add_memory(scope_key, content, source="legacy", category=category) is not None:
                inserted += 1
        return inserted

    def search_memories(
        self,
        scope_key: str,
        query_text: str,
        *,
        limit: int = 8,
        exclude_ids: Iterable[int] = (),
    ) -> list[MemoryRecord]:
        """严格按 scope_key 检索相关性最高的活跃记忆，支持去重与最新记忆保底。"""
        exclude_set = set(exclude_ids)
        terms = _extract_query_terms(query_text)
        picked_ids: list[int] = []
        records_by_id: dict[int, MemoryRecord] = {}
        fetch_limit = limit + len(exclude_set)

        with closing(self._connect()) as db:
            # 1) FTS5 召回（OR 组合 2-gram 与英文词，按 bm25 排序）
            if terms:
                fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
                try:
                    fts_rows = db.execute(
                        """
                        SELECT m.*
                        FROM memories_fts f
                        JOIN memories m ON m.id = f.memory_id
                        WHERE f.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                          AND memories_fts MATCH ?
                        ORDER BY bm25(memories_fts), m.id DESC
                        LIMIT ?
                        """,
                        (scope_key, scope_key, fts_query, fetch_limit),
                    ).fetchall()
                    for r in fts_rows:
                        rec = self._row_to_memory(r)
                        if rec.id in exclude_set:
                            continue
                        records_by_id[rec.id] = rec
                        if rec.id not in picked_ids:
                            picked_ids.append(rec.id)
                except sqlite3.OperationalError:
                    pass

            # 2) 保底携带最新 3 条本作用域新学或手动新增记忆（避免刚教的新梗或约定在短问句中漏召回）
            learned_rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_key = ? AND status = 'active' AND source IN ('learned', 'manual')
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (scope_key, 3 + len(exclude_set)),
            ).fetchall()
            added_learned = 0
            for r in learned_rows:
                rec = self._row_to_memory(r)
                if rec.id in exclude_set:
                    continue
                records_by_id[rec.id] = rec
                if rec.id not in picked_ids:
                    picked_ids.append(rec.id)
                added_learned += 1
                if added_learned >= 3:
                    break

            # 3) 若仍不足 limit，按最近更新补足最多 min(3, limit) 条（避免空记忆时冷场，同时控制数量）
            if len(picked_ids) < min(3, limit):
                recent_rows = db.execute(
                    """
                    SELECT * FROM memories
                    WHERE scope_key = ? AND status = 'active'
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (scope_key, min(3, limit) + len(exclude_set)),
                ).fetchall()
                for r in recent_rows:
                    rec = self._row_to_memory(r)
                    if rec.id in exclude_set:
                        continue
                    records_by_id[rec.id] = rec
                    if rec.id not in picked_ids:
                        picked_ids.append(rec.id)

        return [records_by_id[mid] for mid in picked_ids[:limit]]

    def search_memories_for_draft(
        self,
        scope_key: str,
        draft_text: str,
        *,
        exclude_ids: Iterable[int] = (),
        limit: int = 6,
    ) -> list[MemoryRecord]:
        """仅基于草稿文本做严格 FTS5 匹配（不保底补位），用于精准探测主轮漏召回记忆。"""
        terms = _extract_query_terms(draft_text)
        if not terms:
            return []
        exclude_set = set(exclude_ids)
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
        results: list[MemoryRecord] = []
        with closing(self._connect()) as db:
            try:
                fts_rows = db.execute(
                    """
                    SELECT m.*
                    FROM memories_fts f
                    JOIN memories m ON m.id = f.memory_id
                    WHERE f.scope_key = ? AND m.scope_key = ? AND m.status = 'active'
                      AND memories_fts MATCH ?
                    ORDER BY bm25(memories_fts), m.pinned DESC, m.id DESC
                    LIMIT ?
                    """,
                    (scope_key, scope_key, fts_query, limit + len(exclude_set)),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            for r in fts_rows:
                rec = self._row_to_memory(r)
                if rec.id in exclude_set:
                    continue
                results.append(rec)
                if len(results) >= limit:
                    break
        return results

    def list_memories(
        self,
        scope_key: str,
        *,
        status: str = "active",
        source: str = "",
        only_pinned: bool = False,
    ) -> list[MemoryRecord]:
        """按置顶优先、最近更新倒序列出指定作用域的记忆，支持按来源或置顶筛选。"""
        clean_source = source.strip()
        pin_only = only_pinned or clean_source == "pinned"
        sql = "SELECT * FROM memories WHERE scope_key = ? AND status = ?"
        params: list[object] = [scope_key, status]
        if pin_only:
            sql += " AND pinned = 1"
        elif clean_source:
            sql += " AND source = ?"
            params.append(clean_source)
        sql += " ORDER BY pinned DESC, updated_at DESC, id DESC"
        with closing(self._connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_memories_by_source(self, scope_key: str, *, status: str = "active") -> dict[str, int]:
        """统计指定作用域各来源活跃记忆条数。"""
        counts = {"all": 0, "learned": 0, "manual": 0, "legacy": 0}
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT source, COUNT(*) AS cnt FROM memories WHERE scope_key = ? AND status = ? GROUP BY source",
                (scope_key, status),
            ).fetchall()
        for r in rows:
            cnt = int(r["cnt"])
            counts["all"] += cnt
            src = str(r["source"] or "")
            if src in counts:
                counts[src] += cnt
        return counts

    def archive_memory(self, scope_key: str, memory_id: int) -> bool:
        """将记忆标记为 archived 并移出检索索引。"""
        ts = time.time()
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "UPDATE memories SET status = 'archived', updated_at = ? WHERE id = ? AND scope_key = ? AND status = 'active'",
                (ts, memory_id, scope_key),
            )
            db.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
            return bool(cur.rowcount)

    def clear_turns(self, scope_key: str) -> int:
        """清空指定作用域的短期对话轮次。"""
        with closing(self._connect()) as db, db:
            cur = db.execute("DELETE FROM turns WHERE scope_key = ?", (scope_key,))
            return int(cur.rowcount)

    def list_scopes(self) -> list[dict]:
        """汇总所有已出现会话作用域的记忆数（含新学数）与轮次数，按最近活跃倒序排列。"""
        with closing(self._connect()) as db:
            mem_rows = db.execute(
                """
                SELECT scope_key,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN source = 'learned' THEN 1 ELSE 0 END) AS learned_cnt,
                       MAX(updated_at) AS latest_at
                FROM memories
                WHERE status = 'active'
                GROUP BY scope_key
                """
            ).fetchall()
            turn_rows = db.execute(
                """
                SELECT scope_key,
                       COUNT(*) AS cnt,
                       MAX(created_at) AS latest_at
                FROM turns
                GROUP BY scope_key
                """
            ).fetchall()
        merged: dict[str, dict] = {}
        for r in mem_rows:
            merged[r["scope_key"]] = {
                "scope_key": r["scope_key"],
                "memories": int(r["cnt"]),
                "learned_memories": int(r["learned_cnt"] or 0),
                "turns": 0,
                "latest_at": float(r["latest_at"] or 0.0),
            }
        for r in turn_rows:
            entry = merged.setdefault(
                r["scope_key"],
                {
                    "scope_key": r["scope_key"],
                    "memories": 0,
                    "learned_memories": 0,
                    "turns": 0,
                    "latest_at": 0.0,
                },
            )
            entry["turns"] = int(r["cnt"])
            entry["latest_at"] = max(float(entry["latest_at"]), float(r["latest_at"] or 0.0))
        return sorted(
            merged.values(),
            key=lambda x: (x["latest_at"], x["turns"], x["memories"], x["scope_key"]),
            reverse=True,
        )

    def recent_stickers(self, scope_key: str, *, limit: int = 3) -> list[str]:
        """返回指定作用域最近使用过的表情包别名，用于防复读冷却。"""
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT sticker FROM turns
                WHERE scope_key = ? AND role = 'assistant' AND sticker != ''
                ORDER BY id DESC
                LIMIT ?
                """,
                (scope_key, limit),
            ).fetchall()
        return [str(r["sticker"]) for r in rows]

    # ---------- 表情包库（FTS5 语境检索 + 启停 + 防复读） ----------

    def upsert_sticker(
        self,
        *,
        alias: str,
        file_name: str,
        fmt: str,
        tags: str = "",
        scene: str = "",
        description: str = "",
        is_exclusive: bool = True,
        enabled: bool = True,
        legacy_id: int | None = None,
        usage_count: int = 0,
    ) -> int:
        """幂等新增或更新一条表情包元数据并刷新 FTS5 索引。"""
        clean_alias = alias.strip()
        if not clean_alias:
            raise ValueError("表情包别名不能为空")
        toks = _tokenize_zh(f"{clean_alias} {tags} {scene} {description}")
        ts = time.time()
        with closing(self._connect()) as db, db:
            existing = db.execute("SELECT id FROM stickers WHERE alias = ?", (clean_alias,)).fetchone()
            if existing:
                sid = int(existing["id"])
                db.execute(
                    """
                    UPDATE stickers
                    SET legacy_id = COALESCE(?, legacy_id),
                        file_name = ?, fmt = ?, is_exclusive = ?,
                        tags = ?, scene = ?, description = ?, tokens = ?, enabled = ?
                    WHERE id = ?
                    """,
                    (legacy_id, file_name, fmt, int(is_exclusive), tags, scene, description, toks, int(enabled), sid),
                )
            else:
                cur = db.execute(
                    """
                    INSERT INTO stickers (
                        legacy_id, alias, file_name, fmt, is_exclusive,
                        tags, scene, description, tokens, enabled, usage_count, last_used_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        legacy_id,
                        clean_alias,
                        file_name,
                        fmt,
                        int(is_exclusive),
                        tags,
                        scene,
                        description,
                        toks,
                        int(enabled),
                        int(usage_count),
                        ts,
                    ),
                )
                sid = int(cur.lastrowid)
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("INSERT INTO stickers_fts (sticker_id, tokens) VALUES (?, ?)", (sid, toks))
            return sid

    def list_stickers(self, *, only_enabled: bool = False, q: str = "") -> list[StickerRecord]:
        """按别名/标签/场景查询表情包列表。"""
        with closing(self._connect()) as db:
            sql = "SELECT * FROM stickers"
            conds: list[str] = []
            params: list[object] = []
            if only_enabled:
                conds.append("enabled = 1")
            if q.strip():
                like = f"%{q.strip()}%"
                conds.append("(alias LIKE ? OR tags LIKE ? OR scene LIKE ? OR description LIKE ?)")
                params.extend([like, like, like, like])
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY is_exclusive DESC, usage_count DESC, id ASC"
            rows = db.execute(sql, params).fetchall()
        return [self._row_to_sticker(r) for r in rows]

    def get_sticker_by_alias(self, alias: str, *, only_enabled: bool = False) -> StickerRecord | None:
        with closing(self._connect()) as db:
            sql = "SELECT * FROM stickers WHERE alias = ?"
            if only_enabled:
                sql += " AND enabled = 1"
            row = db.execute(sql, (alias.strip(),)).fetchone()
        return self._row_to_sticker(row) if row else None

    def get_sticker_by_id(self, sid: int) -> StickerRecord | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM stickers WHERE id = ?", (sid,)).fetchone()
        return self._row_to_sticker(row) if row else None

    def update_sticker(
        self,
        sid: int,
        *,
        alias: str | None = None,
        tags: str | None = None,
        scene: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> StickerRecord | None:
        cur_rec = self.get_sticker_by_id(sid)
        if not cur_rec:
            return None
        new_alias = alias.strip() if isinstance(alias, str) and alias.strip() else cur_rec.alias
        new_tags = tags.strip() if isinstance(tags, str) else cur_rec.tags
        new_scene = scene.strip() if isinstance(scene, str) else cur_rec.scene
        new_desc = description.strip() if isinstance(description, str) else cur_rec.description
        new_enabled = cur_rec.enabled if enabled is None else bool(enabled)
        toks = _tokenize_zh(f"{new_alias} {new_tags} {new_scene} {new_desc}")
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE stickers
                SET alias = ?, tags = ?, scene = ?, description = ?, tokens = ?, enabled = ?
                WHERE id = ?
                """,
                (new_alias, new_tags, new_scene, new_desc, toks, int(new_enabled), sid),
            )
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("INSERT INTO stickers_fts (sticker_id, tokens) VALUES (?, ?)", (sid, toks))
        return self.get_sticker_by_id(sid)

    def delete_sticker(self, sid: int) -> StickerRecord | None:
        rec = self.get_sticker_by_id(sid)
        if not rec:
            return None
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM stickers_fts WHERE sticker_id = ?", (sid,))
            db.execute("DELETE FROM stickers WHERE id = ?", (sid,))
        return rec

    def mark_sticker_used(self, alias: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE stickers SET usage_count = usage_count + 1, last_used_at = ? WHERE alias = ?",
                (time.time(), alias.strip()),
            )

    def select_candidate_stickers(
        self,
        query_text: str,
        *,
        recent_aliases: Iterable[str] = (),
        limit: int = 12,
    ) -> list[StickerRecord]:
        """结合当前语境 FTS5 召回与高频保底，并把近期发过的表情排到冷却区避免刷屏。"""
        recent_set = set(recent_aliases)
        terms = _extract_query_terms(query_text)
        picked: dict[int, StickerRecord] = {}

        with closing(self._connect()) as db:
            if terms:
                fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms[:24])
                try:
                    fts_rows = db.execute(
                        """
                        SELECT s.*
                        FROM stickers_fts f
                        JOIN stickers s ON s.id = f.sticker_id
                        WHERE s.enabled = 1 AND stickers_fts MATCH ?
                        ORDER BY bm25(stickers_fts), s.is_exclusive DESC, s.usage_count DESC
                        LIMIT ?
                        """,
                        (fts_query, max(limit, 8)),
                    ).fetchall()
                    for r in fts_rows:
                        rec = self._row_to_sticker(r)
                        picked[rec.id] = rec
                except sqlite3.OperationalError:
                    pass

            all_enabled = db.execute(
                """
                SELECT * FROM stickers
                WHERE enabled = 1
                ORDER BY is_exclusive DESC, usage_count DESC, id ASC
                """
            ).fetchall()
            for r in all_enabled:
                rec = self._row_to_sticker(r)
                if len(picked) >= limit and rec.alias in recent_set:
                    continue
                picked.setdefault(rec.id, rec)
                if len(picked) >= limit + len(recent_set):
                    break

        fresh = [rec for rec in picked.values() if rec.alias not in recent_set]
        cooled = [rec for rec in picked.values() if rec.alias in recent_set]
        return (fresh + cooled)[:limit]

    def resolve_sticker(
        self,
        name_or_hint: str,
        *,
        recent_aliases: Iterable[str] = (),
    ) -> StickerRecord | None:
        """先按精确别名匹配启用表情，若模型输出情绪描述/近似名则走 FTS5 语义兜底。"""
        raw = name_or_hint.strip()
        if not raw:
            return None
        exact = self.get_sticker_by_alias(raw, only_enabled=True)
        if exact:
            return exact

        # 去掉模型偶尔误带的“（...）”附加说明后再匹配一次
        short = raw.split("（", 1)[0].split("(", 1)[0].strip()
        if short and short != raw:
            exact2 = self.get_sticker_by_alias(short, only_enabled=True)
            if exact2:
                return exact2

        candidates = self.select_candidate_stickers(raw, recent_aliases=recent_aliases, limit=4)
        terms = _extract_query_terms(raw)
        if candidates and terms:
            recent_set = set(recent_aliases)
            for c in candidates:
                if c.alias not in recent_set:
                    return c
            return candidates[0]
        return None

    @staticmethod
    def _row_to_sticker(row: sqlite3.Row) -> StickerRecord:
        return StickerRecord(
            id=int(row["id"]),
            legacy_id=row["legacy_id"],
            alias=row["alias"],
            file_name=row["file_name"],
            fmt=row["fmt"],
            is_exclusive=bool(row["is_exclusive"]),
            tags=row["tags"],
            scene=row["scene"],
            description=row["description"],
            enabled=bool(row["enabled"]),
            usage_count=int(row["usage_count"]),
            last_used_at=float(row["last_used_at"]),
            created_at=float(row["created_at"]),
        )

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> MemoryRecord:
        keys = row.keys()
        return MemoryRecord(
            id=int(row["id"]),
            scope_key=row["scope_key"],
            source=row["source"],
            category=row["category"],
            content=row["content"],
            status=row["status"],
            supersedes_id=row["supersedes_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            pinned=bool(row["pinned"]) if "pinned" in keys else False,
            trigger_tags=str(row["trigger_tags"] or "") if "trigger_tags" in keys else "",
        )
