"""HR 聊天记录：扩展自动同步 + 工作台展示。

同步是「全量发、库里去重」：扩展每次打开聊天面板都把最近 20 条发过来，
靠 (platform, job_title, role, content) 唯一索引去重。这样扩展侧不需要记
"上次同步到哪"，逻辑最简单；代价是每次多几十条 INSERT，本地单用户无所谓。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from ..db import repo
from ..db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat-logs", tags=["chat-logs"])


class ChatLogSync(BaseModel):
    platform: str
    page_url: str | None = None
    job_title: str | None = None
    messages: list[dict] = Field(default_factory=list)  # [{role, text}]


class ChatLogSyncResult(BaseModel):
    saved: int


def _match_job_id(conn, job_title: str | None) -> int | None:
    """按标题精确匹配库里的岗位。

    宁可不关联也不猜：模糊匹配（contains）会把「Java开发实习生」匹配到
    库里任何一个带这个词的岗位，工作台上就会张冠李戴。
    """
    if not job_title:
        return None
    row = conn.execute(
        """
        SELECT j.id FROM job j
          JOIN job_profile p ON p.job_id = j.id AND p.is_current
         WHERE p.title = %s
         ORDER BY j.id DESC LIMIT 1
        """,
        (job_title,),
    ).fetchone()
    return int(row[0]) if row else None


def _ensure_skeleton_job(conn, job_title: str) -> int:
    """岗位没入库时建一条骨架记录，让聊天记录有地方挂。

    不调 LLM、不抽画像（detail_level=digest），所以不花钱；
    source_job_id 用 chat:{标题} 做幂等键，同一岗位重复同步只会建一次。
    用户之后在岗位上正式抓取时会生成完整画像，聊天记录的关联不受影响。
    """
    idempotent_key = f"chat:{job_title}"
    row = conn.execute(
        "SELECT id FROM job WHERE source = 'manual' AND source_job_id = %s",
        (idempotent_key,),
    ).fetchone()
    if row:
        return int(row[0])
    cur = conn.execute(
        """
        INSERT INTO job (source, source_job_id, raw_text, detail_level)
        VALUES ('manual', %s, %s, 'digest') RETURNING id
        """,
        (idempotent_key, job_title),
    )
    return int(cur.fetchone()[0])



_CLASSIFY_CACHE: dict[str, str | None] = {}
_AMBIGUOUS_TOKENS = ("合适", "匹配", "考虑", "招满", "岗位", "机会", "抱歉", "遗憾", "谢谢", "录用", "名额")
# 一次同步最多花在模型分类上的总预算（秒）。同步是扩展自动触发的，不能被模型拖住
SYNC_CLASSIFY_BUDGET_S = 8.0


def _looks_like_our_message(text: str, own_messages: set[str], ap_store) -> bool:
    """这条被标成 HR 的消息其实是我们自己发出去的吗？

    两种来源（2026-12-18 实测，在 BOSS 上点「立即沟通」后平台会自动替我们发一句）：
      1. 平台默认招呼语模板（is_platform_auto_greeting，整句规范化相等）
      2. 我们给这个岗位真正发出去过的 greet_queue 话术（status sent/partial）
         或 chat_log 里已记录为「我」的消息 —— 规范化后**整句**相等

    2026-12-18 复核 P1-4：原来的「前 12 字相同就算自己」会把
    「您好，我看到贵司在招AI工程师，请问还在招吗」这种 HR 正常回复
    误判成自己发的。前缀相同不是同一句话，必须整句相等。
    """
    from ..autopilot import chat_rules

    t = chat_rules.norm_text(text)
    if not t:
        return False
    if ap_store.is_platform_auto_greeting(text):
        return True
    if own_messages:
        return any(chat_rules.norm_text(own) == t for own in own_messages if own)
    return False


async def _classify_hr_reply(text: str, deadline: float | None = None) -> str | None:
    """规则优先；只在可能涉及拒绝/模糊语义时用一次短超时模型判别，失败按 reply 兜底。

    注意：这里第一行必须调**同步规则分类**（ap_store.classify_hr_reply），
    原实现写成了 await _classify_hr_reply(text) 自己调自己 —— 无限递归，
    一旦走到这里就会 RecursionError（2026-12-17 修）。
    deadline（time.monotonic()）用于限制整次同步的模型等待总预算（P2-13）。
    """
    from ..autopilot import store as ap_store

    kind = ap_store.classify_hr_reply(text)
    if kind != "reply":
        return kind
    if ap_store.is_platform_notice(text):
        return None
    if not any(tok in (text or "") for tok in _AMBIGUOUS_TOKENS):
        return "reply"
    key = hashlib.sha1((text or "").encode("utf-8")).hexdigest()
    if key in _CLASSIFY_CACHE:
        return _CLASSIFY_CACHE[key]
    if deadline is not None:
        import time as _time

        left = deadline - _time.monotonic()
        if left <= 0.2:
            logger.info("HR 分类总预算用完，按 reply 兜底：%s", (text or "")[:60])
            return "reply"
    out = "reply"
    try:
        from ..llm.deepseek import chat_json, parse_json_object

        prompt = ("判断这条 HR 消息是否是在拒绝岗位机会（不匹配/不合适/已招满/暂不考虑）。"
                  "只输出 JSON：{\"label\":\"reply\" 或 \"reject\"}。普通沟通、约面试、要资料都是 reply。")
        timeout = 6.0
        if deadline is not None:
            import time as _time

            timeout = max(0.5, min(timeout, deadline - _time.monotonic()))
        res = await asyncio.wait_for(
            chat_json(prompt, (text or "")[:1000], what="HR回复分类", max_tokens=120),
            timeout=timeout,
        )
        data = parse_json_object(res.text, what="HR回复分类")
        if isinstance(data, dict) and str(data.get("label") or "").lower() == "reject":
            out = None
    except Exception:  # noqa: BLE001 - 分类失败不阻断同步，宁愿让用户确认
        logger.info("HR 分类模型失败，按 reply 兜底：%s", (text or "")[:60])
    _CLASSIFY_CACHE[key] = out
    if len(_CLASSIFY_CACHE) > 512:
        _CLASSIFY_CACHE.clear()
    return out


@router.post("/sync")
async def sync_chat_logs(payload: ChatLogSync) -> dict:
    messages = [m for m in payload.messages if (m.get("text") or "").strip()]
    if not messages:
        return {"saved": 0, "total": 0}

    # 标题必须是真实岗位名（2026-12-17 修）
    #   实测：BOSS 聊天页右侧「你与该职位竞争者PK情况」小卡被扩展泛化选择器
    #   当成了岗位标题，导致 30 条 chat_log + 2 条 hr_action 全挂在一个假岗位下。
    #   后端也是最后一道关：不合法的标题直接拒收（不让它进库/建骨架岗位）。
    # 2026-12-18 复核 P0-3：
    #   · 没有标题时不再写 job_title=NULL 的孤儿记录（原来会悄悄入库）
    #   · 拒收时明确返回 skipped + hint，扩展侧能看到为什么没同步
    from ..autopilot import chat_rules, store as ap_store

    if not (payload.job_title or "").strip():
        logger.info("聊天同步忽略无标题消息（%d 条）", len(messages))
        return {"saved": 0, "total": 0, "skipped": "missing_title",
                "hint": "没读到岗位标题，这条会话未入库（可在聊天页点诊断看标题选择器）"}
    if not ap_store.is_valid_chat_title(payload.job_title):
        logger.info("聊天同步忽略疑似区块标题：%r", payload.job_title)
        return {"saved": 0, "total": 0, "skipped": "invalid_title",
                "job_title": payload.job_title,
                "hint": f"标题「{payload.job_title}」不像岗位名，已跳过（避免污染聊天记录）"}

    # 2026-12-18 复核 P2-13：模型分类移出数据库事务。
    # 原来在 `with connection()` 的循环里逐条 await（每条最多 6 秒），
    # 同步请求会长时间占着连接池连接。现在先分类（总预算 8 秒），再一次性落库。
    pre_kind: dict[int, str | None] = {}
    import time as _time

    classify_deadline = _time.monotonic() + SYNC_CLASSIFY_BUDGET_S
    for i, m in enumerate(messages):
        role = (m.get("role") or "HR").strip()
        text = (m.get("text") or "").strip()
        if role == "我":
            continue
        if (ap_store.is_platform_notice(text) or ap_store.is_platform_auto_greeting(text)
                or chat_rules.is_ui_noise(text)):
            continue
        try:
            pre_kind[i] = await _classify_hr_reply(text, deadline=classify_deadline)
        except Exception:  # noqa: BLE001 - 识别失败按普通回复兜底
            logger.exception("HR 请求识别失败（忽略）")
            pre_kind[i] = "reply"

    with get_pool().connection() as conn:
        job_id = _match_job_id(conn, payload.job_title)
        if job_id is None and payload.job_title:
            # 库里没有这个岗位：建一条骨架记录，让聊天和工作台有地方挂。
            # 只存标题不做 LLM 抽取，所以不花钱
            job_id = _ensure_skeleton_job(conn, payload.job_title)
            logger.info("聊天同步自动建档 job=%s title=%s", job_id, payload.job_title)

        # 我们自己发出去的话（2026-12-18 修）
        #   实测：点「立即沟通」后 BOSS 会自动替我们发出一句默认招呼语
        #   「您好，可以占用您一点时间，我想进一步了解一下这个职位」，
        #   扩展把它读成了 role=HR → 后端当成"HR 回复了" → 4 条 hr_action 待确认，
        #   全部是假 HR 回复。
        #   现在按两条规则纠回来：① 平台默认招呼语模板；② 我们给这个岗位真正发出去过的话术。
        #   2026-12-18 复核 P1-4：只取已发送（sent/partial）的 greet 话术 + 已记录的「我」消息，
        #   未发送/失败/跳过的话术不算 —— 没发出去的话不可能出现在聊天里。
        own_messages: set[str] = set()
        if job_id is not None:
            try:
                rows = conn.execute(
                    "SELECT message FROM greet_queue WHERE job_id = %s "
                    "AND status IN ('sent','partial') AND message IS NOT NULL",
                    (job_id,),
                ).fetchall()
                own_messages = {str(r[0]).strip() for r in rows if r and r[0]}
                rows = conn.execute(
                    "SELECT content FROM chat_log WHERE job_id = %s AND role = '我'",
                    (job_id,),
                ).fetchall()
                own_messages |= {str(r[0]).strip() for r in rows if r and r[0]}
            except Exception:  # noqa: BLE001 - 查不到话术不影响同步
                logger.debug("读取 greet_queue 话术失败（忽略）", exc_info=True)

        saved = 0
        added_hr = 0
        added_me = 0
        last_hr = ""
        skipped_notice = 0
        for i, m in enumerate(messages):
            role = (m.get("role") or "HR").strip()
            text = (m.get("text") or "").strip()
            # 平台系统提示（【求职护航提示】等）和聊天页 UI 按钮文案不是 HR 说的话：
            # 不写进聊天记录、不计数、更不会生成 hr_action（2026-12-17 修 / 12-18 补 UI 噪音）
            if role != "我" and (ap_store.is_platform_notice(text) or chat_rules.is_ui_noise(text)):
                skipped_notice += 1
                continue
            # 自己发出去的（平台默认招呼语 / 我们的 greet 话术）被读成 HR → 纠回「我」
            if role != "我" and _looks_like_our_message(text, own_messages, ap_store):
                logger.info("聊天同步：把疑似 HR 的自身消息改判为「我」：%r", text[:50])
                role = "我"
            cur = conn.execute(
                """
                INSERT INTO chat_log (platform, page_url, job_title, job_id, role, content)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (platform, coalesce(job_title, ''), role, content) DO NOTHING
                """,
                (payload.platform, payload.page_url, payload.job_title, job_id, role, text),
            )
            if cur.rowcount:
                saved += cur.rowcount
                # 按角色分开计数：只有 HR 新说的才值得弹通知。
                # 混在一起的话，用户自己刚打完一句话也会触发一条「HR 有新消息」，
                # 通知一旦误报过两次，就再没人会点它了
                if role == "我":
                    added_me += 1
                else:
                    added_hr += 1
                    last_hr = text
                    # HR 回复（非拒绝/不匹配）与要简历/电话/微信/约面试都进「等你同意」，不自动回复/答应
                    try:
                        kind = pre_kind.get(i)
                        if kind:
                            ap_store.add_hr_action(
                                conn, job_id=job_id, job_title=payload.job_title,
                                page_url=payload.page_url, kind=kind, hr_text=text,
                            )
                    except Exception:  # noqa: BLE001 - 识别失败不影响同步本身
                        logger.exception("HR 请求识别失败（忽略）")
        conn.commit()
        total = conn.execute(
            "SELECT count(*) FROM chat_log WHERE job_id = %s",
            (job_id,),
        ).fetchone()[0] if job_id else 0

    if saved:
        logger.info(
            "聊天记录同步 platform=%s job=%s 新增 %d/%d（HR %d）",
            payload.platform, job_id, saved, len(messages), added_hr,
        )
    return {
        "saved": saved,
        "total": int(total),
        # 下面三个字段只服务于「要不要提醒」这一个判断。
        # 扩展拿不到它们就只能靠"有新增"来弹窗，而"有新增"里有一半是自己发的话
        "added_hr": added_hr,
        "added_me": added_me,
        "last_hr": last_hr[:120],
        "job_title": payload.job_title,
        "skipped_notice": skipped_notice,
    }


@router.get("")
async def list_chat_logs(
    job_id: int,
    # 负数 limit 会让 PostgreSQL 直接报错
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """工作台用：这个岗位关联的聊天记录，按同步顺序正序展示。"""
    with get_pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT role, content, synced_at
              FROM chat_log
             WHERE job_id = %s
             ORDER BY id
             LIMIT %s
            """,
            (job_id, limit),
        ).fetchall()
    return {
        "count": len(rows),
        "items": [
            {
                "role": r[0],
                "content": r[1],
                "synced_at": r[2].isoformat() if r[2] else None,
            }
            for r in rows
        ],
    }
