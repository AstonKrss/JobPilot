"""求职任务（Mission）：用户一句话下达的目标，比如「帮我投十个广州 agent、十个深圳测开」。

一条任务 = 城市 × 方向 × 目标数量。agent 在后台反复执行直到完成：
    1. 先从库里找：城市对、方向对、没打过招呼、这家公司以前没对你已读不回
    2. 库里不够 → 让浏览器扩展按这个任务的搜索词去 BOSS 搜（更多页）
    3. 判断合适的 → 自动打招呼（不需要确认）
    4. 盯 HR 回复：有回复就通知；要简历 / 电话 / 微信 / 面试时等用户同意

为什么不是一次性的"跑一轮"：
    一轮可能只凑到 3 个，每日上限也会截断。任务记住"还差几个"，
    下一轮（定时 / 扩展心跳）自动接着做，用户不用盯着。
"""

from __future__ import annotations

import json
import logging
import re

import psycopg
from psycopg.types.json import Jsonb

from ..llm.deepseek import chat_json, parse_json_object
from . import store

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autopilot_mission (
    id            BIGSERIAL PRIMARY KEY,
    text          TEXT,                       -- 用户原话
    city          TEXT NOT NULL,
    direction     TEXT NOT NULL,              -- 展示用：「AI Agent」「测试开发」
    match_terms   JSONB NOT NULL DEFAULT '[]',-- 标题里出现任一个才算方向对
    search_terms  JSONB NOT NULL DEFAULT '[]',-- 给扩展去 BOSS 搜的词
    target        INT  NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','done','cancelled')),
    rounds        INT  NOT NULL DEFAULT 0,
    last_round_at TIMESTAMPTZ,
    note          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    done_at       TIMESTAMPTZ
);
ALTER TABLE greet_queue ADD COLUMN IF NOT EXISTS mission_id BIGINT;
CREATE INDEX IF NOT EXISTS idx_greet_queue_mission ON greet_queue (mission_id);
"""
_ready = False


def ensure_schema(conn: psycopg.Connection) -> None:
    global _ready
    if _ready:
        return
    store.ensure_schema(conn)
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
        conn.commit()
    except psycopg.errors.LockNotAvailable:
        conn.rollback()
        logger.warning("mission 建表拿不到锁，跳过")
        return
    _ready = True


# ---------- 解析用户的话 ----------

# 方向 → (展示名, 标题匹配词, 搜索词)。模型解析失败时的兜底，也给模型当参考
DIRECTIONS = {
    "agent": ("AI Agent", ["agent", "智能体", "ai应用", "大模型", "llm", "aigc", "ai开发", "ai工程", "rag"],
              ["AI Agent 实习", "大模型应用开发 实习", "AI应用开发 实习", "智能体 实习"]),
    "测开": ("测试开发", ["测试开发", "测开", "测试", "qa", "自动化测试", "质量"],
           ["测试开发 实习", "软件测试 实习", "自动化测试 实习", "测开 实习"]),
    "java": ("Java 后端", ["java", "后端", "服务端"], ["Java 实习", "Java后端 实习", "后端开发 实习"]),
    "后端": ("后端开发", ["后端", "java", "python", "go", "服务端"], ["后端开发 实习", "Java 实习", "Python 实习"]),
    "python": ("Python", ["python", "后端"], ["Python 实习", "Python开发 实习"]),
    "前端": ("前端", ["前端", "web", "vue", "react"], ["前端 实习", "前端开发 实习"]),
    "算法": ("算法", ["算法", "机器学习", "深度学习"], ["算法 实习", "机器学习 实习"]),
    "运维": ("运维/DevOps", ["运维", "devops", "sre"], ["运维 实习", "DevOps 实习"]),
    "全栈": ("全栈开发", ["全栈", "前后端", "full stack", "fullstack"], ["全栈开发 实习", "全栈工程师 实习"]),
    "智能体": ("智能体开发", ["智能体", "agent", "大模型", "ai应用", "llm"], ["智能体开发 实习", "AI Agent 实习"]),
    "测试": ("软件测试", ["测试", "qa", "质量", "测开"], ["软件测试 实习", "测试工程师 实习", "测试开发 实习"]),
}

def profile_directions(profile: dict, limit: int = 4) -> list[dict]:
    """从简历技能/项目文本推导方向候选，不预设某个方向。"""
    skills=[]
    for s in (profile or {}).get("skills") or []:
        name=s if isinstance(s,str) else (s.get("name") if isinstance(s,dict) else "")
        if str(name or "").strip(): skills.append(str(name).strip())
    blob=(json.dumps(profile or {},ensure_ascii=False)+" "+" ".join(skills)).lower()
    scored={}
    for key,(name,terms,searches) in DIRECTIONS.items():
        score=0; lowkey=key.lower()
        for sk in skills:
            sl=sk.lower()
            if sl==lowkey or sl==name.lower(): score+=15
            elif any(t and (t in sl or sl in t) for t in terms): score+=8
            elif any(t and t in sl for t in searches): score+=3
        score+=sum(2 for t in terms if t and t in blob)
        if score: scored[key]=(score,"AI应用开发" if key=="agent" else name,searches)
    ordered=sorted(scored.items(),key=lambda kv:(-kv[1][0],kv[0]))
    out=[{"key":k,"name":n,"search_terms":list(se)} for k,(_,n,se) in ordered[:limit]]
    return out or [{"key":sk.lower(),"name":sk,"search_terms":[sk]} for sk in skills[:limit]]


_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    if s in _CN_NUM:
        return _CN_NUM[s]
    if s.startswith("十"):
        return 10 + _CN_NUM.get(s[1:], 0)
    if s.endswith("十"):
        return _CN_NUM.get(s[0], 1) * 10
    if "十" in s:
        a, b = s.split("十", 1)
        return _CN_NUM.get(a, 1) * 10 + _CN_NUM.get(b, 0)
    return None


def _cities() -> list[str]:
    from ..discover.platform_urls import BOSS_CITY

    return list(BOSS_CITY)


_NUM = r"(\d+|[一二两三四五六七八九十]{1,3})\s*个"


def parse_rule(text: str, default_count: int = 10) -> list[dict]:
    """规则解析（模型不可用时的兜底）。以城市为锚切段，数量可以在城市前或后：
    「帮我投十个广州agent十个深圳测开」「深圳测开投十五个，广州agent二十个」「广州agent和深圳测开各十个」
    """
    text = text or ""
    pat = "|".join(map(re.escape, sorted(_cities(), key=len, reverse=True)))
    ms = list(re.finditer(pat, text))
    if not ms:
        return []
    first = re.search(_NUM, text)
    num_before = bool(first and first.start() < ms[0].start())
    each = re.search(r"各\s*" + _NUM, text)
    out: list[dict] = []
    for i, mc in enumerate(ms):
        prev_end = ms[i - 1].end() if i else 0
        nxt = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        after = text[mc.end():nxt]
        if num_before:
            mn = re.search(_NUM, text[prev_end:mc.start()])
            m2 = re.search(_NUM, after)
            seg = after[:m2.start()] if (m2 and i + 1 < len(ms)) else after
        else:
            mn = re.search(_NUM, after)
            seg = after[:mn.start()] if mn else after
        if each:
            mn = each
        count = _cn_to_int(mn.group(1)) if mn else default_count
        count = max(1, min(count or default_count, 50))
        city = mc.group(0)
        low = seg.lower()
        key = next((k for k in DIRECTIONS if k in low), None)
        if key is None:
            rest = re.sub(r"(帮我|投|找|个|的|岗位|岗|各|和|、|，|,|\s|\d+|[一二两三四五六七八九十])", "", seg).strip()
            if not rest:
                continue
            out.append({"city": city, "direction": rest[:12], "count": count,
                        "match_terms": [rest.lower()], "search_terms": [f"{rest} 实习"]})
            continue
        name, terms, searches = DIRECTIONS[key]
        out.append({"city": city, "direction": name, "count": count, "match_terms": terms, "search_terms": searches})
    return out


PARSE_PROMPT = """把求职者的一句话拆成投递任务。只输出 JSON：
{"missions":[{"city":"城市","direction":"方向简称","count":数字,
  "match_terms":["岗位标题里出现任一个就算这个方向的词，小写，5-8个"],
  "search_terms":["去BOSS直聘搜索用的词，3-4个，学生加'实习'"]}]}
