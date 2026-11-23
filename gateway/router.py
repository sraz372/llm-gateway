"""路由层：重试 → 降级 → 熔断 → 记账。

一次请求的流程（按 FALLBACK_CHAIN 顺序）：

    provider A ──失败(429/5xx/超时)──> 同一个 A 重试（0.5s、1s 退避）
              ──3 次都失败──────────> A 连续失败计数 +1，切 provider B
    provider B ──成功──────────────> 返回，并记 fallback=true

某家连续失败 3 次就熔断 60 秒：这 60 秒里直接跳过它，不再浪费一次超时。
熔断到期后自动放行（半开），成功一次就把计数清零。

设计取舍：
1. **用 httpx 而不是 openai SDK**。SDK 会把「重试、超时、错误映射」都包一层，
   而这三件事恰好是这个项目要展示的东西；httpx 让我能精确控制每次尝试的
   状态码、耗时，也方便测试时换成 MockTransport（不发真请求）。
2. **400/401/403 这类不重试**。参数错、key 错，重试三次只是把同样的错误演三遍，
   直接记失败并切下一家。
3. **流式不跨 provider 重试**。已经吐给客户端的字节收不回来，所以流式只在
   「第一个字节之前」允许降级。
"""
import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional

import httpx

from .config import (BACKOFF_BASE, BREAKER_COOLDOWN, BREAKER_THRESHOLD,
                     RETRY_PER_PROVIDER, UPSTREAM_TIMEOUT)
from .providers import Provider
from .store import UsageStore

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


@dataclass
class Attempt:
    provider: str
    ok: bool
    status: Optional[int] = None
    error: str = ""
    latency_ms: int = 0

    def as_dict(self) -> dict:
        return {"provider": self.provider, "ok": self.ok, "status": self.status,
                "error": self.error, "latency_ms": self.latency_ms}


@dataclass
class ChatResult:
    data: dict
    provider: str
    model: str
    fallback: bool
    latency_ms: int
    ptok: int = 0
    ctok: int = 0
    cost: float = 0.0
    attempts: list[Attempt] = field(default_factory=list)


class AllProvidersFailed(RuntimeError):
    def __init__(self, attempts: list[Attempt]):
        self.attempts = attempts
        detail = " | ".join(
            f"{a.provider}: {a.error or ('HTTP ' + str(a.status))}" for a in attempts)
        super().__init__("所有上游都失败 -> " + (detail or "无可用 provider"))


