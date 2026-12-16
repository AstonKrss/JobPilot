"""Agent 黑板：所有决策共享的一份状态（阶段 1，2026-12-16）。

为什么要有这一层（见 artifacts/agent统一架构改造设计.md）
    对话 agent 和 Autopilot 各管各的：对话里说「别投外包」，Autopilot 收不到；
    Autopilot 判过哪些岗位、为什么不合适，下一轮自己也不记得，于是每轮都卡在同一批。
    这里放三样大家都要读写的东西：

    job_decision     每个岗位对某份简历的结论（greet/skip/need_detail…）+ 原因
    agent_memory     从对话里提取的约束（不投外包、排除某公司、只要某城市…）
    platform_health  平台健康度：最后一次风控、冷却到几点、今天请求了多少次
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)
TZ = timezone(timedelta(hours=8))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_decision (
    job_id      BIGINT NOT NULL,
    resume_id   BIGINT NOT NULL,
    verdict     TEXT NOT NULL,            -- greet | skip | need_detail | failed
    fit         REAL,
    reason      TEXT,
    source      TEXT NOT NULL DEFAULT 'judge',   -- judge | rule | user
    profile_key TEXT,                     -- 简历画像指纹：画像变了旧结论作废
    decided_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, resume_id)
);
CREATE TABLE IF NOT EXISTS agent_memory (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,            -- exclude_outsourcing | exclude_company | exclude_title | only_city | note
    value       JSONB NOT NULL DEFAULT '{}',
    scope       TEXT NOT NULL DEFAULT 'always',   -- always | today
    valid_date  DATE,
    source_text TEXT,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS platform_health (
    platform      TEXT PRIMARY KEY,
    last_risk_at  TIMESTAMPTZ,
    risk_note     TEXT,
    cooldown_until TIMESTAMPTZ,
    req_date      DATE,
    req_count     INT NOT NULL DEFAULT 0
);
"""
_ready = False

# 结论有效期：skip 7 天（岗位可能更新 JD），failed 只挡 6 小时（模型/网络临时失败）
TTL = {"skip": timedelta(days=7), "failed": timedelta(hours=6), "need_detail": timedelta(hours=12)}
RISK_COOLDOWN = timedelta(hours=3)


def ensure(conn) -> None:
    global _ready
    if _ready:
        return
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
        conn.commit()
        _ready = True
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.warning("agent 黑板建表失败（稍后重试）", exc_info=True)


def _today():
    return datetime.now(TZ).date()


# ---------------- job_decision ----------------

def record_decisions(conn, resume_id: int, profile_key: str, rows: list[dict]) -> int:
    """rows: [{job_id, verdict, fit, reason, source}]"""
    ensure(conn)
    n = 0
    for r in rows:
        conn.execute(
            """
            INSERT INTO job_decision (job_id, resume_id, verdict, fit, reason, source, profile_key, decided_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s, now())
            ON CONFLICT (job_id, resume_id) DO UPDATE SET verdict=EXCLUDED.verdict, fit=EXCLUDED.fit,
                reason=EXCLUDED.reason, source=EXCLUDED.source, profile_key=EXCLUDED.profile_key, decided_at=now()
            """,
            (int(r["job_id"]), int(resume_id), r["verdict"], r.get("fit"), (r.get("reason") or "")[:300],
             r.get("source") or "judge", profile_key),
        )
        n += 1
    conn.commit()
    return n


def settled_job_ids(conn, resume_id: int, profile_key: str) -> dict[int, str]:
    """仍在有效期内、不该再占候选名额的岗位 {job_id: verdict}。画像变了的旧结论不算。"""
    ensure(conn)
    rows = conn.execute(
        "SELECT job_id, verdict, decided_at, profile_key FROM job_decision WHERE resume_id = %s",
        (resume_id,),
    ).fetchall()
    now = datetime.now(timezone.utc)
    out = {}
    for jid, verdict, at, pk in rows:
        if pk and profile_key and pk != profile_key:
            continue
        ttl = TTL.get(verdict)
        if ttl is None:            # greet 由 greet_queue 管，这里不挡
            continue
        if at and now - at < ttl:
            out[int(jid)] = verdict
    return out


def decision_of(conn, job_id: int, resume_id: int) -> dict | None:
    ensure(conn)
    r = conn.execute(
        "SELECT verdict, fit, reason, source, decided_at FROM job_decision WHERE job_id=%s AND resume_id=%s",
        (job_id, resume_id),
    ).fetchone()
    if not r:
        return None
    return {"verdict": r[0], "fit": r[1], "reason": r[2], "source": r[3], "decided_at": r[4].isoformat() if r[4] else None}