规则：
- 每个「城市 × 方向」一条；没说数量用 {default_count}；没说城市就用 {default_city}
- match_terms 覆盖方向词同义叫法与用户原词（5-8 个）；不要编造用户没提的方向
求职者是{stage}，参考方向表：{ref}"""


async def parse(text: str, *, student: bool, default_city: str, default_count: int = 10) -> list[dict]:
    """先用规则；规则能拆出完整的「城市×方向」就不调模型（实测服务商偶尔 6 tok/s，一句话要等一分钟）。
    规则拆不出来再问模型，最多等 15 秒。"""
    import asyncio

    ruled = parse_rule(text, default_count)
    if ruled and all(r["direction"] for r in ruled) and _rule_confident(text, ruled):
        return ruled
    expanded = expand_multi(text, ruled, default_count)
    if expanded and all(len(e["match_terms"]) > 1 for e in expanded):
        return expanded  # 多方向 × 多城市，规则已经能拆清楚，不用等模型
    ref = json.dumps({k: v[1][:5] for k, v in DIRECTIONS.items()}, ensure_ascii=False)
    try:
        res = await asyncio.wait_for(chat_json(
            PARSE_PROMPT.replace("{default_city}", default_city).replace("{stage}", "在校生" if student else "社招")
            .replace("{default_count}", str(default_count)).replace("{ref}", ref),
            text, what="任务解析", max_tokens=1200,
        ), timeout=15)
        items = parse_json_object(res.text, what="任务解析").get("missions") or []
    except Exception as exc:  # noqa: BLE001 - 模型不可用时用规则
        logger.info("任务解析退回规则：%s", exc)
        items = []
    cities = set(_cities())
    clean = []
    for it in items:
        city = str(it.get("city") or "").replace("市", "").strip()
        if city not in cities:
            continue
        try:
            count = max(1, min(int(it.get("count") or default_count), 50))
        except (TypeError, ValueError):
            count = default_count
        terms = [str(t).lower().strip() for t in (it.get("match_terms") or []) if str(t).strip()][:10]
        search = [str(t).strip() for t in (it.get("search_terms") or []) if str(t).strip()][:5]
        if not terms or not search:
            continue
        clean.append({"city": city, "direction": str(it.get("direction") or terms[0])[:20],
                      "count": count, "match_terms": terms, "search_terms": search})
    return clean or expand_multi(text, ruled or parse_rule(text, default_count), default_count)


def _rule_confident(text: str, ruled: list[dict]) -> bool:
    """规则结果可信吗：每个城市都识别到了已知方向，且句子里没有规则不认识的多方向列举。"""
    known = sum(1 for r in ruled if r["match_terms"] and len(r["match_terms"]) > 1)
    multi_dir = len(re.findall(r"[、/／]|或者|或", text)) >= 2  # 「agent、全栈、测试」这种一句多方向 → 交给模型
    return known == len(ruled) and not multi_dir


def expand_multi(text: str, items: list[dict], default_count: int = 10) -> list[dict]:
    """一句话多方向 + 多城市（「agent/全栈/智能体/测试 的实习，三个城市共 30 个」）：
    每个城市一条任务，方向词合并。总数平均分到各城市。"""
    low = (text or "").lower()
    keys = [k for k in DIRECTIONS if k in low]
    if "智能体" in text and "agent" not in keys:
        keys.insert(0, "agent")
    if not keys:
        return items
    terms, searches, names = [], [], []
    for k in keys:
        n, t, s_ = DIRECTIONS[k]
        names.append(n); terms += t; searches += s_[:2]
    cities = list(dict.fromkeys([i["city"] for i in items]))
    if not cities:
        pat = "|".join(map(re.escape, sorted(_cities(), key=len, reverse=True)))
        cities = list(dict.fromkeys(re.findall(pat, text or "")))
    if not cities:
        return items
    m_total = re.search(r"(?:共|总共|一共|打招呼)\s*(\d+|[一二两三四五六七八九十]{1,3})\s*个", text)
    if m_total:
        total = _cn_to_int(m_total.group(1)) or default_count
        per = max(1, total // len(cities))
        counts = {c: per for c in cities}
    else:
        per_city = {}
        for c in cities:
            m = re.search(re.escape(c) + r"\s*(\d+|[一二两三四五六七八九十]{1,3})\s*个", text) or \
                re.search(r"(\d+|[一二两三四五六七八九十]{1,3})\s*个\s*" + re.escape(c), text)
            per_city[c] = (_cn_to_int(m.group(1)) if m else None) or next((i["count"] for i in items if i["city"] == c), default_count)
        counts = per_city
    name = "/".join(dict.fromkeys(names))[:20]
    return [{"city": c, "direction": name, "count": counts.get(c, default_count),
             "match_terms": list(dict.fromkeys(terms))[:16], "search_terms": list(dict.fromkeys(searches))[:6]}
            for c in cities]


# ---------- 存取 ----------

def create(conn, text: str, items: list[dict]) -> list[int]:
    ensure_schema(conn)
    ids = []
    for it in items:
        row = conn.execute(
            """
            INSERT INTO autopilot_mission (text, city, direction, match_terms, search_terms, target)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (text, it["city"], it["direction"], Jsonb(it["match_terms"]), Jsonb(it["search_terms"]), it["count"]),
        ).fetchone()
        ids.append(int(row[0]))
    conn.commit()
    return ids


