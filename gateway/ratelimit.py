"""令牌桶限流（按客户端 key）。

为什么不用第三方库：需求只有「每 key 每分钟 N 次」，十个请求一个信号量就够，
引一个 slowapi 反而多一层中间件和一套限流语义要理解。

语义：桶容量 = 每分钟配额，匀速补充（每 60/limit 秒补 1 个）。这样既允许突发
（桶满时一次打满），又限制长跑速率。
"""
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Verdict:
    """一次限流判定的结果，Redis 版和内存版共用同一套返回结构。"""

    allowed: bool
    remaining: int      # 剩余配额，-1 表示不限流
    retry_after: int    # 被拒时建议重试的秒数


class TokenBucket:
    def __init__(self, per_minute: int):
        self.capacity = float(per_minute)
        self.rate = per_minute / 60.0        # 每秒补充
        self._tokens = float(per_minute)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def take(self, n: int = 1) -> bool:
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
            self._last = now
            if self._tokens >= n:
                self._tokens -= n
                return True
            return False

    @property
    def tokens(self) -> float:
        return round(self._tokens, 2)


class RateLimiter:
    """按 key 维护一个桶；key 为空时用 'anonymous'。"""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._buckets: dict[str, TokenBucket] = {}
        self._lock = threading.Lock()
        self.backend = "memory"

    def _bucket(self, key: str) -> TokenBucket:
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = self._buckets[key] = TokenBucket(self.per_minute)
            return bucket

    def check(self, key: str = "anonymous") -> Verdict:
        if self.per_minute <= 0:
            return Verdict(True, -1, 0)
        bucket = self._bucket(key)
        ok = bucket.take()
        if ok:
            return Verdict(True, max(0, int(bucket.tokens)), 0)
        # 桶里差 1 个令牌，按补速推算要等几秒
        wait = max(1, int(round((1 - bucket.tokens) / bucket.rate)))
        return Verdict(False, 0, wait)

    def allow(self, key: str = "anonymous") -> bool:
        return self.check(key).allowed
