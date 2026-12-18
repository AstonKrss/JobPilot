"""Autopilot 的数据层。SQL 只写在这里。

三张表
    autopilot_goal    用户目标（一行，id=1）。agent 每轮按它决定搜什么、打多少招呼
    greet_queue       打招呼任务队列。后端写入，扩展领取执行并回报
    autopilot_run     每轮循环的记录（做了什么、花了多少、为什么）

建表放在这里（ensure_schema）而不是 schema.sql：
    这是独立子系统，幂等建表随首次调用执行，不需要改动主 schema 的执行顺序。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autopilot_goal (
    id            INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    resume_id     BIGINT,
    keywords      JSONB NOT NULL DEFAULT '[]',   -- 为空时按简历自动推
    cities        JSONB NOT NULL DEFAULT '[]',   -- 为空时用求职偏好
    daily_greet   INT  NOT NULL DEFAULT 15,      -- 每天最多打招呼数（BOSS 有日上限，留余量）
    min_fit       REAL NOT NULL DEFAULT 55,      -- 低于这个分不打招呼
    accept_internship BOOLEAN NOT NULL DEFAULT TRUE,
    accept_outsourcing BOOLEAN NOT NULL DEFAULT FALSE,
    exclude_title_words JSONB NOT NULL DEFAULT '[]',
    exclude_companies   JSONB NOT NULL DEFAULT '[]',
    greet_style   TEXT NOT NULL DEFAULT '简洁真诚，突出与岗位最相关的 1-2 项经历，不超过 80 字',
    interval_min  INT  NOT NULL DEFAULT 120,     -- 循环间隔
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO autopilot_goal (id) VALUES (1) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS greet_queue (
    id          BIGSERIAL PRIMARY KEY,
    job_id      BIGINT NOT NULL REFERENCES job(id) ON DELETE CASCADE,
    url         TEXT NOT NULL,
    title       TEXT,
    company     TEXT,
    fit         REAL,
    reason      TEXT,
    message     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('review','pending','claimed','sent','partial','failed','skipped')),
    attempts    INT  NOT NULL DEFAULT 0,
    error       TEXT,
    run_id      BIGINT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at  TIMESTAMPTZ,
    done_at     TIMESTAMPTZ,
    UNIQUE (job_id)
);
CREATE INDEX IF NOT EXISTS idx_greet_queue_status ON greet_queue (status, created_at);

CREATE TABLE IF NOT EXISTS autopilot_run (
    id          BIGSERIAL PRIMARY KEY,
    trigger     TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    status      TEXT NOT NULL DEFAULT 'running',
    summary     JSONB NOT NULL DEFAULT '{}',
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_autopilot_run_time ON autopilot_run (started_at DESC);

-- 人工确认：新入队的招呼先停在 review，用户在看板上同意后才变 pending 给扩展发
-- partial（2026-12-18 复核 P1-6）：平台默认招呼语发出去了，但自定义话术追加失败。
-- 不能算 sent（用户以为个性化话术已发），也不能算 failed（岗位确实联系上了）；
-- 单列状态，看板提示「只发了默认招呼语」并允许重发自定义话术。
ALTER TABLE greet_queue DROP CONSTRAINT IF EXISTS greet_queue_status_check;
ALTER TABLE greet_queue ADD CONSTRAINT greet_queue_status_check
    CHECK (status IN ('review','pending','claimed','sent','partial','failed','skipped'));
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS require_approval BOOLEAN NOT NULL DEFAULT FALSE;
-- 用户决定（2026-12-15）：打招呼不需要确认；只有 HR 要简历/联系方式等"交出个人信息"的动作才需要
ALTER TABLE autopilot_goal ALTER COLUMN require_approval SET DEFAULT FALSE;
UPDATE autopilot_goal SET require_approval = FALSE WHERE id = 1 AND updated_at < '2026-12-15 15:55+08';
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS max_keywords INT NOT NULL DEFAULT 8;
-- 网页 / agent 发起"立即跑一轮"：扩展每分钟来问一次，拿到就跑
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS run_requested_at TIMESTAMPTZ;
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS ext_seen_at TIMESTAMPTZ;
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS ext_running BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS pages_per_keyword INT NOT NULL DEFAULT 3;
-- 扩展上报自己的版本号（2026-12-18 复核 P2-12）：unpacked 扩展不会自动更新，
-- 诊断里能看到用户实际加载的是哪一版，否则改了代码也看不出有没有生效。
ALTER TABLE autopilot_goal ADD COLUMN IF NOT EXISTS ext_version TEXT;

-- HR 请求：HR 在聊天里要简历 / 电话 / 微信 / 约面试时，先停在这里等用户同意
CREATE TABLE IF NOT EXISTS hr_action (
    id          BIGSERIAL PRIMARY KEY,
    job_id      BIGINT REFERENCES job(id) ON DELETE SET NULL,
    job_title   TEXT,
    platform    TEXT NOT NULL DEFAULT 'boss',
    page_url    TEXT,
    kind        TEXT NOT NULL,               -- resume | phone | wechat | interview | other
    hr_text     TEXT NOT NULL,               -- HR 原话
    reply       TEXT,                        -- 建议的回复
    status      TEXT NOT NULL DEFAULT 'review'
                CHECK (status IN ('review','approved','claimed','done','failed','rejected')),
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at  TIMESTAMPTZ,
    claimed_at  TIMESTAMPTZ,
    done_at     TIMESTAMPTZ,
    UNIQUE (platform, job_title, kind, hr_text)
);
ALTER TABLE hr_action ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;
"""

