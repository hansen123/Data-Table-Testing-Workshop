"""模型输出缓存（原始响应落库）。

为什么需要：
同一个需求、同一个模型，拆点/用例/ SQL 每次重新请求都可能得到不同结果。
除了把 temperature 降到 0，还要把"这次模型到底返回了什么"留下来：
- 同一 prompt 直接复用上次响应，重复生成结果一致；
- 缓存表里保存 model / base_url / temperature / seed / 原始响应，事后可审计、可对比；
- 换提示词、模型、温度、seed 会自动生成新 key，不会误用旧结果。

实现用独立 sqlite 连接（timeout=2s），避免和生成事务抢写锁；
缓存写失败只记日志，不影响主流程。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from datetime import datetime

from .config import settings

logger = logging.getLogger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS llm_cache (
    key TEXT PRIMARY KEY,
    model TEXT DEFAULT '',
    base_url TEXT DEFAULT '',
    temperature REAL DEFAULT 0,
    seed INTEGER,
    response TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
)
"""


_ensured_path: str | None = None


def _conn() -> sqlite3.Connection:
    global _ensured_path
    conn = sqlite3.connect(settings.db_path, timeout=2)
    conn.execute("PRAGMA busy_timeout=2000")
    if _ensured_path != settings.db_path:
        # 建表按库路径记一次：每次 get/put 都 CREATE+commit 会拿写锁，和生成事务抢锁；
        # 只记布尔会在 db_path 切换（测试临时库）后漏建表
        conn.execute(_DDL)
        conn.commit()
        _ensured_path = settings.db_path
    return conn


def make_key(*, base_url: str, model: str, temperature: float,
             max_tokens: int, seed: int | None, system: str, user: str) -> str:
    raw = json.dumps({
        "base_url": base_url, "model": model,
        "temperature": round(float(temperature), 6),
        "max_tokens": max_tokens, "seed": seed,
        "system": system, "user": user,
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get(key: str) -> str | None:
    if not settings.llm_cache:
        return None
    c = None
    try:
        c = _conn()
        row = c.execute("SELECT response FROM llm_cache WHERE key=?", (key,)).fetchone()
        return row[0] if row and row[0] else None
    except Exception:
        logger.warning("读取模型缓存失败（key=%s）", key[:8], exc_info=True)
        return None
    finally:
        if c is not None:
            c.close()


def put(key: str, *, model: str, base_url: str, temperature: float,
        seed: int | None, response: str) -> None:
    if not settings.llm_cache or not response:
        return
    c = None
    try:
        c = _conn()
        c.execute(
            "INSERT OR REPLACE INTO llm_cache"
            "(key,model,base_url,temperature,seed,response,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, model, base_url, float(temperature), seed, response,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        c.commit()
    except Exception:
        logger.warning("写入模型缓存失败（key=%s）", key[:8], exc_info=True)
    finally:
        if c is not None:
            c.close()


def clear() -> int:
    c = None
    try:
        c = _conn()
        n = c.execute("DELETE FROM llm_cache").rowcount
        c.commit()
        return int(n or 0)
    except Exception:
        logger.warning("清空模型缓存失败", exc_info=True)
        return 0
    finally:
        if c is not None:
            c.close()


def stats() -> dict:
    c = None
    try:
        c = _conn()
        n = c.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0]
        return {"entries": int(n), "enabled": bool(settings.llm_cache)}
    except Exception:
        return {"entries": 0, "enabled": bool(settings.llm_cache)}
    finally:
        if c is not None:
            c.close()
