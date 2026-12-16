"""ChatAgent：唯一面向用户的对话入口；PlanAgent 负责拆意图与分发任务。

分层（见 docs/design-decisions.md 十二.4）
    ChatAgent 只对话，不算数 —— 理解用户、澄清缺口、汇报结果。
    PlanAgent 把意图拆成确定的任务序列交给能力模块执行。

    意图拆解用一次模型调用（输出槽位更新与是否需要澄清），
    **任务执行本身是确定性代码**：检索、匹配、排序全走已有规则与向量，
    不让模型即兴发挥。agent 的自主循环必须有出口 —— 这里出口就是
    "意图清楚就执行，不清楚就只问一句"。

上下文处理
    每轮上下文 = 结构化槽位 + 最近 8 条对话 + 本轮工具结果。
    岗位 JD 这类大对象不进上下文，只进 job_id，前端按需加载。
    全量回放会让上下文随会话线性膨胀（之前算过：全量岗位就 305K token）。
"""

from __future__ import annotations

import logging

from ..config import settings
from ..db import conversation_repo
from ..db import repo
from ..discover import agent as discover_agent
from ..memory import episode as episode_mem
from ..memory import extract, profile_repo, writer
from ..db import match_repo
from ..db.pool import get_pool
from ..llm.deepseek import chat_json, parse_json_object
from ..match.engine import Decision, rank
from ..match.semantic import build_evidence_items, embed, cosine
from ..match.domain_vocab import expand_query
from ..match.semantic_judge import align_skills

logger = logging.getLogger(__name__)

PLAN_SYSTEM_PROMPT = """你是求职助手的规划器。根据用户消息和会话状态，输出 JSON 对象（不要解释）：

{
  "intent": "用户想找的岗位方向，一句话概括；这轮没表达新意图就沿用已有意图，填 null 表示无变化",
  "cities": ["目标城市"...],
  "resume_id": 数字或 null,
  "clarify": "缺少关键信息时，先问用户的一句话；信息足够执行检索则填 null",
  "chat": "不需要检索时（闲聊、追问、感谢），给一句直接回复；需要检索则填 null",
  "action": "用户要求你**主动出去找新岗位**（如「帮我主动去官网找岗位」「自动搜一搜各公司官网有没有新岗位」）时填 "discover"；只查现有岗位库不填。与其他字段的关系：action=discover 优先执行，此时 clarify/chat 都填 null",
  "profile_updates": [
    {"key": "槽位名", "op": "replace|add|remove", "value": 值,
     "modality": "exclusive|additive|tentative", "evidence": "用户原话片段"}
  ]
}

判定标准：
- 用户表达了岗位方向（如"想找 agent 相关的"）或目标城市，就更新对应字段。
- intent 只有一个字段，装不下就概括成"XX 方向"。
- intent 来源（按优先级）：① 用户本轮消息里明确说的方向；② 会话槽位里已有的 intent；
  ③ **最近几轮对话里明确讨论过的方向**——包括你自己上一轮回复里确认过的方向
  （你刚答过「存储方向挺稳的」，用户接着问「有什么合适的岗位」，就该按存储搜）。
  仍然排除：【过往结论】这类召回背景是**跨会话的旧记忆**，用户本轮和最近几轮
  都没提到它时，不能直接当意图——宁可 clarify 问一句（问句里可以带旧方向作为选项）。
- 用户让你**主动出去找新岗位**（"帮我主动找""自动去各公司官网看看有没有新岗位"）
  → action 填 "discover"，clarify 与 chat 都填 null。**这条优先于"缺方向就 clarify"**：
  主动搜索不依赖方向 —— 没有方向也直接执行，抓回来的岗位按画像与城市筛；
  召回背景里有旧方向同样不妨碍执行。
- 走 chat 出口时，如果用户消息里出现了**明确的岗位方向**（如「存储方向怎么样」「AI Agent 岗有前景吗」），
  **必须同时把 intent 填上**——这是在积累上下文：下一轮用户说「有什么合适的岗位」时才能直接按
  这个方向搜，不用重说一遍。只回话不填 intent，等于把用户刚说的方向弄丢了（实战抓到过）。
- **只要 intent 有了就足够执行检索**，城市留空表示"不按城市限制"，clarify 填 null。
  不要因为用户没说城市就反问 —— 用户问的是方向，先把方向上的岗位捞给他看，
  城市的事可以在结果里说明（"这几个在佛山，你设的是深圳"）。
- 只有当 intent 和历史槽位里都没有岗位方向时才 clarify，问"想找什么方向的岗位"。
- 用户在追问上次的结果、说谢谢、闲聊时，chat 给一句自然回复，clarify 填 null。
- 与求职无关的请求（写代码、讲算法题、常识问答、闲聊话题）：chat 用一句话回应
  并拉回求职主题，**不执行任务本身**——不写代码、不给步骤、不展开解释，
  控制在 60 字以内。用户问"帮我写个快排"，正确回应是"代码不归我管，不过刷题
  是为了找工作吧？目前简历和方向要不要帮你看看"，而不是真的写快排。

profile_updates 只记**需要长期记住的求职偏好**，没有就填空数组 []：
- key 只能取：cities / job_nature / salary_floor / edu_level / work_auth /
  target_roles / hard_constraints / excluded_companies /
  accept_outsourcing / accept_relocation
- modality：exclusive 排他（"只找""不考虑""以后都"）；additive 补充
  （"也可以""都行"）；tentative 不确定（"可能""也许""听说"）
- evidence 必须是用户原话片段，不要自己组织语言
- 临时条件不记："这次先看看深圳的" ≠ 长期只要深圳
- 对岗位的评论、提问、闲聊都不算偏好（"这个岗位怎么样""简历怎么改"）
- 槽位语义容易混，按这个来：target_roles 是倾向的公司类型（大厂/国企/研究院），
  hard_constraints 是对工作条件的要求（双休/不加班/五险一金），
  work_auth 是届别与应届身份，edu_level 是学历
- 自我介绍里的客观信息也算（"我是 2028 届本科" → work_auth 2028、edu_level 本科）
- 用户说完"记住了"时，除了 chat 回一句，**必须同时在 profile_updates 里
  给出对应的槽位变更** —— 只说记下了、不写数据，等于骗人"""

REPLY_SYSTEM_PROMPT = """你是求职助手的对话回复。基于给定的检索结果写一段自然回复。

要求：
1. 直接回应用户这轮的问题，先给结论（找到几个、最值得看哪个），再列岗位。
2. 每个岗位一行：「岗位名（城市，分数）— 亮点或差距」，最多列 5 个。
3. 不要在回复文本里贴任何 URL —— 投递入口会以链接卡片展示，回复里说"点卡片上的去投递"即可。
4. 不要编造任何结果里没有的信息。没有就说没有，并说明差在哪。
5. 控制在 250 字以内。
6. 如果给了「方向对但投不进去的岗位」，用一行说清它为什么不行（城市不符 / 技能差几项），
   并给一句可执行的建议（改城市设置 / 补哪一项）。**不要混进推荐列表里**，
   也不要因为它出现了就以为可以投。
6a. 注意「属于用户这个方向的有几个」。如果是 0，第一句必须直说
   「这个方向暂时没有能投的」，后面列的岗位要标成「方向不同、但你能投」，
   **不能用"最值得看""建议优先"这类推荐语气** —— 用户问的是产品岗，
   递过去的 Java 岗再高分也不是答案。
7. 只输出 JSON 对象：{"reply": "你的回复内容"}，不要 Markdown 代码块。"""


def _job_doc(job: dict) -> str:
    parts = [job.get("title") or "", job.get("city") or ""]
    parts += [str(s) for s in (job.get("must_have_skills") or [])]
    parts += [str(s) for s in (job.get("nice_to_have_skills") or [])]
    return " ".join(p for p in parts if p)


async def _semantic_alignment_with_status(
    profile: dict, jobs: list[dict], prefs: dict | None = None
) -> tuple[dict, bool]:
    """语义判定：向量召回候选对，模型逐对裁定。返回 (结果, 是否异常降级)。

    prefs 要传：语义层的候选池按同一套硬约束预检过滤。
    """
    if not settings.enable_semantic:
        return {}, False
    try:
        return await align_skills(profile, jobs, prefs=prefs), False
    except Exception as exc:  # noqa: BLE001
        logger.warning("语义判定失败，本次仅用规则匹配：%s", exc)
        return {}, True


async def _semantic_alignment(profile: dict, jobs: list[dict], prefs: dict | None = None) -> dict:
    """旧签名保留。"""
    res, _ = await _semantic_alignment_with_status(profile, jobs, prefs)
    return res


def _pick_resume(profiles: dict[int, dict], intent: str, default_id: int | None = None) -> tuple[int | None, dict]:
    """多份简历时选哪份来算匹配。

    优先级（2026-11-08 真实使用模拟发现的缺陷）：**用户标记的主简历 > 语义相似 > 最新**。
    原来纯按"意图 × 简历证据"的向量相似度选，实测选错了：库里同时有测试样例
    （sample_resume.pdf，Go/K8s/Kafka 模板）和真实主简历（Java/Spring Boot 21 项），
    样例的技能词表恰好和"后端"语义更近，于是对话链路全程用样例算缺口 ——
    而工作台用的是主简历，同一份岗位两处看到两套"你缺什么"。主简历是用户
    明确的意思表示，它的优先级高于任何自动推断；语义选择只在没有主简历时兜底。
    """
    if not profiles:
        return None, {}
    if len(profiles) == 1:
        resume_id = next(iter(profiles))
        return resume_id, {"reason": "库里只有这一份"}
    if default_id and default_id in profiles:
        return default_id, {"reason": "用你标记的主简历"}
    if not intent:
        first = max(profiles)
        return first, {"reason": "未指定方向，默认用最新一份"}
    evidence = [" ".join(build_evidence_items(p)[:8]) for p in profiles.values()]
    vectors = embed([intent] + evidence)
    if vectors is None:
        first = max(profiles)
        return first, {"reason": "语义模型不可用，默认用最新一份"}
    intent_vector = vectors[0]
    best_id, best_score = None, -1.0
    for resume_id, vector in zip(profiles, vectors[1:]):
        score = cosine(intent_vector, vector)
        if score > best_score:
            best_id, best_score = resume_id, score
    return best_id, {"reason": "按意图与简历内容的语义相关度选出（未设主简历）", "similarity": round(best_score, 3)}


