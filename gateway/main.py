"""FastAPI 入口：OpenAI 兼容接口 + 运行面板。

对外只暴露三个业务接口：
    POST /v1/chat/completions   兼容 OpenAI，客户端把 base_url 指过来就能用
    GET  /health              各家上游状态（熔断中会标出来）
    GET  /stats?day=YYYY-MM-DD 用量与花费
外加一个 GET / 运行面板。
"""
import json
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import config
from .dashboard import TEMPLATE
from .providers import load_providers
from .ratelimit import RateLimiter
from .redis_limit import RedisSlidingWindowLimiter
from .router import AllProvidersFailed, Router
from .store import UsageStore


def _create_limiter():
    """有 REDIS_URL 走 Redis 滑动窗口（多副本共享），否则进程内令牌桶。"""
    if config.REDIS_URL:
        limiter = RedisSlidingWindowLimiter(
            config.REDIS_URL, config.RATE_LIMIT_PER_MIN,
            window_s=config.RATE_LIMIT_WINDOW_S,
        )
    else:
        limiter = RateLimiter(config.RATE_LIMIT_PER_MIN)
    return limiter


def _create_state(app: FastAPI) -> None:
    providers, chain = load_providers()
    app.state.providers = providers
    app.state.chain = chain
    app.state.store = UsageStore(config.DB_PATH)
    app.state.router = Router(providers, chain, store=app.state.store)
    app.state.limiter = _create_limiter()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _create_state(app)
    if not app.state.chain:
        print("⚠️  没有任何可用 provider：请在 .env 里填 DEEPSEEK_API_KEY 等，"
              "或用 GATEWAY_PROVIDERS_FILE 指定 providers.json")
    else:
        print(f"✅ 可用 provider：{app.state.chain}")
    lim = app.state.limiter
    print(f"🚦 限流后端：{lim.backend}（{config.RATE_LIMIT_PER_MIN} 次/"
          f"{int(config.RATE_LIMIT_WINDOW_S)}s per key）")
    yield
    await app.state.router.aclose()
    app.state.store.close()
    if hasattr(app.state.limiter, "close"):
        app.state.limiter.close()


app = FastAPI(title="LLM Gateway", version="1.0.0", lifespan=lifespan,
              description="多模型统一网关：重试 + 降级 + 熔断 + 限流 + 记账")


async def require_key(x_api_key: Optional[str] = Header(default=None),
                      authorization: Optional[str] = Header(default=None)) -> str:
    """校验客户端 key：支持 X-API-Key 或 Authorization: Bearer xxx。"""
    if not config.CLIENT_KEYS:
        return x_api_key or "anonymous"
    token = x_api_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if token not in config.CLIENT_KEYS:
        raise HTTPException(status_code=401, detail="无效的 API Key")
    return token


async def enforce_limit(request: Request, client_key: str = Depends(require_key)) -> str:
    limiter = request.app.state.limiter
    verdict = limiter.check(client_key)
    if not verdict.allowed:
        raise HTTPException(
            status_code=429,
            detail=f"限流：每个 key 每 {int(config.RATE_LIMIT_WINDOW_S)} 秒 "
                   f"{config.RATE_LIMIT_PER_MIN} 次（后端 {limiter.backend}）",
            headers={
                "Retry-After": str(verdict.retry_after or 1),
                "X-RateLimit-Limit": str(config.RATE_LIMIT_PER_MIN),
                "X-RateLimit-Remaining": "0",
            },
        )
    return client_key


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, client_key: str = Depends(enforce_limit)):
    body = await request.json()
    messages = body.get("messages")
    if not messages:
        raise HTTPException(status_code=422, detail="messages 不能为空")

    router: Router = request.app.state.router
    if body.get("stream"):
        async def gen():
            try:
                async for chunk in router.chat_stream(body, client_key=client_key):
                    yield chunk
            except AllProvidersFailed as exc:
                yield (json.dumps({"error": {"type": "upstream_failed", "attempts":
                                             [a.as_dict() for a in exc.attempts]}},
                                  ensure_ascii=False) + "\n\n").encode()
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Gateway": "llm-gateway"})

    try:
        result = await router.chat(body, client_key=client_key)
    except AllProvidersFailed as exc:
        return JSONResponse(status_code=502, content={
            "error": {"type": "upstream_failed", "message": str(exc),
                      "attempts": [a.as_dict() for a in exc.attempts]}})

    payload = dict(result.data)
    payload["model"] = result.model
    payload["gateway"] = {
        "provider": result.provider,
        "fallback": result.fallback,
        "latency_ms": result.latency_ms,
        "cost_cny": round(result.cost, 8),
        "attempts": [a.as_dict() for a in result.attempts],
    }
    return JSONResponse(content=payload, headers={
        "X-Gateway-Provider": result.provider,
        "X-Gateway-Fallback": str(result.fallback).lower(),
    })


