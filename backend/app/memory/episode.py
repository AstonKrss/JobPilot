"""情节记忆：把一次会话压成一条摘要，下次开场按相关度召回。

为什么需要它
    1M 窗口也装不下三个月的对话（每天 30 轮 × 90 天 ≈ 2700 轮）。更要紧的是
    新会话从零开始——昨天聊过"正浩那岗要 2028 届硕士，我不符合"，今天开新对话
    模型不知道，用户得重讲一遍。

为什么召回只在会话开场做一次
    每轮重新召回会让 prompt 前缀一直变，服务端的 KV Cache 全部失效
    （V4.1 把缓存压到 1/4 HBM 就是为了长上下文，白白浪费掉很可惜）。
    一次会话通常只有一个主题，开场召回一次完全够用。

打分三项缺一不可
    只用向量：会把三个月前那次闲聊召回；
    只用时间衰减：会漏掉"不接受外包"这种长期有效的信息；
    只用频次：热门记忆永远霸榜。

2026-11-03 重配（docs/agent-eval-diagnosis-2026-10-29.md 4.5）
    旧权重 0.55/0.25/0.20 实测有两个结构性偏差：
    1) 正反馈 —— hit_count 只增不减、5 次即饱和，饱和后频次项变成永久加分，
       "被召回过就更容易被召回"。实测一条 cos=0.764 的记忆输给 cos=0.494
       的记忆（57 次命中的那条永远第 1）；
    2) 无下限 —— 无关 query（天气、写代码）也稳定返回 3 条，
       最高 sim 只有 0.29，噪音照样注入 prompt。
    修法：相似度低于 MIN_SIM 直接不召回（宁可不带背景，不塞噪音）；
    频次项乘上「距上次召回」的衰减（60 天半衰期），霸榜记忆不再自我强化；
    权重让位给相似度（0.70/0.20/0.10）。打分抽成纯函数 _score_one，
    离线回归见 scripts/check_episode_recall.py（不需要库、不需要向量模型）。
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb

from ..llm.deepseek import chat_json, parse_json_object
from ..match import semantic

logger = logging.getLogger(__name__)

# 召回打分权重（2026-11-03 重配，依据见模块 docstring 与诊断文档 4.5）。
# 旧值 0.55/0.25/0.20：频次项饱和后是永久加分，正反馈霸榜
W_SIM = 0.86
W_TIME = 0.10
W_FREQ = 0.04
HALF_LIFE_DAYS = 30.0
# 频次的半衰期比时间项长（60 天）：它表达的是"这条记忆长期有用"，
# 衰减只为压住霸榜，不是为了遗忘
FREQ_HALF_LIFE_DAYS = 60.0
# 相似度阈值：低于它的记忆一律不召回。阈值下全部落空就返回空，
# 让 prompt 干净 —— 无关 query 带 3 条噪音背景，比不带背景更糟
MIN_SIM = 0.52

SUMMARIZE_PROMPT = """把这段求职咨询对话压成一条记忆。只输出 JSON：

{"topic": "20 字以内的主题", "summary": "200 字以内的摘要", 
 "facts": ["关键结论1", "关键结论2"]}