# 召回层参数
RECALL_LIMIT = 25          # 向量候选上限：够覆盖"方向像"的全部，又不至于让判定层白跑
RECALL_MAX = 40            # 候选总数上限（字面 + 向量并集后）
# 硬上限：字面命中可能极宽（问「开发」命中半库），防止候选多到打分阶段变慢。
# 定 80 的依据：库容 191 时，「后端实习」字面命中 61 个，
# 而真正方向对的是 21 个 —— 80 足够容下宽召回，又不至于整库进打分。
RECALL_HARD_CAP = 200
BLOCKED_MIN_SIM = 0.55     # 「方向对但投不进」里，非字面命中的至少要这么像才算同方向


# 切片段时丢掉的词：它们是"话题词"不是"方向词"，
# 留着会让「岗位」「工作」这种词命中一切标题
STOP_FRAGMENTS = {"岗位", "工作", "职位", "机会", "方向", "相关", "一个", "什么"}


def _fragments(*texts: str) -> list[str]:
    """把意图切成 2~4 字的片段，用于字面匹配。

    为什么不能整串比：意图常常是组合词（"后端实习"），而标题是"Java开发实习生"。
    整串匹配一个都命中不了 —— 实测「后端实习」只能召回 8/13 个开发实习岗。
    切成片段后，"后端" 和 "实习" 都能命中，召回补齐到 13/13。

    2 字片段会产生 "端实" 这种无意义组合，但它们几乎不会出现在真实标题里，
    所以不会带来误召回；真正起作用的是 "后端""实习" 这些实词。
    """
    out: list[str] = []
    for text in texts:
        raw = "".join(ch for ch in str(text or "") if ch.isalnum())
        if len(raw) >= 2:
            out.append(raw)
        for n in (2, 3, 4):
            for i in range(max(0, len(raw) - n + 1)):
                frag = raw[i:i + n]
                if len(frag) == n and frag not in STOP_FRAGMENTS:
                    out.append(frag)
    return list(dict.fromkeys(out))


def _recall_candidates(
    intent: str, queries: list[str], jobs: list[dict]
) -> tuple[list[dict], dict]:
    """按方向捞候选，**完全不看简历**。

    召回层负责"方向相关"而不是"能不能投"：城市/学历/经验由判定层处理，
    否则方向对但投不进的岗位会凭空消失。字面命中按片段权重 + 语义相似度排序，
    再截断；宽泛的「实习」「开发」不再把精确方向岗位挤出候选集。
    """
    if not jobs:
        return [], {"total": 0, "lexical": 0, "vector": 0, "terms": []}
    terms = [t for t in [intent, *(queries or [])] if t and len(t) >= 2]
    frags = _fragments(*terms)
    raw_terms = ["".join(ch for ch in str(t) if ch.isalnum()) for t in terms]
    generic_frags = {"实习", "开发", "工程师", "岗位", "职位", "工作"}
    # 方向提示词：避免「后端实习」只靠泛化片段"实习"把所有实习岗同权排在一起，
    # 导致开发/后端类实习被 id 顺序挤出截断。
    direction_rules = (
        (("后端", "服务端"), ("后端", "服务端", "java", "python", "go", "golang", "devops",
                              "开发", "研发", "测试开发", "全栈", "ai", "agent", "软件", "数据")),
        (("前端", "web"), ("前端", "web", "react", "vue", "h5", "全栈", "开发", "javascript", "typescript")),
        (("数据", "算法", "机器学习", "ai"), ("数据", "算法", "机器学习", "深度学习", "大模型", "llm",
                                              "nlp", "cv", "python", "开发", "ai", "agent")),
        (("测试", "测开", "qa"), ("测试", "测开", "qa", "自动化", "质量", "开发", "python", "java")),
        (("产品",), ("产品", "pm", "产品经理", "产品运营")),
    )
    hint_bonus = 0.0
    low_intent = " ".join(terms).lower()
    for triggers, hints in direction_rules:
        if any(tr.lower() in low_intent for tr in triggers):
            hint_bonus = 10.0
            break
    hint_words = []
    for triggers, hints in direction_rules:
        if any(tr.lower() in low_intent for tr in triggers):
            hint_words = [h.lower() for h in hints]
            break

    def _title_score(title: str) -> float:
        t = "".join(ch for ch in str(title or "") if ch.isalnum())
        if not t: return 0.0
        score = 0.0
        for term in raw_terms:
            if term and term in t:
                score += 80 + 20 * len(term)
                break
        for f in frags:
            if f in t:
                w = float(len(f) * len(f))
                if f in generic_frags: w = max(1.0, w * 0.35)
                score += w
        low_t = str(title or "").lower()
        if hint_words and any(h in low_t for h in hint_words):
            score += hint_bonus
        return score
    sims = _semantic_order(intent, queries or [], jobs)
    title_scores = {int(j["job_id"]): _title_score(j.get("title") or "") for j in jobs}
    lexical_ids = [int(j["job_id"]) for j in jobs if frags and any(f in str(j.get("title") or "") for f in frags)]
    by_sim = sorted(jobs, key=lambda j: -sims.get(int(j["job_id"]), 0.0))
    vector_ids = [int(j["job_id"]) for j in by_sim[:RECALL_LIMIT]]
    keep = list(dict.fromkeys([*lexical_ids, *vector_ids]))
    if len(keep) > RECALL_MAX:
        lexical_set = set(lexical_ids)
        lexical_kept = sorted(
            [jid for jid in keep if jid in lexical_set],
            key=lambda jid: (-(title_scores.get(jid, 0.0) + sims.get(jid, 0.0) * 30.0), -sims.get(jid, 0.0)),
        )
        vector_only = [jid for jid in keep if jid not in lexical_set]
        vector_only.sort(key=lambda jid: -sims.get(jid, 0.0))
        keep = lexical_kept + vector_only[: max(RECALL_LIMIT, RECALL_MAX - len(lexical_kept))]
        if len(keep) > RECALL_HARD_CAP:
            keep = keep[:RECALL_HARD_CAP]
    keep_set = set(keep)
    selected = [j for j in by_sim if int(j["job_id"]) in keep_set]
    selected_ids = [int(j["job_id"]) for j in selected]
    union_count = len(dict.fromkeys([*lexical_ids, *vector_ids]))
    return selected, {
        "total": len(jobs), "lexical": len(lexical_ids), "vector": len(vector_ids),
        "lexical_ids": lexical_ids, "vector_ids": vector_ids, "selected_ids": selected_ids,
        "truncated": union_count > len(selected), "union_count": union_count,
        "terms": terms[:5], "fragments": frags[:20],
    }

def _semantic_order(intent: str, queries: list[str], jobs: list[dict]) -> dict[int, float]:
    """意图 + 扩展词 对岗位文档的向量相似度，用于在规则分之外看"方向对不对"。"""
    queries = [q for q in [intent, *queries] if q]
    if not queries or not jobs:
        return {}
    # 标题缺失的岗位会拼出空文档：空文档的向量没有意义，直接跳过
    docs = [(j, _job_doc(j)) for j in jobs]
    docs = [(j, d) for j, d in docs if d]
    if not docs:
        return {}
    vectors = embed(queries + [d for _, d in docs])
    if vectors is None:
        return {}
    query_vectors = vectors[: len(queries)]
    out: dict[int, float] = {}
    for (job, _), vector in zip(docs, vectors[len(queries):]):
        out[int(job.get("job_id") or 0)] = round(
            max(cosine(q, vector) for q in query_vectors), 4
        )
    return out


async def _expand_queries(intent: str, profile: dict | None, used_llm: bool) -> tuple[list[str], bool]:
    """查询扩展：词表优先，词表没命中才用模型。返回 (扩展词列表, 是否用了模型)。"""
    vocab = expand_query(intent)
    if vocab:
        return vocab, False
    if used_llm or not intent:
        return [], used_llm
    skills: list[str] = []
    if profile:
        for skill in profile.get("skills") or []:
            name = skill if isinstance(skill, str) else skill.get("name")
            if name:
                skills.append(str(name))
    try:
        result = await chat_json(
            "你是检索词扩展器。给定求职意图与候选人技能，输出 JSON："
            '{"variants": ["用于检索岗位的扩展词", ...]}。'
            "只输出 3-8 个与意图同方向、不同措辞的词，不要解释。",
            f"意图：{intent}\n技能：{'、'.join(skills[:12])}",
            what="查询扩展",
            max_tokens=600,
        )
        payload = parse_json_object(result.text, what="查询扩展")
        variants = [str(v) for v in payload.get("variants") or [] if str(v).strip()][:8]
        return variants, True
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询扩展失败，跳过：%s", exc)
        return [], used_llm