def list_missions(conn, active_only: bool = False) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        f"""
        SELECT m.id, m.text, m.city, m.direction, m.match_terms, m.search_terms, m.target, m.status,
               m.rounds, m.last_round_at, m.note, m.created_at,
               count(g.id) FILTER (WHERE g.status = 'sent') AS sent,
               count(g.id) FILTER (WHERE g.status IN ('pending','claimed','review')) AS queued,
               count(DISTINCT g.job_id) FILTER (WHERE g.status = 'sent' AND EXISTS (
                   SELECT 1 FROM chat_log c WHERE c.job_id = g.job_id AND c.role = 'HR')) AS replied
          FROM autopilot_mission m
          LEFT JOIN greet_queue g ON g.mission_id = m.id
         {"WHERE m.status = 'active'" if active_only else "WHERE m.status <> 'cancelled'"}
         GROUP BY m.id ORDER BY (m.status = 'active') DESC, m.id DESC
        """
    ).fetchall()
    return [
        {
            "id": r[0], "text": r[1], "city": r[2], "direction": r[3], "match_terms": r[4] or [],
            "search_terms": r[5] or [], "target": r[6], "status": r[7], "rounds": r[8],
            "last_round_at": r[9].isoformat() if r[9] else None, "note": r[10],
            "created_at": r[11].isoformat() if r[11] else None,
            "sent": int(r[12] or 0), "queued": int(r[13] or 0), "replied": int(r[14] or 0),
            "remaining": max(0, r[6] - int(r[12] or 0) - int(r[13] or 0)),
        }
        for r in rows
    ]