# ---------------- agent_memory（对话约束） ----------------

def add_memory(conn, kind: str, value: dict, *, scope: str = "always", source_text: str = "") -> int:
    ensure(conn)
    row = conn.execute(
        "INSERT INTO agent_memory (kind, value, scope, valid_date, source_text) VALUES (%s,%s,%s,%s,%s) RETURNING id",
        (kind, Jsonb(value), scope, _today() if scope == "today" else None, source_text[:300]),
    ).fetchone()
    conn.commit()
    return int(row[0])


def active_memory(conn) -> list[dict]:
    ensure(conn)
    rows = conn.execute(
        "SELECT id, kind, value, scope, valid_date, source_text FROM agent_memory WHERE active "
        "AND (scope = 'always' OR valid_date = %s) ORDER BY id",
        (_today(),),
    ).fetchall()
    return [{"id": r[0], "kind": r[1], "value": r[2], "scope": r[3], "source_text": r[5]} for r in rows]


def deactivate_memory(conn, kind: str, match: str | None = None) -> int:
    ensure(conn)
    if match:
        cur = conn.execute("UPDATE agent_memory SET active=false WHERE active AND kind=%s AND value::text ILIKE %s",
                           (kind, f"%{match}%"))
    else:
        cur = conn.execute("UPDATE agent_memory SET active=false WHERE active AND kind=%s", (kind,))
    conn.commit()
    return cur.rowcount


def memory_filters(conn) -> dict:
    """把约束编译成 cycle 能直接用的过滤器。"""
    f = {"exclude_outsourcing": False, "exclude_companies": [], "exclude_titles": [], "only_cities": [], "notes": []}
    for m in active_memory(conn):
        v = m["value"] or {}
        if m["kind"] == "exclude_outsourcing":
            f["exclude_outsourcing"] = True
        elif m["kind"] == "exclude_company" and v.get("name"):
            f["exclude_companies"].append(v["name"])
        elif m["kind"] == "exclude_title" and v.get("word"):
            f["exclude_titles"].append(v["word"])
        elif m["kind"] == "only_city" and v.get("cities"):
            f["only_cities"] = list(v["cities"])
        elif m["kind"] == "note":
            f["notes"].append(m.get("source_text") or "")
    return f


_OUTSRC = re.compile(r"外包|驻场|派遣|人力资源|人力外包|外派")


def looks_outsourcing(job: dict, raw_text: str = "") -> bool:
    blob = " ".join(str(job.get(k) or "") for k in ("title", "company", "job_nature")) + " " + (raw_text or "")[:400]
    return bool(_OUTSRC.search(blob))


# 对话里的约束识别（规则；识别不了就不当约束，交回对话）
from ..discover.platform_urls import BOSS_CITY as _BOSS_CITY
_CITIES = tuple(_BOSS_CITY)


def parse_constraint(text: str) -> dict | None:
    t = (text or "").replace(" ", "")
    if not t or len(t) > 80:
        return None
    scope = "today" if re.search(r"今天|今日|这次", t) else "always"
    undo = bool(re.search(r"可以投|也投|恢复|取消.{0,4}(限制|约束)|不用排除", t))
    if re.search(r"外包|驻场|派遣", t) and re.search(r"不|别|不要|排除|拒绝|不投|可以投|也投", t):
        return {"kind": "exclude_outsourcing", "value": {}, "scope": scope, "undo": undo,
                "say": ("外包岗位恢复可投" if undo else "不再给外包/驻场/派遣岗位打招呼")}
    m = re.search(r"(?:别|不要|不|排除|拉黑)(?:投|给|理|再投)?(.{2,12}?)(?:公司|的岗位|这家)", t)
    if m and not re.search(r"外包|实习|岗位$", m.group(1)):
        name = m.group(1).strip("的了")
        return {"kind": "exclude_company", "value": {"name": name}, "scope": scope, "undo": undo,
                "say": f"排除公司「{name}」"}
    m = re.search(r"(?:别|不要|不)投.{0,2}(销售|客服|运营|产品|算法|前端|硬件|嵌入式|运维|销售类|电商)", t)
    if m:
        return {"kind": "exclude_title", "value": {"word": m.group(1).rstrip("类")}, "scope": scope, "undo": undo,
                "say": f"标题含「{m.group(1).rstrip('类')}」的不打招呼"}
    m = re.search(r"只(?:投|要|看|找)(.{0,8})", t)
    if m:
        cs = [c for c in _CITIES if c in m.group(1)]
        if cs:
            return {"kind": "only_city", "value": {"cities": cs}, "scope": scope, "undo": undo,
                    "say": f"只在 {'、'.join(cs)} 打招呼"}
    return None


