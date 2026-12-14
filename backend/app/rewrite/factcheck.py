"""事实核查：判断改写示例是否引入了原文没有的内容。

分两层，顺序是有意的
    第一层规则（本模块）：比对数字、英文专名。这类违规有客观证据，一条正则就能抓，
    不花钱也不会误判。跑在 LLM 之前，能挡掉大部分硬造假。
    第二层语义（见 pipeline.py）：规则通过后再交给模型判断"职责程度"是否被抬高。
    先规则后模型，是因为让模型去数「3000万」在不在原文里，既贵又不可靠。

边界设定（用户决策为「宽松」，但保留一条硬下限）
    允许：补充通用表述、职责归纳、句式重组（「负责后端开发」→「负责后端服务的设计与实现」）
    禁止：新增数字、英文专名（技术名 / 公司名 / 项目代号）

为什么硬下限不能放宽
    通用表述被追问时还能圆回来；「日均 3000 万笔」被追问一次就穿。
    后者不是表述问题，是证据问题，而对求职者来说，面试穿帮的代价远大于简历好看。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# 数字：整数、小数、千分位、带单位（万 / 亿 / % / K）
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*\s*(?:万|亿|%|K|k|ms|s\b)?")
# 中文数字串。「三千万」与「3000万」必须被视为同一个数值，
# 否则示例只是把中文换成阿拉伯数字，就会被误判成凭空编造
_CN_NUM_RE = re.compile(r"[零一二两三四五六七八九十百千万亿]{2,10}")
# 英文专名：技术栈、公司代号、指标名（P99 / QPS / Kafka / Kubernetes）
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+#_-]{1,}")
# 英文虚词与常见非专名，避免把 "the" "and" 当成新事实
_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "have", "has", "had", "will", "can", "our", "your", "their", "its", "all",
    "not", "but", "you", "use", "used", "using", "based", "into", "over",
    # 单位与量词后缀：120ms / 3.14s / 40k 里的 ms/s/k 不是专名。
    # 不加这一条，「将 P99 延迟从 120ms 降到 45ms」会被判"新增专名 ms"。
    # 注意不要顺手把 qps/tps 加进来 —— 那是真实指标名，必须核查。
    "ms", "us", "ns", "s", "k", "m", "g", "kb", "mb", "gb", "tb",
    "px", "pt", "em", "rem", "d", "h", "min", "sec",
}

# 单字中文数词 + 量词/单位（「十人」「亿级」「三成」）—— 
# 原来的 _CN_NUM_RE 要求 2 个以上中文字符，导致「十人团队」「亿级用户」整类漏网。
# 这里单独补一条：单字数词后面必须是量词，避免「万一」「一线」这类词误报。
_CN_NUM_WITH_UNIT_RE = re.compile(
    r"[一二两三四五六七八九十百千万亿]+(?:人|个|名|位|条|次|项|年|月|日|天|小时|分钟|秒|级|倍|成|分|台|套|款|篇|页|家|所)"
)

# 职责等级：改写只能降，不能升。
# 为什么要代码执行而不是只写进 prompt —— 两个独立测试（白盒审计 + 简历改写审查）
# 都实测过：纯中文改写「参与→主导」「凭空加负责」全部通过原来的核查，
# 而 prompt 里早就写了「不得提高职责程度」。prompt 管不住的必须代码管。
_SENIORITY_LEVELS = (
    ("主导", 4), ("统筹", 4), ("独立负责", 4), ("独立设计", 4), ("牵头", 4),
    ("负责", 3), ("主持", 3), ("带领", 3), ("管理", 3),
    ("参与", 2), ("协助", 2), ("配合", 2),
    ("了解", 1), ("接触", 1),
)


def _seniority_hits(text: str) -> dict[str, int]:
    """文本里出现的职责词 → 最高等级。"""
    out: dict[str, int] = {}
    for word, level in _SENIORITY_LEVELS:
        if word in (text or ""):
            out[word] = max(out.get(word, 0), level)
    return out


def check_seniority_inflation(example: str, source_text: str) -> list[str]:
    """检查改写是否抬高了职责程度。

    判定：改写里出现的高职级词，必须在**原文的对应位置**也有。
    不能因为"原文别处出现过主导"就允许这一句写主导 —— 那是把 A 项目的
    职级搬到 B 项目上，面试官一问就穿（两个 agent 都实测到这个漏洞：
    SOURCE 里有「主导风控引擎重构」，于是「负责支付链路」改成「主导支付链路」
    全部放行）。

    做法：对每个高职级词，要求它出现在原文里**与示例有共同锚点**的句子里。
    锚点取示例里的拉丁专名和数字——那是这段改写在说的具体事。
    找不到共同锚点时，退化为"原文里不得出现该词"，宁可严一点。

    「主导→负责」「负责→参与」是修正，永远放行。
    """
    dst = _seniority_hits(example)
    if not dst:
        return []

    # 示例里的锚点：专名 + 数字，用来定位它讲的是原文哪一句
    anchors = {t.lower() for t in extract_latin_terms(example)}
    anchors |= {f"{v:g}" for v in extract_number_values(example) if v > 10}

    # 按句切原文，找与示例相关的句子。
    # 没有锚点时不能退回全文 —— 全文里任何一句的「负责」都会给示例背书，
    # 等于没查。这时改成"整份原文都不得含该词"之外，只看同一句有没有共同词。
    sentences = [s for s in re.split(r"[。；;！!？?\n]", source_text or "") if s.strip()]
    if anchors:
        related = [
            s for s in sentences
            if any(a in s.lower() for a in anchors)
        ]
    else:
        # 无锚点：用示例里的中文实词（2 字以上）找相关句
        bigrams = {
            (example[i:i + 2])
            for i in range(len(example) - 1)
            if all("\u4e00" <= ch <= "\u9fff" for ch in example[i:i + 2])
        }
        related = [
            s for s in sentences
            if sum(1 for b in bigrams if b in s) >= 2
        ]
    scope = "".join(related) if related else ""
    src = _seniority_hits(scope)

    issues: list[str] = []
    for word, level in dst.items():
        if level >= 3 and word not in src:
            issues.append(f"抬高了职责程度（「{word}」在描述这件事的原文里没有）")
    return issues

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_BIG_UNITS = {"万": 10_000, "亿": 100_000_000}

# 包含中文数字字符但并非数量的常见词，直接跳过避免误报
_CN_FALSE_POSITIVES = {"万一", "千万不要", "百分之", "一般", "一致", "统一", "一线", "十分"}


def cn_to_number(text: str) -> float | None:
    """把「三千万」「一百二十」转成数值。无法解析时返回 None。"""
    if not text or text in _CN_FALSE_POSITIVES:
        return None
    total = 0.0
    section = 0.0
    number = 0.0
    for ch in text:
        if ch in _CN_DIGITS:
            number = float(_CN_DIGITS[ch])
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            if number == 0:
                number = 1.0  # 「十」单独出现表示 10
            section += number * unit
            number = 0.0
        elif ch in _CN_BIG_UNITS:
            unit = _CN_BIG_UNITS[ch]
            section = (section + number) * unit
            total += section
            section = 0.0
            number = 0.0
        else:
            return None
    value = total + section + number
    return value if value > 0 else None


def extract_number_values(text: str) -> set[float]:
    """提取全部数值（阿拉伯数字 + 中文数字），用于跨写法比对。

    统一成数值而不是字符串：这是「3000万 = 三千万」能被正确识别的唯一办法。
    误报的代价是让用户困惑（明明没编造却被标红），比漏报更伤信任。
    """
    values: set[float] = set()

    for match in _NUMBER_RE.findall(text or ""):
        token = re.sub(r"\s+", "", match)
        m = re.match(r"(\d+(?:[.,]\d+)*)(万|亿|K|k|%|ms)?", token)
        if not m:
            continue
        try:
            base = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        unit = m.group(2)
        if unit == "万":
            base *= 10_000
        elif unit == "亿":
            base *= 100_000_000
        elif unit in ("K", "k"):
            base *= 1_000
        values.add(base)

    for match in _CN_NUM_RE.findall(text or ""):
        number = cn_to_number(match)
        if number is not None:
            values.add(number)

    # 单字数词 + 量词：「十人」「亿级」。
    # 注意「亿级」「千万级」这类，数词部分可能只是单个大单位字
    # （「亿」本身 cn_to_number 会返回 None，视为 1 亿）。
    for match in _CN_NUM_WITH_UNIT_RE.findall(text or ""):
        num_part = re.match(r"[一二两三四五六七八九十百千万亿]+", match).group(0)
        number = cn_to_number(num_part)
        if number is None and num_part in _CN_BIG_UNITS:
            number = float(_CN_BIG_UNITS[num_part])
        if number is not None:
            values.add(number)

    return values


@dataclass(slots=True)
class FactCheckResult:
    passed: bool
    issues: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return "；".join(self.issues) if self.issues else "通过"


def _normalize(text: str) -> str:
    """归一去空白，避免「3000 万」与「3000万」被判成不同。

    只删「数字与单位之间」的空白，不删所有空白。
    为什么（2026-12-14 实测）
        原来 `re.sub(r"\\s+", "", text)` 会把「python go kafka redis」
        粘成「pythongokafkarediskubernetes」，然后拉丁专名的词边界断言
        `(?<![a-z0-9])kafka(?![a-z0-9])` 永远匹配不到 —— 原文里明明有
        Kafka，却被判"新增专名"。合空间归一和专名匹配是两个需求，
        不能共用一次全局替换。
    """
    text = text or ""
    # 数字与中文单位之间的空白：3000 万 → 3000万
    text = re.sub(r"(?<=\d)\s+(?=[万亿%Kk])", "", text)
    # 数字与时间单位之间的空白：120 ms → 120ms
    text = re.sub(r"(?<=\d)\s+(?=(?:ms|us|ns|s|min|h|d)\b)", "", text)
    return text


def extract_latin_terms(text: str) -> set[str]:
    out: set[str] = set()
    for match in _LATIN_RE.findall(text or ""):
        if match.lower() in _STOPWORDS:
            continue
        if len(match) < 2:
            continue
        out.add(match)
    return out


def _fmt_num(value: float) -> str:
    """把数值还原成易读写法，用于错误提示（30000000 → 3000万）。"""
    if value >= 100_000_000:
        return f"{value / 100_000_000:g}亿"
    if value >= 10_000:
        return f"{value / 10_000:g}万"
    return f"{value:g}"


def check_org_entities(example: str, source_text: str) -> list[str]:
    """检查改写是否新增了中文机构名。

    为什么需要单独一条
        数字和拉丁专名都能正则抓，但中文公司名无法穷举
        （「阿里巴巴」「字节跳动」「某某科技」）。白盒审计实测：
        「在阿里巴巴负责交易系统稳定性建设」在旧实现下完全通过。
        这类造假最危险 —— 面试官一问"你在阿里做过什么"就穿帮。

    做法：不试图识别所有机构名，只抓"明确指向某个组织"的句式：
        「在 XX 负责/担任/工作」 「就职于 XX」「曾任 XX」「XX 公司/集团/科技/银行」
    然后把 XX 拿到原文里比对。找不到就拦。
    宁可误报（用户改一下措辞），不可漏报（凭空多一段大厂经历）。
    """
    text = example or ""
    src = _normalize(source_text).lower()
    issues: list[str] = []

    patterns = (
        r"在([\u4e00-\u9fa5A-Za-z]{2,12})(?:负责|担任|工作|任职|实习|就职)",
        r"(?:就职于|任职于|毕业于|曾任职|曾就职于)([\u4e00-\u9fa5A-Za-z]{2,12})",
        r"([\u4e00-\u9fa5]{2,10}(?:公司|集团|科技|银行|研究院|事业部|工作室))",
    )
    seen: set[str] = set()
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            name = match.group(1).strip()
            if len(name) < 2 or name in seen:
                continue
            seen.add(name)
            # 「在团队/在项目/在公司」这类泛指不算机构名
            if name in {"团队", "项目", "公司", "学校", "实验室", "部门", "小组"}:
                continue
            if name.lower() not in src:
                issues.append(f"新增机构名「{name}」，原文中未出现")
    return issues


def check_example(example: str, source_text: str) -> FactCheckResult:
    """规则层核查。source_text 是简历原文（按阅读顺序拼成）。

    判定口径：示例里出现的数值与英文专名，必须能在原文里找到。
    数值按「数值」而非字符串比对 —— 「三千万」与「3000万」是同一个事实的两种写法，
    按字符串比会把正常改写判成造假。
    「找不到」即视为新增事实，这是硬下限，不因「宽松」而放宽。

    2026-12-14 补三类漏网（两个独立测试都实测穿透了旧实现）：
      · 纯中文职责抬高（参与→主导）：check_seniority_inflation
      · 单字数词 + 量词（十人团队、亿级用户）
      · 拉丁词按子串比对（Java 被当成 JavaScript 命中）→ 改词边界
    """
    if not example or not example.strip():
        return FactCheckResult(True, [])

    norm_source = _normalize(source_text)
    issues: list[str] = []

    source_values = extract_number_values(source_text)
    for value in extract_number_values(example):
        if value not in source_values:
            issues.append(f"新增数字「{_fmt_num(value)}」，原文中未出现")

    # 拉丁专名：用词边界匹配，不能用裸子串。
    # 「Java」出现在原文时，「JavaScript」不该被判为已覆盖（反之亦然）。
    #
    # 边界不能用 (?<![a-z0-9]) —— _normalize 已经把空白删掉了，
    # 「Kafka 与 Redis」归一后是「Kafka与Redis」，CJK 字符既不是 [a-z0-9]
    # 也不是空白，边界断言会直接失效（实测把原文里明明有的 Kafka 判成新增）。
    # 这里用"前后不能是拉丁字母/数字"，CJK 视为分隔符。
    source_lower = norm_source.lower()
    for term in extract_latin_terms(example):
        pattern = r"(?<![a-z0-9])" + re.escape(term.lower()) + r"(?![a-z0-9])"
        if not re.search(pattern, source_lower):
            issues.append(f"新增专名「{term}」，原文中未出现")

    issues.extend(check_seniority_inflation(example, source_text))
    issues.extend(check_org_entities(example, source_text))

    return FactCheckResult(not issues, issues)