async def handle_message(
    user_text: str,
    conversation_id: int | None,
    notify=None,
) -> dict:
    """处理一轮用户消息：拆意图 → 执行 → 回复。全部落库。

    notify 是可选的异步回调，执行过程中每完成一步就推一条人话进度，
    供流式接口实时展示。不传就是旧行为（一次性返回）。

    进度事件带时间戳（2026-12-14 加）
        用户原话：「我调用一个长任务我就会想知道 agent 现在到哪里了、
        用时多少」。光有文字标签回答不了"用时多少"，所以每条事件带
        elapsed_ms（距本轮开始）和 step_ms（这一步花了多久）。
        前端据此画阶段耗时条，也让"哪一步慢"在界面上直接可见。
    """
    import time as _time

    steps: list[str] = []
    timings: list[dict] = []
    _t0 = _time.monotonic()
    _last = _t0

    async def step(label: str) -> None:
        nonlocal _last
        now = _time.monotonic()
        steps.append(label)
        timings.append({
            "label": label,
            "elapsed_ms": int((now - _t0) * 1000),
            "step_ms": int((now - _last) * 1000),
        })
        _last = now
        if notify is not None:
            try:
                await notify(label, timings[-1])
            except TypeError:
                # 兼容只收一个参数的旧回调
                try:
                    await notify(label)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 - 进度推送失败不影响主流程
                pass

    user_text = (user_text or "").replace("\x00", "").strip()
    if not user_text:
        return {"error": "消息为空"}

    # ---- 多目标请求分流 ----
    # 用户可能在一句话里提多件事（查岗 + 没有就抓 + 改简历 + 记偏好）。
    # 单目标路径（一次规划定一个出口）处理不了，实测会撞到 clarify：
    #   「先帮我查深圳有没有适合我的岗位…然后如果库里没有就主动发现…」
    #   → route=clarify，回复「想找什么方向的岗位？」，六件事一件没做。
    # 这里先判断，命中就走多步执行器；没命中走原来的路径（行为不变）。
    # ---- 一句话拆多件事（2026-12-16 长对话第 5 轮修）----
    #
    #   用户说：「那外包的就别投了，还有今天打招呼帮我多打 10 个」
    #   旧代码三段 if 各自 return，命中第一段（约束）就返回了 —— 第二件事
    #   「今天多打 10 个」被丢掉，而且约束的 scope 按**整句**判，被半句里的
    #   「今天」污染成"只对今天生效"。
    #
    #   现在：先按半句切开（understand.split_halves），每个半句独立识别，
    #   然后**逐条执行**，最后把每条的结果拼成一句回复。
    #   有一条识别出来就返回（不再走普通对话）；一条都没有就继续往下走。
    try:
        from ..agent import understand
        from ..agent import state as _bb
        from ..autopilot import settings as ap_settings

        _items = understand.classify(user_text)
    except Exception:  # noqa: BLE001 - 识别失败不影响主流程
        logger.exception("多意图识别失败，回退常规处理")
        _items = []

    if _items:
        _replies: list[str] = []
        _routes: list[str] = []
        _missions: list = []
        with get_pool().connection() as conn:
            for _it in _items:
                if _it["kind"] == "constraint":
                    try:
                        _m = _bb.apply_constraint(conn, _it["constraint"], _it["half"])
                        _replies.append(_m)
                        _routes.append("constraint")
                    except Exception:  # noqa: BLE001
                        logger.exception("写入约束失败")
                elif _it["kind"] == "setting":
                    try:
                        _res = ap_settings.apply_intent(conn, _it["setting"], note=_it["half"][:200])
                        _replies.append(_res["message"])
                        _routes.append("settings")
                    except Exception:  # noqa: BLE001
                        logger.exception("写入设置失败")
                elif _it["kind"] == "mission":
                    try:
                        from ..autopilot import api as ap_api

                        _res = await ap_api.create_mission(ap_api.MissionReq(text=_it["half"]))
                        _parts = "、".join(
                            f"{m['city']}{m['direction']} {m['count']} 个" for m in _res["missions"]
                        )
                        _fr = _res.get("first_round") or {}
                        _ext = _res.get("extension") or {}
                        _replies.append(
                            f"投递任务已交给 Autopilot：{_parts}。"
                            f"库里先挑出 {_fr.get('queued', 0)} 个合适的去打招呼，"
                            + ("不够的让浏览器扩展去 BOSS 继续搜。" if _ext.get("online")
                               else "扩展上线后会去 BOSS 继续搜。")
                        )
                        _routes.append("mission")
                        _missions.extend(_res["missions"])
                    except Exception:  # noqa: BLE001
                        logger.exception("创建投递任务失败")
            if not conversation_id:
                conversation_id = conversation_repo.create(conn, user_text[:30] or None, {})
            conversation_repo.add_message(conn, conversation_id, "user", user_text)
            conversation_repo.add_message(conn, conversation_id, "assistant", "\n".join(_replies))
            conn.commit()
        await step("已处理 " + str(len(_replies)) + " 件事")
        _route = _routes[0] if len(_routes) == 1 else "multi_intent"
        return {
            "reply": "\n".join(_replies),
            "conversation_id": conversation_id,
            "jobs": [],
            "steps": steps,
            "timings": timings,
            "route": _route,
            "intents": _routes,
            "missions": _missions,
        }

    from .planner import detect_multi_goal

    if detect_multi_goal(user_text):
        try:
            return await _handle_multi_goal(user_text, conversation_id, steps, step, timings)
        except Exception as exc:  # noqa: BLE001 - 多步失败要能退回单目标
            logger.exception("多步执行失败，回退单目标路径")
            await step(f"多步执行出错（{type(exc).__name__}），回退常规处理")

    with get_pool().connection() as conn:
        if conversation_id:
            conv = conversation_repo.get(conn, conversation_id)
            if conv is None:
                conversation_id = None
        if not conversation_id:
            conversation_id = conversation_repo.create(
                conn, user_text[:30] or None, {}
            )
            conn.commit()
        conv = conversation_repo.get(conn, conversation_id)
        slots: dict = dict(conv.get("slots") or {}) if conv else {}
        history = conversation_repo.recent_window(
            conn, conversation_id, settings.history_window_turns * 2
        )

        # 求职偏好：每次都要加载（它是唯一权威，且体量很小）
        try:
            prof = profile_repo.get_flat_profile(conn)
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取画像失败（忽略）：%s", exc)
            prof = {}

        # 情节记忆：**只在会话开场召回一次**，结果存进 slots。
        # 每轮重新召回会让 prompt 前缀一直变，服务端 KV Cache 全部失效 ——
        # 而一次会话通常只有一个主题，开场召回一次完全够用
        if not slots.get("recall_block") and not history:
            try:
                episodes = episode_mem.recall(conn, user_text, top_k=settings.recall_top_k)
                block = episode_mem.build_recall_block(episodes)
                if block:
                    slots["recall_block"] = block
                    conversation_repo.update_slots(conn, conversation_id, slots)
                    conn.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("情节召回失败（忽略）：%s", exc)

    # ---- 事实类问答：查真实数据回答，不凭感觉编（2026-12-16 阶段 3）----
    #
    #   长对话实测 3 轮答错，根子都是「答案在库里但没去查」：
    #     第 6 轮「推荐里有没有资深岗」→ 凭感觉说"没有"
    #     第 7 轮「总结设置/进度」→ 说"今天多打 10 个"（没改过），没提今天已发 10 个
    #     第 4 轮「第二个还差什么」→ 反问用户想按哪个改
    #   这里在 PlanAgent 之前先尝试用真实数据回答；认不出的问题返回 None
    #   走下面对话流程。不调模型（查表就能答的事，调模型只会让它自由发挥）。
    try:
        from ..agent import answer as _answer

        _ans = _answer.try_answer(user_text, conversation_id=conversation_id, slots=slots)
    except Exception:  # noqa: BLE001
        logger.exception("事实问答异常，回退常规对话")
        _ans = None
    if _ans:
        try:
            with get_pool().connection() as conn:
                conversation_repo.add_message(conn, conversation_id, "user", user_text)
                conversation_repo.add_message(conn, conversation_id, "assistant", _ans["reply"])
                conn.commit()
        except Exception:  # noqa: BLE001 - 落库失败不影响回复
            logger.exception("事实问答落库失败（忽略）")
        await step("已查询真实数据")
        return {
            "reply": _ans["reply"],
            "conversation_id": conversation_id,
            "jobs": [],
            "steps": steps,
            "timings": timings,
            "route": _ans.get("route") or "answer",
            "trace": {"route": _ans.get("route") or "answer", "degraded": []},
        }

    # ---- PlanAgent：拆意图（一次模型调用） ----
    await step("理解你的需求…")
    # 求职偏好也进规划阶段：原来规划器看不到偏好，用户说过"以后只找佛山"
    # 它也只会看本轮消息和槽位，导致每次都要靠 clarify 再问一遍。
    # 画像在 prompt 里排第二段（稳定度仅次于召回背景），不会打碎缓存。
    plan_user = _render_plan_prompt(
        profile_block=_profile_block(prof),
        recall_block=slots.get("recall_block") or "",
        slots=slots,
        # 历史取满窗口：原来只给 6 条（3 轮），长会话后期早期信息全丢。
        # 稳定度排序已经保证它排在易变内容之前，多给几轮不伤缓存
        history=history,
        user_text=user_text,
        budget_chars=settings.plan_context_budget_chars,
    )
    try:
        plan = await chat_json(
            PLAN_SYSTEM_PROMPT,
            plan_user,
            what="意图规划",
            max_tokens=800,
            # 会话级稳定标识：服务端按 session 路由 prompt cache——
            # 不传则每次随机 uuid，跨轮缓存从未命中（实测对话回复阶段仅 ~16%）
            session_id=f"conv-{conversation_id}",
        )
        plan_data = parse_json_object(plan.text, what="意图规划")
    except Exception as exc:  # noqa: BLE001
        logger.warning("意图规划失败：%s", exc)
        plan_data = {}
        plan_failed = True
    else:
        plan_failed = False

    intent = plan_data.get("intent") or slots.get("intent")
    cities = plan_data.get("cities") or slots.get("cities") or []
    clarify = (plan_data.get("clarify") or "").strip()
    chat_reply = (plan_data.get("chat") or "").strip()
    # discover = 用户要求"主动出去找新岗位"。它是行为出口，与检索互斥：
    # 检索回答"库里有什么"，discover 回答"外面新出现了什么"
    action = (plan_data.get("action") or "").strip().lower()

    # 意图来源合法性由代码判定：意图片段必须能在「本轮消息 + 最近对话」里找到。
    # 最近对话（recent_window）是本会话的上下文——用户说过、或助手回复里确认过的
    # 方向都是合法来源（实战抓到：用户问「存储方向怎么样」、助手答了，下一轮
    # 「有什么合适的岗位」被 clarify 挡住——方向明明就在历史里）。
    # 召回背景（跨会话旧记忆）不在 recent_window 里——从那里脑补的意图仍被拦截
    # （R7 修复不回退）。
    hist_text = " ".join((m.get("content") or "") for m in (history or []))
    intent_source = None
    if intent:
        pieces = _fragments(intent)
        if any(p in user_text for p in pieces):
            intent_source = "user_message"
        elif hist_text and any(p in hist_text for p in pieces):
            intent_source = "history"
        else:
            intent_source = "unknown"
    if intent and not slots.get("intent") and intent_source == "unknown":
        logger.info("意图来源拦截：意图「%s」的片段不在本轮消息与最近对话里，判为召回污染", intent)
        intent = None
        slots.pop("intent", None)
        intent_source = "blocked"
        if not clarify:
            clarify = "想找什么方向的岗位？给我一个关键词就行（后端 / 产品 / 数据分析），我按这个方向去筛。"

    if intent:
        slots["intent"] = intent
    if cities:
        slots["cities"] = cities

    # 意图和历史槽位都没有方向时，不要用一个空意图去检索。
    # 原来的写法会用空意图走完整条管线，把全库按简历分数倒出来 ——
    # 用户问"佛山有什么岗位"，得到的是一堆和他想找的方向无关的岗位，
    # 而真正的答案应该是"你想找什么方向"。
    # action=discover 例外：主动去官网抓新岗位不依赖方向（抓回来按画像筛），
    # 兜底 clarify 若在这里先把 clarify 填上，discover 分支就永远进不去
    # （实测教训：PlanAgent 正确输出了 discover，回复却还是反问方向）
    if not intent and not clarify and not chat_reply and not slots.get("intent") and action != "discover":
        clarify = (
            "想找什么方向的岗位？给我一个关键词就行（后端 / 产品 / 数据分析），"
            "我按这个方向去筛。"
        )
    intent = intent or slots.get("intent")

    plan_note = "意图：" + (intent or "（沿用之前）")
    if cities:
        plan_note += " · 目标城市：" + "、".join(cities)
    await step(plan_note)

    # ---- 画像写入 ----
    # 与 PlanAgent 合并执行：它已经在读用户原话、已经在输出 cities，
    # 顺带抽偏好等于零额外调用、零额外延迟。
    # 单独再调一次 observe() 会让每轮 +2~3 秒（服务商约 6 tok/s），
    # 而记忆写入最大的风险从来不是"抽得慢"，是"压根没运行"。
    memory_note = ""
    pending_note = ""
    scope_note = ""
    # 走 chat / clarify 出口的消息不经过检索分支，也要能返回：
    # 前端和调用方统一读这两个字段，缺了就是另一种 500（收尾处无条件 update）
    direction_payload = {"direction_hits": None, "intent": ""}
    # 结构化 Trace：供评测落盘定位（多路召回 ID 分离 + 截断标记 + 降级标记），不影响前端展示
    trace_payload: dict = {
        "route": "unknown",
        "degraded": ["plan_fallback"] if plan_failed else [],
        "intent_source": intent_source,
    }
    updates = extract.clean_updates(plan_data.get("profile_updates") or [])
    if updates and _is_search_command(user_text):
        kept = [u for u in updates if u.get("key") not in SEARCH_ONLY_KEYS]
        dropped = [u for u in updates if u.get("key") in SEARCH_ONLY_KEYS]
        if dropped:
            # 不写，但要说明白。静默丢弃和写错一样糟：
            # 用户会以为"我说过佛山了，系统应该记得"
            scope_note = "、".join(
                writer.LABELS.get(u.get("key"), u.get("key")) for u in dropped
            )
        updates = kept
    if updates:
        with get_pool().connection() as conn:
            written = writer.apply_actions(conn, updates, conversation_id)
            if written["applied"]:
                # 写完必须重新读一次：本轮的 prefs 和回复都要用新值，
                # 否则用户刚说"只找佛山"，这一轮仍然按旧城市去搜
                prof = profile_repo.get_flat_profile(conn)
        if written["applied"]:
            memory_note = writer.describe(written["applied"])
            await step("已写入画像：" + memory_note)
        elif written["pending"]:
            # pending 原来是个死胡同：裁决说「挂起等用户确认」，但没有任何
            # 地方会去确认，等于「静默丢弃」多绕一步。所以这里把它变成一句
            # 问话 —— 用户回一句「要/不要」就会重新走一遍 L1，
            # 比悄悄丢掉诚实，也比直接写进去安全
            pending_note = "、".join(
                writer.LABELS.get(a.get("key"), a.get("key")) for a in written["pending"]
            )
            await step(f"{len(written['pending'])} 条表述不确定，先挂起")

    # ---- 主动发现：出去官网抓新岗位 ----
    if action == "discover" and not clarify:
        jobs_payload: list[dict] = []
        await step("主动扫描官网招聘源…")
        try:
            # 传 step 而不是原始 notify：discover 的进度也要进 timings，
            # 否则"抓取"这段在界面上的耗时显示为 0（它是长任务里最慢的一段）
            summary = await discover_agent.run_round(trigger="chat", notify=step)
        except RuntimeError as exc:
            # 上一轮还在跑（模块级锁）。如实相告，不假装跑完
            reply = str(exc)
        else:
            reply = discover_agent.format_reply(summary)
            # 对话卡片走第四种类型 discovered：与检索结果的三栏区分开，
            # 徽章显示「官网新发现」，雷达判定到发现页看（同口径）
            jobs_payload = [
                {
                    "job_id": j["job_id"],
                    "title": j["title"],
                    "company": j.get("company"),
                    "city": j.get("city"),
                    "url": j.get("url"),
                    "column": "discovered",
                    "urgent": bool(j.get("urgent")),
                }
                for j in summary.get("new_jobs", [])[:6]
            ]
            slots["last_discover_run"] = summary.get("run_id")
        trace_payload["route"] = "discover"
    # ---- 不需要检索：闲聊/追问 ----
    elif chat_reply and not clarify:
        reply = chat_reply
        jobs_payload: list[dict] = []
        trace_payload["route"] = "chat"
    # ---- 缺关键信息：先问再做，不猜 ----
    # 但 clarify 只在「没有任何可用的持久方向」时合法：槽位里已有 intent 时，
    # 「有什么合适的岗位」这类消息应该直接按已有方向搜——模型输出的 clarify
    # 不能覆盖持久状态（实战抓到：槽位里明明有 intent，回复却反问方向，
    # 用户被迫重说一遍）。真正的新方向冲突会走 intent 更新，不走到这里。
    elif clarify and not slots.get("intent"):
        reply = clarify
        jobs_payload = []
        trace_payload["route"] = "clarify"
    else:
        trace_payload["route"] = "search"
        # ---- 执行检索管道 ----
        with get_pool().connection() as conn:
            profiles = {
                int(r["resume_id"]): r
                for r in _all_profiles(conn)
            }
            jobs = match_repo.list_current_job_profiles(conn)
        await step(f"扫描岗位库（{len(jobs)} 个在库岗位）")


        await step("挑选最相关的简历…")
        # 主简历优先（见 _pick_resume docstring：语义选择曾把测试样例选到真简历前面）
        default_rid = repo.get_default_resume_id(conn)
        resume_id, resume_note = _pick_resume(profiles, intent or "", default_rid)
        if resume_id is None:
            reply = "库里还没有已解析的简历。先在「简历」页上传一份 PDF，我再帮你找岗位。"
            jobs_payload = []
        else:
            profile = profiles[resume_id]
            slots["resume_id"] = resume_id
            slots["resume_note"] = resume_note
            await step(f"选用简历 #{resume_id}（{resume_note.get('reason', '')}）")

            # prefs 从画像装配，不再手写常量。
            # 原来 5 个常量硬编码，其中 accept_internship=False 直接和画像里
            # job_nature="实习" 打架，把整个实习池挡在检索之外 ——
            # 用户说"帮我找佛山的后端实习"，返回的 6 个岗位里一个实习都没有
            prefs = _prefs_from_profile(prof, cities)

            # ---- 第一段：召回（只看方向，不看简历）----
            await step("扩展检索词…")
            queries, used_llm = await _expand_queries(intent or "", profile, used_llm=False)
            if queries:
                await step("扩展检索词：" + "、".join(queries[:6]) + ("…" if len(queries) > 6 else ""))
            else:
                await step("检索词：用原始意图，词表与模型都没有扩展")

            candidate_jobs, recall_meta = _recall_candidates(intent or "", queries, jobs)
            await step(
                f"按方向捞候选：{len(candidate_jobs)} 个"
                f"（全库 {recall_meta['total']}，字面命中 {recall_meta['lexical']}）"
            )

            # ---- 第二段：判定（能不能投），只在候选内做 ----
            await step("语义判定：向量召回 + 模型逐对裁定…")
            semantic, semantic_degraded = await _semantic_alignment_with_status(
                profile, candidate_jobs, prefs
            )
            if semantic_degraded:
                trace_payload["degraded"].append("semantic_judge_fallback")
            await step("匹配打分（学历/城市/性质/技能）…")
            results = rank(profile, candidate_jobs, prefs, semantic)
            sims = _semantic_order(intent or "", queries, candidate_jobs)
            if not sims and candidate_jobs:
                trace_payload["degraded"].append("vector_unavailable")

            # 薪资条件（2026-12-16 长对话第 2 轮修）
            #   用户说「日薪最好 150 以上」，原来这条只写在回复里"结果里没标"，
            #   没有真的过滤 —— 条件被静默忽略。
            #   现在：从本轮原话识别出日薪下限，按 salary_raw 过滤掉明显低于预期
            #   的岗位；薪资未标注的保留（不惩罚信息缺失），并在 step 里如实报数。
            _salary_min = None
            try:
                from ..agent.understand import parse_salary_min
                _salary_min = parse_salary_min(user_text)
            except Exception:  # noqa: BLE001
                _salary_min = None
            _salary_dropped = 0
            _salary_unknown = 0
            if _salary_min:
                from .tools_recall import _parse_salary_monthly

                _floor = _salary_min * 22   # 与 tools_recall 同一换算口径（22 个工作日/月）
                _kept_jobs = []
                for _j in candidate_jobs:
                    _raw = _j.get("salary_raw")
                    _m = _parse_salary_monthly(_raw)
                    if _m is None:
                        _salary_unknown += 1
                        _kept_jobs.append(_j)
                    elif _m < _floor:
                        _salary_dropped += 1
                    else:
                        _kept_jobs.append(_j)
                if _salary_dropped or _salary_unknown:
                    await step(
                        f"按日薪 ≥{_salary_min} 过滤：去掉 {_salary_dropped} 个"
                        + (f"，{_salary_unknown} 个薪资未标注未参与" if _salary_unknown else "")
                    )
                candidate_jobs = _kept_jobs
                results = rank(profile, candidate_jobs, prefs, semantic)
                sims = _semantic_order(intent or "", queries, candidate_jobs)

            passed = [r for r in results if r.decision is not Decision.REJECT]
            await step(f"{len(passed)} 个方向内的岗位能投")

            # cand_by_id 必须在 _in_direction 定义之前赋值：
            # 闭包捕获的是自由变量，Python 只在**调用时**才解析它 ——
            # 语法上不报错，运行到排序那一刻才炸（实测：整条对话 500）。
            # 这类错误 jsdom/单测抓不到，因为没人真的跑过排序路径
            cand_by_id = {int(j.get("job_id") or 0): j for j in candidate_jobs}
            frags = recall_meta.get("fragments") or []

            def _in_direction(r) -> bool:
                title = str((cand_by_id.get(r.job_id) or {}).get("title") or "")
                return any(f in title for f in frags) or sims.get(r.job_id, 0) >= BLOCKED_MIN_SIM

            # 排序：**方向内优先**，方向内再按命中强度 → 决策组 → 分数。
            # 之前的排序只有「决策组 + 分数」，方向权重只有 3 分，跨不过分数差——
            # 实测「找后端实习」时，2 个安全员（分数虚高）和 2 个 Java 全职岗
            # 把 5 个真实习岗全部挤出 top6，返回里一个实习都没有。
            # 用户问的是方向，方向外的岗位分数再高也不是答案；它们可以出现在
            # 列表尾部，但不能占前面的名额。
            #
            # 2026-12-16：方向命中是二值（是/否），导致只靠「实习」2 个字命中的
            # Devops 和命中 27 分的 Agent 岗同档 —— 实测 Devops 85 分排进前三。
            # 改成先按**命中强度**（片段长度和）排：真正对口的在前，只沾边的是同档垫底。
            group_order = {Decision.PASS: 0, Decision.NEED_CONFIRM: 1, Decision.REJECT: 2}

            def _affinity(r) -> int:
                title = str((cand_by_id.get(r.job_id) or {}).get("title") or "")
                return sum(len(f) for f in frags if f in title)

            def _order(r):
                sim = sims.get(r.job_id, 0.0)
                in_dir = _in_direction(r)
                return (0 if in_dir else 1,
                        -_affinity(r) if in_dir else 0,
                        group_order[r.decision], -((r.score or 0) + sim * 10))

            passed.sort(key=_order)
            top = passed[:6]
            direction_hits = sum(1 for r in top if _in_direction(r))

            # ---- 第三段：方向对但投不进的岗位 ----
            # 这一栏是这次改动的重点：原先 REJECT 直接把人筛掉，用户永远不知道
            # "你想去的方向上有 4 个岗位，只是卡在城市/技能"。现在把它们单独列出来，
            # 并带上卡在哪一条。
            # frags / _in_direction / cand_by_id 在上面 fit 栏排序处已定义，
            # 这里直接用同一套判据 —— blocked 栏和 fit 栏必须认同一个"方向"，
            # 否则会出现"同一个岗位在两栏都不属于方向"的自相矛盾
            # cand_by_id 已在上面 fit 排序处定义（那里必须先于 _in_direction）

            # 容量动态：方向内一个能投的都没有时（direction_hits==0），这一栏
            # 就是回复的主角，3 个装不下（库里产品岗有 4 个，实测 86/84/52 挤掉 83）。
            # 正常情况下方向内能投的岗位已在 fit 栏，blocked 只需 3 个补漏
            blocked_max = 5 if direction_hits == 0 else 3
            blocked = sorted(
                (r for r in results if r.decision is Decision.REJECT and _in_direction(r)),
                key=lambda r: (-_affinity(r), -sims.get(r.job_id, 0.0)),
            )[:blocked_max]
            if blocked:
                await step(
                    f"另有 {len(blocked)} 个方向对但卡住的岗位"
                    + ("（这个方向暂时没有能投的，它们是重点）" if direction_hits == 0 else "")
                )

            # 注意：direction_hits 统计的是 top6 里的方向内岗位（见上面排序处）。
            # 统计整个 passed 的话，39 个候选里 20 个方向内，"6 个里 6 个方向内"
            # 和"39 个里 20 个"给模型的信号完全不同，前者才是用户眼前的事实

            await step("整理结果、生成回复…")
            reply, reply_degraded = await _compose_with_status(
                user_text, intent or "", resume_id, top, blocked, sims,
                direction_hits=direction_hits,
                profile_block=_profile_block(prof),
                recall_block=slots.get("recall_block") or "",
                cities_by_id={int(j.get("job_id") or 0): j.get("city") for j in candidate_jobs},
                session_id=f"conv-{conversation_id}",
            )
            # 收尾打点：没有这一条，timings 的最后一项停在"开始生成回复"，
            # 用户看到总耗时 5.0s 而实际等了 9.3s —— 差的那 4.3 秒正是生成回复本身。
            # "用时多少"这个需求的全部意义就是让这段可见（2026-12-14 实测发现）。
            await step("完成")
            by_id = {int(j.get("job_id") or 0): j for j in candidate_jobs}
            jobs_payload = [
                {
                    "job_id": r.job_id,
                    "title": r.title or r.company or "未命名岗位",
                    "company": r.company,
                    "city": (by_id.get(r.job_id) or {}).get("city"),
                    "url": (by_id.get(r.job_id) or {}).get("url"),
                    "score": r.score,
                    "decision": r.decision.value,
                    "semantic_sim": sims.get(r.job_id),
                    "missed_skills": r.missed_skills,
                    # 三栏里的位置。前端据此区分"能投"和"方向对但卡住"，
                    # 不再靠自己猜 decision 的含义
                    "column": "fit",
                    # 方向全不匹配时，fit 栏里这些是"顺带能投"的方向外岗位。
                    # 标在卡片上而不是只放回复文本里：历史消息重放时也要能显示
                    "off_direction": direction_hits == 0 and not _in_direction(r),
                }
                for r in top
            ] + [
                {
                    "job_id": r.job_id,
                    "title": r.title or r.company or "未命名岗位",
                    "company": r.company,
                    "city": (by_id.get(r.job_id) or {}).get("city"),
                    "url": (by_id.get(r.job_id) or {}).get("url"),
                    "score": r.score,
                    "decision": r.decision.value,
                    "semantic_sim": sims.get(r.job_id),
                    "missed_skills": r.missed_skills,
                    "column": "blocked",
                    # 卡在哪，给前端直接显示，不用它自己去读 checks
                    "blockers": [c.detail for c in r.checks if c.decision.value == "reject"][:3],
                }
                for r in blocked
            ]
            slots["last_job_ids"] = [r.job_id for r in top]
            # 顶层带上方向命中数与意图：direction_hits==0 时前端要把 blocked 栏
            # 排到前面，并给 fit 栏的岗位标「不是这个方向」—— 否则用户看到
            # 一排 Java 岗排在产品岗前面，会以为系统又没听懂
            direction_payload = {"direction_hits": direction_hits, "intent": intent or ""}
            trace_payload["recall"] = {
                "total": recall_meta.get("total", 0),
                "lexical_ids": recall_meta.get("lexical_ids") or [],
                "vector_ids": recall_meta.get("vector_ids") or [],
                "selected_ids": recall_meta.get("selected_ids") or [],
                "truncated": bool(recall_meta.get("truncated")),
                "union_count": recall_meta.get("union_count", 0),
                "terms": recall_meta.get("terms") or [],
                "passed_count": len(passed),
                "top_ids": [r.job_id for r in top],
                "blocked_ids": [r.job_id for r in blocked],
                "sims_top": {str(jid): sims.get(jid) for jid in [r.job_id for r in top] + [r.job_id for r in blocked] if jid in sims},
            }
            if reply_degraded:
                trace_payload["degraded"].append("compose_template_fallback")

    # 写入结果必须说出来。用户被告知"记住了"而库里没变，
    # 比干脆不记更糟 —— 预期被建立起来，之后所有判断都建立在错的前提上。
    # 反过来，真的写了也要说，否则用户不知道系统到底记成了什么
    if memory_note and reply:
        reply = f"{reply}\n\n已写入画像：{memory_note}"
    if scope_note and reply:
        reply = f"{reply}\n\n这次的「{scope_note}」我当成这一轮的搜索条件，没写进长期偏好 —— 要长期按它筛就说一句「以后都这样」"
    if pending_note and reply:
        reply = f"{reply}\n\n你提到的「{pending_note}」我不确定是长期要求还是这次的条件，先没写进去。要按它长期筛吗？"

    # ---- 落库 ----
    with get_pool().connection() as conn:
        conversation_repo.add_message(conn, conversation_id, "user", user_text)
        conversation_repo.add_message(
            conn, conversation_id, "assistant", reply, {"jobs": jobs_payload} if jobs_payload else None
        )
        conversation_repo.update_slots(conn, conversation_id, slots)
        conn.commit()

    out = {
        "conversation_id": conversation_id,
        "reply": reply,
        "jobs": jobs_payload,
        "slots": slots,
        "steps": steps,
        # 每步的耗时明细（label / elapsed_ms / step_ms），前端画阶段条用
        "timings": timings or [],
        "trace": trace_payload,
    }
    out.update(direction_payload)
    return out


