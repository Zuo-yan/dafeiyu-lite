"""可选语义召回共享截止时间、有界 SQLite 离线执行器与后台压力协调器（Step 3 P0）。"""

from __future__ import annotations

import array
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterable, Sequence

from .api_resilience import DeadlineBudget
from .memory_cues import is_trivial_chitchat, safe_detail
from .private_notebook import Vocabulary
from .special_days import SpecialDayRecord, resolve_today_special_days
from .storage import EpisodeRecord, LiteStore, MemoryRecord, RefEntry, detail_query

if TYPE_CHECKING:
    from .config import AppConfig
    from .embedding_client import GeminiEmbeddingClient
    from .private_notebook import PrivateNotebook

logger = logging.getLogger(__name__)

DEFAULT_RECALL_BUDGET_SEC = 3.0
MIN_RECALL_BUDGET_SEC = 0.5
MAX_RECALL_BUDGET_SEC = 15.0

# 后台重任务错峰偏置（秒）：避免启动阶段或闲置刚恢复时多类任务同时踩踏。
_BACKGROUND_STAGGER_OFFSETS: dict[str, float] = {
    "quota_refresh": 1.0,
    "memory_reconcile": 3.0,
    "vector_sync": 6.0,
    "scope_compaction": 9.0,
    "lifecycle_maintenance": 12.0,
    "rsi_patrol": 15.0,
}


def resolve_recall_budget_sec(config: AppConfig | None, *, override: float | None = None) -> float:
    """读取并钳制可选语义召回共享预算（默认 3.0s，可由配置或环境变量覆盖）。"""
    raw = override
    if raw is None and config is not None:
        raw = getattr(config, "recall_budget_sec", None)
    if raw is None:
        env_raw = os.environ.get("DAFEIYU_RECALL_BUDGET_SEC", "").strip()
        if env_raw:
            try:
                raw = float(env_raw)
            except ValueError:
                raw = None
    if raw is None:
        return DEFAULT_RECALL_BUDGET_SEC
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_RECALL_BUDGET_SEC
    if val <= 0.0:
        return DEFAULT_RECALL_BUDGET_SEC
    return max(0.15, min(MAX_RECALL_BUDGET_SEC, val))


@dataclass(frozen=True, slots=True)
class ResourcePressureSnapshot:
    """本机内存与控制组资源压力非敏感快照。"""

    level: str = "normal"  # "normal" | "elevated" | "critical"
    cgroup_ratio: float | None = None
    available_mb: float | None = None
    reason: str = ""

    @property
    def elevated(self) -> bool:
        return self.level in ("elevated", "critical")

    @property
    def critical(self) -> bool:
        return self.level == "critical"

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "cgroup_ratio": round(self.cgroup_ratio, 3) if self.cgroup_ratio is not None else None,
            "available_mb": round(self.available_mb, 1) if self.available_mb is not None else None,
            "reason": self.reason,
        }


