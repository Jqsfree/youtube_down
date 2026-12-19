"""批量下载自适应间隔与平台级限流闸门 —— 纯逻辑，不依赖 PySide6 / yt-dlp。"""

from __future__ import annotations

import random
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable


def interruptible_wait(
    seconds: float,
    *,
    stop=None,
    pause_event: threading.Event | None = None,
    chunk: float = 0.2,
) -> bool:
    """可中断休眠：取消（stop()）立即返回 False；暂停期间挂起但不计时。

    Returns:
        True 表示完整等待结束；False 表示被取消中断。
    """
    remaining = max(0.0, seconds)
    while True:
        if stop is not None and stop():
            return False
        if pause_event is not None and not pause_event.is_set():
            # 暂停不消耗退避时间
            pause_event.wait(chunk)
            continue
        if remaining <= 0:
            return True
        step = min(chunk, remaining)
        time.sleep(step)
        remaining -= step


class AdaptivePacer:
    """自适应批量间隔：连续成功略提速，bot/429 退避。"""

    def __init__(
        self,
        sleep_min: float,
        sleep_max: float,
        *,
        ok_streak_to_speedup: int = 15,
        speedup_step: float = 0.5,
        min_floor: float = 1.5,
        max_ceiling: float = 30.0,
        bot_pause_sec: float = 120.0,
    ) -> None:
        self.sleep_min = sleep_min
        self.sleep_max = sleep_max
        self.ok_streak = 0
        self.ok_streak_to_speedup = ok_streak_to_speedup
        self.speedup_step = speedup_step
        self.min_floor = min_floor
        self.max_ceiling = max_ceiling
        self.bot_pause_sec = bot_pause_sec

    def wait(self, *, stop=None, pause_event: threading.Event | None = None) -> None:
        if self.sleep_max <= 0:
            return
        lo = max(0.0, self.sleep_min)
        hi = max(lo, self.sleep_max)
        interruptible_wait(random.uniform(lo, hi), stop=stop, pause_event=pause_event)

    def delay_since(
        self,
        last_ts: float | None,
        *,
        stop=None,
        pause_event: threading.Event | None = None,
    ) -> float:
        """距上次任务结束至少间隔 uniform(min, max) 秒；暂停不计时。

        返回本次实际等待秒数（0 表示无需等待）。
        """
        if last_ts is None or self.sleep_max <= 0:
            return 0.0
        lo = max(0.0, self.sleep_min)
        hi = max(lo, self.sleep_max)
        remaining = random.uniform(lo, hi) - (time.monotonic() - last_ts)
        if remaining > 0:
            interruptible_wait(remaining, stop=stop, pause_event=pause_event)
        return max(0.0, remaining)

    def on_success(self) -> None:
        self.ok_streak += 1
        if self.sleep_max > 0 and self.ok_streak >= self.ok_streak_to_speedup:
            self.sleep_min = max(self.min_floor, self.sleep_min - self.speedup_step)
            self.sleep_max = max(self.sleep_min, self.sleep_max - self.speedup_step)
            self.ok_streak = 0

    def on_skip(self) -> None:
        self.ok_streak += 1

    def slow_down(self) -> None:
        self.ok_streak = 0
        self.sleep_min = min(self.max_ceiling, max(self.min_floor, self.sleep_min * 2))
        self.sleep_max = min(self.max_ceiling, max(self.sleep_min, self.sleep_max * 2))

    def on_bot_or_rate_limit(
        self, *, stop=None, pause_event: threading.Event | None = None,
    ) -> None:
        self.slow_down()
        print(
            f"触发限流/bot，退避 {self.bot_pause_sec:.0f}s，"
            f"间隔调整为 {self.sleep_min:.1f}-{self.sleep_max:.1f}s",
            flush=True,
        )
        interruptible_wait(self.bot_pause_sec, stop=stop, pause_event=pause_event)


@dataclass(frozen=True)
class DownloadProfile:
    initial: int
    maximum: int
    fragments: int
    interval: tuple[float, float]


PROFILES = {
    "stable": DownloadProfile(1, 2, 3, (3, 6)),
    "balanced": DownloadProfile(2, 3, 4, (2, 4)),
    "fast": DownloadProfile(3, 4, 6, (1, 3)),
}


