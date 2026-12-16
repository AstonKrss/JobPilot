"""技能匹配的共用逻辑。

被两处使用：硬约束层（判断必备技能是否低到该否决）与打分层（计算命中率得分）。
两处必须用同一套判定，否则会出现「否决层认为没命中、打分层认为命中」的自相矛盾。

并列结构的处理
    JD 常写「Go 或 Java」「PyTorch 或 TensorFlow」。若把整串当一个技能比较，
    只会 Go 的候选人永远命中不了。所以比较前按「或 / 、 / ,」等切分成候选集，
    命中任一项即算满足。切分只发生在匹配时，不改动存储的原文 ——
    解释里要给用户看 JD 的实际措辞。

两字符技能名的特殊处理
    「Go」是常见技能但只有两个字符，若允许子串匹配会命中「django」。
    因此子串匹配要求长度 >= 3，短名必须精确相等。
"""

from __future__ import annotations

import re

from ..normalize.fuzzy import norm_key
from ..normalize.skill_alias import expand

_SPLIT_RE = re.compile(r"[或/、,，;；|]+|以及|或者")

# JD 技能常写成整句：「Java编程语言、面向对象思想」「Linux常用命令」
# 「Redis、MQ、Nginx等常用中间件」。按 _SPLIT_RE 切完还是「Java编程语言」，
# 和简历里的「Java」不相等（拉丁词刚改成精确匹配，见 skill_hit 注释）。
# 所以再从每个片段里把**拉丁词**单独抽出来当候选 token：
#   「Java编程语言」→ {java编程语言, java}
#   「Linux常用命令」→ {linux常用命令, linux}
# 只抽拉丁/数字/+#. 构成的连续串，中文不抽（中文靠子串匹配）。
_LATIN_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9.+#\-]*")

# 子串匹配的最小长度。低于此长度只允许精确相等，否则 "go" 会命中 "django"
MIN_SUBSTRING_LEN = 3

# 不具区分度的泛化词：出现这些 token 时**不能**单独作为"命中"依据。
# 2026-12-15 端到端评审发现的 P0：
#   JD 要求「使用过至少一款 AI 编程工具（Cursor / Copilot / Claude Code / Codex 等）」
#   skill_tokens 抽出 'ai'，而任何写过"AI 应用开发"的简历其 token 集里也有 'ai'
#   → 精确相等 → 命中。实测 C（AI 方向）从未用过 Cursor/Copilot，
#   却"命中"了这条硬要求，它 5 个 pass 里有 4 个建立在这个假命中上。
#
# 判定标准：这个词本身不指向任何具体能力，只指向一个大领域。
# 「AI」「ML」「IT」「开发」「技术」都属此类 —— 要求里有它们时，
# 必须靠同一句里的**具体**词（Cursor/Copilot/PyTorch/RAG）来判断。
_GENERIC_TOKENS = {
    "ai", "ml", "dl", "it", "cs", "sde", "rd",
    "技术", "开发", "研发", "工程", "系统", "平台", "工具", "框架",
    "算法", "模型", "数据", "业务", "项目", "产品",
}


def skill_tokens(skill: str) -> set[str]:
    """把一条技能要求拆成检索键集合，并做别名展开。

    两步缺一不可：切分解决「Go 或 Java」的并列写法，
    别名展开解决「K8s / Kubernetes」的同义写法 —— 后者字面完全不同，
    任何字符串相似度都命中不了。
    """
    tokens: set[str] = set()
    for piece in _SPLIT_RE.split(skill or ""):
        key = norm_key(piece)
        if key:
            tokens |= expand(key)
        # 从整句里抽出拉丁词作为额外候选（见 _LATIN_IN_TEXT 的说明）。
        # 只在片段里**确实含中文**时抽 —— 片段本身就是纯拉丁词时
        # （「Spring Boot」）不需要，否则会把 "Boot" 也当一个技能，
        # 造成 Spring 匹配到 Spring Cloud 这类假阳性。
        if any("一" <= ch <= "鿿" for ch in piece):
            for latin in _LATIN_IN_TEXT.findall(piece):
                if len(latin) >= 2:
                    tokens |= expand(norm_key(latin))
    return tokens


def resume_token_set(resume_skills: list) -> set[str]:
    """合并简历里所有技能的检索键。兼容 [{name:...}] 与纯字符串两种形态。"""
    tokens: set[str] = set()
    for item in resume_skills or []:
        name = item.get("name") if isinstance(item, dict) else str(item)
        tokens |= skill_tokens(name or "")
    return tokens


def _is_latin(token: str) -> bool:
    """纯拉丁/数字的 token（Java、CSS、Node.js、C++）。"""
    return all(not ("一" <= ch <= "鿿") for ch in token)


