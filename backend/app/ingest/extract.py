"""LLM 结构化抽取（简历侧 IE，不是 RAG）。

这个模块的定位是信息抽取：把分段文本映射成固定字段。
不检索、不生成、不润色 —— 生成类工作属于改写层，混在一起会让抽取结果不可复现。

三条硬约束写进了 prompt，因为它们是幻觉的主要入口：
  1) 只依据原文，缺失填 null —— 简历里"没写"和"没写清楚"是两件事，后者不能猜
  2) 技能只抽原文出现过的 —— 否则模型会把 JD 里的常见技能"补"给候选人
  3) edu_fulltime 三态 —— 没提统招就是 null，不能默认成"要求"或"不要求"
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..llm.deepseek import chat_json, parse_json_object
from ..llm.errors import PermanentError
from .segment import Chunk

logger = logging.getLogger(__name__)

EDU_RANK = {"未知": 0, "其他": 1, "大专": 2, "本科": 3, "硕士": 4, "博士": 5}

SYSTEM_PROMPT = """你是简历信息抽取引擎。从给定文本中抽取结构化字段，严格遵守：

1. 只能依据原文。原文没有的信息填 null 或空数组，禁止推测、补全、美化。
2. 禁止输出原文未出现的公司名、学校名、技能名、职称。
2a. **原样抄录，不要改动空格**。原文「MySQL PG」「RabbitMQ XXL-job」「Agent Workflow」
   里的空格必须保留 —— 写成「MySQLPG」「RabbitMQXXL-job」会让技能名变成另一项，
   下游按名字去重和匹配就全错了。同理不要合并或拆分英文词。
3. 时间统一格式：能确定到月写 "YYYY-MM"，只能确定年份写 "YYYY"，无法确定写 null。
4. edu_fulltime 必须三态：原文明确写"统招/全日制"填 true；明确写"非全日制/自考/成人/函授"填 false；没提填 null。
5. work_years 依据工作经历的起止时间累加估算，保留一位小数；无工作经历填 0。
6. 只输出 JSON 对象，不要任何解释文字或 Markdown 代码块。"""

# 强化提示版：首轮抽取质量差时用它重试。差别在于强调"逐段核对"与"宁缺勿滥"，
# 对分段抽取容易漏读的情况有帮助
SYSTEM_PROMPT_STRICT = """你是简历信息抽取引擎。这一次请格外仔细，逐字核对输入文本。

1. 只能依据原文。原文没有的信息填 null 或空数组，禁止推测、补全、美化。
2. **逐字核对**：把输入里的每一行都看一遍，不要跳过任何一行、不要只看开头。
2b. 抄录时保留原文空格：「MySQL PG」不是「MySQLPG」，「Agent Workflow」不是「AgentWorkflow」。
3. 技能、经历、项目里的要点要抽全，不要只抽最显眼的一两条。
4. 时间统一格式：能确定到月写 "YYYY-MM"，只能确定年份写 "YYYY"，无法确定写 null。
5. edu_fulltime 必须三态：原文明确写"统招/全日制"填 true；明确写"非全日制/自考/成人/函授"填 false；没提填 null。
6. 只输出 JSON 对象，不要任何解释文字或 Markdown 代码块。"""

# 整份一次抽取：首轮分段抽取质量差时的另一种策略。
# 分段会把上下文切碎，跨段的同一条经历可能被拆到两段里；
# 整份一次能让模型看到全局，代价是单次输入更长、输出更容易漏字段
WHOLE_TEMPLATE = """简历全文：

<<<
{text}
>>>

请一次性输出如下结构的 JSON（字段名不可变，未知填 null 或 []）：
{{
  "edu_level": "大专|本科|硕士|博士|其他|未知",
  "edu_fulltime": true|false|null,
  "school": "学校名",
  "major": "专业",
  "graduation_year": 2023,
  "work_years": 3.5,
  "skills": [{{"name": "技能名", "level": "熟练/精通等原文措辞，无则 null", "evidence": "原文依据片段"}}],
  "experiences": [{{"company": "公司", "title": "职位", "city": "工作城市，原文未写则 null", "start": "YYYY-MM", "end": "YYYY-MM 或 null 表示至今", "highlights": ["职责或成果，逐条"]}}],
  "projects": [{{"name": "项目名", "role": "角色", "tech": ["技术栈"], "highlights": ["描述，逐条"]}}]
}}"""

# 可选的抽取策略。默认分段；质量自评不通过时换着试
STRATEGIES = ("segments", "whole", "strict")

USER_TEMPLATE = """简历文本（第 {index} 段，共 {total} 段）：

