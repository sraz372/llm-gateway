"""Redis 滑动窗口限流：ZSET 存时间戳 + Lua 保证原子。

为什么从进程内令牌桶换到 Redis：
- 令牌桶的计数在进程内存里。uvicorn 开多 worker、或容器起多副本时，每个进程各算一份配额，
  实际额度 = 副本数 × 配置值，限流等于没限；进程重启后计数清零，被限的客户端立刻满血复活。
- Redis 是进程外共享状态，多副本共用一个窗口，重启不丢。

为什么用 ZSET 而不是「INCR + EXPIRE」：
- INCR 是固定窗口，窗口边界前后各打一批，1 秒内能过 2×limit 条（临界突刺）；
- ZSET 每次请求写一个时间戳，取 [now-window, now] 计数，窗口随请求滑动，没有边界问题。
  代价是每个 key 最多存 limit 个成员，30 条量级内存可忽略。

原子性：「清过期 → 计数 → 写入 → 续期」必须一次完成，否则并发下几个请求同时读到
used < limit 就一起放过去了。Lua 在 Redis 里单线程跑完，只花 1 个 RTT。
"""
import logging
import time
import uuid
from typing import Optional

import redis
from redis.exceptions import RedisError

from .ratelimit import RateLimiter, Verdict

log = logging.getLogger("gateway.ratelimit")

# KEYS[1]=key  ARGV[1]=now(ms)  ARGV[2]=window(ms)  ARGV[3]=limit  ARGV[4]=member
# 返回 {allowed, remaining, retry_after_s}
_LUA = r"""
local key    = KEYS[1]
local now    = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit  = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local used = redis.call('ZCARD', key)

if used < limit then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, window)
  return {1, limit - used - 1, 0}
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry = 0
if oldest[2] then
  retry = math.ceil((tonumber(oldest[2]) + window - now) / 1000)
end
return {0, 0, retry}
"""


class RedisSlidingWindowLimiter:
    """和 RateLimiter 同一套接口（check/allow），Redis 挂了自动退回内存令牌桶。"""

    def __init__(self, url: str, per_minute: int, window_s: float = 60.0,
                 prefix: str = "gw:rl:", timeout: float = 0.5,
                 failopen_cooldown: float = 30.0):
        self.per_minute = per_minute
        self.window_ms = int(window_s * 1000)
        self.prefix = prefix
        self.failopen_cooldown = failopen_cooldown
        self._broken_until = 0.0
        self._fallback = RateLimiter(per_minute)
        self._script = None
        self._redis: Optional[redis.Redis] = None
        self.url = url
        try:
            self._redis = redis.Redis.from_url(
                url, decode_responses=True, protocol=2,   # Windows 版 Redis 3.x 不支持 RESP3
                socket_connect_timeout=timeout, socket_timeout=timeout,
                retry_on_timeout=False,
            )
            self._redis.ping()
            self._script = self._redis.register_script(_LUA)
            self.backend = "redis"
        except (RedisError, OSError) as exc:      # 连不上就直降级，不阻塞启动
            log.warning("Redis 不可用（%s），限流退回进程内令牌桶：%s", url, exc)
            self.backend = "memory"
            self._broken_until = float("inf")

    # ---- 对外接口 -------------------------------------------------------
    def check(self, key: str = "anonymous") -> Verdict:
        if self.per_minute <= 0:
            return Verdict(True, -1, 0)
        if self.backend == "redis" and time.monotonic() >= self._broken_until:
            verdict = self._check_redis(key)
            if verdict is not None:
                return verdict
        return self._fallback.check(key)

    def allow(self, key: str = "anonymous") -> bool:
        return self.check(key).allowed

    def close(self) -> None:
        if self._redis is not None:
            try:
                self._redis.close()
            except Exception:                      # noqa: BLE001 - 关连接失败不影响退出
                pass

    # ---- 内部 -----------------------------------------------------------
    def _check_redis(self, key: str) -> Optional[Verdict]:
        now_ms = int(time.time() * 1000)
        member = "%d-%s" % (now_ms, uuid.uuid4().hex[:8])   # 同毫秒并发不覆盖
        try:
            allowed, remaining, retry = self._script(
                keys=[self.prefix + key],
                args=[now_ms, self.window_ms, self.per_minute, member],
            )
            return Verdict(bool(allowed), int(remaining), int(retry))
        except (RedisError, OSError) as exc:
            # 熔断 30s：不让每个请求都为了一次 Redis 超时多等 0.5s
            self._broken_until = time.monotonic() + self.failopen_cooldown
            self.backend = "memory"
            log.warning("Redis 限流失败，%ss 内改走内存桶：%s", int(self.failopen_cooldown), exc)
            return None


__all__ = ["RedisSlidingWindowLimiter"]
