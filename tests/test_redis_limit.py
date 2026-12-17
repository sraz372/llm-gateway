"""Redis 限流测试：命中、滑动窗口过期、并发原子性、Redis 挂了降级。

跑法（先确认本机 Redis 在 6379 上）：
    .venv\\Scripts\\python.exe -m pytest tests/test_redis_limit.py -v
Redis 没起时前三个用例自动 skip，降级用例照样跑。
"""
import threading
import time
import uuid

import pytest

from gateway.ratelimit import RateLimiter
from gateway.redis_limit import RedisSlidingWindowLimiter

URL = "redis://127.0.0.1:6379/0"


def _redis_ok() -> bool:
    try:
        import redis
        redis.Redis.from_url(URL, socket_connect_timeout=0.5).ping()
        return True
    except Exception:                                   # noqa: BLE001
        return False


needs_redis = pytest.mark.skipif(not _redis_ok(), reason="本机 6379 上没有 Redis")


def _key() -> str:
    return "test:" + uuid.uuid4().hex[:10]


@needs_redis
def test_limit_then_reject():
    lim = RedisSlidingWindowLimiter(URL, per_minute=3, window_s=60)
    assert lim.backend == "redis"
    k = _key()
    verdicts = [lim.check(k) for _ in range(4)]

    assert [v.allowed for v in verdicts] == [True, True, True, False]
    assert [v.remaining for v in verdicts[:3]] == [2, 1, 0]
    assert verdicts[3].retry_after >= 1
    assert lim.allow(k) is False


@needs_redis
def test_window_slides():
    lim = RedisSlidingWindowLimiter(URL, per_minute=1, window_s=1)
    k = _key()
    assert lim.allow(k) is True
    assert lim.allow(k) is False
    time.sleep(1.15)
    assert lim.allow(k) is True, "窗口滑过去后应该重新放行"


@needs_redis
def test_concurrent_no_overrun():
    """20 个线程抢 5 个配额，必须只过 5 个（Lua 原子性）。"""
    lim = RedisSlidingWindowLimiter(URL, per_minute=5, window_s=60)
    k = _key()
    results, lock = [], threading.Lock()

    def worker():
        ok = lim.allow(k)
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 5, results
    assert results.count(False) == 15


def test_fallback_when_redis_down():
    """端口上没 Redis：启动即降级到内存桶，接口照常可用。"""
    lim = RedisSlidingWindowLimiter("redis://127.0.0.1:6399/0", per_minute=2,
                                    window_s=60, timeout=0.2)
    assert lim.backend == "memory"
    assert lim.allow(_key()) is True
    k = _key()
    assert [lim.allow(k) for _ in range(2)] == [True, True]
    assert lim.allow(k) is False


def test_zero_means_unlimited():
    lim = RateLimiter(0)
    assert lim.check("any").allowed is True
    assert lim.check("any").remaining == -1
