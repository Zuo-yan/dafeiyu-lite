"""控制台状态快照单连接聚合读取与短时缓存助手（零重型依赖，写操作即时失效）。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from .storage import SpecialDayRecord


@dataclass(frozen=True, slots=True)
class StatusDbSnapshot:
    """一次单连接聚合读取产出的状态数据。"""

    stickers_total: int
    stickers_enabled: int
    vector_stats: dict[str, Any]
    scopes: list[dict[str, Any]]
    special_days: list[SpecialDayRecord]


def _db_file_signature(db_path: Path) -> tuple[int, int, int, int]:
    """返回主库与 WAL 文件的 (size, mtime_ns) 轻量签名，检测外部写入。"""
    sig: list[int] = []
    for candidate in (db_path, Path(f"{db_path}-wal")):
        try:
            st = candidate.stat()
            sig.extend((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.extend((-1, -1))
    return (sig[0], sig[1], sig[2], sig[3])


def read_status_db_snapshot(
    db_path: Path,
    *,
    model: str,
    dim: int,
) -> StatusDbSnapshot:
    """在单条只读 SQLite 连接内通过 3 条聚合/批量查询读取全部状态计数与列表。"""
    dim_int = int(dim)
    with closing(sqlite3.connect(str(db_path), timeout=10.0)) as db:
        db.row_factory = sqlite3.Row
        counts = db.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM stickers) AS stickers_total,
                (SELECT COUNT(*) FROM stickers WHERE enabled = 1) AS stickers_enabled,
                (SELECT COUNT(*) FROM memories WHERE status = 'active') AS memories_total,
                (SELECT COUNT(*) FROM memories m
                    JOIN memory_vectors v ON v.memory_id = m.id
                    WHERE m.status = 'active' AND v.model = ? AND v.dim = ?) AS memories_indexed,
                (SELECT COUNT(*) FROM turn_episodes) AS episodes_total,
                (SELECT COUNT(*) FROM turn_episodes
                    WHERE vec IS NOT NULL AND model = ? AND dim = ?) AS episodes_indexed,
                (SELECT COUNT(*) FROM stickers s
                    JOIN sticker_vectors v ON v.sticker_id = s.id
                    WHERE s.enabled = 1 AND v.model = ? AND v.dim = ?) AS stickers_indexed
            """,
            (model, dim_int, model, dim_int, model, dim_int),
        ).fetchone()

        scope_rows = db.execute(
            """
            SELECT scope_key,
                   SUM(mem_cnt) AS memories,
                   SUM(learned_cnt) AS learned_memories,
                   SUM(turn_cnt) AS turns,
                   MAX(latest_at) AS latest_at
            FROM (
                SELECT scope_key,
                       COUNT(*) AS mem_cnt,
                       SUM(CASE WHEN source = 'learned' THEN 1 ELSE 0 END) AS learned_cnt,
                       0 AS turn_cnt,
                       MAX(updated_at) AS latest_at
                FROM memories
                WHERE status = 'active'
                GROUP BY scope_key
                UNION ALL
                SELECT scope_key,
                       0 AS mem_cnt,
                       0 AS learned_cnt,
                       COUNT(*) AS turn_cnt,
                       MAX(created_at) AS latest_at
                FROM turns
                GROUP BY scope_key
            )
            GROUP BY scope_key
            ORDER BY latest_at DESC, turns DESC, memories DESC, scope_key DESC
            """
        ).fetchall()

        sd_rows = db.execute(
            """
            SELECT * FROM special_days
            WHERE enabled = 1
            ORDER BY calendar ASC, month ASC, day ASC, id ASC
            """
        ).fetchall()

    stickers_total = int(counts["stickers_total"] or 0) if counts else 0
    stickers_enabled = int(counts["stickers_enabled"] or 0) if counts else 0
    vector_stats = {
        "model": model,
        "dim": dim_int,
        "memories_total": int(counts["memories_total"] or 0) if counts else 0,
        "memories_indexed": int(counts["memories_indexed"] or 0) if counts else 0,
        "episodes_total": int(counts["episodes_total"] or 0) if counts else 0,
        "episodes_indexed": int(counts["episodes_indexed"] or 0) if counts else 0,
        "stickers_total": stickers_enabled,
        "stickers_indexed": int(counts["stickers_indexed"] or 0) if counts else 0,
    }
    scopes = [
        {
            "scope_key": str(r["scope_key"]),
            "memories": int(r["memories"] or 0),
            "learned_memories": int(r["learned_memories"] or 0),
            "turns": int(r["turns"] or 0),
            "latest_at": float(r["latest_at"] or 0.0),
        }
        for r in scope_rows
    ]
    special_days = [
        SpecialDayRecord(
            id=int(r["id"]),
            scope_key=str(r["scope_key"] or ""),
            name=str(r["name"]),
            calendar=str(r["calendar"]),
            month=int(r["month"]),
            day=int(r["day"]),
            year=int(r["year"]) if r["year"] is not None else None,
            greeting_hint=str(r["greeting_hint"] or ""),
            note=str(r["note"] or ""),
            source=str(r["source"] or "manual"),
            enabled=bool(r["enabled"]),
            created_at=float(r["created_at"] or 0.0),
            updated_at=float(r["updated_at"] or 0.0),
        )
        for r in sd_rows
    ]
    return StatusDbSnapshot(
        stickers_total=stickers_total,
        stickers_enabled=stickers_enabled,
        vector_stats=vector_stats,
        scopes=scopes,
        special_days=special_days,
    )


class StatusReadCache:
    """线程安全的短时状态读取缓存，结合显式失效与文件签名校验避免陈旧读。"""

    def __init__(self, db_path: Path, *, ttl_sec: float = 2.0) -> None:
        self.db_path = Path(db_path)
        self.ttl_sec = max(0.0, float(ttl_sec))
        self._lock = threading.RLock()
        self._generation: int = 0
        self._cached_at: float = 0.0
        self._cached_key: tuple[str, int, tuple[int, int, int, int], int] | None = None
        self._cached_value: StatusDbSnapshot | None = None

    def invalidate(self) -> None:
        """数据或配置变更后立即失效缓存。"""
        with self._lock:
            self._generation += 1
            self._cached_at = 0.0
            self._cached_key = None
            self._cached_value = None

    def get(self, *, model: str, dim: int, use_cache: bool = True) -> StatusDbSnapshot:
        now = time.monotonic()
        sig = _db_file_signature(self.db_path)
        with self._lock:
            gen = self._generation
            cache_key = (model, int(dim), sig, gen)
            if (
                use_cache
                and self.ttl_sec > 0.0
                and self._cached_value is not None
                and self._cached_key == cache_key
                and (now - self._cached_at) < self.ttl_sec
            ):
                return self._cached_value

        snap = read_status_db_snapshot(self.db_path, model=model, dim=dim)
        with self._lock:
            # 仅在读取期间未发生显式失效时回填缓存，避免脏覆盖
            if self._generation == gen:
                self._cached_key = cache_key
                self._cached_value = snap
                self._cached_at = time.monotonic()
        return snap
