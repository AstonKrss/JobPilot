"""Autopilot 设置：长期设置 + 「只对今天生效」的临时设置，都存数据库。

为什么要分两层
    用户会说「今天不设上限」「今天多打 20 个」「今天先别打招呼」——
    这些只该影响今天，明天自动回到原来的设置。如果直接改 autopilot_goal，
    用户第二天还得记得改回去，忘了就一直按今天的临时值跑。

    长期：autopilot_goal（已有）
    今天：autopilot_override（本文件）—— 每条带 valid_date，过了这天自动失效

读设置统一走 effective()，所有用到上限的地方（入队额度、扩展领任务、计划）都调它，
口径只有一个。

「不设上限」也有硬顶 HARD_CAP：BOSS 每天主动沟通有平台上限，打太多会触发风控，
所以"不限"实际是 HARD_CAP，并在返回值里说清楚。
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timezone, timedelta

from psycopg.types.json import Jsonb

from . import store

logger = logging.getLogger(__name__)

HARD_CAP = 100          # 「不设上限」时的实际上限（平台日上限 + 风控余量）
TZ = timezone(timedelta(hours=8))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autopilot_override (
    key         TEXT NOT NULL,
    valid_date  DATE NOT NULL,
    value       JSONB NOT NULL,
    source      TEXT,                 -- web | chat | api
    note        TEXT,                 -- 用户原话
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (key, valid_date)
);
"""
_ready = False

# 可以「今天临时改」的设置项
OVERRIDABLE = {
    "daily_greet": "每天打招呼上限",
    "enabled": "Autopilot 开关",
    "min_fit": "最低匹配分",
    "interval_min": "每轮间隔（分钟）",
    "cities": "城市",
    "keywords": "搜索词",
}


def _today() -> date:
    return datetime.now(TZ).date()


def ensure_schema(conn) -> None:
    global _ready
    if _ready:
        return
    store.ensure_schema(conn)
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
        conn.commit()
        _ready = True
    except Exception:  # noqa: BLE001
        conn.rollback()
        logger.warning("override 建表失败（稍后重试）", exc_info=True)


def today_overrides(conn) -> dict:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT key, value, note, source, created_at FROM autopilot_override WHERE valid_date = %s",
        (_today(),),
    ).fetchall()
    return {r[0]: {"value": r[1], "note": r[2], "source": r[3],
                   "created_at": r[4].isoformat() if r[4] else None} for r in rows}


def set_today(conn, key: str, value, *, source: str = "api", note: str | None = None) -> None:
    if key not in OVERRIDABLE:
        raise ValueError(f"不能临时修改：{key}")
    ensure_schema(conn)
    conn.execute(
        """
        INSERT INTO autopilot_override (key, valid_date, value, source, note)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (key, valid_date) DO UPDATE SET value = EXCLUDED.value,
               source = EXCLUDED.source, note = EXCLUDED.note, created_at = now()
        """,
        (key, _today(), Jsonb(value), source, note),
    )
    conn.commit()


def clear_today(conn, key: str | None = None) -> int:
    ensure_schema(conn)
    if key:
        cur = conn.execute("DELETE FROM autopilot_override WHERE valid_date = %s AND key = %s", (_today(), key))
    else:
        cur = conn.execute("DELETE FROM autopilot_override WHERE valid_date = %s", (_today(),))
    conn.commit()
    return cur.rowcount


def effective(conn) -> dict:
    """真正生效的设置 = 长期设置 + 今天的临时覆盖。所有读设置的地方都用它。"""
    goal = store.get_goal(conn)
    ov = today_overrides(conn)
    eff = dict(goal)
    for k, v in ov.items():
        eff[k] = v["value"]
    # daily_greet: None / -1 表示「今天不设上限」→ 落到硬顶
    raw = eff.get("daily_greet")
    unlimited = raw is None or (isinstance(raw, (int, float)) and raw < 0)
    eff["daily_greet_unlimited"] = unlimited
    eff["daily_greet"] = HARD_CAP if unlimited else int(raw)
    eff["overrides"] = ov
    return eff


def describe(eff: dict, sent_today: int) -> str:
    cap = "不设上限（平台保护上限 %d）" % HARD_CAP if eff.get("daily_greet_unlimited") else f"{eff['daily_greet']} 个"
    parts = [f"今天打招呼上限：{cap}，已发 {sent_today} 个"]
    if "daily_greet" in eff.get("overrides", {}):
        parts.append("（今天临时设置，明天恢复）")
    if not eff.get("enabled"):
        parts.append("；Autopilot 当前暂停")
    return "".join(parts)


# ---------- 对话里的设置意图 ----------

_NUM = r"(\d+|[一二两三四五六七八九十百]{1,4})"
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100}