def estimate_tokens(text: str) -> int:
    """上游没返回 usage 时的兜底估算（中文约 1.5 字/token，英文约 4 字符/token）。

    只用于流式且上游不支持 stream_options.include_usage 的场景，
    记账精度会差 ±20%，README 里标了这一点。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk / 1.5 + other / 4))


class Router:
    def __init__(self, providers: dict[str, Provider], chain: list[str],
                 store: Optional[UsageStore] = None,
                 client: Optional[httpx.AsyncClient] = None,
                 retry: int = RETRY_PER_PROVIDER,
                 breaker_threshold: int = BREAKER_THRESHOLD,
                 breaker_cooldown: float = BREAKER_COOLDOWN,
                 backoff: float = BACKOFF_BASE,
                 timeout: float = UPSTREAM_TIMEOUT,
                 sleep=asyncio.sleep):
        self.providers = providers
        self.chain = [n for n in chain if n in providers]
        self.store = store
        self.retry = max(1, retry)
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown = breaker_cooldown
        self.backoff = backoff
        self.sleep = sleep
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._own_client = client is None
        self._breaker: dict[str, dict] = {n: {"count": 0, "open_until": 0.0} for n in self.chain}

    # ---------- 熔断状态 ----------

    def _tripped(self, name: str) -> bool:
        return self._breaker[name]["open_until"] > time.time()

    def _mark(self, name: str, ok: bool) -> None:
        st = self._breaker[name]
        if ok:
            st["count"] = 0
            st["open_until"] = 0.0
            return
        st["count"] += 1
        if st["count"] >= self.breaker_threshold:
            st["open_until"] = time.time() + self.breaker_cooldown
            st["count"] = 0

    def health(self) -> dict:
        now = time.time()
        out = {}
        for name in self.chain:
            st = self._breaker[name]
            out[name] = {
                "tripped": st["open_until"] > now,
                "open_for_s": max(0, round(st["open_until"] - now, 1)),
                "fail_streak": st["count"],
                "model": self.providers[name].model,
                "price": [self.providers[name].price_in, self.providers[name].price_out],
            }
        return out

    # ---------- 主流程 ----------

    def _payload(self, provider: Provider, body: dict) -> dict:
        payload = dict(body)
        payload.pop("model", None)
        payload["model"] = provider.model
        return payload

    def _order(self, body: dict) -> list[str]:
        """请求里的 model 字段：给了 provider 名就把它提到最前面，否则按默认链。"""
        want = (body.get("model") or "").strip().lower()
        if want in ("", "auto", "gateway", "default"):
            return list(self.chain)
        if want in self.providers:
            return [want] + [n for n in self.chain if n != want]
        return list(self.chain)

    async def chat(self, body: dict, client_key: str = "anonymous") -> ChatResult:
        attempts: list[Attempt] = []
        started = time.perf_counter()
        first_provider = self._order(body)[0]

        for name in self._order(body):
            if self._tripped(name):
                attempts.append(Attempt(name, False, error="熔断中（跳过）"))
                continue
            provider = self.providers[name]
            for i in range(self.retry):
                t0 = time.perf_counter()
                try:
                    resp = await self._client.post(
                        provider.chat_url,
                        headers={"Authorization": f"Bearer {provider.api_key}"},
                        json=self._payload(provider, body),
                        timeout=provider.timeout,
                    )
                except httpx.TimeoutException:
                    self._mark(name, False)
                    attempts.append(Attempt(name, False, error="上游超时",
                                            latency_ms=int((time.perf_counter() - t0) * 1000)))
                    await self._wait(i)
                    continue
                except httpx.HTTPError as exc:
                    self._mark(name, False)
                    attempts.append(Attempt(name, False, error=f"连接失败: {type(exc).__name__}",
                                            latency_ms=int((time.perf_counter() - t0) * 1000)))
                    await self._wait(i)
                    continue

                ms = int((time.perf_counter() - t0) * 1000)
                if resp.status_code == 200:
                    data = resp.json()
                    usage = data.get("usage") or {}
                    ptok = int(usage.get("prompt_tokens") or 0)
                    ctok = int(usage.get("completion_tokens") or 0)
                    cost = provider.cost(ptok, ctok)
                    self._mark(name, True)
                    attempts.append(Attempt(name, True, 200, "", ms))
                    total_ms = int((time.perf_counter() - started) * 1000)
                    fallback = name != first_provider
                    if self.store:
                        self.store.record(provider=name, model=provider.model, ok=True,
                                          status=200, ptok=ptok, ctok=ctok, cost=cost,
                                          latency_ms=total_ms, fallback=fallback,
                                          client=client_key)
                    return ChatResult(data=data, provider=name, model=provider.model,
                                      fallback=fallback, latency_ms=total_ms,
                                      ptok=ptok, ctok=ctok, cost=cost, attempts=attempts)

                # 非 200：可重试的状态码先重试，其余直接判这家失败
                self._mark(name, False)
                snippet = resp.text[:200].replace("\n", " ")
                attempts.append(Attempt(name, False, resp.status_code,
                                        snippet, ms))
                if self.store:
                    self.store.record(provider=name, model=provider.model, ok=False,
                                      status=resp.status_code, error=snippet,
                                      latency_ms=ms, client=client_key)
                if resp.status_code in RETRYABLE_STATUS:
                    await self._wait(i)
                    continue
                break                       # 400/401 之类，重试没意义，换下一家

        if self.store:
            self.store.record(provider="none", model="", ok=False, status=502,
                              error="all failed", latency_ms=int((time.perf_counter() - started) * 1000),
                              client=client_key)
        raise AllProvidersFailed(attempts)

    async def chat_stream(self, body: dict, client_key: str = "anonymous") -> AsyncIterator[bytes]:
        """流式转发：原样把上游 SSE 转发给客户端，结束后补一笔账。

        只在「还没吐第一个字节」时允许降级；一旦开始转发就不能再切 provider。
        """
        payload = dict(body)
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})

        last_error: Optional[Exception] = None
        for name in self._order(body):
            if self._tripped(name):
                continue
            provider = self.providers[name]
            url = provider.chat_url
            headers = {"Authorization": f"Bearer {provider.api_key}"}
            started = time.perf_counter()
            ptok = ctok = 0
            got_any = False
            try:
                async with self._client.stream("POST", url, headers=headers,
                                               json=self._payload(provider, payload),
                                               timeout=provider.timeout) as resp:
                    if resp.status_code != 200:
                        text = (await resp.aread()).decode("utf-8", "ignore")[:200]
                        self._mark(name, False)
                        if self.store:
                            self.store.record(provider=name, model=provider.model, ok=False,
                                              status=resp.status_code, error=text,
                                              client=client_key)
                        last_error = RuntimeError(f"{name} HTTP {resp.status_code}: {text}")
                        continue
                    self._mark(name, True)
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        got_any = True
                        # 从最后一个带 usage 的 chunk 里取真实 token 数
                        if line.startswith("data: ") and '"usage"' in line:
                            try:
                                obj = json.loads(line[6:])
                                u = obj.get("usage") or {}
                                ptok = int(u.get("prompt_tokens") or ptok)
                                ctok = int(u.get("completion_tokens") or ctok)
                            except json.JSONDecodeError:
                                pass
                        yield (line + "\n\n").encode()
            except httpx.HTTPError as exc:
                self._mark(name, False)
                last_error = exc
                if got_any:
                    raise                    # 已经转发过内容，不能再换 provider
                continue
            finally:
                if got_any and self.store:
                    self.store.record(
                        provider=name, model=provider.model, ok=True, status=200,
                        ptok=ptok, ctok=ctok, cost=provider.cost(ptok, ctok),
                        latency_ms=int((time.perf_counter() - started) * 1000),
                        fallback=name != self._order(body)[0], client=client_key)
            return

        raise last_error or RuntimeError("没有可用 provider")

    async def _wait(self, attempt: int) -> None:
        await self.sleep(self.backoff * (2 ** attempt))

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()