_ready = False


def ensure_schema(conn: psycopg.Connection) -> None:
    """幂等建表。DDL 要拿排他锁：如果别的连接正拿着这张表（比如一轮还在跑的判断），
    ALTER 会一直排队，把整个请求挂死（2026-12-15 实测：建任务接口卡住一分多钟）。
    所以设 lock_timeout，拿不到锁就跳过，下次再试。"""
    global _ready
    if _ready:
        return
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
    except psycopg.errors.LockNotAvailable:
        conn.rollback()
        logger.warning("autopilot 建表拿不到锁，跳过（表已存在时不影响使用）")
        return
    conn.commit()
    _ready = True


# ---------- 目标 ----------

GOAL_FIELDS = (
    "enabled", "require_approval", "max_keywords", "pages_per_keyword", "resume_id", "keywords", "cities", "daily_greet", "min_fit",
    "accept_internship", "accept_outsourcing", "exclude_title_words",
    "exclude_companies", "greet_style", "interval_min",
)
_JSON_FIELDS = {"keywords", "cities", "exclude_title_words", "exclude_companies"}


def get_goal(conn: psycopg.Connection) -> dict:
    ensure_schema(conn)
    row = conn.execute(
        f"SELECT {', '.join(GOAL_FIELDS)}, updated_at FROM autopilot_goal WHERE id = 1"
    ).fetchone()
    goal = dict(zip(GOAL_FIELDS, row[:-1]))
    goal["updated_at"] = row[-1].isoformat() if row[-1] else None
    return goal


def update_goal(conn: psycopg.Connection, patch: dict) -> dict:
    ensure_schema(conn)
    sets, params = [], []
    for key, value in patch.items():
        if key not in GOAL_FIELDS:
            continue
        sets.append(f"{key} = %s")
        params.append(Jsonb(value) if key in _JSON_FIELDS else value)
    if sets:
        conn.execute(
            f"UPDATE autopilot_goal SET {', '.join(sets)}, updated_at = now() WHERE id = 1",
            params,
        )
        conn.commit()
    return get_goal(conn)


# ---------- 运行记录 ----------

def start_run(conn: psycopg.Connection, trigger: str) -> int:
    ensure_schema(conn)
    row = conn.execute(
        "INSERT INTO autopilot_run (trigger) VALUES (%s) RETURNING id", (trigger,)
    ).fetchone()
    conn.commit()
    return int(row[0])


def finish_run(conn, run_id: int, summary: dict, status: str = "done", error: str | None = None) -> None:
    conn.execute(
        "UPDATE autopilot_run SET finished_at = now(), status = %s, summary = %s, error = %s WHERE id = %s",
        (status, Jsonb(summary), error, run_id),
    )
    conn.commit()


def last_runs(conn, limit: int = 10) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT id, trigger, started_at, finished_at, status, summary, error "
        "FROM autopilot_run ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [
        {
            "id": r[0], "trigger": r[1],
            "started_at": r[2].isoformat() if r[2] else None,
            "finished_at": r[3].isoformat() if r[3] else None,
            "status": r[4], "summary": r[5] or {}, "error": r[6],
        }
        for r in rows
    ]