要求：
1. topic 要具体（「评估正浩 EcoFirst 实习岗」而不是「聊岗位」）
2. summary 只写结论与依据，不要复述寒暄
3. facts 最多 3 条，每条是可复用的判断（如「该岗要求 2028 届硕士在读，用户本科不符」）
4. 没有实质结论时 facts 可以是空数组"""


def _decay(created_at: datetime | None, half_life_days: float,
           now: datetime | None = None) -> float:
    """指数时间衰减。None 按不过期、未来时间按 1.0 处理（时钟偏差不该被惩罚）。

    now 可注入：离线回归测试用固定时钟，否则每次跑结果都会漂。
    """
    if created_at is None:
        return 1.0
    now = now or datetime.now(timezone.utc)
    dt = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    days = max((now - dt).total_seconds() / 86400.0, 0.0)
    return math.exp(-days / half_life_days)


# 旧名保留：时间项的衰减（30 天半衰期），agent.py 之外没有别的调用方
def _key_time(created_at: datetime | None) -> float:
    return _decay(created_at, HALF_LIFE_DAYS)


def _score_one(
    sim: float,
    created_at: datetime | None,
    hit_count: int,
    last_hit_at: datetime | None,
    now: datetime | None = None,
) -> tuple[float, bool]:
    """单条记忆的召回得分。返回 (score, 是否保留)。

    相似度不足直接判出局（返回 False），不再参与排序 —— 这是在"过滤"
    而不是"压低分数"：压 0.1 分还是会被时间项捞回来（实测教训）。

    频次项 = min(命中/5, 1) × exp(-距上次召回天数 / 60)。分子表达
    "常用"，衰减表达"最近常用"—— 57 次命中但 90 天没被用到的记忆，
    加成从旧公式的 0.20 掉到 0.02，正反馈链条被掐断。
    """
    if sim < MIN_SIM:
        return 0.0, False
    freq = 0.0
    if hit_count and hit_count > 0:
        anchor = last_hit_at or created_at
        freq = min(hit_count / 5.0, 1.0) * _decay(anchor, FREQ_HALF_LIFE_DAYS, now)
    score = (
        W_SIM * sim
        + W_TIME * _decay(created_at, HALF_LIFE_DAYS, now)
        + W_FREQ * freq
    )
    return score, True


def _to_bytes(vec: list[float]) -> bytes | None:
    try:
        import numpy as np

        return np.asarray(vec, dtype=np.float32).tobytes()
    except Exception:  # noqa: BLE001
        return None


def _from_bytes(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    try:
        import numpy as np

        return [float(x) for x in np.frombuffer(blob, dtype=np.float32)]
    except Exception:  # noqa: BLE001
        return []


async def summarize_conversation(
    conn: psycopg.Connection, conversation_id: int
) -> dict | None:
    """把一次会话压成一条情节记忆。消息太少或模型没给出结论时返回 None。"""
    rows = conn.execute(
        """
        SELECT role, content FROM conversation_message
         WHERE conversation_id = %s ORDER BY id
        """,
        (conversation_id,),
    ).fetchall()
    if len(rows) < 4:  # 少于两轮没什么可记的
        return None

    # 只喂用户说的话 + 助手回答的前半段：摘要要的是结论，不是完整回放
    lines = []
    for role, content in rows:
        text = (content or "").strip()
        if not text:
            continue
        lines.append(f"{'用户' if role == 'user' else '助手'}：{text[:400]}")
    transcript = "\n".join(lines)[-6000:]

    result = await chat_json(
        SUMMARIZE_PROMPT, transcript, what="情节摘要", max_tokens=600
    )
    data = parse_json_object(result.text, what="情节摘要")
    topic = (data.get("topic") or "").strip()
    summary = (data.get("summary") or "").strip()
    if not topic or not summary:
        return None

    facts = [str(f).strip() for f in (data.get("facts") or []) if str(f).strip()][:3]
    vectors = semantic.embed([f"{topic}｜{summary}"])
    blob = _to_bytes(vectors[0]) if vectors else None

    row = conn.execute(
        """
        INSERT INTO episode (conversation_id, topic, summary, facts, embedding)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (conversation_id, topic, summary, Jsonb(facts), blob),
    ).fetchone()
    conn.commit()
    logger.info("情节记忆已生成 #%s：%s", row[0], topic)
    return {"id": int(row[0]), "topic": topic, "summary": summary, "facts": facts}


def recall(conn: psycopg.Connection, query: str, top_k: int = 3, *, record_hits: bool = True) -> list[dict]:
    """按「相似 + 新鲜度 + 衰减后的复用次数」召回，返回最多 top_k 条。

    相似度低于 MIN_SIM 的一律不进结果；全部低于阈值就返回空列表，
    由调用方决定"没有背景"怎么表达 —— 这里不负责凑数。
    """
    rows = conn.execute(
        """
        SELECT id, topic, summary, facts, embedding, created_at, hit_count, last_hit_at
          FROM episode ORDER BY id DESC LIMIT 200
        """
    ).fetchall()
    if not rows:
        return []

    qvec = (semantic.embed([query]) or [None])[0]
    scored: list[dict] = []
    for r in rows:
        evec = _from_bytes(r[4])
        sim = semantic.cosine(qvec, evec) if qvec and evec else 0.0
        score, keep = _score_one(sim, r[5], r[6] or 0, r[7])
        if not keep:
            continue
        scored.append({
            "id": r[0], "topic": r[1], "summary": r[2], "facts": r[3] or [],
            "created_at": r[5], "score": round(score, 4), "sim": round(sim, 3),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    top = scored[:top_k]

    # 观测接口不能刷高 hit_count；只有真正注入对话上下文才记录命中，避免频次自我强化。
    if top and record_hits:
        conn.execute(
            "UPDATE episode SET hit_count = hit_count + 1, last_hit_at = now()"
            " WHERE id = ANY(%s)",
            ([e["id"] for e in top],),
        )
        conn.commit()
    return top


def build_recall_block(episodes: list[dict]) -> str:
    """拼成给模型看的一段背景（约 800 字）。没有记忆时返回空串。"""
    if not episodes:
        return ""
    lines = ["【过往结论，按相关度从上到下】"]
    for i, e in enumerate(episodes, start=1):
        when = e["created_at"].strftime("%m-%d") if e.get("created_at") else "—"
        lines.append(f"{i}. [{when}] {e['topic']}")
        lines.append(f"   结论：{e['summary']}")
        if e.get("facts"):
            lines.append(f"   要点：{'；'.join(e['facts'])}")
    lines.append(
        "注意：以上为历史记忆，可能已过时。与当前对话或画像冲突时，"
        "一律以用户最新说法为准，并主动指出哪里不一致。"
    )
    return "\n".join(lines)
