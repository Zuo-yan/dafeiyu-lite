"""合规与限流护栏：配额缓存熔断、每小时硬上限与全局单并发锁。"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable


def finite_quota_value(raw: object) -> float | None:
    """只接受有限数值。布尔值、空值或越界整数不代表有效的剩余额度。"""
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError, TypeError):
        return None
    return value if math.isfinite(value) else None


@dataclass(slots=True)
class QuotaPool:
    """单个模型分组（如 Gemini / Claude & GPT）的配额明细。"""

    key: str
    label: str
    five_hour_remaining_pct: float
    weekly_remaining_pct: float
    five_hour_reset_at: str = ""
    weekly_reset_at: str = ""
    description: str = ""


@dataclass(slots=True)
class QuotaSnapshot:
    """订阅配额快照（顶层字段代表当前激活模型对应的额度池，pools 包含全部分组）。"""

    five_hour_remaining_pct: float
    weekly_remaining_pct: float
    checked_at: float
    raw_summary: str = ""
    active_pool: str = ""
    pools: tuple[QuotaPool, ...] = ()

    def to_dict(self) -> dict:
        """序列化为 WebUI 与 API 使用的 JSON 结构。"""
        return {
            "five_hour_remaining_pct": self.five_hour_remaining_pct,
            "weekly_remaining_pct": self.weekly_remaining_pct,
            "raw_summary": self.raw_summary,
            "active_pool": self.active_pool,
            "pools": [
                {
                    "key": p.key,
                    "label": p.label,
                    "five_hour_remaining_pct": p.five_hour_remaining_pct,
                    "weekly_remaining_pct": p.weekly_remaining_pct,
                    "five_hour_reset_at": p.five_hour_reset_at,
                    "weekly_reset_at": p.weekly_reset_at,
                    "description": p.description,
                    "active": bool(self.active_pool and p.key == self.active_pool),
                }
                for p in self.pools
            ],
        }


class QuotaCooldownError(RuntimeError):
    """配额查询处于失败冷却期内，避免在冷缓存下反复撞超时。"""


class QuotaGuard:
    """带缓存、单飞去重与后台错峰刷新的配额守卫（Stale-While-Revalidate），避免对话被查额度卡死或超时。"""

    def __init__(
        self,
        *,
        ttl_sec: int = 300,
        stale_max_sec: int = 3600,
        min_five_hour_pct: float = 0.0,
        min_weekly_pct: float = 0.0,
        failure_cooldown_sec: int = 300,
        scope_key: str = "default",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.ttl_sec = ttl_sec
        self.stale_max_sec = stale_max_sec
        self.min_five_hour_pct = min_five_hour_pct
        self.min_weekly_pct = min_weekly_pct
        self.failure_cooldown_sec = failure_cooldown_sec
        self.scope_key = scope_key
        self._clock: Callable[[], float] = clock or time.monotonic
        self._cache: QuotaSnapshot | None = None
        self._inflight_task: asyncio.Task[QuotaSnapshot] | None = None
        self._inflight_gen: int = 0
        self._inflight_is_background: bool = False
        self._manual_waiters: int = 0
        self._delay_task: asyncio.Task[None] | None = None
        self._delay_gen: int = 0
        self._draining_tasks: set[asyncio.Task[object]] = set()
        self._refresh_pending: bool = False
        self._last_failure_at: float | None = None
        self._last_error: str = ""

    @property
    def cached_snapshot(self) -> QuotaSnapshot | None:
        return self._cache

    @property
    def in_flight(self) -> bool:
        return self._inflight_task is not None and not self._inflight_task.done()

    @property
    def has_pending_refresh(self) -> bool:
        return self._refresh_pending

    def _in_failure_cooldown(self, ts: float) -> bool:
        """近期查额度刚失败时返回 True，避免反复撞超时消耗资源（冷缓存同样生效）。"""
        if self._last_failure_at is None or self.failure_cooldown_sec <= 0:
            return False
        return (ts - self._last_failure_at) < self.failure_cooldown_sec

    def in_failure_cooldown(self, *, now: float | None = None) -> bool:
        ts = self._clock() if now is None else float(now)
        return self._in_failure_cooldown(ts)

    def cooldown_remaining_sec(self, *, now: float | None = None) -> float:
        if self._last_failure_at is None or self.failure_cooldown_sec <= 0:
            return 0.0
        ts = self._clock() if now is None else float(now)
        return max(0.0, self.failure_cooldown_sec - (ts - self._last_failure_at))

    def _finish_ts(self, base_now: float | None, t_start: float) -> float:
        """以请求结束时刻计算写入/冷却时间戳，确保失败冷却从失败结束后起算。"""
        if base_now is None:
            return self._clock()
        elapsed = max(0.0, self._clock() - t_start)
        return float(base_now) + elapsed

    def _track_draining(self, task: asyncio.Task[object]) -> None:
        self._draining_tasks.add(task)
        task.add_done_callback(self._draining_tasks.discard)

    def _cancel_delay_task(self) -> bool:
        self._delay_gen += 1
        task = self._delay_task
        self._delay_task = None
        if task is not None and not task.done():
            self._track_draining(task)
            task.cancel()
            return True
        return False

    def yield_to_chat(self) -> bool:
        """真实对话到达时优先让出资源：取消挂起的延迟与后台查额度任务，保留待补刷标记。"""
        cancelled = self._cancel_delay_task()
        task = self._inflight_task
        if task is not None and not task.done() and self._inflight_is_background and self._manual_waiters <= 0:
            self._inflight_gen += 1
            self._inflight_task = None
            self._inflight_is_background = False
            self._track_draining(task)
            task.cancel()
            cancelled = True
            if not self._in_failure_cooldown(self._clock()):
                self._refresh_pending = True
        return cancelled

    def cancel_background_refresh(self) -> None:
        """关闭后端时取消挂起的延迟与后台刷新任务。"""
        self._cancel_delay_task()
        self._refresh_pending = False
        task = self._inflight_task
        if task is not None and not task.done():
            self._inflight_gen += 1
            self._inflight_task = None
            self._inflight_is_background = False
            self._track_draining(task)
            task.cancel()

    async def await_draining(self) -> None:
        """等待已被取消的旧刷新任务完成退出与子进程回收。"""
        pending = [t for t in list(self._draining_tasks) if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def aclose(self) -> None:
        """异步关闭守卫：取消所有在途/延迟任务并等待清理完成。"""
        self.cancel_background_refresh()
        await self.await_draining()

    def is_healthy(self, snapshot: QuotaSnapshot) -> bool:
        if self.min_five_hour_pct <= 0.0 and self.min_weekly_pct <= 0.0:
            return True
        return (
            snapshot.five_hour_remaining_pct >= self.min_five_hour_pct
            and snapshot.weekly_remaining_pct >= self.min_weekly_pct
        )

    def is_pool_healthy(self, snapshot: QuotaSnapshot | None, pool_key: str) -> bool:
        """按指定模型池判断是否有余量（未知快照不误判耗尽；默认仅 0% 耗尽返回 False 供跨池容灾切换）。"""
        if snapshot is None:
            return True
        if snapshot.pools:
            for pool in snapshot.pools:
                if pool.key == pool_key:
                    if self.min_five_hour_pct <= 0.0 and self.min_weekly_pct <= 0.0:
                        return pool.five_hour_remaining_pct > 0.0 and pool.weekly_remaining_pct > 0.0
                    return (
                        pool.five_hour_remaining_pct >= self.min_five_hour_pct
                        and pool.weekly_remaining_pct >= self.min_weekly_pct
                    )
        if self.min_five_hour_pct <= 0.0 and self.min_weekly_pct <= 0.0:
            return snapshot.five_hour_remaining_pct > 0.0 and snapshot.weekly_remaining_pct > 0.0
        return self.is_healthy(snapshot)

    def is_exhausted(self, snapshot: QuotaSnapshot | None = None, pool_key: str = "") -> bool:
        """判断指定池或当前激活池是否明确 0% 耗尽（未知缓存返回 False，绝不伪造 100%）。"""
        snap = self._cache if snapshot is None else snapshot
        if snap is None:
            return False
        target = pool_key or snap.active_pool
        if snap.pools and target:
            for pool in snap.pools:
                if pool.key == target:
                    return pool.five_hour_remaining_pct <= 0.0 or pool.weekly_remaining_pct <= 0.0
        return snap.five_hour_remaining_pct <= 0.0 or snap.weekly_remaining_pct <= 0.0

    def state(self, *, now: float | None = None, pool_key: str = "") -> str:
        """返回明确的配额状态：unknown / fresh / stale / exhausted。"""
        if self._cache is None:
            return "unknown"
        if self.is_exhausted(self._cache, pool_key=pool_key) or not self.is_healthy(self._cache):
            return "exhausted"
        ts = self._clock() if now is None else float(now)
        age = max(0.0, ts - self._cache.checked_at)
        return "stale" if age >= self.ttl_sec else "fresh"

    def status(self, *, now: float | None = None, pool_key: str = "") -> dict:
        """返回配额守卫的可观测状态快照（区分未知、过期、耗尽、冷却与在途刷新）。"""
        ts = self._clock() if now is None else float(now)
        age = max(0.0, ts - self._cache.checked_at) if self._cache is not None else None
        exhausted_pools = [
            p.key
            for p in (self._cache.pools if self._cache is not None else ())
            if p.five_hour_remaining_pct <= 0.0 or p.weekly_remaining_pct <= 0.0
        ]
        st = self.state(now=ts, pool_key=pool_key)
        return {
            "scope_key": self.scope_key,
            "state": st,
            "known": self._cache is not None,
            "stale": bool(age is not None and age >= self.ttl_sec),
            "exhausted": st == "exhausted",
            "exhausted_pools": exhausted_pools,
            "age_sec": round(age, 1) if age is not None else None,
            "refreshing": self.in_flight,
            "refresh_pending": self._refresh_pending,
            "in_cooldown": self._in_failure_cooldown(ts),
            "cooldown_remaining_sec": round(self.cooldown_remaining_sec(now=ts), 1),
            "last_error": self._last_error,
        }

    def _start_inflight_fetch(
        self,
        fetcher: Callable[[], Awaitable[QuotaSnapshot]],
        *,
        background: bool,
        now: float | None = None,
    ) -> asyncio.Task[QuotaSnapshot]:
        """按作用域单飞启动或复用唯一在途配额查询，使用代次令牌防止取消旧任务误清状态。"""
        existing = self._inflight_task
        if existing is not None and not existing.done():
            if not background:
                self._inflight_is_background = False
            return existing

        cur_task = asyncio.current_task()
        if self._delay_task is not None and self._delay_task is not cur_task:
            self._cancel_delay_task()

        loop = asyncio.get_running_loop()
        self._inflight_gen += 1
        gen = self._inflight_gen
        self._inflight_is_background = background
        t_start = self._clock()

        async def _runner() -> QuotaSnapshot:
            try:
                snap = await fetcher()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if self._inflight_gen == gen:
                    self._last_failure_at = self._finish_ts(now, t_start)
                    self._last_error = f"{type(err).__name__}: {err}"[:200]
                    self._refresh_pending = False
                raise
            else:
                if self._inflight_gen == gen:
                    snap.checked_at = self._finish_ts(now, t_start)
                    self._cache = snap
                    self._last_failure_at = None
                    self._last_error = ""
                    self._refresh_pending = False
                return snap
            finally:
                if self._inflight_gen == gen and self._inflight_task is asyncio.current_task():
                    self._inflight_task = None
                    self._inflight_is_background = False

        task: asyncio.Task[QuotaSnapshot] = loop.create_task(_runner())
        self._inflight_task = task

        def _on_done(t: asyncio.Task[QuotaSnapshot]) -> None:
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None and background and self._manual_waiters <= 0:
                print(f"Background quota refresh warning: {type(exc).__name__}: {exc}", flush=True)

        task.add_done_callback(_on_done)
        return task

    def _schedule_background_refresh(self, fetcher: Callable[[], Awaitable[QuotaSnapshot]]) -> None:
        """在后台静默刷新配额（单飞去重，失败不影响前台对话）。"""
        self.start_background_refresh(fetcher, respect_cooldown=True)

    def start_background_refresh(
        self,
        fetcher: Callable[[], Awaitable[QuotaSnapshot]],
        *,
        is_busy: Callable[[], bool] | None = None,
        respect_cooldown: bool = True,
        now: float | None = None,
    ) -> asyncio.Task[QuotaSnapshot] | None:
        """立即单飞触发一次后台刷新（启动、定时与 SWR 共用；忙碌或冷却期内自动跳过）。"""
        existing = self._inflight_task
        if existing is not None and not existing.done():
            return existing
        ts = self._clock() if now is None else float(now)
        if respect_cooldown and self._in_failure_cooldown(ts):
            return None
        if is_busy is not None and is_busy():
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._refresh_pending = False
        return self._start_inflight_fetch(fetcher, background=True, now=now)

    def schedule_deferred_refresh(
        self,
        fetcher: Callable[[], Awaitable[QuotaSnapshot]],
        *,
        delay_sec: float = 3.0,
        is_busy: Callable[[], bool] | None = None,
        force_pending: bool = False,
    ) -> bool:
        """在系统空闲窗口错峰执行配额刷新，避免与大模型推理并发抢占内存。"""
        ts = self._clock()
        if not self._refresh_pending and not force_pending:
            return False
        if self._inflight_task is not None and not self._inflight_task.done():
            return False
        if self._delay_task is not None and not self._delay_task.done():
            return False
        if self._in_failure_cooldown(ts):
            return False

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        self._delay_gen += 1
        dgen = self._delay_gen

        async def _delayed() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                if self._delay_gen != dgen:
                    return
                if is_busy is not None and is_busy():
                    return
                if self._in_failure_cooldown(self._clock()):
                    self._refresh_pending = False
                    return
                self._refresh_pending = False
                if self._delay_gen == dgen and self._delay_task is asyncio.current_task():
                    self._delay_task = None
                self._start_inflight_fetch(fetcher, background=True)
            except asyncio.CancelledError:
                raise
            finally:
                if self._delay_gen == dgen and self._delay_task is asyncio.current_task():
                    self._delay_task = None

        self._delay_task = loop.create_task(_delayed())
        return True

    async def check(
        self,
        fetcher: Callable[[], Awaitable[QuotaSnapshot]],
        *,
        force: bool = False,
        now: float | None = None,
        defer_refresh: bool = False,
    ) -> tuple[bool, QuotaSnapshot | None]:
        ts = self._clock() if now is None else float(now)

        # 聊天关键路径（defer_refresh=True 且非强制）：无论冷缓存或超 stale_max_sec，均绝不前台调用 fetcher
        if defer_refresh and not force:
            if self._cache is None:
                if not self._in_failure_cooldown(ts):
                    self._refresh_pending = True
                return True, None
            age = ts - self._cache.checked_at
            if age >= self.ttl_sec and not self._in_failure_cooldown(ts):
                self._refresh_pending = True
            return self.is_healthy(self._cache), self._cache

        if not force and self._cache is not None:
            age = ts - self._cache.checked_at
            if age < self.ttl_sec:
                return self.is_healthy(self._cache), self._cache
            # 缓存已超 TTL 但仍在容忍期内且健康：立即放行并后台单飞刷新
            if age < self.stale_max_sec and self.is_healthy(self._cache):
                if not self._in_failure_cooldown(ts):
                    self._schedule_background_refresh(fetcher)
                return True, self._cache
            # 处于失败冷却期时直接沿用旧缓存，不反复触发超时
            if self._in_failure_cooldown(ts):
                return self.is_healthy(self._cache), self._cache

        # 冷缓存（无缓存）在失败冷却期内且非强制刷新：拒绝重复触发超时
        if not force and self._cache is None and self._in_failure_cooldown(ts):
            raise QuotaCooldownError(
                f"配额查询冷却中（剩余 {self.cooldown_remaining_sec(now=ts):.0f}s）：{self._last_error or '上次查询失败'}"
            )

        task = self._start_inflight_fetch(fetcher, background=False, now=now)
        self._manual_waiters += 1
        try:
            snap = await asyncio.shield(task)
        except Exception as err:
            # 非强制刷新时，若曾有健康缓存，瞬时查额度超时/报错则优雅降级，不中断正常聊天
            if not force and self._cache is not None and self.is_healthy(self._cache):
                print(f"Quota refresh degraded to cached snapshot: {type(err).__name__}: {err}", flush=True)
                return True, self._cache
            raise
        finally:
            self._manual_waiters = max(0, self._manual_waiters - 1)

        return self.is_healthy(snap), snap


class RateLimiter:
    """滑动 1 小时硬上限限流器与全局单并发控制。"""

    def __init__(self, *, max_per_hour: int = 60) -> None:
        self.max_per_hour = max_per_hour
        self._timestamps: deque[float] = deque()
        self.lock = asyncio.Lock()

    def try_acquire(self, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - 3600.0
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self.max_per_hour:
            return False
        self._timestamps.append(ts)
        return True

    def current_hour_count(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - 3600.0
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()
        return len(self._timestamps)