def last_run_started(conn) -> datetime | None:
    ensure_schema(conn)
    row = conn.execute("SELECT max(started_at) FROM autopilot_run").fetchone()
    value = row[0] if row else None
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


# ---------- 打招呼队列 ----------

def queued_job_ids(conn) -> set[int]:
    """已经进过队列的岗位（无论成败）：同一岗位永不重复打招呼。"""
    ensure_schema(conn)
    return {int(r[0]) for r in conn.execute("SELECT job_id FROM greet_queue").fetchall()}


def contacted_job_ids(conn) -> set[int]:
    """已经有过沟通的岗位：聊天记录里出现过，或已标记投递。也不再打招呼。"""
    rows = conn.execute(
        "SELECT DISTINCT job_id FROM chat_log WHERE job_id IS NOT NULL "
        "UNION SELECT job_id FROM application"
    ).fetchall()
    return {int(r[0]) for r in rows if r[0] is not None}


def sent_today(conn) -> int:
    ensure_schema(conn)
    # partial 也占用了 BOSS 当天的沟通次数（平台默认招呼语已发出），计入额度
    row = conn.execute(
        "SELECT count(*) FROM greet_queue WHERE status IN ('sent','partial') "
        "AND done_at >= date_trunc('day', now())"
    ).fetchone()
    return int(row[0])


def pending_count(conn) -> int:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT count(*) FROM greet_queue WHERE status IN ('pending','claimed')"
    ).fetchone()
    return int(row[0])


def enqueue_greet(conn, item: dict, run_id: int | None, status: str = "review") -> bool:
    ensure_schema(conn)
    row = conn.execute(
        """
        INSERT INTO greet_queue (job_id, url, title, company, fit, reason, message, run_id, status, mission_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id) DO NOTHING
        RETURNING id
        """,
        (
            item["job_id"], item["url"], item.get("title"), item.get("company"),
            item.get("fit"), item.get("reason"), item["message"], run_id, status, item.get("mission_id"),
        ),
    ).fetchone()
    conn.commit()
    return row is not None


def claim_greets(conn, limit: int) -> list[dict]:
    """扩展领任务。超过 10 分钟没回报的 claimed 视为扩展中途被关，重新放出。"""
    ensure_schema(conn)
    conn.execute(
        "UPDATE greet_queue SET status = 'pending' "
        "WHERE status = 'claimed' AND claimed_at < now() - interval '10 minutes' AND attempts < 3"
    )
    rows = conn.execute(
        """
        UPDATE greet_queue SET status = 'claimed', claimed_at = now(), attempts = attempts + 1
         WHERE id IN (
            SELECT id FROM greet_queue WHERE status = 'pending'
             ORDER BY fit DESC NULLS LAST, id LIMIT %s
             FOR UPDATE SKIP LOCKED)
        RETURNING id, job_id, url, title, company, message, attempts
        """,
        (limit,),
    ).fetchall()
    conn.commit()
    return [
        {"id": r[0], "job_id": r[1], "url": r[2], "title": r[3], "company": r[4], "message": r[5],
         # 第二次领取（attempts > 1）说明上次可能只发出了平台默认招呼语（partial）
         # 或 claimed 超时；扩展看到 already=true 时应继续把自定义话术发出去
         "retry": int(r[6] or 0) > 1}
        for r in rows
    ]


def review_greets(conn, ids: list[int], action: str, message: str | None = None) -> int:
    """用户在看板上确认：approve → pending（扩展会发）；skip → skipped；edit 只改话术。"""
    ensure_schema(conn)
    if action == "approve":
        if message is not None and len(ids) == 1:
            conn.execute("UPDATE greet_queue SET message = %s WHERE id = %s AND status = 'review'", (message, ids[0]))
        cur = conn.execute("UPDATE greet_queue SET status = 'pending' WHERE id = ANY(%s) AND status = 'review'", (ids,))
    elif action == "skip":
        cur = conn.execute(
            "UPDATE greet_queue SET status = 'skipped', error = '你选择跳过', done_at = now() "
            "WHERE id = ANY(%s) AND status IN ('review','pending')", (ids,))
    elif action == "edit":
        cur = conn.execute("UPDATE greet_queue SET message = %s WHERE id = ANY(%s) AND status IN ('review','pending')", (message, ids))
    elif action == "unapprove":
        cur = conn.execute("UPDATE greet_queue SET status = 'review' WHERE id = ANY(%s) AND status = 'pending'", (ids,))
    else:
        raise ValueError(f"未知操作：{action}")
    conn.commit()
    return cur.rowcount


