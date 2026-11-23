"""用量记账：每次调用一行 SQLite 记录。

为什么要记账：网关的核心价值之一是「花了多少钱、哪家在被用、哪家在挂」，
没有这张表，降级和熔断就只是故事，没法回答「这个月成本涨在哪」。

注意 sqlite3 的并发：这里用单连接 + 线程锁，并在初始化时开 WAL。
量级到每秒几百请求就该换 Postgres 了，README 里写了这个边界。
"""
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from .config import DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL    NOT NULL,          -- unix 时间戳
    day       TEXT    NOT NULL,          -- YYYY-MM-DD（本地日期，按天聚合用）
    provider  TEXT    NOT NULL,
    model     TEXT    NOT NULL,
    ok        INTEGER NOT NULL,
    fallback  INTEGER NOT NULL DEFAULT 0,-- 是否降级后才成功
    status    INTEGER,                   -- HTTP 状态码
    error     TEXT,
    ptok      INTEGER DEFAULT 0,
    ctok      INTEGER DEFAULT 0,
    cost      REAL    DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    client    TEXT    DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day);
"""


class UsageStore:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        with self._lock, self._conn as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)

    def record(self, *, provider: str, model: str, ok: bool, status: Optional[int] = None,
               error: str = "", ptok: int = 0, ctok: int = 0, cost: float = 0.0,
               latency_ms: int = 0, fallback: bool = False, client: str = "") -> None:
        now = time.time()
        day = datetime.now().strftime("%Y-%m-%d")
        with self._lock, self._conn as c:
            c.execute(
                "INSERT INTO usage(ts, day, provider, model, ok, fallback, status, error,"
                " ptok, ctok, cost, latency_ms, client) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, day, provider, model, int(ok), int(fallback), status, error[:300],
                 ptok, ctok, cost, latency_ms, client),
            )

    def stats(self, day: Optional[str] = None) -> dict:
        day = day or datetime.now().strftime("%Y-%m-%d")
        with self._lock, self._conn as c:
            c.row_factory = sqlite3.Row
            rows = c.execute("SELECT * FROM usage WHERE day = ?", (day,)).fetchall()

        total = len(rows)
        ok = sum(1 for r in rows if r["ok"])
        fallback = sum(1 for r in rows if r["fallback"])
        lat = sorted(r["latency_ms"] for r in rows if r["ok"])
        per: dict[str, dict] = {}
        for r in rows:
            p = per.setdefault(r["provider"], {"calls": 0, "ok": 0, "ptok": 0, "ctok": 0,
                                               "cost": 0.0, "errors": 0})
            p["calls"] += 1
            p["ok"] += 1 if r["ok"] else 0
            p["errors"] += 0 if r["ok"] else 1
            p["ptok"] += r["ptok"]
            p["ctok"] += r["ctok"]
            p["cost"] = round(p["cost"] + r["cost"], 6)

        def p95(vals: list[int]) -> int:
            if not vals:
                return 0
            return vals[min(len(vals) - 1, int(len(vals) * 0.95))]

        return {
            "day": day,
            "calls": total,
            "success": ok,
            "failed": total - ok,
            "success_rate": round(ok / total, 4) if total else 0.0,
            "fallback_calls": fallback,
            "ptok": sum(r["ptok"] for r in rows),
            "ctok": sum(r["ctok"] for r in rows),
            "cost_cny": round(sum(r["cost"] for r in rows), 6),
            "latency_avg_ms": int(sum(lat) / len(lat)) if lat else 0,
            "latency_p95_ms": p95(lat),
            "providers": per,
        }

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock, self._conn as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT ts, provider, ok, fallback, ptok, ctok, cost, latency_ms, error"
                " FROM usage ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["time"] = datetime.fromtimestamp(d["ts"]).strftime("%H:%M:%S")
            out.append(d)
        return out

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = ["UsageStore", "timezone"]
