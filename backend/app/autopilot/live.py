"""运行进度事件流：扩展和后端每走一步写一条，前端右栏轮询展示「跑到哪了」。

之前进度只存在扩展的 chrome.storage 里，网页看不到；现在统一写库。
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autopilot_event (
    id         BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    source     TEXT NOT NULL DEFAULT 'backend',   -- backend | extension
    stage      TEXT,                              -- 搜索岗位 / 判断岗位 / 打招呼 / ...
    level      TEXT NOT NULL DEFAULT 'info',      -- info | ok | warn | error
    text       TEXT NOT NULL,
    data       JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ap_event_id ON autopilot_event (id DESC);
"""
_ready = False


def _ensure(conn):
    global _ready
    if not _ready:
        conn.execute(_SCHEMA); conn.commit(); _ready = True


def add(conn, text: str, *, stage: str | None = None, level: str = "info", source: str = "backend", data: dict | None = None) -> None:
    _ensure(conn)
    conn.execute("INSERT INTO autopilot_event (source, stage, level, text, data) VALUES (%s,%s,%s,%s,%s)",
                 (source, stage, level, text[:500], Jsonb(data or {})))
    conn.commit()


def since(conn, after: int = 0, limit: int = 200) -> list[dict]:
    _ensure(conn)
    if after:
        rows = conn.execute("SELECT id, at, source, stage, level, text, data FROM autopilot_event WHERE id > %s ORDER BY id LIMIT %s", (after, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM (SELECT id, at, source, stage, level, text, data FROM autopilot_event ORDER BY id DESC LIMIT 60) t ORDER BY id").fetchall()
    return [{"id": r[0], "at": r[1].isoformat(), "source": r[2], "stage": r[3], "level": r[4], "text": r[5], "data": r[6]} for r in rows]