<<<
{text}
>>>

请输出如下结构的 JSON（字段名不可变，未知填 null 或 []）：
{{
  "edu_level": "大专|本科|硕士|博士|其他|未知",
  "edu_fulltime": true|false|null,
  "school": "学校名",
  "major": "专业",
  "graduation_year": 2023,
  "work_years": 3.5,
  "skills": [{{"name": "技能名", "level": "熟练/精通等原文措辞，无则 null", "evidence": "原文依据片段"}}],
  "experiences": [{{"company": "公司", "title": "职位", "city": "工作城市，原文未写则 null", "start": "YYYY-MM", "end": "YYYY-MM 或 null 表示至今", "highlights": ["职责或成果，逐条"]}}],
  "projects": [{{"name": "项目名", "role": "角色", "tech": ["技术栈"], "highlights": ["描述，逐条"]}}]
}}"""


class SkillItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str
    level: str | None = None
    evidence: str | None = None


class ExperienceItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    company: str | None = None
    title: str | None = None
    # 工作城市。匹配的城市硬约束依赖它：简历侧没有城市，就无法判断 JD 的
    # 「北京」是否匹配。这是 M2 的必要输入，不能靠 JD 侧单方面决定
    city: str | None = None
    start: str | None = None
    end: str | None = None
    highlights: list[str] = Field(default_factory=list)


class ProjectItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str | None = None
    role: str | None = None
    tech: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list)


class ResumeExtract(BaseModel):
    """单段抽取结果。字段全部可空：一份简历的某一段本来就可能只有项目没有教育。"""

    model_config = ConfigDict(extra="ignore")

    edu_level: str | None = None
    edu_fulltime: bool | None = None
    school: str | None = None
    major: str | None = None
    graduation_year: int | None = None
    work_years: float | None = None
    skills: list[SkillItem] = Field(default_factory=list)
    experiences: list[ExperienceItem] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)


def _validate(payload: dict, what: str) -> ResumeExtract:
    try:
        return ResumeExtract.model_validate(payload)
    except ValidationError as exc:
        # 结构不合约等于 prompt 与模型输出脱节，重试无意义，直接暴露
        raise PermanentError(
            "模型输出的字段结构不符合约定",
            detail=f"{what}: {exc.errors()[:3]}",
        ) from exc


async def extract_profile(chunks: list[Chunk], strategy: str = "segments") -> tuple[dict, dict]:
    """按指定策略抽取后合并。

    返回 (画像 dict, 元信息)。元信息含 token 成本，用于对照单份 0.5 元上限。

    三种策略
        segments（默认）：逐段抽再合并。稳，但段落切碎时可能漏。
        whole：整份一次抽。上下文完整，跨段的经历不会被拆散。
        strict：逐段抽，但提示词强调"逐字核对、抽全"。
    首轮质量自评不通过时，由调用方换策略重试。
    """
    partials: list[ResumeExtract] = []
    tokens_in = tokens_out = reasoning_tokens = 0
    cost = 0.0

    # 整次抽取共用一个会话 ID。分段之间的 system prompt 完全相同，
    # 网关的 prompt 缓存因此能命中，成本明显低于每次换会话
    session = f"resume-extract-{uuid.uuid4().hex[:12]}"

    if strategy == "whole":
        text = "\n".join(chunk.text for chunk in chunks)
        calls = [(SYSTEM_PROMPT, WHOLE_TEMPLATE.format(text=text))]
    elif strategy == "strict":
        calls = [
            (
                SYSTEM_PROMPT_STRICT,
                USER_TEMPLATE.format(index=c.index + 1, total=len(chunks), text=c.text),
            )
            for c in chunks
        ]
    else:
        calls = [
            (
                SYSTEM_PROMPT,
                USER_TEMPLATE.format(index=c.index + 1, total=len(chunks), text=c.text),
            )
            for c in chunks
        ]

    for index, (system, user) in enumerate(calls, start=1):
        result = await chat_json(
            system,
            user,
            what=f"简历抽取 {strategy} 第{index}/{len(calls)}段",
            session_id=session,
            # 同一份简历重新解析时复用上次的抽取结果。
            # 三种策略会对同一段文本各试一次，缓存能省掉后面的重复调用
            cache_tag="resume_extract",
        )
        tokens_in += result.tokens_in
        tokens_out += result.tokens_out
        reasoning_tokens += result.reasoning_tokens
        cost += result.cost_cny

        partials.append(_validate(parse_json_object(result.text, what="简历抽取"), "简历抽取"))

    merged = _merge(partials, "\n".join(c.text for c in chunks))
    # 模型抄长技能串时会吃掉英文之间的空格（「MySQL PG」→「MySQLPG」）。
    # prompt 里已经写了约束，但这是模型的稳定倾向，光靠提示词不够 ——
    # 用原文把空格补回来，属于可以硬校验的那类问题。
    _restore_spacing(merged, "\n".join(c.text for c in chunks))
    meta = {
        "chunks": len(chunks),
        "strategy": strategy,
        "calls": len(calls),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "reasoning_tokens": reasoning_tokens,
        "cost_cny": round(cost, 4),
    }
    logger.info("简历抽取完成：策略 %s，%d 段，¥%.4f", strategy, len(calls), cost)
    return merged, meta


def _proj_key(name: str) -> str:
    """项目的去重键：去掉分隔符、标点、大小写差异后比较。

    为什么不能直接用原名字（2026-12-14 实测）
        同一份简历里同个项目会被模型抽出两个名字：
            「JobPilot|智能求职决策 Agent」
            「JobPilot 智能求职 Agent 系统」
            「个人博客项目·全栈工程师」
            「个人博客项目」
        原样比较它们是四个不同项目，画像里就会出现重复项。
        这类差异全部来自「分隔符 + 后缀」，规范化后应当相等。

    规范化做三件事：
      1. 全角→半角（NFKC），大小写折叠
      2. 去掉 ｜|·/、（）() 这类分隔符与括号
      3. 去掉「系统」「实践」「平台」这类环境词后缀
         （**不去「项目」**：它是项目名的一部分，
          去掉后「个人博客项目」变「个人博客」，
          和「个人博客项目全栈工程师」反而不像了）
    """
    s = unicodedata.normalize("NFKC", name or "").strip().lower()
    s = re.sub(r"[|｜·•/\\、,，:：;；\-—_()（）\[\]【】]", " ", s)
    s = re.sub(r"\s+", "", s)
    for suffix in ("系统", "实践", "平台"):
        if s.endswith(suffix) and len(s) > len(suffix) + 2:
            s = s[: -len(suffix)]
    return s


def _similar_proj_key(name: str, existing: dict[str, "ProjectItem"]) -> str | None:
    """在已有项目里找同名/近名的那一个。找不到返回 None。

    三条判据（任一命中即认为是同一个项目）：
      1. 规范化后完全相等
      2. 一个是另一个的前缀，且短的那个 ≥ 6 字符
         （「个人博客」是「个人博客全栈工程师」的前缀）
      3. **字符 bigram 重叠率 ≥ 0.75**
         （「jobpilot智能求职决策agent」vs「jobpilot智能求职agent」——
          前缀判据不行，但 bigram 重叠率 0.84，能认出来）

    为什么需要第 3 条
        模型对同一个项目会给出不同的名字变体：
            「JobPilot|智能求职决策 Agent」/「JobPilot 智能求职 Agent 系统」
            「xv6 操作系统内核实践|MIT 6.S081(2021)」/「MIT 6.S081 (2021) xv6 课程实验」
        只做前缀匹配会漏掉这些，画像里就出现 8 个项目但实际只有 4 个。
    """
    k = _proj_key(name)
    if not k:
        return None
    if k in existing:
        return k
    k_grams = _bigrams(k)
    for other in existing:
        short, long_ = sorted((k, other), key=len)
        if len(short) >= 4 and long_.startswith(short):
            return other
        # 短名太短时 bigram 重叠会虚高（「个人博客」vs「个人博客全栈」），
        # 所以只有两边都够长才比
        if len(k) < 8 or len(other) < 8:
            continue
        o_grams = _bigrams(other)
        if not o_grams:
            continue
        if k_grams:
            overlap = len(k_grams & o_grams) / min(len(k_grams), len(o_grams))
            if overlap >= 0.75:
                return other
        # 词序不同的写法靠公共子串兜底：
        #   「xv6操作系统内核实践mit6.s0812021」
        #   「mit6.s0812021xv6课程实验」
        # bigram 重叠率不够（顺序被打乱），但公共子串 mit6.s0812021 有 13 字符。
        # 阈值取 ratio ≥ 0.4 而不是 0.6：中文项目名常有「课程实验」这类
        # 描述性后缀，占比会拉低；靠绝对长度（≥8）来保证不是在匹配偶然的短串
        lcs = _longest_common_substring(k, other)
        if len(lcs) >= 8 and len(lcs) / len(short) >= 0.4:
            return other
    return None


def _bigrams(text: str) -> set[str]:
    """字符二元组集合。中文没有空格分词，bigram 是最稳的近似。"""
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _longest_common_substring(a: str, b: str) -> str:
    """最长公共子串（连续）。用于识别词序被打乱的同名项目。

    用经典 DP，O(len(a)×len(b))。项目名最多几十字符，开销可忽略。
    """
    if not a or not b:
        return ""
    prev = [0] * (len(b) + 1)
    best_len = best_end = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best_len:
                    best_len = cur[j]
                    best_end = i
        prev = cur
    return a[best_end - best_len : best_end]


def _restore_spacing(profile: dict, source_text: str) -> int:
    """把被模型吃掉空格的英文词，按原文补回来。

    为什么需要这一步（2026-12-14 实测）
        原 PDF 文本层写的是「MySQL PG」「RabbitMQ XXL-job」「Agent Workflow」，
        但抽取结果里变成「MySQLPG」「RabbitMQXXL-job」「AgentWorkflow」。
        后果不只是难看：
          · 技能名成了另一个词，和 JD 里的「MySQL」对不上，判定直接判缺
          · 同义词合并、跨简历去重都按名字比，一个空格就是两条不同技能
        prompt 里已经加了「原样抄录」约束，但模型对长串仍会合并 —— 所以补一道
        代码校验：只在原文确实出现过带空格的写法时才补，绝不凭空造新拼写。

    策略：对每个"全小写化后无空格等于原文某段去空格"的情形，用原文那段替换。
    返回修正条数，供日志/测试断言。
    """
    if not source_text:
        return 0

    # 原文里所有"含空格的多词片段"，按去空格后的形式建索引
    # 例：'MySQL PG' -> 'mysqlpg'；'Agent Workflow' -> 'agentworkflow'
    spaced: dict[str, str] = {}
    for match in re.finditer(r"[A-Za-z][A-Za-z0-9+#.\-]*(?:[ \u00a0][A-Za-z0-9+#.\-]+)+", source_text):
        run = match.group(0).strip()
        key = re.sub(r"[ \u00a0]", "", run).lower()
        if len(key) >= 4:
            spaced.setdefault(key, run)

    if not spaced:
        return 0

    fixed = 0

    def fix_name(name: str) -> str:
        nonlocal fixed
        if not name or " " in name:
            return name
        original = spaced.get(re.sub(r"\s", "", name).lower())
        if original and original != name:
            fixed += 1
            return original
        return name

    for skill in profile.get("skills") or []:
        if isinstance(skill, dict):
            skill["name"] = fix_name(str(skill.get("name") or ""))
        elif isinstance(skill, str):
            idx = (profile.get("skills") or []).index(skill)
            profile["skills"][idx] = fix_name(skill)

    for proj in profile.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        if proj.get("name"):
            proj["name"] = fix_name(str(proj["name"]))
        tech = proj.get("tech") or []
        proj["tech"] = [fix_name(str(t)) for t in tech]

    return fixed


# 常见城市名，用于从学校名/联系方式行里认出城市。
# 不做地理知识库，只覆盖招聘活跃的几十个城市 —— 认不出就返回 None，
# 不猜（宁可城市留空走 NEED_CONFIRM，也不要把「深圳」当成「深」）。
_CITY_NAMES = (
    "北京", "上海", "广州", "深圳", "杭州", "成都", "武汉", "南京", "西安",
    "苏州", "天津", "重庆", "长沙", "郑州", "合肥", "厦门", "福州", "济南",
    "青岛", "大连", "沈阳", "哈尔滨", "长春", "昆明", "南宁", "贵阳", "南昌",
    "石家庄", "太原", "兰州", "乌鲁木齐", "呼和浩特", "海口", "珠海", "东莞",
    "佛山", "中山", "惠州", "江门", "汕头", "湛江", "肇庆", "清远", "揭阳",
    "宁波", "温州", "嘉兴", "绍兴", "金华", "台州", "无锡", "常州", "南通",
    "徐州", "扬州", "镇江", "盐城", "泰州", "连云港", "芜湖", "泉州", "漳州",
)


# 校名里**看起来像城市名、但并不是校区所在地**的大学。
# 「中山大学」在广州不在中山，「南开大学」在天津不在南开区，
# 「同济」「复旦」这类干脆不含地名。这类学校一律返回 None ——
# 猜错城市会让城市硬约束把对口岗位全否掉，比留空严重得多。
_SCHOOL_FALSE_CITIES = {
    "中山大学": None, "南开大学": None, "同济大学": None, "复旦大学": None,
    "暨南大学": None, "华侨大学": None, "嘉庚学院": None,
}


def _city_from_school(school: str | None) -> str | None:
    """从学校名推断城市。

    只认两种可靠形态：
      ① 「城市名 + 大学/学院」开头：深圳大学、南京大学、武汉大学
      ② 「城市名 + 电子科技大学/理工大学/…」：杭州电子科技大学
    不认「华南师范大学」「中山大学」这类 —— 前者没有城市名，
    后者虽有「中山」但学校在广州（在 _SCHOOL_FALSE_CITIES 里显式排除）。
    """
    if not school:
        return None
    if school in _SCHOOL_FALSE_CITIES:
        return None
    for city in _CITY_NAMES:
        if school.startswith(f"{city}大学") or school.startswith(f"{city}学院"):
            return city
        # 「杭州电子科技大学」「深圳职业技术大学」这类：城市名在最前且后面跟院校性质
        if school.startswith(city) and any(
            k in school[:10] for k in ("大学", "学院", "职业技术", "电子科技", "理工")
        ):
            return city
    return None


def _city_from_source(source_text: str | None) -> str | None:
    """从简历开头几行（联系方式区）里认城市。

    简历惯例是「姓名 / 城市 ｜ 手机 ｜ 邮箱」或「现居深圳」。
    只在**前 400 字符**里找，避免正文里提到的公司所在地被误当成现居城市。
    取**出现的第一个**城市名：联系方式区里第一个城市通常就是现居地。
    """
    if not source_text:
        return None
    head = source_text[:400]
    best: tuple[int, str] | None = None
    for city in _CITY_NAMES:
        pos = head.find(city)
        if pos >= 0 and (best is None or pos < best[0]):
            best = (pos, city)
    return best[1] if best else None


def _longer(current: str | None, candidate: str | None) -> str | None:
    """两个候选值里取更长的那个（用于专业名、学校名这类"越完整越好"的字段）。

    为什么不用"后到覆盖"：模型对同一字段在不同段落会给出不同详细度的值。
    「个人简介：计算机专业在读」这一句会被抽成 major="计算机"，
    而教育段是「计算机科学与技术」。合并时谁在后面谁赢，结果就取决于
    段落顺序 —— 这是不可接受的随机性。
    取更长的那个是确定性规则，且符合"专业全称比简称更有信息量"。
    """
    if not current:
        return candidate or None
    if not candidate:
        return current
    return candidate if len(candidate) > len(current) else current


def _merge(partials: list[ResumeExtract], source_text: str = "") -> dict:
    """合并多段结果。

    冲突处理原则：
      · 学历取最高层次（同一份简历里可能既写大专又写后续本科）
      · 工作年限取最大（分段抽时每段只能看到局部经历，各自的累加都偏小）
      · 统招状态一旦有明确值就保留 —— 这是硬约束字段，宁可保留明确信号
      · 技能/经历/项目按业务键去重后拼接
    """
    edu_level = "未知"
    edu_fulltime: bool | None = None
    school = major = None
    graduation_year: int | None = None
    work_years = 0.0
    skills: dict[str, SkillItem] = {}
    experiences: dict[tuple[str, str], ExperienceItem] = {}
    projects: dict[str, ProjectItem] = {}

    for part in partials:
        if part.edu_level and EDU_RANK.get(part.edu_level, 0) >= EDU_RANK.get(edu_level, 0):
            edu_level = part.edu_level
            # 学历变更时同步更新学校/专业/毕业年，避免出现"硕士学历 + 本科学校"
            if part.school:
                school = _longer(school, part.school)
            # 专业取**更长的那个**，不是"后到的覆盖先到的"。
            # 实测（2026-12-14）：教育段抽出「计算机科学与技术」（对），
            # 个人简介段抽出「计算机」（模型把"计算机专业在读"当成了专业名），
            # 后者在合并时把前者覆盖掉了 —— 用户看到自己的专业被砍成一个词。
            # 长的那一版更可能是完整专业名（专业名很少比简称更短）。
            if part.major:
                major = _longer(major, part.major)
            if part.graduation_year:
                graduation_year = part.graduation_year

        if part.edu_fulltime is not None:
            edu_fulltime = part.edu_fulltime

        if part.work_years is not None:
            work_years = max(work_years, part.work_years)

        for skill in part.skills:
            key = skill.name.strip().lower()
            if key and key not in skills:
                skills[key] = skill

        for exp in part.experiences:
            key = ((exp.company or "").strip(), (exp.start or "").strip())
            if key == ("", ""):
                continue
            if key in experiences:
                # 同一段经历被两段文本各抽到一部分时，合并 highlights
                experiences[key].highlights.extend(exp.highlights)
            else:
                experiences[key] = exp

        for proj in part.projects:
            name = (proj.name or "").strip()
            if not name:
                continue
            key = _similar_proj_key(name, projects)
            if key:
                # 同名/近名项目：合并要点与技术栈，不重复建条目。
                # 名称保留**更长的**那个 —— 长的通常带角色或副标题
                target = projects[key]
                if len(name) > len(target.name or ""):
                    target.name = name
                for h in proj.highlights:
                    if h not in target.highlights:
                        target.highlights.append(h)
                for tech in proj.tech:
                    if tech not in target.tech:
                        target.tech.append(tech)
                if proj.role and not target.role:
                    target.role = proj.role
            else:
                projects[_proj_key(name)] = proj

    # 当前所在城市，三个来源按可靠性递减：
    #   ① 最近一段有城市的经历（最准：那是他实际在的地方）
    #   ② 学校所在城市（在校生通常就在学校城市 —— 本项目主要用户是在校生）
    #   ③ 简历开头联系方式行里的城市（"深圳 ｜ 13900002222 ｜ ..."）
    # 为什么补 ②③（2026-12-14 实测）
    #   原来只认 ①，而这三份测试简历的实习经历里都没单独写城市字段，
    #   结果 current_city 全是 None。下游匹配拿不到期望城市，
    #   全库 149 岗只能靠"简历推断的当前城市"兜底 —— 而它也是空的，
    #   于是城市判定全部退化成 NEED_CONFIRM。城市的可靠性决定了
    #   整个硬约束第一道闸门能不能用。
    current_city = None
    with_city = [e for e in experiences.values() if e.city]
    if with_city:
        current_city = max(with_city, key=lambda e: e.start or "").city
    if not current_city:
        current_city = _city_from_school(school) or _city_from_source(source_text)

    return {
        "basic": {
            "edu_level": edu_level,
            "edu_fulltime": edu_fulltime,
            "school": school,
            "major": major,
            "graduation_year": graduation_year,
            "work_years": round(work_years, 1),
            "current_city": current_city,
        },
        "skills": [s.model_dump() for s in skills.values()],
        "experiences": [e.model_dump() for e in experiences.values()],
        "projects": [p.model_dump() for p in projects.values()],
    }


# ---------------------------------------------------------------------------
# 跨简历合并：同一个人的多份简历 → 一份统一画像
# ---------------------------------------------------------------------------
# 为什么需要（用户实测提出）
#     同一个人会针对不同岗位准备多份简历：投后端的强调 Java/Redis，
#     投底层的强调 C++/epoll，投 Agent 的强调 RAG/MCP。
#     每份单独解析出来都是「部分真相」，而匹配必须用**全集**：
#     用户投后端岗时，简历里那份「底层版」没写的 Redis 经验也该算数。
#
# 合并语义（三条规则，缺一不可）
#     1. 并集：技能 / 项目 / 经历都取并集，同名项合并要点
#     2. 冲突取最新：工作年限、学历层次这类标量，取「最近一次简历」的值
#     3. 留痕：合并结果的每个字段都记下来自哪份简历，用户能核对
#
# 为什么不做成「自动合并所有简历」
#     用户可能同时维护「实习版」和「社招版」，这两份不该混。
#     所以合并是显式动作（用户勾选哪几份），结果单独存一条 profile，
#     不覆盖任何原简历的画像。


async def merge_profiles(items: list[dict], *, semantic_dedupe: bool = True) -> dict:
    """把多份简历画像合并成一份。

    items 的每一项形如：
        {"resume_id": 42, "file_name": "...", "updated_at": "...", "profile": {...}}
    **必须按时间从旧到新排序**（新值覆盖旧值）。

    semantic_dedupe=True 时，对合并后的要点再做一次**语义归并**：
    不同简历对同一件事的不同措辞会被压成一条（选写得最好的那条）。
    这是必需的 —— 实测一份经历的 12 条 highlights 实际只有 3 件事，
    机械去重（字符串相等）完全抓不到。关掉它只用于测试与离线场景。

    返回：
        {"basic": ..., "skills": [...], "experiences": [...],
         "projects": [...], "sources": {...}, "notes": [...]}
    """
    if not items:
        return {
            "basic": {},
            "skills": [],
            "experiences": [],
            "projects": [],
            "sources": {},
            "notes": ["没有可合并的简历"],
        }

    notes: list[str] = []
    sources: dict[str, list[int]] = {}

    # ---- basic：标量取最新（遍历顺序 = 从旧到新，后者覆盖前者）----
    basic: dict = {}
    # 学历取**最高**而不是最新：用户读了硕士不会因为新简历只写本科就降级
    best_edu_rank = 0
    best_edu: str | None = None
    for it in items:
        b = (it.get("profile") or {}).get("basic") or {}
        rid = it.get("resume_id")
        for key, value in b.items():
            if value in (None, "", [], {}):
                continue
            if key == "edu_level":
                rank = EDU_RANK.get(value, 0)
                if rank >= best_edu_rank:
                    best_edu_rank, best_edu = rank, value
                continue
            if key == "work_years":
                # 工作年限取**最大**：多份简历可能只在不同版本里写了不同时段，
                # 取最新会丢掉更早那份累计的年限
                try:
                    basic[key] = max(float(basic.get(key) or 0), float(value))
                except (TypeError, ValueError):
                    basic[key] = value
                sources.setdefault(key, []).append(rid)
                continue
            # 其余标量（学校/专业/毕业年/当前城市）：最新的说了算
            basic[key] = value
            sources.setdefault(key, []).append(rid)
    if best_edu:
        basic["edu_level"] = best_edu

    # ---- skills：并集，同名保留证据最长的 ----
    skills: dict[str, dict] = {}
    for it in items:
        for s in (it.get("profile") or {}).get("skills") or []:
            name = (s.get("name") or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in skills:
                old = skills[key]
                # 证据更完整的那条留下 —— 它更能支撑「我真的会这个」
                if len(s.get("evidence") or "") > len(old.get("evidence") or ""):
                    old["evidence"] = s.get("evidence")
                if not old.get("level") and s.get("level"):
                    old["level"] = s.get("level")
                sources.setdefault("skills", []).append(it.get("resume_id"))
            else:
                skills[key] = dict(s)
                sources.setdefault("skills", []).append(it.get("resume_id"))

    # ---- experiences：按 (公司, 起始月) 去重，要点合并 ----
    experiences: dict[tuple[str, str], dict] = {}
    for it in items:
        for e in (it.get("profile") or {}).get("experiences") or []:
            key = ((e.get("company") or "").strip(), (e.get("start") or "").strip())
            if key == ("", ""):
                continue
            if key in experiences:
                tgt = experiences[key]
                for h in e.get("highlights") or []:
                    if h not in tgt["highlights"]:
                        tgt["highlights"].append(h)
            else:
                experiences[key] = {
                    **e,
                    "highlights": list(e.get("highlights") or []),
                }
            sources.setdefault("experiences", []).append(it.get("resume_id"))

    # ---- projects：名称相似度去重，要点合并 ----
    projects: dict[str, dict] = {}
    for it in items:
        for p in (it.get("profile") or {}).get("projects") or []:
            name = (p.get("name") or "").strip()
            if not name:
                continue
            # 复用与单份简历合并同一套判据：规范化 + 前缀 + bigram + LCS
            probe: dict[str, ProjectItem] = {
                k: ProjectItem.model_validate(v) for k, v in projects.items()
            }
            hit = _similar_proj_key(name, probe)
            if hit and hit in projects:
                tgt = projects[hit]
                if len(name) > len(tgt.get("name") or ""):
                    tgt["name"] = name
                for h in p.get("highlights") or []:
                    if h not in tgt["highlights"]:
                        tgt["highlights"].append(h)
                for tech in p.get("tech") or []:
                    if tech not in tgt["tech"]:
                        tgt["tech"].append(tech)
                if p.get("role") and not tgt.get("role"):
                    tgt["role"] = p["role"]
            else:
                projects[_proj_key(name)] = {
                    **p,
                    "highlights": list(p.get("highlights") or []),
                    "tech": list(p.get("tech") or []),
                }
            sources.setdefault("projects", []).append(it.get("resume_id"))

    # 当前城市：从合并后的经历里取最近一段（与 _merge 同口径）
    with_city = [e for e in experiences.values() if e.get("city")]
    if with_city:
        basic["current_city"] = max(with_city, key=lambda e: e.get("start") or "").get("city")

    # ---- 语义归并 ----
    # 机械去重只能抓"完全相同"的字符串。实测一份经历的 12 条要点里
    # 同一件事被 3-4 种措辞重复描述（术语、主语、详略都不同），
    # 字符串比较一条都抓不到。所以最后过一遍模型做语义归并。
    #
    # 为什么在这里做而不是在单份简历的 _merge 里：
    #   单份简历内部重复少（同一次抽取的措辞一致），
    #   跨简历才是重复的主要来源 —— 而 _merge 看不到其他简历。
    deduped_count = {"experiences": 0, "projects": 0}
    if semantic_dedupe:
        from .dedupe import dedupe_highlights

        for e in experiences.values():
            before = len(e.get("highlights") or [])
            if before <= 1:
                continue
            ctx = f"{e.get('company') or ''} {e.get('title') or ''}".strip()
            e["highlights"] = await dedupe_highlights(e["highlights"], context=ctx)
            deduped_count["experiences"] += before - len(e["highlights"])

        for p in projects.values():
            before = len(p.get("highlights") or [])
            if before <= 1:
                continue
            p["highlights"] = await dedupe_highlights(
                p["highlights"], context=p.get("name") or ""
            )
            deduped_count["projects"] += before - len(p["highlights"])

    n = len(items)
    notes.append(f"合并了 {n} 份简历：技能 {len(skills)} 个、项目 {len(projects)} 个、经历 {len(experiences)} 段")
    if deduped_count["experiences"] or deduped_count["projects"]:
        notes.append(
            f"语义归并去掉 {deduped_count['experiences'] + deduped_count['projects']} 条重复要点"
            f"（经历 {deduped_count['experiences']} 条、项目 {deduped_count['projects']} 条）"
        )
    notes.append("工作年限取各版本最大值；学历取最高；其余标量以最新一份为准")
    return {
        "basic": basic,
        "skills": list(skills.values()),
        "experiences": list(experiences.values()),
        "projects": list(projects.values()),
        "sources": sources,
        "notes": notes,
    }