def _n(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        v = _CN.get(ch)
        if v is None:
            return None
        if v in (10, 100):
            total += (cur or 1) * v
            cur = 0
        else:
            cur = v
    return total + cur


def parse_setting_intent(text: str) -> dict | None:
    """识别「改设置」的话。返回 {scope: today|always, changes: {key: value}, reply_hint}，不是设置就返回 None。

    例：
      今天不设上限 / 今天不限量            → today daily_greet=-1
      今天打 50 个 / 今天上限改成50         → today daily_greet=50
      今天多打 20 个                        → today daily_greet=当前+20（由调用方算）
      以后每天 40 个 / 每天上限设成 40      → always daily_greet=40
      今天先别打招呼 / 暂停 autopilot       → today enabled=false / always enabled=false
      恢复默认 / 取消今天的设置             → clear today
    """
    t = (text or "").replace(" ", "")
    if not re.search(r"上限|限量|不限|打招呼|招呼|暂停|恢复|开启|别打|停|每天|今天|今日|匹配分|间隔", t):
        return None
    # 「帮我投十个广州agent」是下任务，不是改设置：带城市 + 方向的交给 mission
    if re.search(r"帮我(投|找)|广州|深圳|佛山|北京|上海|杭州", t) and not re.search(r"上限|限量|不限", t):
        return None
    # 说了「今天/今日」就是临时；说「以后/每天/默认/长期」且没说今天，就是长期
    if re.search(r"今天|今日|这次", t):
        scope = "today"
    elif re.search(r"以后|每天|一直|默认|长期|永久", t):
        scope = "always"
    else:
        scope = "today"

    if re.search(r"(恢复默认|取消今天|今天.*(恢复|还原)|按原来)", t):
        return {"scope": "clear"}

    m = re.search(r"匹配分.{0,6}?" + _NUM, t)
    if m:
        v = _n(m.groups()[-1])
        return {"scope": scope, "changes": {"min_fit": max(0, min(v if v is not None else 55, 95))}}
    if re.search(r"(不设|不限|取消|去掉|没有|无)(上限|限量|限制)|不限量|上不封顶|随便打", t):
        return {"scope": scope, "changes": {"daily_greet": -1}}

    m = re.search(r"多(打|发|投)" + _NUM + r"个?", t)
    if m:
        return {"scope": scope, "changes": {"daily_greet_add": _n(m.group(2))}}

    m = re.search(r"(上限|最多|打|发|投)(改成|设成|设为|调到|改为|到)?" + _NUM + r"个", t) or \
        re.search(_NUM + r"个(招呼|上限)", t)
    if m and re.search(r"上限|最多|每天|今天|今日|招呼", t):
        val = _n(m.groups()[-1] if m.re.pattern.startswith("(上限") else m.group(1))
        if val is not None:
            return {"scope": scope, "changes": {"daily_greet": max(0, min(val, HARD_CAP))}}

    if re.search(r"(别|不要|先别|暂停|停止|停一下|先停).{0,4}(打招呼|招呼|autopilot|自动|投)", t, re.I) or \
            re.search(r"暂停(autopilot)?$", t, re.I):
        return {"scope": scope, "changes": {"enabled": False}}
    if re.search(r"(开启|恢复|继续|开始).{0,4}(打招呼|招呼|autopilot|自动)", t, re.I):
        return {"scope": scope, "changes": {"enabled": True}}

    return None


def apply_intent(conn, intent: dict, *, note: str) -> dict:
    """把识别出的设置写进库，返回给用户看的说明。"""
    if intent["scope"] == "clear":
        n = clear_today(conn)
        eff = effective(conn)
        return {"ok": True, "message": f"已取消今天的 {n} 项临时设置，恢复长期设置。" + describe(eff, store.sent_today(conn))}
    changes = dict(intent.get("changes") or {})
    eff = effective(conn)
    if "daily_greet_add" in changes:
        base = eff["daily_greet"]
        changes = {"daily_greet": min(base + int(changes.pop("daily_greet_add") or 0), HARD_CAP)}
    if intent["scope"] == "always":
        patch = {k: (HARD_CAP if (k == "daily_greet" and v == -1) else v) for k, v in changes.items()}
        store.update_goal(conn, patch)
        for k in changes:
            clear_today(conn, k)  # 长期设置覆盖掉今天的临时值，免得"改了没生效"
    else:
        for k, v in changes.items():
            set_today(conn, k, v, source="chat", note=note)
    eff = effective(conn)
    when = "从今天起长期生效" if intent["scope"] == "always" else "只对今天生效，明天自动恢复"
    return {"ok": True, "scope": intent["scope"], "changes": changes,
            "message": f"好的，{when}。" + describe(eff, store.sent_today(conn))}