@app.get("/v1/models")
async def models(request: Request):
    providers = request.app.state.providers
    return {"object": "list", "data": [
        {"id": name, "object": "model", "owned_by": p.base_url,
         "gateway_model": p.model, "price_in": p.price_in, "price_out": p.price_out}
        for name, p in providers.items()]}


@app.get("/health")
async def health(request: Request):
    router: Router = request.app.state.router
    up = router.health()
    return {
        "status": "ok" if up else "no_provider",
        "providers": up,
        "chain": router.chain,
        "rate_limit_per_min": config.RATE_LIMIT_PER_MIN,
        "rate_limit_backend": request.app.state.limiter.backend,
    }


@app.get("/stats")
async def stats(request: Request, day: Optional[str] = None):
    return request.app.state.store.stats(day)


PILL_UP = '<span class="pill up">可用</span>'
PILL_DOWN = '<span class="pill down">熔断中'
PILL_OK = '<span class="pill up">成功</span>'
PILL_FAIL = '<span class="pill down">失败</span>'
PILL_FB = ' <span class="pill fb">降级</span>'


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    router: Router = request.app.state.router
    store: UsageStore = request.app.state.store
    s = store.stats()
    up = router.health()

    rows = []
    for name, info in up.items():
        if info["tripped"]:
            state = PILL_DOWN + str(info["open_for_s"]) + "s</span>"
        else:
            state = PILL_UP
        rows.append(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td><td>%s / %s</td></tr>"
            % (name, info["model"], state, info["fail_streak"],
               info["price"][0], info["price"][1])
        )
    health_rows = "".join(rows) or "<tr><td colspan=5>没有可用 provider</td></tr>"

    rows = []
    for name, p in s["providers"].items():
        rows.append(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td>¥%.4f</td></tr>"
            % (name, p["calls"], p["ok"], p["errors"], p["ptok"], p["ctok"], p["cost"])
        )
    prov_rows = "".join(rows) or "<tr><td colspan=7>今天还没有调用</td></tr>"

    rows = []
    for r in store.recent(20):
        state = PILL_OK if r["ok"] else PILL_FAIL
        if r["fallback"]:
            state += PILL_FB
        rows.append(
            "<tr><td>%s</td><td><code>%s</code></td><td>%s</td>"
            "<td>%s / %s</td><td>%s ms</td><td>%s</td></tr>"
            % (r["time"], r["provider"], state, r["ptok"], r["ctok"],
               r["latency_ms"], r["error"] or "")
        )
    recent_rows = "".join(rows) or "<tr><td colspan=6>暂无记录</td></tr>"

    html = TEMPLATE.format(
        calls=s["calls"], success_rate=round(s["success_rate"] * 100, 1),
        fallback=s["fallback_calls"], cost=f"{s['cost_cny']:.4f}",
        avg=s["latency_avg_ms"], p95=s["latency_p95_ms"],
        ptok=s["ptok"], ctok=s["ctok"],
        health_rows=health_rows, provider_rows=prov_rows, recent_rows=recent_rows,
    )
    return HTMLResponse(html)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("gateway.main:app", host="0.0.0.0",
                port=int(os.environ.get("PORT", "8100")), reload=False)
