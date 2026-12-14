"""硬约束判定：这是门槛，不是评分项。

三条设计原则，都来自「匹配不是相似度问题」这个前提：

1. 不走向量
   「3 年经验」与「应届」在向量空间里可能很近，但结构上不可互换。
   硬约束必须用结构化字段做精确比较。

2. 不进加权和
   加权和的结构性缺陷是加分项可以无限补偿否决项 —— 学历不达标，技能再匹配也没人会看。
   所以这里只产出「通过 / 否决 / 待确认」三态，不产出分数。

3. 信息缺失时给「待确认」，不给「否决」
   简历没写「统招」不等于「非统招」。把缺失当成不满足，会静默淘汰掉大量本合格的人，
   而且用户完全看不出为什么。宁可多问一句，也不要不声不响地筛掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from ..normalize.fuzzy import norm_key
from .skills import resume_token_set, split_hits

EDU_RANK: dict[str, int] = {"未知": 0, "其他": 1, "大专": 2, "本科": 3, "硕士": 4, "博士": 5}
EDU_NO_REQUIREMENT = {"", "不限", "无要求", "学历不限"}

# 必备技能的命中率门槛。低于此值否决。
#
# 为什么不是「缺一项就否决」：JD 的必备技能常写成「精通 Go 或 Java，熟悉 MySQL、Redis、Kafka」
# 这类组合，要求 4 项而候选人命中 3 项是很正常的合格候选人。全有全无会把他淘汰。
# 为什么不是「一项都不否决」：技能全部不符的岗位（例如 Java 岗对 Go 候选人）
# 仍然通过并排在列表里，是明显噪音。
# 0.5 是初始经验值，须在评测集上校准后固定。
MIN_MUST_SKILL_RATIO = 0.5

_REMOTE_RE = re.compile(r"远程|remote|全国|不限地点", re.I)
_CITY_NOISE = ("地区", "区域", "市")


class Decision(str, Enum):
    PASS = "pass"
    REJECT = "reject"
    NEED_CONFIRM = "confirm"


@dataclass(slots=True)
class RuleCheck:
    rule: str          # 机器标识：education / city / job_nature
    label: str         # 中文名，直接用于界面
    decision: Decision
    detail: str        # 人话结论
    jd_evidence: str | None = None  # JD 原文依据，让否决可追溯

    @property
    def blocked(self) -> bool:
        return self.decision is Decision.REJECT

    @property
    def uncertain(self) -> bool:
        return self.decision is Decision.NEED_CONFIRM


def city_key(text: str | None) -> str:
    """城市检索键：去标点空格、去「市/地区」后缀。

    「北京市」与「北京」必须归到同一个键，否则最基础的一条硬约束就失效。
    """
    if not text:
        return ""
    s = norm_key(text)
    for suffix in _CITY_NOISE:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
    return s


# 明显是街道地址而非城市名的特征：门牌号、路/街/道、楼/座/层、园区。
# 真实库里有 6 个岗位的 city 是「储鑫路15号浙数文化科技园A座」——
# 对任何期望城市都不匹配（既误杀杭州岗，又可能匹配到路名含城市名的）。
_ADDRESS_RE = re.compile(r"\d+号|[路街道巷]\d*[号弄]?|\d+[楼座层]|园区|大厦|广场|中心$")


def city_match(resume_city: str | None, jd_city: str | None) -> bool:
    a, b = city_key(resume_city), city_key(jd_city)
    if not a or not b:
        return False
    if a == b:
        return True

    # 「南京」不该匹配「南京东路」。JD 侧是地址串时，只认完全相等或
    # 「城市 + 区」的形式（地址串一律不算同城，交给 NEED_CONFIRM）。
    if _ADDRESS_RE.search(str(jd_city or "")):
        return False

    # 「北京」与「北京海淀」视为同城。
    # 边界：这里允许「北京上海」也被判同城 —— 真实 JD 不会把两个城市连写在
    # city 字段里（那种情况在原始 JD 里是「北京/上海」，归一后仍有 / 分隔）。
    # 想彻底区分需要一份城市名表做反向校验，成本大于收益，先不做。
    # 地址串（南京东路、储鑫路15号…）已经在上面按 _ADDRESS_RE 挡掉了。
    return (len(a) >= 2 and a in b) or (len(b) >= 2 and b in a)


def is_remote(jd_city: str | None) -> bool:
    return bool(jd_city and _REMOTE_RE.search(jd_city))


def _evidence(job: dict, key: str) -> str | None:
    return (job.get("hard_constraint_evidence") or {}).get(key)


def check_education(resume_basic: dict, job: dict) -> RuleCheck:
    """学历 + 统招。两者合用一条判定，因为它们总是同时出现在同一句 JD 里。

    统招只在 JD 明写时校验（三态字段为 True 时）。这是刻意的：
    「本科及以上」不含统招含义，若把它当统招要求，会误杀所有非全日制学历的候选人。
    """
    jd_edu = (job.get("edu_level") or "").strip()
    evidence = _evidence(job, "edu_level")

    if jd_edu in EDU_NO_REQUIREMENT:
        return RuleCheck("education", "学历", Decision.PASS, "岗位未限制学历层次", evidence)

    resume_edu = (resume_basic.get("edu_level") or "未知").strip()
    if resume_edu not in EDU_RANK or resume_edu == "未知":
        return RuleCheck(
            "education",
            "学历",
            Decision.NEED_CONFIRM,
            f"岗位要求{jd_edu}，但未能从简历中识别出学历层次",
            evidence,
        )

    if EDU_RANK[resume_edu] < EDU_RANK.get(jd_edu, 0):
        return RuleCheck(
            "education",
            "学历",
            Decision.REJECT,
            f"岗位要求{jd_edu}，你的最高学历是{resume_edu}",
            evidence,
        )

    # 层次已达标，再查统招。只有 JD 明确写了统招（True）才校验
    if job.get("edu_fulltime_required") is True:
        fulltime = resume_basic.get("edu_fulltime")
        if fulltime is False:
            return RuleCheck(
                "education",
                "学历",
                Decision.REJECT,
                f"岗位要求统招全日制{jd_edu}，你的学历为非全日制",
                _evidence(job, "edu_fulltime_required") or evidence,
            )
        if fulltime is None:
            return RuleCheck(
                "education",
                "学历",
                Decision.NEED_CONFIRM,
                f"岗位要求统招全日制{jd_edu}，但简历未注明是否统招",
                _evidence(job, "edu_fulltime_required") or evidence,
            )

    return RuleCheck(
        "education", "学历", Decision.PASS, f"学历符合（要求{jd_edu}，你是{resume_edu}）", evidence
    )


def check_city(resume_basic: dict, job: dict, prefs: dict) -> RuleCheck:
    """城市判定：期望城市优先，简历推断的当前城市只作兜底。

    这个优先级不是可有可无的：简历里最近一段工作在杭州，但求职者完全可以想投北京的岗位。
    拿「当前城市」当「可接受城市」，会把他最想去的机会全部否掉 —— 而且他自己看不出原因，
    只会觉得这个工具不准。
    """
    jd_city = (job.get("city") or "").strip()
    evidence = _evidence(job, "city")

    if not jd_city:
        return RuleCheck("city", "城市", Decision.PASS, "岗位未标注工作城市", None)
    if is_remote(jd_city):
        return RuleCheck("city", "城市", Decision.PASS, f"岗位支持远程（{jd_city}）", evidence)

    targets = [t for t in (prefs.get("target_cities") or []) if t]
    if targets:
        if any(city_match(t, jd_city) for t in targets):
            return RuleCheck("city", "城市", Decision.PASS, f"城市符合你的期望（{jd_city}）", evidence)
        target_text = "、".join(targets)
        if prefs.get("accept_relocation"):
            return RuleCheck(
                "city",
                "城市",
                Decision.PASS,
                f"岗位在{jd_city}，不在期望城市（{target_text}），你已设置接受异地",
                evidence,
            )
        return RuleCheck(
            "city", "城市", Decision.REJECT, f"岗位在{jd_city}，你的期望城市是{target_text}", evidence
        )

    resume_city = resume_basic.get("current_city")
    if not resume_city:
        return RuleCheck(
            "city",
            "城市",
            Decision.NEED_CONFIRM,
            f"岗位在{jd_city}，且你尚未设置期望城市、简历中也未识别出城市",
            evidence,
        )

    if city_match(resume_city, jd_city):
        return RuleCheck(
            "city", "城市", Decision.PASS, f"城市匹配（按简历推断的当前城市：{resume_city}）", evidence
        )
    if prefs.get("accept_relocation"):
        return RuleCheck(
            "city",
            "城市",
            Decision.PASS,
            f"岗位在{jd_city}，你当前在{resume_city}（你已设置接受异地）",
            evidence,
        )
    return RuleCheck(
        "city",
        "城市",
        Decision.REJECT,
        f"岗位在{jd_city}，你当前在{resume_city}（未设置期望城市，先按当前城市判断）",
        evidence,
    )


def check_job_nature(job: dict, prefs: dict) -> RuleCheck:
    """工作性质。默认全接受，只有用户在偏好里明确拒绝时才否决。

    这条做成一票否决而不是扣分：不接受外包的人，看到外包岗完全没有意义，
    排在列表后段也只是噪音。

    三态的坑（2026-12-14 实测）
        原来实习和兼职的默认值写的是 False，语义变成"用户没说接受就否决"，
        而雷达那边 stage 默认 internship（"现阶段以实习为主"）—— **两处默认相反**。
        结果同一个岗位：雷达判"达标"，工作台判"这是实习岗位，你已设置只找全职"，
        可用户的求职偏好里岗位类型根本没设置过。用户按哪一页行动都可能错。

        现在的口径分三层，逐层覆盖：
          1. prefs 里有明确布尔值 → 用它（用户在界面上点过）
          2. prefs 里是 None/缺键 → 看画像推断（≥2 年经验视为社招，不推实习）
          3. 画像也判断不了 → 放行（应届生的默认场景就是实习/校招）
    """
    nature = (job.get("job_nature") or "").strip()
    evidence = _evidence(job, "job_nature")

    if not nature:
        return RuleCheck("job_nature", "工作性质", Decision.PASS, "岗位未标注工作性质", None)

    accept_intern = prefs.get("accept_internship")
    if accept_intern is None:
        # 没有 API 层填的 stage 时（单测、场景回放），用画像兜底
        hinted = prefs.get("_inferred_accept_internship")
        accept_intern = hinted

    # 注意：这里必须用 `is False` 而不是 `not`。
    # 前者只把"明确说过不接受"当成拒绝，None/缺键都放行。
    if nature == "外包" and prefs.get("accept_outsourcing") is False:
        return RuleCheck("job_nature", "工作性质", Decision.REJECT, "这是外包岗位，你已设置不接受外包", evidence)
    if nature == "实习" and accept_intern is False:
        return RuleCheck("job_nature", "工作性质", Decision.REJECT, "这是实习岗位，按你的经历/设置不投实习", evidence)
    if nature == "兼职" and (prefs.get("accept_parttime") is False or (
        prefs.get("accept_parttime") is None and prefs.get("_inferred_accept_internship") is False
    )):
        return RuleCheck("job_nature", "工作性质", Decision.REJECT, "这是兼职岗位，按你的经历/设置不投兼职", evidence)

    return RuleCheck("job_nature", "工作性质", Decision.PASS, f"工作性质：{nature}", evidence)


def check_must_skills(
    resume_profile: dict,
    job: dict,
    prefs: dict,
    semantic_hits: dict[str, dict] | None = None,
) -> RuleCheck:
    """必备技能：按命中率阈值判定，不是全有全无。

    这一条补上了一个真实的漏洞：早先版本把必备技能当纯扣分项，结果某 Java 岗对
    Go 候选人命中 0/3，却因为学历城市都通过而排在推荐列表里 —— 用户看到的是噪音。
    """
    must = job.get("must_have_skills") or []
    if not must:
        return RuleCheck("must_skills", "必备技能", Decision.PASS, "岗位未列出必备技能")

    tokens = resume_token_set(resume_profile.get("skills") or [])
    hit, miss = split_hits(tokens, must)
    # 语义判定升级的项也算命中：否则"确实具备但换了个说法"的岗位
    # 会在硬约束这一关就被拦掉，后面的打分根本轮不到它
    semantic_hits = semantic_hits or {}
    upgraded = [s for s in miss if s in semantic_hits]
    if upgraded:
        hit = hit + upgraded
        miss = [s for s in miss if s not in semantic_hits]
    ratio = len(hit) / len(must)
    threshold = float(prefs.get("min_must_skill_ratio") or MIN_MUST_SKILL_RATIO)
    summary = f"必备技能命中 {len(hit)}/{len(must)}"
    if upgraded:
        summary += f"（{len(upgraded)} 项由语义判定补上）"

    # 技能数很少时把门槛提到 100%（2026-12-15 端到端实测）
    #   JD 只写 2 项必备时，命中 1 项 = 50% 正好过阈值。但"缺一半"在
    #   只有 2 项的情况下意味着**缺了一个硬性能力**，不是"覆盖不够全面"。
    #   实测：A（Java 后端）投「测试实习生」（必备 = Java + C/C++）
    #   命中 Java、缺 C/C++ → 1/2 → 50% → pass。
    #   一个要求 C++ 的岗对不会 C++ 的人就是不该投，投了浪费双方时间。
    #   3 项以上才用 50%：那时"缺 1 项"确实可能只是不全面。
    if len(must) == 1 and ratio < 1.0:
        return RuleCheck(
            "must_skills",
            "必备技能",
            Decision.REJECT,
            f"{summary}，岗位只列了 1 项硬性要求，缺它即不匹配（缺：{'、'.join(miss)}）",
        )

    if ratio < threshold:
        return RuleCheck(
            "must_skills",
            "必备技能",
            Decision.REJECT,
            f"{summary}，低于 {threshold:.0%} 的门槛（缺：{'、'.join(miss)}）",
        )
    return RuleCheck("must_skills", "必备技能", Decision.PASS, summary)


def evaluate_hard_constraints(
    resume_profile: dict,
    job: dict,
    prefs: dict,
    semantic_hits: dict[str, dict] | None = None,
) -> list[RuleCheck]:
    """四条硬约束一次算完。任一 REJECT 即出局，不进入评分。"""
    basic = resume_profile.get("basic") or {}
    # 画像侧的实习推断挂进 prefs（不改调用方传进来的 dict 之外的东西，
    # 用副本避免污染缓存键）
    prefs = dict(prefs or {})
    if prefs.get("accept_internship") is None and "_inferred_accept_internship" not in prefs:
        inferred = infer_accept_internship(resume_profile)
        if inferred is not None:
            prefs["_inferred_accept_internship"] = inferred
    return [
        check_education(basic, job),
        check_city(basic, job, prefs),
        check_job_nature(job, prefs),
        check_must_skills(resume_profile, job, prefs, semantic_hits),
    ]


def infer_accept_internship(resume_profile: dict) -> bool | None:
    """从画像推断"这个人找不找实习"。

    为什么不在 rules 里直接读 prefs
        规则层要能被单独测试（eval 直接调 evaluate，不经过 API）。
        API 层已经把求职偏好的 stage 填进 prefs，但单测/场景回放没有那一步。
        所以这里给一个画像侧的兜底信号：有 2 年以上工作经验的人，
        推实习岗没有意义 —— 那不是"差一点"，是路子不对。

    返回 None 表示画像本身也判断不了（应届/无经历），交给调用方决定。
    """
    basic = (resume_profile or {}).get("basic") or {}
    try:
        years = float(basic.get("work_years") or 0)
    except (TypeError, ValueError):
        return None
    if years >= 2:
        return False
    return None