def _read_int_file(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def probe_resource_pressure() -> ResourcePressureSnapshot:
    """零依赖探测小机内存压力（Linux cgroup v2 + /proc/meminfo；其他平台返回 normal）。"""
    cgroup_ratio: float | None = None
    avail_mb: float | None = None
    reasons: list[str] = []
    level = "normal"

    cur = _read_int_file(Path("/sys/fs/cgroup/memory.current"))
    high = _read_int_file(Path("/sys/fs/cgroup/memory.high"))
    limit = high or _read_int_file(Path("/sys/fs/cgroup/memory.max"))
    if cur is not None and limit is not None and limit > 0:
        cgroup_ratio = cur / float(limit)
        if cgroup_ratio >= 0.88:
            level = "critical"
            reasons.append(f"cgroup:{cgroup_ratio:.2f}")
        elif cgroup_ratio >= 0.78:
            level = "elevated"
            reasons.append(f"cgroup:{cgroup_ratio:.2f}")

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        avail_mb = int(parts[1]) / 1024.0
                    break
        except (OSError, ValueError):
            avail_mb = None
        if avail_mb is not None:
            if avail_mb < 120.0:
                level = "critical"
                reasons.append(f"avail_mb:{avail_mb:.0f}")
            elif avail_mb < 200.0 and level == "normal":
                level = "elevated"
                reasons.append(f"avail_mb:{avail_mb:.0f}")

    return ResourcePressureSnapshot(
        level=level,
        cgroup_ratio=cgroup_ratio,
        available_mb=avail_mb,
        reason=",".join(reasons),
    )


class BackgroundPressureCoordinator:
    """统一协调后台任务（配额刷新、向量同步、记忆维护、自更新、RSI 巡检）与聊天繁忙/资源压力。"""

    def __init__(
        self,
        *,
        is_chat_busy: Callable[[], bool] | None = None,
        pressure_probe: Callable[[], ResourcePressureSnapshot] | None = None,
        clock: Callable[[], float] = time.monotonic,
        startup_grace_sec: float = 0.0,
        post_chat_quiet_sec: float = 5.0,
        max_heavy_tasks: int = 1,
    ) -> None:
        self._lock_busy = is_chat_busy or (lambda: False)
        self._inbox_probes: list[Callable[[], bool]] = []
        self._pressure_probe = pressure_probe or probe_resource_pressure
        self._clock = clock
        self.started_at: float = float(clock())
        self.startup_grace_sec: float = max(0.0, float(startup_grace_sec))
        self.post_chat_quiet_sec: float = max(0.0, float(post_chat_quiet_sec))
        self.max_heavy_tasks: int = max(1, int(max_heavy_tasks))

        self._active_chat_turns: int = 0
        self.last_chat_activity_at: float = 0.0
        self._active_heavy: set[str] = set()
        self._last_task_started: dict[str, float] = {}
        self.deferred_counts: dict[str, int] = {}

    def arm_startup_grace(self, grace_sec: float = 20.0) -> None:
        """服务实际启动暖机时启用启动错峰保护窗，避免冷启动阶段多类重任务同时踩踏。"""
        self.started_at = float(self._clock())
        self.startup_grace_sec = max(0.0, float(grace_sec))

    def register_inbox_busy_probe(self, probe: Callable[[], bool]) -> None:
        if probe not in self._inbox_probes:
            self._inbox_probes.append(probe)

    def mark_chat_start(self) -> None:
        self._active_chat_turns += 1
        self.last_chat_activity_at = float(self._clock())

    def mark_chat_end(self) -> None:
        self._active_chat_turns = max(0, self._active_chat_turns - 1)
        self.last_chat_activity_at = float(self._clock())

    def is_chat_busy(self) -> bool:
        if self._active_chat_turns > 0 or bool(self._lock_busy()):
            return True
        for probe in self._inbox_probes:
            try:
                if probe():
                    return True
            except Exception:
                continue
        return False

    def current_pressure(self) -> ResourcePressureSnapshot:
        try:
            snap = self._pressure_probe()
            return snap if isinstance(snap, ResourcePressureSnapshot) else ResourcePressureSnapshot()
        except Exception:
            return ResourcePressureSnapshot()

    def should_defer_background(
        self,
        task_name: str,
        *,
        heavy: bool = True,
        ignore_startup_grace: bool = False,
        ignore_post_chat_quiet: bool = False,
    ) -> tuple[bool, str]:
        """判断后台任务当前是否应避让聊天、启动暖机、刚结束对话静默期或内存压力。"""
        if self.is_chat_busy():
            return True, "chat_busy"
        pressure = self.current_pressure()
        if pressure.critical or (heavy and pressure.elevated):
            return True, f"memory_pressure:{pressure.level}"
        now = float(self._clock())
        if heavy and not ignore_startup_grace and self.startup_grace_sec > 0.0:
            if (now - self.started_at) < self.startup_grace_sec:
                return True, "startup_grace"
        if heavy and not ignore_post_chat_quiet and self.post_chat_quiet_sec > 0.0 and self.last_chat_activity_at > 0.0:
            if (now - self.last_chat_activity_at) < self.post_chat_quiet_sec:
                return True, "post_chat_quiet"
        if heavy and len(self._active_heavy) >= self.max_heavy_tasks and task_name not in self._active_heavy:
            return True, "heavy_slot_busy"
        return False, ""

    def is_busy_for_heavy_task(self, task_name: str = "generic") -> bool:
        """供 SelfUpdater / 配额延迟刷新 / RSI 巡检等外部回调复用的统一避让判定。"""
        deferred, _ = self.should_defer_background(task_name, heavy=True)
        return deferred

    def recommended_delay(self, task_name: str, requested_delay_sec: float, *, heavy: bool = True) -> float:
        """为后台任务计算错峰延迟；显式极短测试延迟（<1s）保持原值不干扰单元测试。"""
        req = max(0.0, float(requested_delay_sec))
        if req < 1.0 or not heavy:
            return req
        offset = _BACKGROUND_STAGGER_OFFSETS.get(task_name, 2.0)
        delay = req + offset
        now = float(self._clock())
        if self.startup_grace_sec > 0.0:
            rem_startup = self.startup_grace_sec - (now - self.started_at)
            if rem_startup > 0.0:
                delay = max(delay, rem_startup + offset)
        if self.post_chat_quiet_sec > 0.0 and self.last_chat_activity_at > 0.0:
            rem_quiet = self.post_chat_quiet_sec - (now - self.last_chat_activity_at)
            if rem_quiet > 0.0:
                delay = max(delay, rem_quiet + offset)
        return round(delay, 3)

    @asynccontextmanager
    async def background_slot(
        self,
        task_name: str,
        *,
        heavy: bool = True,
        ignore_startup_grace: bool = False,
        ignore_post_chat_quiet: bool = False,
    ) -> AsyncIterator[tuple[bool, str]]:
        """非阻塞申请后台重任务槽位；若需避让则记录原因并立即让出，绝不与聊天争抢。"""
        deferred, reason = self.should_defer_background(
            task_name,
            heavy=heavy,
            ignore_startup_grace=ignore_startup_grace,
            ignore_post_chat_quiet=ignore_post_chat_quiet,
        )
        if deferred:
            self.deferred_counts[reason] = self.deferred_counts.get(reason, 0) + 1
            yield False, reason
            return
        if heavy:
            self._active_heavy.add(task_name)
        self._last_task_started[task_name] = float(self._clock())
        try:
            yield True, ""
        finally:
            if heavy:
                self._active_heavy.discard(task_name)

    def status_dict(self) -> dict[str, Any]:
        return {
            "chat_busy": self.is_chat_busy(),
            "active_heavy_tasks": sorted(self._active_heavy),
            "pressure": self.current_pressure().to_dict(),
            "deferred_counts": dict(self.deferred_counts),
        }


class RecallJobToken:
    """线程与事件循环共享的取消令牌：asyncio 取消无法强杀线程，由令牌协同丢弃迟到结果并中断 SQLite。"""

    __slots__ = ("cancelled", "thread_id", "finished")

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self.thread_id: int | None = None

    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()

    def cancel(self) -> None:
        self.cancelled.set()


class BoundedRecallExecutor:
    """有界专用 SQLite/本地召回线程池：隔离线程连接、限制并发、丢弃迟到结果、确定性关闭。"""

    def __init__(
        self,
        *,
        max_workers: int = 3,
        max_optional_in_flight: int = 2,
    ) -> None:
        self.max_workers = max(2, min(4, int(max_workers)))
        # 始终保留至少 1 个独立槽位给必选本地读取（置顶记忆/最近轮次/引用），不被卡住的可选检索饿死。
        self.max_optional_in_flight = max(1, min(self.max_workers - 1, int(max_optional_in_flight)))
        self._pool: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._optional_in_flight = 0
        self._total_in_flight = 0
        self._active_tokens: set[RecallJobToken] = set()

        self.completed: int = 0
        self.timeouts: int = 0
        self.cancellations: int = 0
        self.saturated_rejects: int = 0
        self.late_results_discarded: int = 0

    def _ensure_pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise RuntimeError("recall executor already closed")
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self.max_workers,
                    thread_name_prefix="dafeiyu-recall",
                )
            return self._pool

    def _submit_job(
        self,
        fn: Callable[[RecallJobToken], Any],
        *,
        optional: bool,
        store: LiteStore | None,
        readonly: bool,
    ) -> tuple[Future | None, RecallJobToken | None, str]:
        with self._lock:
            if self._closed:
                return None, None, "closed"
            if optional and self._optional_in_flight >= self.max_optional_in_flight:
                self.saturated_rejects += 1
                return None, None, "saturated"
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self.max_workers,
                    thread_name_prefix="dafeiyu-recall",
                )
            token = RecallJobToken()
            self._active_tokens.add(token)
            self._total_in_flight += 1
            if optional:
                self._optional_in_flight += 1
            pool = self._pool

        def _worker() -> Any:
            token.thread_id = threading.get_ident()
            try:
                if token.is_cancelled() or self._closed:
                    with self._lock:
                        self.late_results_discarded += 1
                    return None
                if store is not None:
                    with store.thread_session(readonly=readonly):
                        res = fn(token)
                else:
                    res = fn(token)
                if token.is_cancelled() or self._closed:
                    with self._lock:
                        self.late_results_discarded += 1
                    return None
                with self._lock:
                    self.completed += 1
                return res
            except sqlite3.OperationalError as err:
                if token.is_cancelled() or self._closed or "interrupted" in str(err).lower():
                    with self._lock:
                        self.late_results_discarded += 1
                    return None
                raise
            finally:
                token.finished.set()
                with self._lock:
                    self._active_tokens.discard(token)
                    self._total_in_flight = max(0, self._total_in_flight - 1)
                    if optional:
                        self._optional_in_flight = max(0, self._optional_in_flight - 1)

        try:
            fut = pool.submit(_worker)
            return fut, token, ""
        except RuntimeError:
            token.finished.set()
            with self._lock:
                self._active_tokens.discard(token)
                self._total_in_flight = max(0, self._total_in_flight - 1)
                if optional:
                    self._optional_in_flight = max(0, self._optional_in_flight - 1)
            return None, None, "closed"

    async def run_optional(
        self,
        fn: Callable[[RecallJobToken], Any],
        *,
        timeout_sec: float,
        store: LiteStore | None = None,
        readonly: bool = True,
    ) -> tuple[bool, Any, str]:
        """在专用有界线程池中执行可选本地召回；超时或取消立即中断 SQLite 并丢弃迟到结果。"""
        if timeout_sec <= 0.02:
            self.timeouts += 1
            return False, None, "timeout"
        fut, token, reject_reason = self._submit_job(fn, optional=True, store=store, readonly=readonly)
        if fut is None or token is None:
            return False, None, reject_reason
        try:
            async with asyncio.timeout(float(timeout_sec)):
                result = await asyncio.wrap_future(fut)
            if token.is_cancelled():
                return False, None, "cancelled"
            return True, result, ""
        except TimeoutError:
            token.cancel()
            if store is not None:
                store.interrupt_thread(token.thread_id)
            with self._lock:
                self.timeouts += 1
            return False, None, "timeout"
        except asyncio.CancelledError:
            token.cancel()
            if store is not None:
                store.interrupt_thread(token.thread_id)
            with self._lock:
                self.cancellations += 1
            raise
        except Exception as err:
            logger.debug("可选本地召回执行异常（已降级）: %s", type(err).__name__)
            return False, None, type(err).__name__

    async def run_mandatory(
        self,
        fn: Callable[[RecallJobToken], Any],
        *,
        store: LiteStore | None = None,
        readonly: bool = True,
    ) -> Any:
        """在专用保留槽位上离线执行必选本地 SQLite 读取（不阻塞事件循环，不被可选检索饿死）。"""
        fut, token, reject_reason = self._submit_job(fn, optional=False, store=store, readonly=readonly)
        if fut is None or token is None:
            # 仅在关闭后回退同步执行或直接抛出
            if reject_reason == "closed":
                return fn(RecallJobToken())
            raise RuntimeError(f"mandatory recall job rejected: {reject_reason}")
        try:
            return await asyncio.wrap_future(fut)
        except asyncio.CancelledError:
            token.cancel()
            if store is not None:
                store.interrupt_thread(token.thread_id)
            with self._lock:
                self.cancellations += 1
            raise

    def close_sync(self, *, store: LiteStore | None = None) -> None:
        """确定性关闭顺序：标记关闭 -> 取消全部令牌并中断 SQLite -> 等待线程退出 -> 关闭遗留连接。"""
        with self._lock:
            self._closed = True
            tokens = tuple(self._active_tokens)
            pool = self._pool
            self._pool = None
        for tok in tokens:
            tok.cancel()
        if store is not None:
            store.interrupt_all_connections()
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        if store is not None:
            store.close()

    async def close(self, *, store: LiteStore | None = None) -> None:
        await asyncio.to_thread(self.close_sync, store=store)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "max_workers": self.max_workers,
                "max_optional_in_flight": self.max_optional_in_flight,
                "total_in_flight": self._total_in_flight,
                "optional_in_flight": self._optional_in_flight,
                "completed": self.completed,
                "timeouts": self.timeouts,
                "cancellations": self.cancellations,
                "saturated_rejects": self.saturated_rejects,
                "late_results_discarded": self.late_results_discarded,
            }


