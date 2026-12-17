"""运行时配置。

原则：所有可变的东西都从环境变量读，`.env` 只是本地开发时偷懒用的载体，
线上（Docker）直接注入环境变量即可，代码里不出现任何硬编码的 key。
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

DB_PATH = os.environ.get("GATEWAY_DB", str(BASE_DIR / "usage.db"))
# 可选：providers.json 覆盖内置的三家配置（自定义上游、演练降级都用它）
PROVIDERS_FILE = os.environ.get("GATEWAY_PROVIDERS_FILE", str(BASE_DIR / "providers.json"))

UPSTREAM_TIMEOUT = float(os.environ.get("GATEWAY_TIMEOUT", "30"))
# 单个 provider 的重试次数（含首次），失败后按 0.5s、1s… 指数退避
RETRY_PER_PROVIDER = int(os.environ.get("GATEWAY_RETRY", "3"))
BACKOFF_BASE = float(os.environ.get("GATEWAY_BACKOFF", "0.5"))
# 连续失败几次熔断、熔断多久
BREAKER_THRESHOLD = int(os.environ.get("GATEWAY_BREAKER_THRESHOLD", "3"))
BREAKER_COOLDOWN = float(os.environ.get("GATEWAY_BREAKER_COOLDOWN", "60"))
# 每个客户端 key 每分钟允许的请求数，0 = 不限流
RATE_LIMIT_PER_MIN = int(os.environ.get("GATEWAY_RATE_LIMIT", "30"))
# 限流窗口（秒）。填 GATEWAY_REDIS_URL 就用 Redis 滑动窗口，多副本共享计数；
# 不填则退回进程内令牌桶（只在单进程运行时准确）
RATE_LIMIT_WINDOW_S = float(os.environ.get("GATEWAY_RATE_WINDOW", "60"))
REDIS_URL = os.environ.get("GATEWAY_REDIS_URL", "").strip()
# 客户端调用网关所需的 key（逗号分隔）。留空 = 不校验，方便本地调试
CLIENT_KEYS = [k.strip() for k in os.environ.get("GATEWAY_KEYS", "").split(",") if k.strip()]