def _intent_related(a: str, b: str) -> bool:
    """两个检索方向是否还在同一件事上（重规划不许偷偷换方向）。

    判据刻意宽松 —— 这里只需要拦住"完全跑偏"，不拦"放宽同义词"：
      「量子计算」vs「量子 计算 量子算法」 → True（含共同实词）
      「量子计算」vs「CAE C++ 开发」       → False（完全不搭）
      「后端」   vs「Java 后端 服务端」     → True
      「前端」   vs「React 前端」           → True

    做法：按非字母数字切开，取长度 ≥2 的词，看两边有没有交集。
    中文不分词，所以对中文按 2~4 字滑窗取片段。
    """
    def keys(text: str) -> set[str]:
        out: set[str] = set()
        raw = "".join(ch if ch.isalnum() else " " for ch in (text or ""))
        for word in raw.split():
            low = word.lower()
            if len(low) >= 2:
                out.add(low)
            # 中文词再拆 2 字片段（「量子计算」→ 量子/子计/计算）
            if any("\u4e00" <= ch <= "\u9fff" for ch in word):
                for n in (2, 3):
                    for i in range(max(0, len(word) - n + 1)):
                        out.add(word[i : i + n])
        return out

    ka, kb = keys(a), keys(b)
    if not ka or not kb:
        return True  # 信息不足时不拦（保守）
    return bool(ka & kb)