@dataclass(slots=True)
class MandatoryTurnContext:
    """每轮对话必选保留的本地上下文（始终保留权限、置顶记忆、最近轮次、引用与词典）。"""

    quoted_ref: RefEntry | None
    ref_raw_text: str
    recent_turns: list[Any]
    pinned_memories: list[MemoryRecord]
    pinned_ids: set[int]
    vocabulary: Vocabulary
    custom_special_days: list[SpecialDayRecord]
    today_special_days: list[SpecialDayRecord]
    greeted_today: bool
    assistant_turns_today: int
    sqlite_read_ms: float = 0.0


@dataclass(slots=True)
class OptionalRecallOutcome:
    """可选语义召回阶段输出（受单一共享截止时间约束，超时保留已完成的有效本地结果）。"""

    hybrid_cands: list[MemoryRecord] = field(default_factory=list)
    recalled_episodes: list[EpisodeRecord] = field(default_factory=list)
    query_vec: array.array | None = None
    vec_latency_ms: float = 0.0
    vec_provider: str = ""
    vec_failed_over: bool = False
    vec_skipped: bool = False
    parallel_fts: bool = False
    degraded: bool = False
    degrade_reason: str = ""
    budget_ms: float = 0.0
    embedding_ms: float = 0.0
    sqlite_recall_ms: float = 0.0
    episode_ms: float = 0.0
    total_ms: float = 0.0


