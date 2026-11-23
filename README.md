# LLM Gateway · 多模型统一网关

把 DeepSeek / 通义千问 / Kimi 塞进同一个 OpenAI 兼容接口，顺手解决四个工程问题：**重试、降级、熔断、记账**。

客户端只要把 `base_url` 指过来，`openai` SDK、LangChain、Dify、任何兼容 OpenAI 的工具都能直接用，一家挂了自动换下一家。

![运行面板](docs/dashboard.png)

---

## 为什么写这个

自己写过「调大模型」的代码就知道，真正烦的不是 prompt，而是这些：

| 现实问题 | 这里的做法 |
| --- | --- |
| 上游偶尔 5xx / 超时，手动重写一遍又一遍 | 每个 provider 重试 3 次，指数退避（0.5s → 1s → 2s） |
| 某家挂了整条业务线停摆 | 重试完自动降级到下一家，返回里标 `fallback: true` |
| 挂掉的那家还要被反复打，白烧钱白等 | 连续失败 3 次熔断 60 秒，期间直接跳过，面板上标「熔断中」 |
| 不知道一天烧了多少钱 | 每次调用按 token 记账入库，`/stats` 出花费、成功率、P95 延迟 |
| 多个项目共用一把 key，容易互相拖垮 | 客户端 key 校验 + 每 key 每分钟限流，超了返 429 |

## 已经跑通的验证

| 项目 | 结果 |
| --- | --- |
| 单元测试（假上游，不发真请求） | **6 passed**：降级、熔断跳过、401 不重试、全失败 attempts=4、cost 公式、model pin provider |
| 真实调用 DeepSeek | 973 ms，入 17 / 出 19 token，**¥0.000186**（公式核对无误） |
| 降级演练（primary 故意错 key） | primary 401（139 ms）→ 自动切 deepseek 200，总 832 ms，`fallback=true` |
| OpenAI 兼容接口 | `POST /v1/chat/completions` 200，0.70 s，响应带 `X-Gateway-Provider` / `X-Gateway-Fallback` |
| 流式 | `stream:true` → `text/event-stream`，8 个 chunk + `[DONE]`，0.76 s |
| key 校验 + 限流 | 无 key / 错 key → 401；同 key 第 3 次调用（限 2）→ **429** |

## 快速开始

```bash
# 1. 依赖
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 配 key（填一家就能跑，填多家才有降级）
copy .env.example .env
#   DEEPSEEK_API_KEY=sk-xxx

# 3. 起服务
run.cmd            # 或 python -m uvicorn gateway.main:app --port 8100
```

打开 <http://127.0.0.1:8100> 是运行面板，<http://127.0.0.1:8100/docs> 是 Swagger。

客户端这样接：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8100/v1", api_key="sk-gw-demo")  # key 未配置时随便填
resp = client.chat.completions.create(
    model="deepseek",          # 填 provider 名 = 只走这家；填别的 = 按 chain 顺序走
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/chat/completions` | OpenAI 兼容，支持 `stream`；响应额外挂 `gateway` 字段（provider / fallback / cost / attempts） |
| GET | `/v1/models` | 当前启用的 provider 列表（含单价） |
| GET | `/health` | 各家上游状态，熔断中的会带 `open_for_s` |
| GET | `/stats?day=YYYY-MM-DD` | 当天调用数、成功率、降级次数、token、花费、平均/P95 延迟、按 provider 分组 |
| GET | `/` | 运行面板（20 秒自动刷新） |

响应头 `X-Gateway-Provider`、`X-Gateway-Fallback` 方便在日志里一眼看出这次走了谁。

## 配置

全部走环境变量（`.env` 自动加载），不配也能跑：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY` / `MOONSHOT_API_KEY` | 空 | 填了哪家就启用哪家 |
| `GATEWAY_PROVIDERS_FILE` | 空 | 指向自定义 `providers.json`，可覆盖预设、加新 provider |
| `GATEWAY_KEYS` | 空 | 允许的客户端 key，逗号分隔；留空 = 不校验 |
| `GATEWAY_RATE_LIMIT` | 30 | 每 key 每分钟请求数，0 = 不限流 |
| `GATEWAY_TIMEOUT` | 30 | 单次上游超时（秒） |
| `GATEWAY_RETRY` | 3 | 每个 provider 重试次数 |
| `GATEWAY_BREAKER_THRESHOLD` | 3 | 连续失败几次熔断 |
| `GATEWAY_BREAKER_COOLDOWN` | 60 | 熔断冷却秒数 |
| `GATEWAY_DB` | `usage.db` | SQLite 记账文件 |

自定义 provider 用 `providers.json`（照抄 `providers.example.json`），key 一律走 `api_key_env` 指向环境变量，**别把 key 写进文件**。

## 目录结构

```
llm-gateway/
├── gateway/
│   ├── config.py        # 环境变量集中在这里
│   ├── providers.py     # 三家预设 + providers.json 覆盖
│   ├── router.py        # 核心：重试 → 降级 → 熔断，流式只在首字节前允许换家
│   ├── store.py         # SQLite 记账（WAL），stats/recent
│   ├── ratelimit.py     # 令牌桶，按客户端 key
│   ├── dashboard.py     # 单文件深色面板模板
│   └── main.py          # FastAPI 入口
├── scripts/smoke.py     # 真实上游冒烟
├── tests/test_router.py # 6 条单测，假上游
├── providers.example.json / providers.demo.json
├── Dockerfile / docker-compose.yml / run.cmd
```

## Docker

```bash
docker compose up -d --build
curl http://127.0.0.1:8100/health
```

记账库挂在 `./data`，容器重建不丢数据；`healthcheck` 直接打 `/health`。

## 踩过的坑

1. **f-string 里不能有反斜杠**（Python 3.11）：面板模板里写 `f'<span class="pill">'` 时用 `\"` 转义，直接 `SyntaxError: f-string expression part cannot include a backslash`。改成先用 `%` 或预先算好字符串再拼。
2. **401 不该重试**：一开始所有失败都重试 3 次，key 错了也要等 4 轮退避。现在只有 `408/425/429/500/502/503/504` 算「值得重试」，`400/401/403/404` 直接判这家失败换下一家。
3. **流式不能中途换家**：已经把一半内容吐给客户端再降级，用户会看到两段接不上的话。所以 `chat_stream()` 只在**首字节到达前**允许换 provider。
4. **DeepSeek 的 400 也算可用响应**：上游返回业务错误时仍是一次成功通信，记账要记 `ok=false` 但不能触发熔断，否则一个坏 prompt 就能把整家熔断掉。
5. **`:memory:` 的 SQLite 不能跨连接**：单测里图省事用 `UsageStore(":memory:")`，结果每次新建连接都是空库，统计永远为 0。改成一文件一临时目录。

## 还没做的

- 语义缓存（同样的问题复用答案）
- 按 model 名到具体 provider 的独立权重路由（目前 `model` 只能 pin 一家）
- Prometheus 指标导出

## License

MIT