# 「短名 + 版本号」的形态：C++ → C++17、Python → Python3、Vue → Vue 3。
# 只认数字与小数点，别的一律不认 —— 这条严格性正是它安全的原因：
#   Java vs JavaScript 多出来的是 "Script"，不匹配 → 仍然判不同技术
#   C    vs C++        多出来的是 "++"，不匹配    → 仍然判不同技术
_VERSION_SUFFIX = re.compile(r"[ .\-_]*[vV]?[0-9][0-9.]*$")


def _version_related(a: str, b: str) -> bool:
    """两个拉丁 token 是否只差一个版本号（C++ / C++17、Python / Python3）。

    2026-12-15 端到端实测发现：简历技能写「C++17」，JD 要求「C++」，
    精确匹配判为未命中 → 一个真正会 C++ 的人在这条上被判缺项。
    实测 job#205「软件测试实习生」（必备 = C++ + 功能测试）因此得 0/2。
    """
    if a == b or not a or not b:
        return False
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    if not long_.startswith(short):
        return False
    return bool(_VERSION_SUFFIX.fullmatch(long_[len(short):]))


def skill_hit(resume_tokens: set[str], skill: str) -> bool:
    """简历是否覆盖该条要求。任一候选 token 命中即算满足。

    拉丁词必须**精确相等**，不能子串包含（2026-12-15 修）
        原来双向子串让「Java」命中「JavaScript」、「C」命中「CSS」「C++」、
        「SQL」命中「MySQL」「PostgreSQL」。后果不是"分数略高"：
        实测 A（Java 后端，简历里没有 JS）投「全栈 AI 开发实习生」
        （必备 JSON = [CSS, JavaScript]）被判 1/2 命中 → 50% → **正好过阈值 → pass**。
        一个技能完全不重合的岗位就这样进了推荐列表。
        这比"分数虚高"严重得多 —— 它直接改变决策。

        中文词保留子串匹配：「自动化测试」应命中「自动化测试经验」，
        中文没有词边界，按整串相等会漏掉大量同义要求。

    前缀冲突手工放行（见 _SKILL_PREFIX_OK）：K8s/Kubernetes、PG/PostgreSQL
    这类缩写靠别名表处理，不靠子串。

    版本号差异算命中（2026-12-15 补）
        「C++17」与「C++」、「Python3」与「Python」、「Vue 3」与「Vue」
        指的是同一项技术。原来精确匹配把它判成两项，实测让一个会 C++ 的人
        在「软件测试实习生」（必备 C++ + 功能测试）上拿 0/2。
        只放行"短名 + 纯数字版本"这一种形态，所以 Java≠JavaScript、
        C≠C++ 这些必须区分的情况不受影响（见 _version_related）。
    """
    for jd_token in skill_tokens(skill):
        is_generic = jd_token in _GENERIC_TOKENS
        for resume_token in resume_tokens:
            if jd_token == resume_token:
                # 泛化词不算命中：'ai' == 'ai' 说明两边都只说了"AI"，
                # 没有证明任何具体能力。见 _GENERIC_TOKENS 的注释。
                if is_generic:
                    continue
                return True
            # 版本号差异（C++ / C++17）：泛化词不放行，'ai' 不该因为 'ai2' 命中
            if not is_generic and _version_related(jd_token, resume_token):
                return True
            # 拉丁词：只接受精确相等，或别名表里已归一的同义
            if _is_latin(jd_token) or _is_latin(resume_token):
                continue
            # 中文词：子串匹配（双向），解决「自动化测试」vs「自动化测试经验」
            # 中文的下限是 2 字而不是 3 —— 「测试」「前端」「算法」都是 2 字，
            # 这是中文技能词最常见长度。拉丁保持 3 是为了不放 Go 命中 Django。
            if _cn_contains(jd_token, resume_token) or _cn_contains(resume_token, jd_token):
                return True
    return False


# 中文子串放行的最低覆盖率（2026-12-15 第三轮）
#   原来只要 ≥2 字就双向放行：简历「测试」命中 JD「性能测试与压测平台搭建」，
#   JD「开发」命中简历「后端开发」—— 前者把一个短词当成了整条要求，后者是泛化词。
#   现在要求：短串不是泛化词，且（≥4 字 或 覆盖长串 ≥ 50%）。
#   「自动化测试」⊂「自动化测试经验」 5/7 ✓；「测试」⊂「性能测试经验」 2/6 ✗；
#   「接口测试」⊂「接口自动化测试」不是子串，本来就不命中（交给语义判定）。
_CN_MIN_RATIO = 0.5


def _cn_contains(short: str, long_: str) -> bool:
    if len(short) < 2 or short == long_ or short not in long_:
        return False
    if short in _GENERIC_TOKENS:
        return False
    return len(short) >= 4 or len(short) / len(long_) >= _CN_MIN_RATIO


def split_hits(resume_tokens: set[str], skills: list[str]) -> tuple[list[str], list[str]]:
    """返回 (命中列表, 未命中列表)。"""
    hit = [s for s in skills if skill_hit(resume_tokens, s)]
    miss = [s for s in skills if s not in hit]
    return hit, miss