def report_greet(conn, greet_id: int, status: str, error: str | None = None) -> dict | None:
    ensure_schema(conn)
    if status not in ("sent", "partial", "failed", "skipped"):
        raise ValueError(f"非法状态：{status}")
    row = conn.execute(
        """
        UPDATE greet_queue SET status = %s, error = %s, done_at = now()
         WHERE id = %s RETURNING job_id, message
        """,
        (status, error, greet_id),
    ).fetchone()
    if row is None:
        conn.rollback()
        return None
    job_id = int(row[0])
    if status in ("sent", "partial"):
        # 打过招呼 = 进入跟踪：概览/工作台/跟进提醒都基于 application。
        # partial（只发出平台默认招呼语，自定义话术没追上）也算联系上了 ——
        # 岗位确实已沟通，但状态要如实标 partial，不能冒充 sent（P1-6）。
        existing = conn.execute("SELECT id FROM application WHERE job_id = %s", (job_id,)).fetchone()
        if existing is None:
            note = "Autopilot 自动打招呼" if status == "sent" else "Autopilot 已发平台默认招呼语（自定义话术未发出）"
            cur = conn.execute(
                "INSERT INTO application (job_id, status, note) VALUES (%s, 'applied', %s) RETURNING id",
                (job_id, note),
            )
            app_id = cur.fetchone()[0]
            conn.execute(
                "INSERT INTO application_event (application_id, status, note) VALUES (%s, 'applied', %s)",
                (app_id, "Autopilot 自动打招呼：" + (row[1] or "")[:200]),
            )
    conn.commit()
    return {"id": greet_id, "job_id": job_id, "status": status}


def release_greets(conn, ids: list[int], note: str = "") -> int:
    """把已领取（claimed）但本轮没执行的打招呼任务还回 pending。

    2026-12-18 复核 P1-7：原来 login/captcha/quota 中止时，剩余条目被
    report_greet('failed') 打成终态，重新登录后这批岗位永远不再发。
    还回 pending 不计失败、不增加 attempts，下一轮自然继续。
    """
    ensure_schema(conn)
    if not ids:
        return 0
    cur = conn.execute(
        """
        UPDATE greet_queue
           SET status = 'pending', claimed_at = NULL, attempts = GREATEST(attempts - 1, 0)
         WHERE id = ANY(%s) AND status = 'claimed'
        """,
        (list(ids),),
    )
    conn.commit()
    return cur.rowcount


def retry_partial_greets(conn, ids: list[int] | None = None) -> int:
    """把「只发了平台默认招呼语」的 partial 重新放回 pending 重发自定义话术。

    2026-12-18 复核 P1-6：partial 不是失败（岗位已沟通，不重复点「立即沟通」），
    但自定义话术还没发出去。重发时扩展会看到 already=true，应走「继续沟通」
    直接进聊天页发话术；这里只负责状态回到 pending。
    """
    ensure_schema(conn)
    if ids:
        cur = conn.execute(
            "UPDATE greet_queue SET status = 'pending', claimed_at = NULL, error = NULL "
            "WHERE id = ANY(%s) AND status = 'partial'",
            (list(ids),),
        )
    else:
        cur = conn.execute(
            "UPDATE greet_queue SET status = 'pending', claimed_at = NULL, error = NULL "
            "WHERE status = 'partial'"
        )
    conn.commit()
    return cur.rowcount