async def _maybe_replan_once(
    plan,
    outcome: dict,
    *,
    user_text: str,
    conversation_id: int | None,
    step,
    timings: list[dict] | None = None,
) -> dict:
    """执行完一轮后，检查「是否该再想一次」，需要时重规划并再跑一轮。

    为什么需要这一步（用户质疑）
        「长任务根本跑不了 我都不知道要这个agent干嘛」

        原实现只在**步骤失败**时调 replan_after_failure，且它刻意不调模型。
        更常见的失败形态是「步骤成功了但结果没用」：
          检索 done，但 direction_hits=0 → tailor 被 run_if 跳过 → 用户白等
          主动发现 done，新岗位入库了，但方向仍无对口 → 同上
        这类情况执行器无法自救 —— 它不知道"0 个对口"意味着该换检索词。

    预算（硬闸，防长任务无限跑）
        只重规划 1 次。理由：
          · 每多一次就多一次模型调用 + 一整轮检索/抓取，用户等不起
          · 实测用户能接受的等待约 2 分钟；一轮全库匹配 + 语义判定就接近这个量
          · 真需要多轮时，交给用户看到结果后再说（对话是连续的）

    失败时行为
        重规划或第二轮执行出任何异常 → 原样返回第一轮结果。
        宁可少做一步，也不能把已经做好的东西弄丢。
    """
    from .planner import Step as PlannerStep
    from .planner import Plan
    from .runtime import Health, should_replan

    timings = timings if timings is not None else []

    # 从 outcome 反推健康度。判据只看结构化字段，不猜文本。
    last_search = outcome.get("last_search") or {}
    direction_hits = last_search.get("direction_hits")
    jobs_count = len(outcome.get("jobs") or [])
    steps_summary = (outcome.get("plan") or {}).get("steps") or []
    any_failed = any(s.get("status") == "failed" for s in steps_summary)
    any_skipped_by_cond = any(
        s.get("status") == "skipped" and "没有方向对口的岗位" in str(s.get("detail") or "")
        for s in steps_summary
    )

    # 健康度定义（2026-12-15 实测修正）
    #
    #   ok       = 没有步骤失败
    #   goal_met = **方向对口**岗位能被用户看到，而不是"有几个能投的"
    #
    #   为什么不能看 jobs_count：
    #     实测跑了「成都量子计算岗」——库里 0 个对口的，但检索仍然返回了
    #     3 个"能投但与量子计算无关"的 AI 岗（因为 direction_hits 只统计
    #     标题命中，而这 3 个是靠向量相似度捞进来的）。
    #     jobs_count=3 让 goal_met 判成 True，重规划没触发，tailor 却被
    #     run_if=has_results 跳过了 —— 结果就是"什么都没做，还告诉用户找到了 3 个"。
    #     真正该看的是"用户要的方向有没有货"。
    #
    #   direction_hits is None 表示工具没给这个字段（旧版本 / 非检索步骤），
    #   此时不阻塞，按达标处理 —— 没有证据就不该判失败。
    direction_ok = direction_hits is None or bool(direction_hits)
    health = Health(
        ok=not any_failed,
        goal_met=direction_ok,
        note=(
            f"方向对口 {direction_hits if direction_hits is not None else '未知'} 个、"
            f"能投 {jobs_count} 个；{'有步骤因条件被跳过' if any_skipped_by_cond else '无跳过'}"
        ),
        unexpected=any_skipped_by_cond,
    )
    if not should_replan(health):
        return outcome

    try:
        await step(f"结果不理想（{health.note}），重新规划一次…")
        from .runtime import _decide, _apply_revision
        from .runtime import Budget, RunState, _replan_payload

        state = RunState(plan=plan, budget=Budget())
        state.history = [
            {"index": s.get("index"), "type": s.get("type"),
             "ok": s.get("status") != "failed",
             "goal_met": s.get("status") == "done",
             "note": str(s.get("detail") or "")[:100]}
            for s in steps_summary
        ]
        decision = await _decide(None, state, health)
        kind = decision.get("kind") or "continue"
        await step(f"重规划判断：{kind}（{decision.get('reason') or '未说明'}）")

        if kind in ("finish", "ask_user"):
            # 不追加步骤，但把结论写进 outcome 让汇总层知道
            outcome = {**outcome, "replan_note": decision.get("reason") or ""}
            if kind == "ask_user":
                outcome = {
                    **outcome,
                    "ask_user": decision.get("question") or "要不要换个方向再找一次？",
                }
            return outcome

        if kind != "revise":
            return outcome

        new_steps = decision.get("steps") or []
        if not new_steps:
            return outcome

        # 代码层硬约束：重规划不许改方向，也不许凭空改简历（2026-12-15 实测）
        #
        #   实测：用户问「成都量子计算岗」，第一轮 0 个对口 → 重规划判 revise
        #   → 第二轮把检索词换成了更宽的方向，捞到 3 个 CAE/C++ 岗
        #   → 然后照着其中一个改了简历。
        #   用户要的是量子计算，拿回来一个 C++ 实习岗的定制简历 ——
        #   这比不做更糟：它假装完成了任务，还消耗了改写成本。
        #
        #   prompt 里已经写了"不许改方向"，但模型不遵守时必须有代码兜底。
        #   判据：
        #     · 方向变了（新 step 的 intent 既不含原 intent 的主词，
        #       也和原 intent 无交集）→ 整条 revise 作废，按 finish 处理
        #     · 原计划里没有 tailor 且第一轮没有对口岗位 → 不许新增 tailor
        original_intent = ""
        for s in plan.steps:
            if s.type == "search":
                original_intent = str(s.args.get("intent") or "")
                break
        cleaned_check = []
        blocked_reason = ""
        for s in new_steps:
            stype = str(s.get("type") or "")
            if stype == "search" and original_intent:
                new_intent = str((s.get("args") or {}).get("intent") or "")
                if new_intent and not _intent_related(original_intent, new_intent):
                    blocked_reason = (
                        f"重规划想把方向从「{original_intent}」换成「{new_intent}」"
                    )
                    break
            if stype == "tailor":
                has_tailor_before = any(x.type == "tailor" for x in plan.steps)
                if not has_tailor_before and not direction_hits:
                    blocked_reason = "重规划想在没有对口岗位的情况下改简历"
                    break
            cleaned_check.append(s)

        if blocked_reason:
            logger.warning("驳回重规划：%s", blocked_reason)
            await step(f"驳回重规划（{blocked_reason}）")
            return {
                **outcome,
                "replan_note": f"没有按原方向找到岗位。{blocked_reason}，已放弃这一轮调整。",
                "replanned": False,
            }
        new_steps = cleaned_check
        if not new_steps:
            return outcome

        # 重规划给出新步骤 → 建一个只含新步骤的计划再跑一轮。
        # 不追加到原 plan 上：原 plan 的步骤都执行过了，混在一起会让
        # should_run 的 depends_on 语义变得难以推理。
        from .planner import _clean_steps

        cleaned = _clean_steps(new_steps)
        if not cleaned:
            return outcome
        for i, s in enumerate(cleaned, start=1):
            s.index = i
            s.run_if = "always"
            s.depends_on = None
        second = Plan(steps=cleaned, goal=plan.goal)
        await step("按重规划执行第二轮…")
        from . import executor as exec_mod

        outcome2 = await exec_mod.execute_plan(
            second, user_text=user_text,
            conversation_id=conversation_id, notify=step,
        )

        # 合并两轮结果：岗位取第二轮（新的），其余保留第一轮的产出
        merged = {**outcome}
        if outcome2.get("jobs"):
            merged["jobs"] = outcome2["jobs"]
            merged["last_search"] = outcome2.get("last_search") or outcome.get("last_search")
        if outcome2.get("blocked"):
            merged["blocked"] = outcome2["blocked"]
        if outcome2.get("tailor"):
            merged["tailor"] = outcome2["tailor"]
        merged["profile_notes"] = list(outcome.get("profile_notes") or []) + list(
            outcome2.get("profile_notes") or []
        )
        merged["lines"] = list(outcome.get("lines") or []) + list(outcome2.get("lines") or [])
        merged["replan_note"] = decision.get("reason") or ""
        merged["replanned"] = True
        return merged

    except Exception as exc:  # noqa: BLE001 - 重规划失败不影响已有结果
        logger.warning("bounded ReAct 重规划失败，沿用第一轮结果：%s", exc)
        return outcome