class PlatformGate:
    """按平台的准入闸门：429/bot 后暂停同平台新任务，健康后逐步恢复。

    Qt-free、线程安全、使用单调时钟。不自动换代理/身份/Cookie。
    """

    def __init__(
        self,
        *,
        base_cooldown: float = 60.0,
        max_cooldown: float = 600.0,
        recover_streak: int = 3,
        profile: DownloadProfile | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._until: dict[str, float] = defaultdict(float)
        self.profile = profile
        self._penalty: dict[str, float] = {}
        self._limit: dict[str, int] = {}
        self._active: dict[str, int] = defaultdict(int)
        self._next: dict[str, float] = defaultdict(float)
        self._generation: dict[str, int] = defaultdict(int)
        self.rate_events = 0
        self.retry_count = 0
        self._healthy: dict[str, int] = defaultdict(int)
        self.base_cooldown = base_cooldown
        self.max_cooldown = max_cooldown
        self.recover_streak = recover_streak

    def cooldown_remaining(self, platform: str) -> float:
        with self._lock:
            return max(0.0, self._until[platform] - self._clock())

    def record_retry(self) -> None:
        with self._lock:
            self.retry_count += 1

    def hit(self, platform: str, retry_after: float | None = None, *, bot: bool = False) -> None:
        """记录一次限流：冷却时长取 Retry-After 或指数退避，同平台并发上限降为 1。"""
        with self._lock:
            if not bot:
                self.rate_events += 1
            now = self._clock()
            if self._until[platform] <= now:
                self._penalty[platform] = min(
                    self.max_cooldown, self._penalty.get(platform, self.base_cooldown / 2) * 2,
                )
            delay = self._penalty[platform]
            if retry_after is not None and retry_after > 0:
                delay = retry_after
            else:
                delay = min(self.max_cooldown, delay * random.uniform(1, 1.2))
            self._until[platform] = max(self._until[platform], now + delay)
            self._healthy[platform] = 0
            self._limit[platform] = 1
            self._generation[platform] += 1

    def on_success(self, platform: str, generation: int | None = None) -> None:
        with self._lock:
            if self._until[platform] > self._clock():
                return
            if generation is not None and generation != self._generation[platform]:
                return
            self._healthy[platform] += 1
            if self._healthy[platform] >= self.recover_streak:
                self._healthy[platform] = 0
                self._penalty.pop(platform, None)
                initial = self.profile.initial if self.profile else 1
                if self.profile or platform in self._limit:
                    self._limit[platform] = self._limit.get(platform, initial) + 1

    def _ceiling(self, platform: str, default: int) -> int:
        initial = self.profile.initial if self.profile else default
        return min(default, self._limit.get(platform, initial))

    def worker_ceiling(self, platform: str, default: int) -> int:
        with self._lock:
            return self._ceiling(platform, default)

    def acquire(self, platform: str, *, stop=None, pause_event=None) -> int | None:
        """Atomically reserve a start slot, including retries already inside workers."""
        while interruptible_wait(0, stop=stop, pause_event=pause_event):
            with self._lock:
                now = self._clock()
                delay = max(self._until[platform], self._next[platform]) - now
                maximum = self.profile.maximum if self.profile else 2**31
                if delay <= 0 and self._active[platform] < self._ceiling(platform, maximum):
                    self._active[platform] += 1
                    if self.profile:
                        self._next[platform] = now + random.uniform(*self.profile.interval)
                    return self._generation[platform]
            if not interruptible_wait(min(delay, 0.2) if delay > 0 else 0.1,
                                      stop=stop, pause_event=pause_event):
                break
        return None

    def release(self, platform: str) -> None:
        with self._lock:
            self._active[platform] -= 1

    def admit(
        self,
        platform: str,
        *,
        stop=None,
        pause_event: threading.Event | None = None,
        chunk: float = 0.5,
    ) -> bool:
        """阻塞直到平台解除冷却；被取消返回 False。不持锁等待。"""
        while True:
            if stop is not None and stop():
                return False
            remaining = self.cooldown_remaining(platform)
            if remaining <= 0:
                return True
            if not interruptible_wait(min(remaining, chunk), stop=stop, pause_event=pause_event):
                return False
