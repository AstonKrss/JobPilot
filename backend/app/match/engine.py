"""匹配引擎：硬约束过滤 → 排序打分 → 生成解释。

分层是刻意的：否决与排序用两套机制，不共用一个分数。
如果把否决也表达成「扣很多分」，总分高的候选人仍可能顶着否决项排在前面，
用户看到的推荐里就会混进学历根本不达标的岗位。

解释是一等输出，不是事后补的说明
    否决理由直接取自 RuleCheck.detail，配合 JD 原文依据（evidence），
    全程不调用模型。求职者最想知道的恰好是「为什么不行」，让模型复述会编。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .rules import Decision, RuleCheck, evaluate_hard_constraints, split_hits
from .scoring import ScorePart, info_completeness, score_match, resume_token_set


@dataclass(slots=True)
class MatchResult:
    job_id: int | None
    title: str | None
    company: str | None
    decision: Decision
    score: float | None
    # 岗位数据完整度：full=完整 JD，digest=列表页摘要（无技能要求）。
    # 摘要岗位的分数不可与完整岗位直接比较，排序时统一排在后面
    detail_level: str = "unknown"
    checks: list[RuleCheck] = field(default_factory=list)
    parts: list[ScorePart] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    missed_skills: list[str] = field(default_factory=list)
    # 必备技能命中计数。给"只谈技能是否对口"的下游用（如打招呼话术／HR 回复），
    # 比只看 missed_skills 更准：must 为空时 missed 也为空，但那是"没数据"而非"全命中"
    skill_must_count: int = 0
    skill_hit_count: int = 0
    # 岗位信息完整度（0-1）与缺失字段。分数只在完整度足够时才对外展示：
    # 缺一半字段的岗位，算出来的分数是噪音，展示它等于误导
    confidence: float = 0.0
    info_missing: list[str] = field(default_factory=list)

    @property
    def display_score(self) -> float | None:
        """对外可见的分数。完整度不足 60% 一律不给分。"""
        return self.score if self.confidence >= 0.6 else None


def match_one(
    resume_profile: dict,
    job: dict,
    prefs: dict | None = None,
    semantic_hits: dict[str, dict] | None = None,
) -> MatchResult:
    prefs = prefs or {}
    checks = evaluate_hard_constraints(resume_profile, job, prefs, semantic_hits)

    base = MatchResult(
        job_id=job.get("job_id"),
        title=job.get("title"),
        company=job.get("company"),
        decision=Decision.PASS,
        score=None,
        detail_level=job.get("detail_level", "unknown"),
        checks=checks,
    )
    # 完整度先算好：后面所有分支（包括直接否决的）都要带上，
    # 否则界面上会出现"被否决但看起来信息很全"的假象
    base.confidence, base.info_missing = info_completeness(job)

    # 缺口必须在所有分支上都有值。
    # 之前只在打分分支里填，导致「技能不达标直接否决」的岗位 missed_skills 为空 ——
    # 界面看不到缺什么、简历定制也拿不到缺口（实测过的真实 bug）
    must = job.get("must_have_skills") or []
    if must:
        tokens = resume_token_set(resume_profile.get("skills") or [])
        _, base.missed_skills = split_hits(tokens, must)
        semantic_hits = semantic_hits or {}
        base.missed_skills = [s for s in base.missed_skills if s not in semantic_hits]
        # 语义命中同样算命中，所以要在过滤之后统计
        base.skill_must_count = len(must)
        base.skill_hit_count = len(must) - len(base.missed_skills)

    rejects = [c for c in checks if c.blocked]
    if rejects:
        base.decision = Decision.REJECT
        # 有几条否决就列几条：用户需要知道是「学历不够」还是「学历 + 城市都不对」，
        # 只报第一条会让他以为改一条就能过
        base.reasons = [
            f"{c.label}不满足：{c.detail}" + (f"（JD 原文：{c.jd_evidence}）" if c.jd_evidence else "")
            for c in rejects
        ]
        return base

    total, parts, missed, upgraded = score_match(resume_profile, job, semantic_hits)
    base.score = total
    base.parts = parts
    base.missed_skills = missed
    # 打分分支会把 missed 覆盖一遍，命中计数必须跟着重算，否则两处口径不一致
    if base.skill_must_count:
        base.skill_hit_count = base.skill_must_count - len(missed)

    # 岗位一条技能要求都没列（非技术岗，或列表页摘要没抓到要求）时，
    # 技能项只能给中性分。这时"通过"是没有依据的：学历/城市/年限全过，
    # 只说明"没被卡住"，不等于"匹配"。
    # 实测里"无人驾驶安全员（中专/3-5年/司机）"就这样混进了通过列表 —— 必须降级。
    no_skill_signal = not (job.get("must_have_skills") or []) and not (
        job.get("nice_to_have_skills") or []
    )
    # 信息完整度过低时也不允许 pass（2026-12-15 端到端实测补的）
    #   已有 no_skill_signal 处理"一条技能都没写"，但漏了另一种情况：
    #   岗位只写了 1 条空泛要求（「熟练使用编程语言」），学历/城市/性质/年限
    #   全部未标注 —— 四个 check 都返回 PASS，但理由全是"未标注/未限制"。
    #   实测「编程开发工程师」就这样进了 pass 列表，confidence 0.33、
    #   score=None，界面显示"通过 · 信息不足未评分"，用户会问
    #   "既然信息不足，凭什么说通过？"
    #
    # 门槛从 0.5 提到 0.6（2026-12-15 第二轮）
    #   0.5 对应"6 个字段缺 3 个"，那时已经半个岗位都不清楚了。
    #   而 display_score 本身就在 confidence < 0.6 时拒绝给分 ——
    #   于是会出现"通过 + 不给分"这种自相矛盾的卡片：
    #   既然连分数都不敢给，凭什么敢说通过。
    #   现在两者用同一个门槛：< 0.6 一律降成「待确认」。
    too_thin = base.confidence < 0.6
    # 摘要岗位（列表页抓到的那部分）不许通过（2026-12-15 第二轮）
    #   detail_level=digest 表示只抓到列表页摘要、没有 JD 正文与技能要求。
    #   这类岗位的 must/nice 都是空的，no_skill_signal 本该拦住它 ——
    #   但实测有些摘要岗带了一两条技能词，于是绕过了那道闸。
    #   技能结论依赖 JD 正文，正文没抓到就不该给出"通过"。
    digest_only = base.detail_level == "digest"
    # 没有任何技能信息时不给分（2026-12-15 第三轮）
    #   必备 36（中性）+ 加分 0 + 年限 12/20 —— 所有没写技能的岗位都是 48 或 56 分，
    #   一个数字出现几十次，用户看到会以为分数是假的。这类分数只反映"没被卡住"，
    #   不是匹配度，所以不展示，统一归到「待确认 · 信息不足」。
    if no_skill_signal:
        base.score = None
    # 资历差距大（2026-12-15 第三轮，用户定：降为待确认，不否决）
    #   标题带高级/资深/专家等，或年限要求比简历多 ≥3 年。
    #   和 autopilot.decide.rule_seniority_block 同口径：这类岗位不会自动打招呼，
    #   但留在待确认里，用户自己想投仍然看得到。
    seniority_gap = _seniority_gap(resume_profile, job)
    base.decision = (
        Decision.NEED_CONFIRM
        if no_skill_signal or too_thin or digest_only or seniority_gap
        or any(c.uncertain for c in checks)
        else Decision.PASS
    )

    reasons: list[str] = []
    for check in checks:
        if check.decision is Decision.PASS:
            # 必备技能的命中细节由下面的打分项给出，这里跳过避免同一句话说两遍
            if check.rule == "must_skills":
                continue
            reasons.append(check.detail)
        elif check.uncertain:
            reasons.append(f"{check.label}待确认：{check.detail}")
    for part in parts:
        reasons.append(f"{part.name} {part.score}/{part.max_score:.0f} — {part.detail}")
    if missed:
        # 未命中的必备技能单独列出。这是用户最需要采取行动的信息，
        # 埋在分数里等于没说
        reasons.append("未覆盖的必备技能：" + "、".join(missed))
    for skill, info in (upgraded or {}).items():
        # 语义升级必须写清依据是哪句简历证据，否则等于黑箱改分
        reasons.append(
            f"语义判定补上：JD「{skill}」← 简历「{info.get('evidence', '')}」"
        )
    if seniority_gap:
        reasons.append(f"资历待确认：{seniority_gap}（不会自动打招呼，想投请自己判断）")
    if base.detail_level == "digest":
        reasons.append(
            "该岗位仅有列表页摘要，未抓到 JD 正文与技能要求，技能相关的结论不可信；"
            "建议进入详情页重新抓取"
        )
    if no_skill_signal and base.detail_level != "digest":
        reasons.append(
            "该岗位未列出任何技能要求（可能不是技术岗，或 JD 里没写具体要求）；"
            "学历/城市/年限通过只代表没被卡住，不能据此判断匹配，建议自行确认"
        )

    base.reasons = reasons
    return base


_SENIOR_WORDS = ("高级", "资深", "专家", "架构师", "负责人", "技术经理", "Senior", "senior", "Staff", "Principal")


def _seniority_gap(resume_profile: dict, job: dict) -> str | None:
    """返回资历差距说明；没有差距返回 None。"""
    if job.get("_ignore_experience"):
        return None
    try:
        years = float((resume_profile.get("basic") or {}).get("work_years") or 0)
    except (TypeError, ValueError):
        years = 0.0
    title = str(job.get("title") or "")
    if years < 3 and any(w in title for w in _SENIOR_WORDS) and "实习" not in title:
        return f"标题是资深岗（{title}），你约 {years:g} 年经验"
    exp_min = job.get("exp_min")
    if exp_min is not None and exp_min - years >= 3:
        return f"要求 {exp_min} 年起，你约 {years:g} 年，差 {exp_min - years:.1f} 年"
    return None


def rank(
    resume_profile: dict,
    jobs: list[dict],
    prefs: dict | None = None,
    semantic: dict[tuple[int, str], dict] | None = None,
) -> list[MatchResult]:
    """批量匹配并排序。

    排序规则：通过 > 待确认 > 否决。
    「待确认」排在通过之后而不是混在一起，因为它们的分数不可比 ——
    一个待确认的岗位可能只是因为简历没写统招，分数再高也不该压过信息完整的匹配项。
    """
    # 语义判定结果是 (job_id, 技能) 形态，先按岗位拆开
    per_job: dict[int, dict[str, dict]] = {}
    for (job_id, skill), info in (semantic or {}).items():
        per_job.setdefault(int(job_id), {})[skill] = info

    results = [
        match_one(
            resume_profile,
            job,
            prefs,
            per_job.get(int(job.get("job_id") or 0), {}),
        )
        for job in jobs
    ]

    order = {Decision.PASS: 0, Decision.NEED_CONFIRM: 1, Decision.REJECT: 2}
    # 排序键（2026-12-15 第二轮改）
    #
    #   原来的键是 (能不能投, -confidence, 缺口数, -分数) —— 分数被放到最后。
    #   后果实测：一个 85 分的岗位可以排在 60 分后面，只要它多缺一项技能、
    #   或者岗位信息少一个字段。用户看到"85 分排第 9"会直接怀疑分数是假的。
    #
    #   现在是 (能不能投, -分数)。
    #   为什么 confidence 不再参与排序：它的作用是**决定要不要给分**，
    #   已经在 display_score 里生效了（< 0.6 不给分）。
    #   给了分之后还把完整度当排序键，等于对同一件事罚两次；
    #   而不给分的岗位分数是 None，自然会沉到有分的后面。
    #
    #   为什么缺口数不再参与排序：缺口已经扣进分数了（必备技能命中率）。
    #   再单独当键，会让"缺 1 项但要求 10 项"的岗位排在
    #   "缺 2 项但要求 3 项"前面 —— 而后者其实更不匹配。
    results.sort(
        key=lambda r: (
            order[r.decision],
            -(r.score if r.score is not None else -1.0),
        )
    )
    return results


def reject_summary(results: list[MatchResult]) -> dict[str, int]:
    """统计否决原因分布。

    用途是发现「某条规则把大部分岗位都毙了」这类结构性问题 ——
    单看一条条结果很难察觉，聚合之后一眼可见。
    """
    counter: dict[str, int] = {}
    for result in results:
        for check in result.checks:
            if check.blocked:
                counter[check.rule] = counter.get(check.rule, 0) + 1
    return counter