def set_status(conn, mission_id: int, status: str) -> bool:
    ensure_schema(conn)
    cur = conn.execute(
        "UPDATE autopilot_mission SET status = %s, done_at = CASE WHEN %s IN ('done','cancelled') THEN now() END WHERE id = %s RETURNING id",
        (status, status, mission_id),
    )
    found = cur.fetchone() is not None
    conn.commit()
    return found


def mark_round(conn, mission_id: int, note: str) -> None:
    conn.execute(
        "UPDATE autopilot_mission SET rounds = rounds + 1, last_round_at = now(), note = %s WHERE id = %s",
        (note[:200], mission_id),
    )
    conn.commit()


def refresh_done(conn) -> None:
    """发够了就标记完成。"""
    for m in list_missions(conn, active_only=True):
        if m["sent"] >= m["target"]:
            set_status(conn, m["id"], "done")


def silent_companies(conn, days: int = 30) -> set[str]:
    """近 N 天打过招呼、但 HR 一句都没回的公司。同一家公司别再连着打扰。"""
    rows = conn.execute(
        """
        SELECT DISTINCT lower(p.company) FROM greet_queue g
          JOIN job_profile p ON p.job_id = g.job_id AND p.is_current
         WHERE g.status = 'sent' AND g.done_at > now() - (%s || ' days')::interval
           AND g.done_at < now() - interval '2 days'
           AND p.company IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM chat_log c WHERE c.job_id = g.job_id AND c.role = 'HR')
        """,
        (str(days),),
    ).fetchall()
    return {r[0] for r in rows if r[0]}


def title_matches(title: str, terms: list[str]) -> bool:
    t = (title or "").lower()
    return any(term and term in t for term in terms)