def list_greets(conn, limit: int = 100) -> list[dict]:
    """看板用：每条带上"HR 有没有回、最后一条说了什么"。"""
    ensure_schema(conn)
    rows = conn.execute(
        """
        SELECT g.id, g.job_id, g.title, g.company, g.fit, g.reason, g.message, g.status,
               g.error, g.created_at, g.done_at, g.url, p.city, p.salary_raw,
               (SELECT count(*) FROM chat_log c WHERE c.job_id = g.job_id AND c.role = 'HR') AS hr_n,
               (SELECT c.content FROM chat_log c WHERE c.job_id = g.job_id AND c.role = 'HR'
                 ORDER BY c.id DESC LIMIT 1) AS hr_last
          FROM greet_queue g
          LEFT JOIN job_profile p ON p.job_id = g.job_id AND p.is_current
         ORDER BY g.id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [
        {
            "id": r[0], "job_id": r[1], "title": r[2], "company": r[3], "fit": r[4],
            "reason": r[5], "message": r[6], "status": r[7], "error": r[8],
            "created_at": r[9].isoformat() if r[9] else None,
            "done_at": r[10].isoformat() if r[10] else None,
            "url": r[11], "city": r[12], "salary_raw": r[13],
            "hr_replies": int(r[14] or 0), "hr_last": r[15],
        }
        for r in rows
    ]


def stats(conn) -> dict:
    ensure_schema(conn)
    rows = conn.execute("SELECT status, count(*) FROM greet_queue GROUP BY status").fetchall()
    by_status = {s: int(n) for s, n in rows}
    replied = conn.execute(
        """
        SELECT count(DISTINCT g.job_id) FROM greet_queue g
         WHERE g.status = 'sent'
           AND EXISTS (SELECT 1 FROM chat_log c WHERE c.job_id = g.job_id AND c.role = 'HR')
        """
    ).fetchone()[0]
    return {
        "by_status": by_status,
        "review": by_status.get("review", 0),
        "sent_total": by_status.get("sent", 0),
        "partial": by_status.get("partial", 0),
        "sent_today": sent_today(conn),
        "replied": int(replied or 0),
        "pending": by_status.get("pending", 0) + by_status.get("claimed", 0),
    }


# ---------- 岗位读取（补全用） ----------

def digest_jobs_to_enrich(conn, job_ids: list[int]) -> list[dict]:
    """在这批候选里，哪些还只是列表摘要、需要扩展去详情页补全。"""
    if not job_ids:
        return []
    rows = conn.execute(
        "SELECT id, url, source FROM job WHERE id = ANY(%s) AND detail_level = 'digest' AND url IS NOT NULL",
        (job_ids,),
    ).fetchall()
    return [{"job_id": int(r[0]), "url": r[1], "source": r[2]} for r in rows]


def job_raw_text(conn, job_id: int) -> str:
    row = conn.execute(
        "SELECT coalesce(p.description, j.raw_text, '') FROM job j "
        "LEFT JOIN job_profile p ON p.job_id = j.id AND p.is_current WHERE j.id = %s",
        (job_id,),
    ).fetchone()
    return (row[0] if row else "") or ""


# ---------- HR 请求（需要用户同意的动作） ----------

HR_KINDS = {
    "resume": ("简历", ("简历", "发一份", "附件", "cv", "CV", "履历")),
    "phone": ("电话", ("电话", "手机号", "号码", "联系方式")),
    "wechat": ("微信", ("微信", "vx", "VX", "wx")),
    "interview": ("面试", ("面试", "约个时间", "什么时候方便", "到公司", "线上聊", "腾讯会议", "笔试")),
    "reply": ("HR 回复", ()),
}


def _is_resume_request(t: str) -> bool:
    """只有“要/发/传/给/附/有 + 简历”才算要简历；避免把“看了你的简历”误判成索要简历。"""
    nouns = ("简历", "cv", "CV", "履历", "附件")
    verbs = ("发", "传", "发送", "提供", "给", "要", "带", "附", "有")
    for noun in nouns:
        idx = t.find(noun)
        while idx >= 0:
            before = t[max(0, idx - 8):idx]
            after = t[idx + len(noun):idx + len(noun) + 5]
            if any(v in before for v in verbs) or any(v in after for v in ("发", "传", "给")):
                return True
            idx = t.find(noun, idx + 1)
    return False


# 平台提示 / 区块标题 / 默认招呼语的词表已收敛到 chat_rules.py（2026-12-18 复核 P2-9）：
# 后端与扩展共用一份，扩展那份由 scripts/sync_extension_rules.py 生成。
# 这里保留原函数名，调用方不用改。
from . import chat_rules as _rules  # noqa: E402

_PLATFORM_NOTICE_MARKERS = _rules.PLATFORM_NOTICE_MARKERS
_TITLE_BLOCKLIST = _rules.TITLE_BLOCKLIST
_PLATFORM_AUTO_GREETING_MARKERS = _rules.PLATFORM_AUTO_GREETING_TEMPLATES


def is_platform_notice(text: str) -> bool:
    """这条“HR 消息”其实是招聘平台的系统提示。"""
    return _rules.is_platform_notice(text)


def is_valid_chat_title(title: str | None) -> bool:
    """看起来像不像一个真实的岗位标题（而不是页面上的推荐区块标题）。"""
    return _rules.is_valid_chat_title(title)


def detect_hr_kind(text: str) -> str | None:
    t = text or ""
    if is_platform_notice(t):
        return None
    for kind, (_, words) in HR_KINDS.items():
        if kind == "resume":
            if _is_resume_request(t):
                return kind
            continue
        if words and any(w in t for w in words):
            return kind
    return None


HR_REJECTION_WORDS = (
    "不匹配", "不合适", "不太合适", "不符合", "暂不考虑", "暂时不考虑",
    "已招满", "岗位已关闭", "职位已关闭", "已找到合适", "暂不匹配", "拒绝",
    "没有合适", "暂无合适", "岗位关闭", "停止招聘", "不再考虑", "已招到人",
    # 2026-12-17 实测 chat_log 里的真实拒绝话术：「当前岗位与您经历匹配度有限」
    "匹配度有限", "匹配度不高", "匹配度不够", "不太匹配", "不够匹配",
)


def is_hr_rejection(text: str) -> bool:
    t = text or ""
    return any(w in t for w in HR_REJECTION_WORDS)


def classify_hr_reply(text: str) -> str | None:
    """HR 新消息分类：平台系统提示/拒绝/不匹配返回 None；要简历等返回对应 kind；其余普通回复返回 reply。"""
    if not (text or "").strip() or is_platform_notice(text) or is_hr_rejection(text):
        return None
    return detect_hr_kind(text) or "reply"


# BOSS 点「立即沟通」后平台会自动替我们发出一句默认招呼语（账号里设的默认）。2026-12-18 实测：
# 聊天记录被扩展读成 role=HR → 后端当成「HR 回复了」生成 hr_action →
# 待确认面板里出现 4 条假的「HR 回复」，内容是「您好，可以占用您一点时间，我想进一步了解一下这个职位」。
# 它不是 HR 说的话，是我们自己发出的。
# 判定规则在 chat_rules.py：只认整句相等（规范化后），不做「可以占用您一点时间」这种
# 子串包含 —— 那会把 HR 的礼貌问句也误判成自己发的（2026-12-18 复核 P0-2）。
def is_platform_auto_greeting(text: str) -> bool:
    """这是平台自动替我们发出的默认招呼语吗？"""
    return _rules.is_platform_auto_greeting(text)


REPLY_TPL = {
    "reply": "好的，收到，谢谢您的回复。我这边了解一下，稍后回复您。",
    "resume": "好的，这就把附件简历发给您，请查收，有任何问题随时联系我，谢谢！",
    "phone": "好的，我的电话已经通过平台发送给您，方便的时候随时联系我。",
    "wechat": "好的，我通过平台把微信发给您，加上后我们详细聊。",
    "interview": "好的，谢谢您的邀请！我这几天时间都比较灵活，您看什么时间方便，我配合您的安排。",
}


def add_hr_action(conn, *, job_id, job_title, page_url, kind, hr_text) -> bool:
    ensure_schema(conn)
    row = conn.execute(
        """
        INSERT INTO hr_action (job_id, job_title, page_url, kind, hr_text, reply)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (platform, job_title, kind, hr_text) DO NOTHING RETURNING id
        """,
        (job_id, job_title, page_url, kind, hr_text[:500], REPLY_TPL.get(kind)),
    ).fetchone()
    conn.commit()
    return row is not None


def list_hr_actions(conn, limit: int = 50) -> list[dict]:
    ensure_schema(conn)
    # 2026-12-18 复核 P1-5：回收不能只在 claim 路径调用 —— 扩展离线/没有新 approved
    # 动作时，旧的 claimed 会永久卡在看板上。看板每次读取都顺手回收一次。
    reap_stale_hr_actions(conn)
    rows = conn.execute(
        """
        SELECT a.id, a.job_id, a.job_title, a.kind, a.hr_text, a.reply, a.status, a.error,
               a.created_at, a.page_url, p.company, p.city
          FROM hr_action a LEFT JOIN job_profile p ON p.job_id = a.job_id AND p.is_current
         ORDER BY (a.status = 'review') DESC, a.id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [
        {
            "id": r[0], "job_id": r[1], "job_title": r[2], "kind": r[3],
            "kind_label": HR_KINDS.get(r[3], ("其他",))[0], "hr_text": r[4], "reply": r[5],
            "status": r[6], "error": r[7], "created_at": r[8].isoformat() if r[8] else None,
            "page_url": r[9], "company": r[10], "city": r[11],
        }
        for r in rows
    ]


def decide_hr_action(conn, action_id: int, approve: bool, reply: str | None) -> bool:
    ensure_schema(conn)
    cur = conn.execute(
        """
        UPDATE hr_action SET status = %s, reply = COALESCE(%s, reply), decided_at = now()
         WHERE id = %s AND status = 'review'
        """,
        ("approved" if approve else "rejected", reply, action_id),
    )
    conn.commit()
    return cur.rowcount > 0


def reap_stale_hr_actions(conn, minutes: int = 30) -> int:
    """claimed 卡死的 HR 请求回收：超时未回报的转 failed 并提示人工核对。

    2026-12-17 实测：hr_action id=1 自 12-16 10:56 一直 claimed，扩展没有回报
    （扩展被关 / 换登录态 / 页面出错）。卡在 claimed 意味着用户永远看不到它，
    也不能重新决定。超过 30 分钟视为扩展丢了，转 failed 让用户知道。
    """
    ensure_schema(conn)
    cur = conn.execute(
        """
        UPDATE hr_action
           SET status = 'failed',
               error = COALESCE(NULLIF(error, ''), '扩展领取后超时未回报（可能已被关闭）')
         WHERE status = 'claimed'
           AND COALESCE(claimed_at, decided_at, created_at) < now() - make_interval(mins => %s)
        """,
        (minutes,),
    )
    conn.commit()
    return cur.rowcount


def claim_hr_actions(conn, limit: int = 3) -> list[dict]:
    ensure_schema(conn)
    reap_stale_hr_actions(conn)
    rows = conn.execute(
        """
        UPDATE hr_action SET status = 'claimed', claimed_at = now()
         WHERE id IN (SELECT id FROM hr_action WHERE status = 'approved' ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)
        RETURNING id, job_title, kind, reply, page_url
        """,
        (limit,),
    ).fetchall()
    conn.commit()
    return [{"id": r[0], "job_title": r[1], "kind": r[2], "reply": r[3], "page_url": r[4]} for r in rows]


def report_hr_action(conn, action_id: int, ok: bool, error: str | None) -> None:
    conn.execute(
        "UPDATE hr_action SET status = %s, error = %s, done_at = now() WHERE id = %s",
        ("done" if ok else "failed", error, action_id),
    )
    conn.commit()


# ---------- 远程触发扩展 ----------

def request_run(conn) -> None:
    ensure_schema(conn)
    conn.execute("UPDATE autopilot_goal SET run_requested_at = now() WHERE id = 1")
    conn.commit()


def poll_run(conn, running: bool, version: str | None = None) -> dict:
    """扩展心跳：记录在线时间；有待执行的请求就取走（取走即清空，避免重复跑）。"""
    ensure_schema(conn)
    row = conn.execute(
        """
        UPDATE autopilot_goal SET ext_seen_at = now(), ext_running = %s,
               ext_version = COALESCE(%s, ext_version),
               run_requested_at = CASE WHEN %s THEN run_requested_at ELSE NULL END
         WHERE id = 1
        RETURNING (SELECT run_requested_at FROM autopilot_goal WHERE id = 1)
        """,
        (running, (version or "").strip()[:32] or None, running),
    ).fetchone()
    conn.commit()
    return {"run": bool(row and row[0]) and not running}


def ext_status(conn) -> dict:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT ext_seen_at, ext_running, run_requested_at, "
        "ext_seen_at > now() - interval '3 minutes', ext_version FROM autopilot_goal WHERE id = 1"
    ).fetchone()
    return {
        "online": bool(row[3]), "running": bool(row[1]),
        "seen_at": row[0].isoformat() if row[0] else None,
        "requested_at": row[2].isoformat() if row[2] else None,
        "version": row[4],
    }
