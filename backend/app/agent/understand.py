"""一句话拆成多件事：约束 / 设置 / 投递任务 / 其余（对话）。

为什么需要它（2026-12-16 长对话实测第 5 轮）
    用户说：「那外包的就别投了，还有今天打招呼帮我多打 10 个」

    实际只处理了第一件（不投外包），而且把它错判成"只对今天生效"——
    因为整句里出现了「今天」两个字，而那句的「今天」说的是**打招呼多打 10 个**。

    两个问题：
      1. 一句话里两件事，只做第一件（第二件被丢掉，用户以为改成了）
      2. 作用域按整句判断，被另一个半句的「今天」污染

    修法：
      · 先把这句话按连接词 / 标点切成半句
      · 每个半句独立判断：是约束、是设置、还是投递任务
      · 作用域只看**包含这个约束的那半句**（"今天"在这半句里才算）

    这个模块只做识别，不写库。调用方按返回的 items 逐条执行。

结构
    items = [
      {"kind": "constraint", "half": "...", "constraint": {...}},
      {"kind": "setting",    "half": "...", "setting": {...}},
      {"kind": "mission",    "half": "..."},
    ]
    没命中任何一条时返回 []（调用方走普通对话链路）。
"""

from __future__ import annotations

import re

# 半句之间的连接词。切的时候保留分隔符，但落进半句文本里不影响识别。
# 注意只切在「另起一件事」的连接词上，不是任何逗号都切：
#   「广州、深圳、佛山都行」里的顿号不是句间分隔
#   「日薪 150 以上，广州深圳佛山都行」里的逗号是
_CONNECTORS = re.compile(
    r"(?:并且|而且|另外|还有|顺便|同时|接着|然后|再加上|外加|以及|再帮|顺便帮)"
    r"|[；;]"
    r"|(?<=[，,])"
)

# 「不投外包」这类约束的主题词 —— 用来判断这半句能不能单独成立
_CONSTRAINT_TOPIC = re.compile(r"外包|驻场|派遣|公司|这家的岗位|销售|客服|运营|产品|算法|前端|硬件|嵌入式|运维|只投|只看|只找|只要|别投|不投|不要投|排除|拉黑")


def split_halves(text: str) -> list[str]:
    """把一句话切成半句。保留原始措辞，不做归一。

    例子
        「那外包的就别投了，还有今天打招呼帮我多打 10 个」
        → ["那外包的就别投了", "今天打招呼帮我多打 10 个"]

    为什么用**分号 / 逗号 + 连接词**而不是简单按逗号切：
        「广州、深圳、佛山都行」这种逗号是列举，切了会把城市拆碎；
        而「还有」「另外」「然后」一定是另起一件事。
    """
    raw = (text or "").strip()
    if not raw:
        return []

    # 先按「连接词」切（这些词出现基本就是新一件事）
    parts: list[str] = []
    pos = 0
    for m in _CONNECTORS.finditer(raw):
        if m.start() > pos:
            seg = raw[pos:m.start()].strip(" ，,。.！!？?\t")
            if seg:
                parts.append(seg)
        pos = m.end()
    tail = raw[pos:].strip(" ，,。.！!？?\t")
    if tail:
        parts.append(tail)

    # 一个连接词都没命中时，整句当一件（避免把列举切碎）
    return parts or [raw]


# ---------- 薪资条件（2026-12-16 长对话第 2 轮修）----------
#
#   用户说「广州深圳佛山都行，日薪最好 150 以上」
#   实际：城市写进了画像，**薪资条件没写入也没生效** —— 回复里只说了
#   "结果里没标，需点卡片核实"。用户提的条件等于被静默忽略。
#
#   现在识别成 {"salary_min_daily": 150}，调用方写进 slot（本轮条件）
#   并参与检索过滤（主路径的 rank 之前按 salary_raw 过滤）。
_SALARY_DAILY = re.compile(
    r"(?:日薪|一天|每天|日工资|实习津贴)\s*(?:最好|至少|要|>=|≥)?\s*(?:有|在)?\s*(\d{2,4})\s*(?:元)?(?:\s*/\s*天)?\s*(?:以上|起)?"
)
_SALARY_MONTHLY = re.compile(
    r"(?:月薪|工资|薪资|底薪)\s*(?:最好|至少|要|>=|≥)?\s*(?:有|在)?\s*(\d{1,2})\s*[kK千]"
    r"|(\d{4,6})\s*(?:元)?\s*/\s*月"
)
_SALARY_DAILY2 = re.compile(r"(\d{2,4})\s*(?:元)?\s*/\s*天")


def parse_salary_min(text: str) -> int | None:
    """从一句话里抽出「每天至少多少钱」的日薪下限。抽不到返回 None。

    支持的说法：
        日薪 150 以上 / 日薪最好 150 / 一天 200 以上 / 150 元/天
        月薪 8k → 换算成日薪（8k ÷ 22 ≈ 363）——只用于过滤，不展示
    """
    t = (text or "").replace(" ", "")
    if not t:
        return None
    m = _SALARY_DAILY.search(t) or _SALARY_DAILY2.search(t)
    if m:
        v = int(m.group(1))
        if 50 <= v <= 2000:
            return v
        return None
    m = _SALARY_MONTHLY.search(t)
    if m:
        if m.group(1):
            monthly = int(m.group(1)) * 1000
        else:
            monthly = int(m.group(2))
        if monthly >= 2000:
            return max(1, int(round(monthly / 22)))
    return None


def classify(text: str) -> list[dict]:
    """把一句话拆成若干「可执行意图」。

    每条的 kind 只可能是 constraint / setting / mission。
    没识别出的半句直接丢弃（它们走对话链路，由 PlanAgent 处理）。

    识别顺序（半句级）：
        1. 约束：必须带约束主题词（外包/公司/只投…）—— 防止把「今天多打 10 个」误当约束
        2. 设置：daily_greet / enabled / min_fit 这类
        3. 投递任务：「帮我投十个广州 agent」
    """
    from . import state as bb
    from ..autopilot import settings as ap_settings

    out: list[dict] = []
    for half in split_halves(text):
        h = half.strip()
        if not h:
            continue

        # 1) 约束：**半句自身**必须像约束（有主题词），否则可能只是"今天多打10个"的句子
        #    交给 parse_constraint 前先过这一关：parse_constraint 的 scope 按传入的
        #    半句判断，所以「今天」的污染自然消失了。
        if _CONSTRAINT_TOPIC.search(h):
            c = bb.parse_constraint(h) if hasattr(bb, "parse_constraint") else None
            if c:
                out.append({"kind": "constraint", "half": h, "constraint": c})
                continue

        # 2) 设置
        st = ap_settings.parse_setting_intent(h)
        if st:
            out.append({"kind": "setting", "half": h, "setting": st})
            continue

        # 3) 投递任务：「帮我投 N 个…」
        if re.search(r"(帮我)?(投|打招呼|沟通|联系).{0,6}(\d+|[一二两三四五六七八九十]{1,3})\s*个", h) or \
                re.search(r"(\d+|[一二两三四五六七八九十]{1,3})\s*个.{0,12}(投|打招呼)", h):
            out.append({"kind": "mission", "half": h})
            continue

    return out