def apply_constraint(conn, c: dict, source_text: str) -> str:
    if c.get("undo"):
        n = deactivate_memory(conn, c["kind"], (c["value"] or {}).get("name") or (c["value"] or {}).get("word"))
        return f"好的，已取消 {n} 条相关限制：{c['say']}。"
    add_memory(conn, c["kind"], c["value"], scope=c["scope"], source_text=source_text)

    # 长期约束同时写进求职偏好（user_profile）—— 两份状态必须同源（2026-12-16 修）
    #
    #   长对话实测：用户在对话里说「以后只找佛山的岗位」，约束进了 agent_memory
    #   （Autopilot 看得到），但 user_profile.cities 没变 —— 于是「匹配」页
    #   还是按旧城市筛，「对话检索」也还是按旧城市。同一句话两个答案。
    #   这里把能一一对应的约束同步写到 user_profile（留历史记录）。
    #   只对 today 生效的不写（临时条件不该变成长期偏好）。
    profile_note = ""
    if c.get("scope") != "today":
        action = _constraint_to_profile_action(c)
        if action:
            try:
                from ..memory import writer

                res = writer.apply_actions(conn, [action], None)
                if res.get("applied"):
                    profile_note = "已写入画像：" + writer.describe(res["applied"])
            except Exception:  # noqa: BLE001 - 同步失败不影响约束本身
                logger.exception("约束同步写画像失败（忽略）")

    when = "只对今天生效" if c["scope"] == "today" else "长期生效（说「今天」才只管今天）"
    msg = f"记住了：{c['say']}，{when}。Autopilot 下一轮开始按这个筛。"
    if profile_note:
        msg += f"\n{profile_note}"
    return msg


def _constraint_to_profile_action(c: dict) -> dict | None:
    """约束 → 求职偏好槽位变更。对不上的返回 None（只留在 agent_memory）。"""
    kind = c.get("kind")
    v = c.get("value") or {}
    if kind == "only_city" and v.get("cities"):
        return {"key": "cities", "op": "replace", "value": list(v["cities"]),
                "modality": "exclusive", "evidence": c.get("source_text") or ""}
    if kind == "exclude_outsourcing":
        return {"key": "accept_outsourcing", "op": "replace", "value": False,
                "modality": "exclusive", "evidence": "不投外包"}
    if kind == "exclude_company" and v.get("name"):
        return {"key": "excluded_companies", "op": "add", "value": [v["name"]],
                "modality": "additive", "evidence": v["name"]}
    return None


# ---------------- platform_health（风控冷却） ----------------

def mark_risk(conn, platform: str, note: str, cooldown: timedelta = RISK_COOLDOWN) -> datetime:
    ensure(conn)
    until = datetime.now(timezone.utc) + cooldown
    conn.execute(
        """INSERT INTO platform_health (platform, last_risk_at, risk_note, cooldown_until) VALUES (%s, now(), %s, %s)
           ON CONFLICT (platform) DO UPDATE SET last_risk_at=now(), risk_note=EXCLUDED.risk_note,
           cooldown_until=EXCLUDED.cooldown_until""",
        (platform, note[:200], until),
    )
    conn.commit()
    return until


def health(conn, platform: str) -> dict:
    ensure(conn)
    r = conn.execute(
        "SELECT last_risk_at, risk_note, cooldown_until, req_date, req_count FROM platform_health WHERE platform=%s",
        (platform,),
    ).fetchone()
    now = datetime.now(timezone.utc)
    if not r:
        return {"platform": platform, "cooling": False, "req_today": 0}
    cooling = bool(r[2] and r[2] > now)
    return {
        "platform": platform, "cooling": cooling,
        "cooldown_until": r[2].isoformat() if r[2] else None,
        "last_risk_at": r[0].isoformat() if r[0] else None, "risk_note": r[1],
        "req_today": r[4] if r[3] == _today() else 0,
    }


def count_request(conn, platform: str, n: int = 1) -> int:
    ensure(conn)
    row = conn.execute(
        """INSERT INTO platform_health (platform, req_date, req_count) VALUES (%s, %s, %s)
           ON CONFLICT (platform) DO UPDATE SET
             req_count = CASE WHEN platform_health.req_date = EXCLUDED.req_date
                              THEN platform_health.req_count + EXCLUDED.req_count ELSE EXCLUDED.req_count END,
             req_date = EXCLUDED.req_date
           RETURNING req_count""",
        (platform, _today(), n),
    ).fetchone()
    conn.commit()
    return int(row[0])