async def _handle_multi_goal(
    user_text: str,
    conversation_id: int | None,
    steps: list[str],
    step,
    timings: list[dict] | None = None,
) -> dict:
    """多目标请求：规划 → 逐步执行 → 汇总回复。

    模型调用固定 2 次：任务规划 + 汇总回复。
    search / discover / tailor / update_profile 全是确定性代码，
    所以整条链路的调用次数与步骤数无关 —— 这正是「不循环」的含义。

    与单目标路径的区别在于「多了一个条件分支」：
    「库里没有就去官网抓」这类请求必须能按上一步结果决定下一步做不做，
    否则只能靠模型在文本里假装执行过。
    """
    from . import executor as exec_mod
    from .planner import make_plan

    # 1) 规划
    await step("拆解你的需求…")
    ctx = ""
    with get_pool().connection() as conn:
        prof = profile_repo.get_flat_profile(conn)
        if prof:
            ctx = "当前求职偏好：" + "、".join(
                f"{k}={v}" for k, v in prof.items() if v not in (None, "", [], {})
            )
    plan = await make_plan(user_text, context=ctx)
    step_lines = " → ".join(
        f"{s.index}.{s.type}" + (f"({s.run_if})" if s.run_if != "always" else "")
        for s in plan.steps
    )
    await step(f"计划 {len(plan.steps)} 步：{step_lines}")

    # 2) 执行
    outcome = await exec_mod.execute_plan(plan, user_text=user_text,
                                          conversation_id=conversation_id,
                                          notify=step)

    # 2b) bounded ReAct：结果未达标时再想一次（2026-12-15 加）
    #
    #   这是「改进版 ReAct」的接线点。原来的 replan_after_failure 只在
    #   **步骤失败**时处置，而更常见的问题是「步骤成功了，但结果不是用户要的」：
    #     检索跑通了，0 个对口岗位 → 后面改简历被跳过 → 用户什么都没得到
    #     主动发现抓到了新岗位，但新岗位里仍然没有方向对口的
    #   这类"成功但没用"的情况，现在会用 runtime.should_replan 的同一个判据
    #   检查一次，需要时调模型重规划、追加步骤、再跑一遍执行器。
    #
    #   为什么放在 execute_plan 之外而不是重写执行器：
    #     现有执行器的每条分支都有实测依据（Moka 302 重定向、重检索写回、
    #     依赖重排…）。重写等于把这些约束重新验一遍，风险远大于收益。
    #     包一层只影响"要不要再跑一轮"，失败时退回原结果，什么都不丢。
    if settings.enable_bounded_react:
        outcome = await _maybe_replan_once(
            plan, outcome, user_text=user_text,
            conversation_id=conversation_id, step=step,
        )

    # 3) 汇总回复（第 2 次模型调用）
    await step("整理结果…")
    reply = await _compose_multi_reply(user_text, plan, outcome)
    # 收尾打点：让总耗时覆盖到"回复生成完"，否则用户看到的总时长比实际短一大截
    await step("完成")

    # 4) 落库
    jobs_payload = []
    for j in outcome.get("jobs") or []:
        jobs_payload.append({
            "job_id": j.get("job_id"),
            "title": j.get("title"),
            "company": j.get("company"),
            "city": j.get("city"),
            "url": j.get("url"),
            "score": j.get("score"),
            "decision": j.get("decision"),
            "missed_skills": j.get("missed_skills") or [],
            "column": j.get("column") or "fit",
        })
    for j in outcome.get("blocked") or []:
        jobs_payload.append({
            "job_id": j.get("job_id"),
            "title": j.get("title"),
            "company": j.get("company"),
            "city": j.get("city"),
            "url": j.get("url"),
            "score": j.get("score"),
            "decision": j.get("decision"),
            "missed_skills": j.get("missed_skills") or [],
            "column": "blocked",
        })

    cid = conversation_id
    with get_pool().connection() as conn:
        if not cid:
            cid = conversation_repo.create(conn, user_text[:30] or None, {})
            conn.commit()
        conversation_repo.add_message(conn, cid, "user", user_text)
        conversation_repo.add_message(conn, cid, "assistant", reply)
        conn.commit()

    for label in outcome.get("lines") or []:
        if label not in steps:
            pass  # 已经在执行器里逐条推过进度

    return {
        "conversation_id": cid,
        "reply": reply,
        "jobs": jobs_payload,
        "slots": {},
        "steps": steps,
        # timings 由 handle_message 传入；没传时给空数组而不是让这里 NameError。
        # 2026-12-15 实测过这个崩溃：加进度功能时在返回体里写了 timings，
        # 但签名里没有 —— 多步任务跑完全部步骤后在组装返回值时抛 NameError，
        # 被 handle_message 的兜底 except 吞掉并回退单目标路径，
        # 用户看到的是"想找什么方向？"，而实际 4 步全做完了、结果全丢。
        "timings": timings,
        "trace": {
            "route": "multi_step",
            "degraded": [],
            "plan": outcome.get("plan"),
            "tailor": outcome.get("tailor"),
            # bounded ReAct 是否真的重规划过、以及为什么（2026-12-15 加）
            #   这两个字段让"长任务到底有没有自我纠正"变成可观测的；
            #   否则只能靠日志推断，而日志在 SSE 里看不到。
            "replanned": outcome.get("replanned"),
            "replan_note": outcome.get("replan_note"),
            "ask_user": outcome.get("ask_user"),
        },
        "direction_hits": None,
        "intent": "",
    }


