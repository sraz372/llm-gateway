"""测试：用 httpx.MockTransport 假造上游，不发真请求、不花 token。

覆盖四件事：
1. 第一家 500、第二家 200 -> 降级成功，记 fallback
2. 同一家 3 次都失败 -> 计数到 3 后熔断，第 4 次请求直接跳过它
3. 401（key 错）不重试，立刻换下一家
4. 全部失败 -> AllProvidersFailed，且错误里带每次尝试
5. 记账：cost 按单价算对
"""
import asyncio
import json

import httpx
import pytest

from gateway.providers import Provider
from gateway.router import AllProvidersFailed, Router
from gateway.store import UsageStore


def make_providers():
    return {
        "a": Provider(name="a", base_url="https://a.test/v1", model="model-a",
                      api_key="k1", price_in=2.0, price_out=8.0, timeout=5),
        "b": Provider(name="b", base_url="https://b.test/v1", model="model-b",
                      api_key="k2", price_in=0.8, price_out=2.0, timeout=5),
    }


def ok_body(text="你好", ptok=10, ctok=5):
    return {"id": "x", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": ptok, "completion_tokens": ctok}}


class FakeUpstream:
    """按 host 决定行为：host 前缀 a.test / b.test。"""

    def __init__(self, plan: dict[str, list[int]], delay: float = 0.0):
        self.plan = {k: list(v) for k, v in plan.items()}
        self.calls: list[str] = []
        self.delay = delay

    def handler(self, request: httpx.Request) -> httpx.Response:
        name = "a" if "a.test" in str(request.url) else "b"
        self.calls.append(name)
        queue = self.plan.get(name) or [200]
        code = queue.pop(0) if len(queue) > 1 else queue[0]
        if code == 200:
            return httpx.Response(200, json=ok_body())
        return httpx.Response(code, json={"error": {"message": f"fake {code}"}})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


async def run(router: Router, body=None):
    return await router.chat(body or {"messages": [{"role": "user", "content": "hi"}]})


@pytest.mark.asyncio
async def test_fallback_when_first_fails():
    up = FakeUpstream({"a": [500], "b": [200]})
    import tempfile, os
    store = UsageStore(os.path.join(tempfile.mkdtemp(), "t.db"))
    router = Router(*make_providers_pair(), store=store, client=up.client(), backoff=0)

    res = await run(router)
    assert res.provider == "b"
    assert res.fallback is True
    assert res.cost > 0
    stats = store.stats()
    assert stats["calls"] >= 1 and stats["fallback_calls"] == 1
    store.close()


def make_providers_pair():
    p = make_providers()
    return p, ["a", "b"]


@pytest.mark.asyncio
async def test_breaker_opens_after_three_failures():
    # a 永远 500 -> 每次请求重试 3 次 -> 1 次请求就把 streak 打到 3
    up = FakeUpstream({"a": [500], "b": [200]})
    import tempfile, os
    store = UsageStore(os.path.join(tempfile.mkdtemp(), "t.db"))
    router = Router(*make_providers_pair(), store=store, client=up.client(),
                    backoff=0, retry=3, breaker_threshold=3, breaker_cooldown=60)

    first = await run(router)
    assert first.provider == "b"
    assert router.health()["a"]["tripped"] is True

    up.calls.clear()
    second = await run(router)
    assert second.provider == "b"
    # 熔断后 a 完全不该被请求
    assert "a" not in up.calls
    store.close()


@pytest.mark.asyncio
async def test_401_not_retried_and_switches_provider():
    up = FakeUpstream({"a": [401], "b": [200]})
    import tempfile, os
    store = UsageStore(os.path.join(tempfile.mkdtemp(), "t.db"))
    router = Router(*make_providers_pair(), store=store, client=up.client(),
                    backoff=0, retry=3)
    res = await run(router)
    assert res.provider == "b"
    # 401 只打一次 a 就切走
    assert up.calls == ["a", "b"]
    store.close()


@pytest.mark.asyncio
async def test_all_fail_raises_with_attempts():
    up = FakeUpstream({"a": [500], "b": [503]})
    import tempfile, os
    store = UsageStore(os.path.join(tempfile.mkdtemp(), "t.db"))
    router = Router(*make_providers_pair(), store=store, client=up.client(),
                    backoff=0, retry=2)
    with pytest.raises(AllProvidersFailed) as ei:
        await run(router)
    assert len(ei.value.attempts) == 4        # 2 家 × 2 次
    assert {a.provider for a in ei.value.attempts} == {"a", "b"}
    store.close()


@pytest.mark.asyncio
async def test_cost_math():
    up = FakeUpstream({"a": [200]})
    p = make_providers()
    router = Router(p, ["a"], client=up.client(), backoff=0)
    res = await run(router)
    # 10 入 * 2 元/百万 + 5 出 * 8 元/百万
    assert abs(res.cost - (10 / 1e6 * 2.0 + 5 / 1e6 * 8.0)) < 1e-12
    await router.aclose()


@pytest.mark.asyncio
async def test_model_field_can_pin_provider():
    up = FakeUpstream({"a": [200], "b": [200]})
    p = make_providers()
    router = Router(p, ["a", "b"], client=up.client(), backoff=0)
    res = await run(router, {"model": "b", "messages": [{"role": "user", "content": "hi"}]})
    assert res.provider == "b" and res.fallback is False
    await router.aclose()
