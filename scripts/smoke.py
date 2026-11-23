"""本地冒烟：走真实上游打一发，确认 key、模型名、记账都对。

用法：
    python scripts/smoke.py "用一句话解释什么是 RAG"
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateway.providers import load_providers          # noqa: E402
from gateway.router import AllProvidersFailed, Router  # noqa: E402
from gateway.store import UsageStore                 # noqa: E402


async def main(question: str):
    providers, chain = load_providers()
    print("可用 provider：", chain or "（无，请先在 .env 里填 key）")
    if not chain:
        return 1
    store = UsageStore()
    router = Router(providers, chain, store=store)
    try:
        res = await router.chat({"messages": [{"role": "user", "content": question}]})
        text = res.data["choices"][0]["message"]["content"]
        print(f"\n[{res.provider} / {res.model}] 耗时 {res.latency_ms} ms"
              f"  入{res.ptok} 出{res.ctok} token  ¥{res.cost:.6f}"
              f"{'  （降级）' if res.fallback else ''}")
        print("-" * 60)
        print(text.strip()[:300])
        print("-" * 60)
        for a in res.attempts:
            print(f"  尝试 {a.provider}: ok={a.ok} status={a.status} {a.latency_ms}ms {a.error}")
        print("\n今日统计：", store.stats())
        return 0
    except AllProvidersFailed as exc:
        print("全部失败：", exc)
        for a in exc.attempts:
            print(f"  {a.provider}: status={a.status} {a.error}")
        return 2
    finally:
        await router.aclose()
        store.close()


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "用一句话解释什么是 RAG"
    raise SystemExit(asyncio.run(main(q)))