async def _compose_multi_reply(user_text: str, plan, outcome: dict) -> str:
    """把多步执行结果写成一段人话。

    不用 ComposeAgent 的短 prompt —— 那段是为「检索结果」设计的
    （最多 5 个岗位一行一个）。多步结果要交代「做了什么 / 结果如何 /
    哪步没成」，结构完全不同。

    汇总失败时退回模板拼接，保证用户总能拿到可读的结果。
    """
    done = [s for s in plan.steps if s.status == "done"]
    skipped = [s for s in plan.steps if s.status == "skipped"]
    failed = [s for s in plan.steps if s.status == "failed"]

    facts: list[str] = []
    for s in done:
        if s.detail and s.type != "reply":
            facts.append(f"- {s.type}：{s.detail}")
    for s in skipped:
        facts.append(f"- {s.type}：跳过（{s.detail}）")
    for s in failed:
        facts.append(f"- {s.type}：失败（{s.detail}）")

    jobs = outcome.get("jobs") or []
    job_lines = [
        f"- {j.get('title')}（{j.get('city') or '城市未标注'}，"
        f"{j.get('company') or ''}，{j.get('score') if j.get('score') is not None else '-'} 分）"
        for j in jobs[:5]
    ]

    tailor = outcome.get("tailor") or {}
    tailor_note = ""
    if tailor:
        rejected_n = len(tailor.get("rejected") or [])
        tailor_note = (
            f"定制简历已生成：{tailor.get('job_title') or ''}，"
            f"共 {tailor.get('accepted') or 0} 处改动被采纳"
            + (f"，{rejected_n} 处被拒" if rejected_n else "")
        )

    nl = chr(10)
    fallback_parts: list[str] = []
    if facts:
        fallback_parts.append("我按步骤做了这些：" + nl + nl.join(facts))
    if job_lines:
        fallback_parts.append("能投的岗位：" + nl + nl.join(job_lines))
    if tailor_note:
        fallback_parts.append(tailor_note)
    fallback = (nl + nl).join(fallback_parts) or "这次没有可执行的动作。"

    try:
        prompt_user = (
            f"用户的要求：{user_text}" + nl + nl + "执行记录：" + nl + nl.join(facts)
        )
        if job_lines:
            prompt_user += nl + nl + "能投的岗位：" + nl + nl.join(job_lines)
        if tailor_note:
            prompt_user += nl + nl + tailor_note

        result = await chat_json(
            COMPOSE_MULTI_SYSTEM,
            prompt_user,
            what="多步汇总",
            max_tokens=700,
        )
        text = parse_json_object(result.text, what="多步汇总")
        if isinstance(text, dict):
            for key in ("reply", "content", "text"):
                if isinstance(text.get(key), str) and text[key].strip():
                    return text[key]
        return fallback
    except Exception as exc:  # noqa: BLE001
        logger.warning("多步汇总生成失败，用模板：%s", exc)
        return fallback


COMPOSE_MULTI_SYSTEM = """你是求职助手。用户在一句话里提了多件事，你刚按计划逐件执行完。
现在要把「做了什么、结果如何、哪一步没成」讲清楚。

要求：
1. 按用户提的顺序讲，先说结论
2. **说清每一步的实际结果**：找到几个岗、抓没抓到、简历改了几处、画像改成了什么
3. 哪一步跳过或失败了，如实说原因，不要含糊
4. 最后给一句可执行的建议（下一步做什么）
5. 不要在正文里贴 URL（卡片会展示）
6. 控制在 300 字以内
7. 只输出 JSON：{"reply": "..."}"""


def _render_plan_prompt(
    profile_block: str,
    recall_block: str,
    slots: dict,
    history: list[dict],
    user_text: str,
    budget_chars: int = 12000,
) -> str:
    """装配 PlanAgent 的 user 段：按「稳定度」排序，而不是按字典顺序。

    顺序不是随手排的 —— 服务端 KV-Cache 按**前缀**匹配，前缀一变后面全废：
        ① 召回背景（会话开场定一次，之后永不改）
        ② 求职偏好（用户在对话里说的意愿，低频变化）
        ③ 最近对话（append-only，上一轮的内容成为下一轮的前缀）
        ④ 会话槽位（每轮都可能变）
        ⑤ 本轮消息（必变）
    最稳定的放最前面，能缓存的 token 最多。

    原来的写法是把这几段塞进一个 dict 再 json.dumps()[3000] —— 两个问题：
      · slots 从 PostgreSQL JSONB 读回来，**键序不保证**。两轮之间顺序一换，
        从第一个键开始就分叉，实测 user 段公共前缀只有 1.5%
      · [:3000] 是字符硬切。上下文一长就把 JSON 切成非法串（实测 3223 字符
        的上下文截到 3000，json.loads 直接 Unterminated string）—— 模型收到的
        不是"少一点上下文"，是坏数据
    现在改成逐段拼装 + 超预算丢**最老的整轮历史**，任何条件下都是合法文本。
    """
    # 槽位按固定键序输出，不依赖 dict 顺序（JSONB 会重排）
    shown_slots = {k: slots[k] for k in sorted(slots) if k != "recall_block"}
    import json

    slots_json = json.dumps(shown_slots, ensure_ascii=False, default=str)

    def assemble(hist: list[dict]) -> str:
        parts = []
        if recall_block:
            # build_recall_block 自带「【过往结论，按相关度从上到下】」表头
            parts.append(recall_block.strip())
        if profile_block:
            # _profile_block 自带「【求职偏好（你在对话里说的）】」表头
            parts.append(profile_block.strip())
        if hist:
            lines = []
            for m in hist:
                who = "用户" if m.get("role") == "user" else "助手"
                lines.append(f"{who}：{(m.get('content') or '').strip()}")
            parts.append("【最近对话】\n" + "\n".join(lines))
        parts.append(f"【会话槽位】\n{slots_json}")
        parts.append(f"【本轮消息】\n{user_text}")
        return "\n\n".join(parts)

    # 超预算从**最老的整轮**开始丢：宁可少看几轮历史，也不截半个句子
    kept = list(history)
    dropped = 0
    body = assemble(kept)
    while len(body) > budget_chars and kept:
        kept.pop(0)
        dropped += 1
        body = assemble(kept)
    if dropped:
        body = f"（早期 {dropped} 轮对话因长度预算已省略）\n\n" + body
    return body


