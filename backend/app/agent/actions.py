"""浏览器动作队列（阶段 2）：后端决定做什么，扩展只负责执行。

为什么用「拉取」而不是推送
    扩展是 MV3 service worker，后端没法主动连它。扩展每分钟心跳一次；
    心跳发现有待办动作，就进入「连续领取」循环，直到 20 秒没有新动作再退出。

动作是原子的：一次只做一件事（搜一个词 / 补一个详情 / 打一个招呼 / 同步一次聊天）。
节奏（间隔、换城市等待、预算）全在后端 runtime 里控制，扩展不再自己编排流程。
"""

from __future__ import annotations

import asyncio
import logging

from psycopg.types.json import Jsonb

from ..db.pool import get_pool

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_action (
    id          BIGSERIAL PRIMARY KEY,
    run_id      TEXT,
    kind        TEXT NOT NULL,          -- boss_search | boss_job_detail | boss_greet | boss_reply_hr | boss_sync_chats | close_tabs
    args        JSONB NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | claimed | done | failed | expired
    result      JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at  TIMESTAMPTZ,
    done_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_browser_action_pending ON browser_action (status, id);
CREATE TABLE IF NOT EXISTS agent_lock (
    id      INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    holder  TEXT,
    until   TIMESTAMPTZ
);
INSERT INTO agent_lock (id) VALUES (1) ON CONFLICT DO NOTHING;
"""
_ready = False

KINDS = {"boss_search", "boss_job_detail", "boss_greet", "boss_reply_hr", "boss_sync_chats", "close_tabs"}


def ensure(conn) -> None:
    global _ready
    if _ready:
        return
    conn.execute("SET lock_timeout = '3s'")
    conn.execute(_SCHEMA)
    conn.execute("SET lock_timeout = 0")
    conn.commit()
    _ready = True


def enqueue(conn, kind: str, args: dict, run_id: str | None = None) -> int:
    if kind not in KINDS:
        raise ValueError(f"未知浏览器动作：{kind}")
    ensure(conn)
    row = conn.execute(
        "INSERT INTO browser_action (run_id, kind, args) VALUES (%s,%s,%s) RETURNING id",
        (run_id, kind, Jsonb(args)),
    ).fetchone()
    conn.commit()
    return int(row[0])


def claim(conn) -> dict | None:
    """扩展领一个动作。认领超过 5 分钟没回报的视为扩展重启丢了，重新放出来。"""
    ensure(conn)
    conn.execute(
        "UPDATE browser_action SET status='pending', claimed_at=NULL "
        "WHERE status='claimed' AND claimed_at < now() - interval '5 minutes'"
    )
    row = conn.execute(
        """
        UPDATE browser_action SET status='claimed', claimed_at=now()
         WHERE id = (SELECT id FROM browser_action WHERE status='pending' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING id, kind, args
        """
    ).fetchone()
    conn.commit()
    return {"id": int(row[0]), "kind": row[1], "args": row[2]} if row else None


def pending_count(conn) -> int:
    ensure(conn)
    return int(conn.execute("SELECT count(*) FROM browser_action WHERE status IN ('pending','claimed')").fetchone()[0])


def report(conn, action_id: int, ok: bool, result: dict | None) -> bool:
    ensure(conn)
    cur = conn.execute(
        "UPDATE browser_action SET status=%s, result=%s, done_at=now() WHERE id=%s AND status IN ('claimed','pending')",
        ("done" if ok else "failed", Jsonb(result or {}), action_id),
    )
    conn.commit()
    return cur.rowcount > 0


def expire_run(conn, run_id: str) -> int:
    """一轮结束（或中止）时，把这轮还没被领走的动作作废。"""
    ensure(conn)
    cur = conn.execute("UPDATE browser_action SET status='expired' WHERE run_id=%s AND status='pending'", (run_id,))
    conn.commit()
    return cur.rowcount


async def call(kind: str, args: dict, *, run_id: str, timeout: float = 180) -> dict:
    """入队并等结果。返回 {ok, ...result} 或 {ok: False, error: 'timeout'|...}。"""
    with get_pool().connection() as conn:
        aid = enqueue(conn, kind, args, run_id)
    waited = 0.0
    step = 1.0
    while waited < timeout:
        await asyncio.sleep(step)
        waited += step
        step = min(3.0, step + 0.5)
        with get_pool().connection() as conn:
            row = conn.execute("SELECT status, result FROM browser_action WHERE id=%s", (aid,)).fetchone()
        if row and row[0] in ("done", "failed"):
            res = dict(row[1] or {})
            res.setdefault("ok", row[0] == "done")
            return res
    with get_pool().connection() as conn:
        conn.execute("UPDATE browser_action SET status='expired' WHERE id=%s AND status IN ('pending','claimed')", (aid,))
        conn.commit()
    return {"ok": False, "error": "timeout", "note": f"扩展 {int(timeout)} 秒内没完成 {kind}"}


# ---------------- 单轮锁 ----------------

def acquire_lock(conn, holder: str, minutes: int = 40) -> bool:
    ensure(conn)
    row = conn.execute(
        "UPDATE agent_lock SET holder=%s, until=now() + make_interval(mins => %s) "
        "WHERE id=1 AND (until IS NULL OR until < now()) RETURNING id",
        (holder, minutes),
    ).fetchone()
    conn.commit()
    return row is not None


def renew_lock(conn, holder: str, minutes: int = 15) -> bool:
    """运行中心跳续期（P1-8）。只续自己持有的锁，不抢别人的。"""
    ensure(conn)
    cur = conn.execute(
        "UPDATE agent_lock SET until=now() + make_interval(mins => %s) WHERE id=1 AND holder=%s",
        (minutes, holder),
    )
    conn.commit()
    return cur.rowcount > 0


def release_lock(conn, holder: str) -> None:
    ensure(conn)
    conn.execute("UPDATE agent_lock SET holder=NULL, until=NULL WHERE id=1 AND holder=%s", (holder,))
    conn.commit()


def lock_status(conn) -> dict:
    ensure(conn)
    r = conn.execute("SELECT holder, until, until > now() FROM agent_lock WHERE id=1").fetchone()
    return {"running": bool(r and r[2]), "holder": r and r[0], "until": r[1].isoformat() if r and r[1] else None}