def _filter_valid_memories(
    items: Iterable[MemoryRecord],
    *,
    scope_key: str,
    exclude_ids: set[int],
    now_ts: float,
) -> list[MemoryRecord]:
    """严格兜底过滤：禁止跨作用域泄露，禁止重新注入已过期、撤回或被取代记忆。"""
    out: list[MemoryRecord] = []
    seen: set[int] = set()
    for m in items:
        if m.scope_key != scope_key:
            continue
        if m.status != "active":
            continue
        if m.id in exclude_ids or m.id in seen:
            continue
        if m.expires_at and m.expires_at <= now_ts:
            continue
        seen.add(m.id)
        out.append(m)
    return out


class RecallCoordinator:
    """整合共享截止时间召回编排、有界 SQLite 执行器与后台压力协调。"""

    def __init__(
        self,
        config: AppConfig,
        store: LiteStore,
        *,
        is_chat_busy: Callable[[], bool] | None = None,
        pressure_probe: Callable[[], ResourcePressureSnapshot] | None = None,
        max_workers: int = 3,
        max_optional_in_flight: int = 2,
    ) -> None:
        self.config = config
        self.store = store
        self.executor = BoundedRecallExecutor(
            max_workers=max_workers,
            max_optional_in_flight=max_optional_in_flight,
        )
        self.background = BackgroundPressureCoordinator(
            is_chat_busy=is_chat_busy,
            pressure_probe=pressure_probe,
        )
        self.budget_override_sec: float | None = None

    @property
    def base_budget_sec(self) -> float:
        return resolve_recall_budget_sec(self.config, override=self.budget_override_sec)

    def allocate_recall_budget(
        self,
        *,
        queue_wait_ms: float = 0.0,
        base_budget_sec: float | None = None,
    ) -> float:
        """按队列等待时间动态分配剩余可选召回预算：低排队给足全额预算，高排队平滑收紧快速消化积压。"""
        base = resolve_recall_budget_sec(self.config, override=base_budget_sec if base_budget_sec is not None else self.budget_override_sec)
        q_sec = max(0.0, float(queue_wait_ms)) / 1000.0
        if q_sec <= 0.5:
            return base
        floor_sec = min(base, max(0.35, min(MIN_RECALL_BUDGET_SEC, base * 0.35)))
        if q_sec >= 15.0:
            return floor_sec
        # 每多排队 1 秒温和压缩 0.2 秒可选语义预算，确保积压消息快速跟上且不剥夺基础本地检索。
        adjusted = base - (q_sec - 0.5) * 0.2
        return round(max(floor_sec, min(base, adjusted)), 3)

    async def load_mandatory_turn_context(
        self,
        *,
        scope_key: str,
        scope_type: str,
        ref_msg_id: str,
        ref_raw_text: str,
        text: str,
        verified_owner: bool,
        personal_text: bool,
        notebook: PrivateNotebook,
        user_date,
        day_start_ts: float,
        greet_kv_key: str,
    ) -> MandatoryTurnContext:
        """在单一隔离线程 SQLite 会话内批量加载本轮必选上下文（绝不阻塞事件循环）。"""
        t0 = time.perf_counter()

        def _load(_token: RecallJobToken) -> MandatoryTurnContext:
            quoted_ref = self.store.lookup_ref(scope_key, ref_msg_id) if ref_msg_id else None
            clean_ref_raw = ref_raw_text
            if quoted_ref and (
                not quoted_ref.content and not quoted_ref.image_note
                or quoted_ref.content and not safe_detail(quoted_ref.content)
            ):
                quoted_ref = None
                clean_ref_raw = ""
            elif clean_ref_raw and not safe_detail(clean_ref_raw):
                clean_ref_raw = ""

            recent_turns = [
                t for t in self.store.recent_turns(scope_key, limit=self.config.max_turns)
                if not t.exclude_recall
            ]
            pinned_memories = self.store.list_pinned_memories(scope_key, limit=12)
            pinned_ids = {m.id for m in pinned_memories}
            vocabulary = (
                notebook.vocabulary(scope_key, text if personal_text else "")
                if verified_owner and scope_type == "private"
                else Vocabulary()
            )
            custom_special_days = self.store.list_special_days(scope_key=scope_key, include_disabled=False)
            today_special_days = resolve_today_special_days(
                user_date, custom_special_days, scope_key=scope_key
            )
            greeted_today = self.store.get_kv(greet_kv_key) == "1"
            assistant_turns_today = (
                self.store.count_assistant_turns_since(scope_key, day_start_ts)
                if today_special_days and not greeted_today
                else 0
            )
            return MandatoryTurnContext(
                quoted_ref=quoted_ref,
                ref_raw_text=clean_ref_raw,
                recent_turns=recent_turns,
                pinned_memories=pinned_memories,
                pinned_ids=pinned_ids,
                vocabulary=vocabulary,
                custom_special_days=custom_special_days,
                today_special_days=today_special_days,
                greeted_today=greeted_today,
                assistant_turns_today=assistant_turns_today,
            )

        ctx = await self.executor.run_mandatory(_load, store=self.store, readonly=True)
        ctx.sqlite_read_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return ctx

    async def run_optional_recall(
        self,
        *,
        scope_key: str,
        search_query: str,
        cues: str,
        images: Sequence[Path],
        pinned_ids: set[int],
        sender_label: str,
        is_owner: bool,
        oldest_recent_id: int | None,
        embedding_client: GeminiEmbeddingClient,
        memory_fast_path: bool,
        queue_wait_ms: float = 0.0,
        budget_sec: float | None = None,
    ) -> OptionalRecallOutcome:
        """在单一共享单调截止时间内执行全部可选语义召回，超时安全保留已完成的有效本地结果。"""
        effective_budget = self.allocate_recall_budget(queue_wait_ms=queue_wait_ms, base_budget_sec=budget_sec)
        outcome = OptionalRecallOutcome(budget_ms=round(effective_budget * 1000.0, 1))
        if memory_fast_path:
            return outcome

        t_stage = time.perf_counter()
        budget = DeadlineBudget(effective_budget)
        need_query_vec = bool(cues or images or self.config.sticker_vector_enabled)
        emb_model = embedding_client.model
        emb_dim = embedding_client.dim

        prefetched_ids: tuple[int, ...] | None = None

        # 1) 并行启动本地 FTS5 预取（仅取候选 ID，稍后实时复核 active/scope/expiry）与远程 Embedding
        lexical_task: asyncio.Task[tuple[bool, Any, str]] | None = None
        if cues:
            def _run_fts(token: RecallJobToken) -> tuple[int, ...]:
                if token.is_cancelled() or budget.expired():
                    return ()
                return self.store.prefetch_memory_ids(
                    scope_key, cues, exclude_ids=pinned_ids,
                )

            lexical_task = asyncio.create_task(
                self.executor.run_optional(
                    _run_fts,
                    timeout_sec=budget.remaining(),
                    store=self.store,
                    readonly=True,
                )
            )

        if need_query_vec and embedding_client.is_available():
            emb_t0 = time.perf_counter()
            try:
                emb_timeout = budget.slice_timeout(effective_budget, min_sec=0.05)
                if emb_timeout is None:
                    outcome.degraded = True
                    outcome.degrade_reason = "budget_exhausted"
                else:
                    emb_res = await embedding_client.embed_content(
                        text=search_query,
                        image_paths=images[:1],
                        task_type="RETRIEVAL_QUERY",
                        timeout_sec=emb_timeout,
                        deadline=budget.deadline,
                    )
                    outcome.vec_latency_ms = emb_res.latency_ms
                    outcome.vec_provider = emb_res.provider
                    outcome.vec_failed_over = emb_res.failed_over
                    outcome.vec_skipped = emb_res.skipped_by_breaker
                    if emb_res.used and emb_res.vector is not None:
                        outcome.query_vec = emb_res.vector
                    elif emb_res.timed_out:
                        outcome.degraded = True
                        outcome.degrade_reason = "embedding_timeout"
                    elif emb_res.skipped_by_breaker:
                        outcome.degraded = True
                        outcome.degrade_reason = "embedding_breaker"
                    elif emb_res.error:
                        outcome.degraded = True
                        outcome.degrade_reason = "embedding_error"
            except BaseException:
                if lexical_task is not None and not lexical_task.done():
                    lexical_task.cancel()
                    await asyncio.gather(lexical_task, return_exceptions=True)
                raise
            finally:
                outcome.embedding_ms = round((time.perf_counter() - emb_t0) * 1000.0, 1)

        # 收获并行 FTS5 预取编号：即使 embedding 已超时，若预取已完成则直接保留编号并实时复核有效记录！
        if lexical_task is not None:
            if lexical_task.done():
                try:
                    ok_fts, fts_res, _fts_reason = lexical_task.result()
                except Exception:
                    ok_fts, fts_res = False, None
                if ok_fts and isinstance(fts_res, tuple):
                    prefetched_ids = fts_res
                    outcome.parallel_fts = True
            else:
                rem_for_fts = budget.remaining()
                if rem_for_fts > 0.05:
                    try:
                        async with asyncio.timeout(rem_for_fts):
                            ok_fts, fts_res, fts_reason = await lexical_task
                        if ok_fts and isinstance(fts_res, tuple):
                            prefetched_ids = fts_res
                            outcome.parallel_fts = True
                        elif fts_reason:
                            outcome.degraded = True
                            outcome.degrade_reason = outcome.degrade_reason or f"fts_{fts_reason}"
                    except TimeoutError:
                        lexical_task.cancel()
                        await asyncio.gather(lexical_task, return_exceptions=True)
                        outcome.degraded = True
                        outcome.degrade_reason = outcome.degrade_reason or "fts_timeout"
                else:
                    lexical_task.cancel()
                    await asyncio.gather(lexical_task, return_exceptions=True)

        async def _resolve_prefetched_live() -> list[MemoryRecord]:
            if not prefetched_ids:
                return []
            try:
                async with asyncio.timeout(0.25):
                    live_rows = await self.executor.run_mandatory(
                        lambda _tok: self.store.resolve_live_memory_ids(
                            scope_key, prefetched_ids[:24], exclude_ids=pinned_ids
                        ),
                        store=self.store,
                        readonly=True,
                    )
                return _filter_valid_memories(
                    live_rows,
                    scope_key=scope_key,
                    exclude_ids=pinned_ids,
                    now_ts=time.time(),
                )
            except Exception:
                return []

        # 2) 三路 RRF 混合检索（受同一共享 deadline 约束；超时或执行器饱和时按主键复核已完成的 FTS5 命中）
        sql_t0 = time.perf_counter()
        rem_hybrid = budget.remaining()
        if rem_hybrid > 0.05 and (cues or (outcome.query_vec is not None and images)):
            def _run_hybrid(token: RecallJobToken) -> list[MemoryRecord]:
                cands, _scores = self.store.hybrid_search_memories(
                    scope_key,
                    cues,
                    outcome.query_vec if (cues or images) else None,
                    model=emb_model,
                    dim=emb_dim,
                    limit=24,
                    exclude_ids=pinned_ids,
                    sender_label=sender_label,
                    is_owner=is_owner,
                    include_fallback=False,
                    prefetched_ids=prefetched_ids,
                    deadline=budget.deadline,
                    cancel_check=token.is_cancelled,
                )
                return cands

            ok_hyb, hyb_res, hyb_reason = await self.executor.run_optional(
                _run_hybrid,
                timeout_sec=rem_hybrid,
                store=self.store,
                readonly=True,
            )
            if ok_hyb and isinstance(hyb_res, list):
                outcome.hybrid_cands = _filter_valid_memories(
                    hyb_res,
                    scope_key=scope_key,
                    exclude_ids=pinned_ids,
                    now_ts=time.time(),
                )
            else:
                outcome.hybrid_cands = await _resolve_prefetched_live()
                outcome.degraded = True
                outcome.degrade_reason = outcome.degrade_reason or f"hybrid_{hyb_reason or 'timeout'}"
        else:
            outcome.hybrid_cands = await _resolve_prefetched_live()
            if (cues or images) and rem_hybrid <= 0.05:
                outcome.degraded = True
                outcome.degrade_reason = outcome.degrade_reason or "deadline_exceeded"
        outcome.sqlite_recall_ms = round((time.perf_counter() - sql_t0) * 1000.0, 1)

        # 3) 历史情景召回（受同一共享 deadline 约束；优先保留已完成的本地口述细节）
        ep_t0 = time.perf_counter()
        can_recall_ep = bool(
            self.config.episode_recall_enabled
            and oldest_recent_id
            and safe_detail(search_query)
            and detail_query(search_query)
        )
        if can_recall_ep:
            details_hits: list[EpisodeRecord] = []
            semantic_hits: list[EpisodeRecord] = []
            rem_ep = budget.remaining()
            if rem_ep > 0.05 and scope_key.startswith("private:"):
                def _run_details(token: RecallJobToken) -> list[EpisodeRecord]:
                    if token.is_cancelled() or budget.expired():
                        return []
                    return self.store.search_turn_details(
                        scope_key, search_query, before_id=oldest_recent_id, limit=2
                    )

                ok_det, det_res, det_reason = await self.executor.run_optional(
                    _run_details,
                    timeout_sec=rem_ep,
                    store=self.store,
                    readonly=True,
                )
                if ok_det and isinstance(det_res, list):
                    details_hits = [ep for ep in det_res if ep.scope_key == scope_key]
                elif det_reason:
                    outcome.degraded = True
                    outcome.degrade_reason = outcome.degrade_reason or f"episode_detail_{det_reason}"

            rem_ep_vec = budget.remaining()
            if outcome.query_vec is not None and rem_ep_vec > 0.05:
                def _run_ep_vec(token: RecallJobToken) -> list[EpisodeRecord]:
                    return self.store.search_turn_episodes(
                        scope_key,
                        outcome.query_vec,
                        model=emb_model,
                        dim=emb_dim,
                        exclude_after_turn_id=oldest_recent_id,
                        min_score=self.config.episode_min_score,
                        limit=2,
                        deadline=budget.deadline,
                        cancel_check=token.is_cancelled,
                    )

                ok_epv, epv_res, epv_reason = await self.executor.run_optional(
                    _run_ep_vec,
                    timeout_sec=rem_ep_vec,
                    store=self.store,
                    readonly=True,
                )
                if ok_epv and isinstance(epv_res, list):
                    semantic_hits = [ep for ep in epv_res if ep.scope_key == scope_key]
                elif epv_reason:
                    outcome.degraded = True
                    outcome.degrade_reason = outcome.degrade_reason or f"episode_vec_{epv_reason}"
            elif outcome.query_vec is not None and rem_ep_vec <= 0.05:
                outcome.degraded = True
                outcome.degrade_reason = outcome.degrade_reason or "episode_budget_exhausted"

            episodes: list[EpisodeRecord] = []
            for ep in [*details_hits[:1], *semantic_hits, *details_hits[1:]]:
                if not safe_detail(ep.content) or any(
                    ep.start_turn_id <= old.end_turn_id and ep.end_turn_id >= old.start_turn_id
                    for old in episodes
                ):
                    continue
                episodes.append(ep)
                if len(episodes) == 2:
                    break
            outcome.recalled_episodes = episodes
        outcome.episode_ms = round((time.perf_counter() - ep_t0) * 1000.0, 1)
        outcome.total_ms = round((time.perf_counter() - t_stage) * 1000.0, 1)
        return outcome

    async def close(self) -> None:
        await self.executor.close(store=self.store)