def _all_profiles(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT r.id, r.file_name, p.basic, p.skills, p.experiences, p.projects
          FROM resume r
          LEFT JOIN resume_profile p ON p.resume_id = r.id AND p.is_current
         WHERE p.id IS NOT NULL
         ORDER BY r.id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        out.append(
            {
                "resume_id": int(r[0]),
                "file_name": r[1],
                "basic": r[2] or {},
                "skills": r[3] or [],
                "experiences": r[4] or [],
                "projects": r[5] or [],
            }
        )
    return out


async def _compose_with_status(
    user_text: str,
    intent: str,
    resume_id: int,
    top: list,
    blocked: list,
    sims: dict[int, float],
    profile_block: str = "",
    recall_block: str = "",
    direction_hits: int | None = None,
    cities_by_id: dict[int, str | None] | None = None,
    session_id: str | None = None,
) -> tuple[str, bool]:
    """把检索结果写成回复，返回 (reply, 是否降级到模板)。

    URL 故意不传：规则第 3 条禁止回复里出现链接（投递入口走卡片），
    所以 URL 对模型是纯噪声 —— 6 个岗位约 1200 字符 ≈ 300 token，
    而且每条 URL 都不同，会把这段前缀全部打碎、缓存命中率直接掉一档。
    """
    lines: list[str] = []
    for r in top:
        city = (cities_by_id or {}).get(r.job_id)
        city_shown = str(city) if city else "城市未标注"
        lines.append(
            f"- {r.title or r.company or '未命名岗位'}"
            f"（{city_shown}，{r.company or ''}，{r.score if r.score is not None else '-'} 分）"
        )
    summary = "\n".join(lines) if lines else "（这个方向上没有能投的岗位）"

    def _why(r) -> str:
        reasons = [c.detail for c in r.checks if c.decision.value == "reject"]
        return "；".join(reasons[:2]) or "硬约束不符"

    def _gap(r) -> str:
        return "、".join(r.missed_skills[:4]) if r.missed_skills else ""

    near = "\n".join(
        f"- {r.title}：{_why(r)}" + (f" → 缺的技能：{_gap(r)}" if _gap(r) else "")
        for r in blocked
    )
    if direction_hits == 0 and blocked:
        structure_note = (
            "输出结构（严格遵守）：\n"
            "1. 第一句直说：这个方向暂时没有你能投的岗位，不要铺垫。\n"
            "2. 主体逐条讲「方向对但投不进」的岗位：卡在哪（城市还是技能）、"
            "缺哪些具体技能、补了哪一项就能投。这是回复的重点，要占大部分篇幅。\n"
            "3. 最后最多一句话附注：「另外有几个非这个方向、但你目前能投的岗位"
            "（列表里标了『不是这个方向』）」—— 语气是'顺带一提'，不许推荐，"
            "不许展开讲这些岗位的好处。\n"
        )
    else:
        structure_note = ""
    try:
        result = await chat_json(
            REPLY_SYSTEM_PROMPT,
            f"{profile_block}"
            f"{recall_block}\n\n"
            f"用户消息：{user_text}\n意图：{intent}\n使用简历：#{resume_id}\n"
            f"{structure_note}"
            f"能投的岗位（已按匹配度排序）。其中属于用户这个方向的只有 "
            f"{direction_hits if direction_hits is not None else '?'} 个：\n{summary}\n\n"
            f"方向对、但你现在投不进去的岗位（写明卡在哪；不要推荐去投，"
            f"也不要假装它们能投）：\n{near or '（无）'}",
            what="对话回复",
            max_tokens=900,
            session_id=session_id,
        )
        text = parse_json_object(result.text, what="对话回复")
        if isinstance(text, dict):
            for key in ("reply", "content", "text", "answer"):
                if isinstance(text.get(key), str) and text[key].strip():
                    return text[key], False
            return "", False
        return str(text), False
    except Exception as exc:  # noqa: BLE001
        logger.warning("回复生成失败，退回模板：%s", exc)
        head = f"围绕「{intent}」找到 {len(top)} 个通过硬约束的岗位：\n" if intent else ""
        note = "（模型暂时不可用，以下为纯规则/模板降级结果）\n"
        return note + head + summary + (f"\n\n语义相近但不满足硬约束：\n{near}" if near else ""), True


async def _compose(*args, **kwargs) -> str:
    """旧签名保留，供外部单独调用时只拿文本。"""
    reply, _ = await _compose_with_status(*args, **kwargs)
    return reply


def _as_bool(value, default: bool) -> bool:
    """把库里读出来的值转成布尔。

    画像存的是 JSONB，同一个槽位历史上有过 true / "true" / "接受" 几种写法
    （早期是人工通过 PUT 接口写的）。不做归一的话，字符串 "false" 是真值 ——
    最坏的情况是用户明确写了"不接受外包"，系统按接受处理。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "是", "接受", "可以", "愿意"):
            return True
        if v in ("false", "0", "否", "不接受", "不", "不愿意"):
            return False
    return default


def _pairs(value) -> list[str]:
    """槽位值统一成字符串列表。历史上的 cities 有 ["广州"] 也有 "广州"。"""
    if not value:
        return []
    if isinstance(value, str):
        return [p for p in value.replace("，", ",").split(",") if p.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)]


INTERNSHIP_WORDS = ("实习", "见习", "日常实习", "暑期实习")
FULLTIME_WORDS = ("全职", "社招", "正式", "校招正职")


# ---- 「这一轮的任务」还是「长期偏好」 ----
#
# 这是把记忆写进对话之后立刻暴露的问题：用户说「帮我找佛山的后端实习岗位」，
# cities 就被写成佛山；下次说「广州的呢」，又变成广州。结果**显式设定不再稳定** ——
# 用户明明说过「以后只找广州」，一次搜索就能把它改掉。
#
# 判据用语气，不用槽位：祈使句（帮我/给我/替我）是让我去做一件事，
# 里面的城市和方向是这次的条件；陈述句（我想找/我只找）才是偏好。
# 带排他标记的祈使句仍然算偏好（「以后只帮我找佛山的」）。
IMPERATIVE_MARKERS = ("帮我", "给我", "替我", "找一下", "搜一下", "看看有没有", "帮忙找")
COMMIT_MARKERS = ("只", "仅", "以后", "记住", "别再", "不想", "不考虑", "排除",
                  "不要", "都别", "改成", "必须", "以后都")
# 只有这两个槽位会被本轮条件污染；其余槽位（外包、学历、届别）祈使句里说的
# 也往往是真偏好，不动
SEARCH_ONLY_KEYS = {"cities", "target_roles"}


def _is_search_command(text: str) -> bool:
    """这句话是不是「让我去搜一下」，而不是在交代长期偏好。"""
    if any(m in text for m in COMMIT_MARKERS):
        return False
    if any(m in text for m in IMPERATIVE_MARKERS):
        return True
    # 短「X呢」跟进式问句（如「广州的呢」「数据分析师呢」）是承接上一轮的
    # 搜索请求——语境上必然是本轮条件而非长期偏好。12 轮长会话实测抓到：
    # 这类消息被当成偏好陈述写进画像，turn1 的排他偏好被污染成 [佛山, 广州]。
    # COMMIT_MARKERS 优先级更高（「以后只找佛山呢」仍判为偏好）。
    t = text.strip()
    if t.endswith("呢") and len(t) <= 15:
        return True
    return False


def _prefs_from_profile(prof: dict, cities: list | None) -> dict:
    """把画像翻译成匹配引擎的开关。

    为什么必须有这一层
        原来这里写的是 5 个常量，其中 accept_internship=False 与画像里
        job_nature="实习" 直接冲突。后果不是"少一个开关"，而是整个实习池
        在检索阶段被清空：用户说"找佛山的后端实习"，返回 6 个岗位里
        一个实习都没有，而库里躺着 38 个实习岗。

    缺省值取向：**未知一律放宽**
        accept_outsourcing 未知 → True，accept_internship 未知 → True。
        理由是判定层还会再拦一次（reject 会写明卡在哪），而召回层如果
        先过滤掉，用户永远不知道有这些岗位存在 —— 前者的代价是多看一条，
        后者的代价是以为"没有"。

    accept_parttime 仍然默认 False：兼职和实习是两回事，混进来会让结果变脏。
    """
    nature = prof.get("job_nature")
    nature_text = " ".join(_pairs(nature)) if isinstance(nature, (list, tuple)) else str(nature or "")

    if any(w in nature_text for w in INTERNSHIP_WORDS):
        accept_internship = True
    elif any(w in nature_text for w in FULLTIME_WORDS):
        accept_internship = False
    else:
        accept_internship = True

    target = [str(c) for c in (cities or []) if c] or _pairs(prof.get("cities"))

    return {
        "accept_relocation": _as_bool(prof.get("accept_relocation"), False),
        "accept_outsourcing": _as_bool(prof.get("accept_outsourcing"), True),
        "accept_internship": accept_internship,
        "accept_parttime": "兼职" in nature_text,
        "target_cities": target,
    }


def _profile_block(prof: dict) -> str:
    """把**求职偏好**拼成给模型看的一小段（约 300 token）。

    注意这里的「偏好」不是「简历画像」：简历画像（学历/学校/技能/项目）
    存在 resume_profile 表，是 LLM 从简历文件里抽出来的客观事实；
    这里是用户在对话里说的主观意愿（目标城市/岗位类型/薪资底线）。
    两者用途不同 —— 偏好用来筛岗位，简历画像用来算匹配分和定制简历。
    早年这段表头写作「求职者长期画像」，与简历画像撞名，已改。

    放在 prompt 最前面且内容稳定：偏好变化是低频事件，
    所以不会因为这段而反复让服务端缓存失效。
    """
    if not prof:
        return ""
    labels = {
        "cities": "目标城市", "job_nature": "岗位类型", "target_roles": "目标岗位",
        "salary_floor": "薪资底线", "edu_level": "学历", "work_auth": "届别/身份",
        "hard_constraints": "硬性要求", "excluded_companies": "排除的公司",
        "accept_outsourcing": "接受外包", "accept_relocation": "接受异地",
    }
    lines = ["【求职偏好（你在对话里说的）】"]
    for key, value in prof.items():
        if value in (None, "", [], {}):
            continue
        label = labels.get(key, key)
        shown = "、".join(value) if isinstance(value, list) else str(value)
        lines.append(f"- {label}：{shown}")
    return "\n".join(lines) + "\n\n" if len(lines) > 1 else ""
