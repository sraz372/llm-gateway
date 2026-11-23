"""上游 provider 配置。

三家（DeepSeek / 通义千问 / Kimi）都是 OpenAI 兼容端点，差异只有三处：
base_url、model 名、单价。所以适配层不需要为每家写代码，一张表就够了。

单价单位是「元 / 百万 token」，数字是 2026 年官网价，**换模型时记得同步改**，
不然 /stats 里的花费是假的。
"""
import json
import os
from dataclasses import dataclass, field
from typing import Optional

from .config import PROVIDERS_FILE

# 内置预设：name -> 配置
PRESETS: dict[str, dict] = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "price_in": 2.0, "price_out": 8.0,
        "key_env": "DEEPSEEK_API_KEY",
    },
    "qwen": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "price_in": 0.8, "price_out": 2.0,
        "key_env": "DASHSCOPE_API_KEY",
    },
    "kimi": {
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "price_in": 12.0, "price_out": 12.0,
        "key_env": "MOONSHOT_API_KEY",
    },
}
DEFAULT_CHAIN = ["deepseek", "qwen", "kimi"]


@dataclass
class Provider:
    name: str
    base_url: str
    model: str
    api_key: str
    price_in: float = 0.0
    price_out: float = 0.0
    timeout: float = 30.0
    extra: dict = field(default_factory=dict)

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def cost(self, ptok: int, ctok: int) -> float:
        return ptok / 1e6 * self.price_in + ctok / 1e6 * self.price_out


def _from_preset(name: str, cfg: dict) -> Optional[Provider]:
    key = os.environ.get(cfg.get("key_env", ""), "").strip()
    if not key:
        return None                      # 没配 key 的 provider 直接不算可用
    return Provider(
        name=name,
        base_url=cfg["base_url"],
        model=cfg.get("model", ""),
        api_key=key,
        price_in=float(cfg.get("price_in", 0)),
        price_out=float(cfg.get("price_out", 0)),
        timeout=float(cfg.get("timeout", 30)),
    )


def load_providers() -> tuple[dict[str, Provider], list[str]]:
    """返回 (可用 provider 表, fallback 顺序)。

    优先级：providers.json（若存在）> 内置预设。
    providers.json 结构：
        {"chain": ["bad", "deepseek"],
         "providers": {"bad": {"base_url": "...", "model": "...", "api_key": "...",
                               "price_in": 0, "price_out": 0}}}
    api_key 也可以写成 "api_key_env": "SOME_ENV"，避免明文落到文件里。
    """
    if PROVIDERS_FILE and os.path.exists(PROVIDERS_FILE):
        with open(PROVIDERS_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        table: dict[str, Provider] = {}
        for name, cfg in (raw.get("providers") or {}).items():
            key = cfg.get("api_key") or os.environ.get(cfg.get("api_key_env", ""), "")
            if not key:
                continue
            table[name] = Provider(
                name=name,
                base_url=cfg["base_url"],
                model=cfg.get("model", ""),
                api_key=key,
                price_in=float(cfg.get("price_in", 0)),
                price_out=float(cfg.get("price_out", 0)),
                timeout=float(cfg.get("timeout", 30)),
            )
        chain = [n for n in (raw.get("chain") or DEFAULT_CHAIN) if n in table]
        return table, chain

    table = {}
    for name in DEFAULT_CHAIN:
        p = _from_preset(name, PRESETS[name])
        if p:
            table[name] = p
    return table, [n for n in DEFAULT_CHAIN if n in table]
