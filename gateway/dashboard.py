"""运维面板（单文件 HTML，无前端构建）。

为什么自己写而不挂个 Grafana：这个项目要展示的是「网关自己知道自己的状态」——
谁在熔断、今天花了多少钱、哪次降级了。一个页面 + 一个 /stats 接口就够了，
引一套监控栈反而把注意力从网关逻辑上挪开。
"""

TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>LLM Gateway · 运行面板</title>
<style>
  :root {{ --bg:#0f1218; --card:#171c26; --line:#242c3a; --text:#dfe6f3; --muted:#8a97ad;
          --ok:#3ddc97; --warn:#ffb454; --bad:#ff6b6b; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px; background:var(--bg); color:var(--text);
         font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:var(--muted); margin-bottom:22px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .card .k {{ color:var(--muted); font-size:12px; }}
  .card .v {{ font-size:24px; font-weight:600; margin-top:6px; }}
  .card .v small {{ font-size:12px; color:var(--muted); font-weight:400; }}
  h2 {{ font-size:15px; margin:26px 0 10px; color:var(--muted); font-weight:500; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card);
           border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
  th,td {{ padding:9px 12px; text-align:left; border-bottom:1px solid var(--line); font-size:13px; }}
  th {{ color:var(--muted); font-weight:500; background:#141924; }}
  tr:last-child td {{ border-bottom:none; }}
  .pill {{ display:inline-block; padding:1px 8px; border-radius:99px; font-size:12px; }}
  .up {{ background:rgba(61,220,151,.14); color:var(--ok); }}
  .down {{ background:rgba(255,107,107,.14); color:var(--bad); }}
  .fb {{ background:rgba(255,180,84,.14); color:var(--warn); }}
  code {{ color:#9ad1ff; }}
  .foot {{ color:var(--muted); font-size:12px; margin-top:16px; }}
</style>
</head>
<body>
  <h1>LLM Gateway</h1>
  <div class="sub">多模型统一网关 · DeepSeek / 通义千问 / Kimi · 重试 + 降级 + 熔断 + 记账
    &nbsp;|&nbsp; <code>POST /v1/chat/completions</code> · <code>GET /health</code> ·
    <code>GET /stats</code> · <a href="/docs" style="color:#9ad1ff">Swagger</a></div>

  <div class="grid">
    <div class="card"><div class="k">今日调用</div><div class="v">{calls}<small> 次</small></div></div>
    <div class="card"><div class="k">成功率</div><div class="v">{success_rate}<small> %</small></div></div>
    <div class="card"><div class="k">降级次数</div><div class="v">{fallback}</div></div>
    <div class="card"><div class="k">今日花费</div><div class="v">¥{cost}<small> 元</small></div></div>
    <div class="card"><div class="k">平均 / P95 延迟</div><div class="v">{avg}<small> / {p95} ms</small></div></div>
    <div class="card"><div class="k">Token（入 / 出）</div><div class="v">{ptok}<small> / {ctok}</small></div></div>
  </div>

  <h2>上游状态</h2>
  <table>
    <tr><th>provider</th><th>模型</th><th>状态</th><th>连续失败</th><th>单价（元/百万 token）</th></tr>
    {health_rows}
  </table>

  <h2>今日分 provider 用量</h2>
  <table>
    <tr><th>provider</th><th>调用</th><th>成功</th><th>失败</th><th>入 token</th><th>出 token</th><th>花费</th></tr>
    {provider_rows}
  </table>

  <h2>最近 20 次调用</h2>
  <table>
    <tr><th>时间</th><th>provider</th><th>结果</th><th>入/出 token</th><th>延迟</th><th>备注</th></tr>
    {recent_rows}
  </table>

  <div class="foot">页面每 20 秒刷新一次；数据来自 SQLite 记账表（usage.db）。</div>
  <script>setTimeout(() => location.reload(), 20000);</script>
</body>
</html>
"""
