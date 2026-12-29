"""单进程收发计数、事件循环延迟采样与有界阶段聚合，不保存消息、用户标识或密钥。"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass
import logging
import math
import time

from .inference_metrics import BoundedObservabilityStats

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class QQCounts:
    private_events: int = 0
    group_events: int = 0
    merged_extra: int = 0
    duplicates: int = 0
    expired: int = 0
    busy: int = 0
    delivered: int = 0
    partial: int = 0
    fallback: int = 0
    unconfirmed: int = 0
    interactions: int = 0
    typing_errors: int = 0


class QQHealth:
    INTERVAL = 1.0
    LIMIT = 0.5
    MAX_LAG_SAMPLES = 200

    def __init__(self, *, max_observability_samples: int = 200):
        self.counts = QQCounts()
        self._timer: asyncio.TimerHandle | None = None
        self._started_mono: float = time.monotonic()
        self._peak = 0.0
        self._last = 0.0
        self._stalls = 0
        self._lag_samples: deque[float] = deque(maxlen=self.MAX_LAG_SAMPLES)
        self.observability = BoundedObservabilityStats(max_samples=max_observability_samples)

    def start(self) -> None:
        if self._timer is None:
            loop = asyncio.get_running_loop()
            self._started_mono = time.monotonic()
            self._schedule(loop, loop.time())

    def _schedule(self, loop: asyncio.AbstractEventLoop, now: float) -> None:
        due = now + self.INTERVAL
        self._timer = loop.call_at(due, self._sample, loop, due)

    def _sample(self, loop: asyncio.AbstractEventLoop, due: float) -> None:
        now = loop.time()
        self._last = max(0.0, now - due)
        self._peak = max(self._peak, self._last)
        self._lag_samples.append(self._last * 1000.0)
        if self._last >= self.LIMIT:
            self._stalls += 1
            logger.warning("事件循环调度延迟 %.0f ms，QQ 收发可能受影响", self._last * 1000)
        # 从实际唤醒时间重新计时，长时间阻塞只算一次。
        self._schedule(loop, now)

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def record_turn(
        self,
        trace: dict | None,
        *,
        switch_reason: object = None,
        ok: bool = True,
    ) -> None:
        """将单轮脱敏观测指标并入有界后台聚合。"""
        self.observability.record_turn(trace, switch_reason=switch_reason, ok=ok)

    def record_stage(self, stage: str, ms: float) -> None:
        """记录单个白名单阶段的本机/模型耗时。"""
        self.observability.record_stage(stage, ms)

    def record_switch_reason(self, reason: object) -> str:
        """记录一次换窗原因枚举计数。"""
        return self.observability.record_switch_reason(reason)

    def _p95_lag_ms(self) -> float:
        if not self._lag_samples:
            return 0.0
        ordered = sorted(self._lag_samples)
        idx = (len(ordered) - 1) * 0.95
        lo = math.floor(idx)
        hi = math.ceil(idx)
        if lo == hi:
            return round(ordered[lo], 1)
        return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 1)

    def snapshot(self) -> dict:
        return {
            **asdict(self.counts),
            "running": self._timer is not None,
            "lag_ms": round(self._last * 1000, 1),
            "peak_ms": round(self._peak * 1000, 1),
            "p95_lag_ms": self._p95_lag_ms(),
            "lag_samples": len(self._lag_samples),
            "stalls": self._stalls,
            "uptime_sec": round(max(0.0, time.monotonic() - self._started_mono), 1),
            "observability": self.observability.snapshot(),
        }
