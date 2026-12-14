"""把还原后的文本切成适合单次调用的分段。

依据项目决策：长简历不截断，按段抽取再合并。
    截断会丢掉最近的工作经历（通常写在简历后半），而那恰恰是匹配最看重的部分；
    先摘要再匹配则会丢掉硬约束需要的精确信息（学历层次、具体年限）。

切分点选在块边界而非字符位置：块边界是版面给出的天然语义单元，
从块中间切开会把一条工作描述劈成两半，抽取时两边都变成残缺句子。

**但块边界不等于安全边界**（2026-12-14 修复的真实 bug）
    一份简历的「项目经历」通常是：项目名 → 技术栈 → 项目介绍 → 个人职责 1/2/3/4。
    这些都是**独立的块**，按块累加切分时，一条 1800 字符的线很容易落在
    「项目介绍：……针对数据库查询效」这里，把一句话劈成
    「……查询效」+「率、缓存一致性……」。
    后果不是"少抽一点"，而是：
      · 前半段里项目名和技术栈在，但描述断了 → 模型抽出一条只有半句的项目
      · 后半段里只有职责但没有项目名 → 模型既不知道它属于哪个项目，
        也不知道该合并，于是整段丢掉
    实测：博客项目的 4 条职责里只抽到 1 条，而且是那半句话。

    修法不是调大 max_chars（治标，换份简历照样撞），而是**识别"未完成的块序列"**：
    切分时若当前块看起来是某个项目/经历的续行（章节内的职责条目、以标点/连接词
    开头、或紧跟在未结束的编号后面），就不能在这里切 —— 向前回退到该章节的
    起始块再切。宁可让一段超过 max_chars，也不要切碎一条项目描述。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .layout import Block

# 单段目标长度。DeepSeek 上下文 1M，这个值不是为了塞得下，
# 而是为了让单次输出保持在结构化字段可控的范围内（输出过长容易漏字段）
MAX_CHUNK_CHARS = 1800

# 段落/章节标题。命中这些的行是"新的一大块"的开始 —— 在它之前切是安全的。
#
# 为什么要收这么多变体（2026-12-14 多格式测试暴露）
#   原来只有 18 个中文词，测试 10 种真实排版时有 2 份识别不到章节：
#     · 英文简历：EDUCATION / WORK EXPERIENCE / PROJECTS / SKILLS 一个都不认
#     · 密集排版：标题和内容挤在同一行（「教育经历　华南理工大学…」），
#       因为下面的长度上限是 20 字符，整行超长就被判为"不是标题"
#   前者导致英文简历被当成一个整块直接送模型，后者导致本该切 5 段的地方
#   只切了 2 段 —— 段落越大，单次输出越容易漏字段。
_SECTION_TITLES = (
    # 中文常见写法
    "教育经历", "教育背景", "学历背景", "学习经历",
    "工作经历", "工作经验", "实习经历", "实习经验", "职业经历",
    "项目经历", "项目经验", "项目作品", "代表项目",
    "专业技能", "技能特长", "掌握技能", "技能清单", "技术能力",
    "个人优势", "自我评价", "个人总结", "个人简介",
    "荣誉奖项", "获奖情况", "所获奖励", "证书",
    "校园经历", "在校经历", "社团经历", "学生工作",
    "个人信息", "基本信息", "个人资料", "联系方式", "求职意向",
    # 英文（大小写不敏感，见 _looks_like_section_start 的 lower 比较）
    "education", "work experience", "experience", "employment",
    "professional experience", "internship", "projects", "project experience",
    "personal projects", "skills", "technical skills", "skill set",
    "awards", "honors", "achievements", "certifications",
    "summary", "profile", "about me", "contact",
)

# 编号条目的开头：1. / 2、/ (3) / 一、 —— 这类行是某个列表的成员，
# 它自己不是"新章节"，但它的**前一行**也不是章节边界
_NUMBERED_RE = re.compile(r"^\s*(?:\d+[.、)）]|[（(]\d+[)）]|[一二三四五六七八九十]+[、.])")

# 明显是"上一句的续行"：以这些开头说明这一行不是新语义单元的起点
_CONTINUATION_PREFIX = (
    "率", "度", "化", "性", "的", "和", "与", "及", "或", "等", "并", "而",
    "从", "在", "为", "对", "把", "被", "使", "让", "是", "有", "了",
)

# 章节标题与正文之间的分隔符：密集排版的「教育经历　华南理工大学…」用这些隔开
_TITLE_SEPARATORS = ("　", "：", ":", "|", "｜", "·", "—", " ", "\t")

# 这些词出现在「词：内容」形态时**不算**章节标题 —— 它们是项目/经历内部的小标题。
# 典型：「技术栈：Java / Spring Boot」、「个人职责：」、「项目介绍：」
#
# 为什么必须排除（2026-12-14 多格式测试实测）
#   把「技术栈：…」当章节标题会让项目被切成「名称一段、技术栈+职责一段」，
#   模型在后者里看不到项目名 —— 正是最开始要修的那个「博客项目只抽到半句」
#   的同一个 bug，只是从另一个入口复发了。
_INLINE_AMBIGUOUS = frozenset({
    "技术栈", "个人职责", "职责", "项目介绍", "项目描述", "工作内容",
    "实践内容", "主要工作", "负责内容", "成果", "产出", "难点", "亮点",
    "任职要求", "岗位职责",
})


def _looks_like_section_start(text: str) -> bool:
    """这一行是不是章节标题（可以在它之前安全切分）。

    两种形态都认：
      · 整行就是标题：「教育经历」/「PROJECTS」
      · 标题 + 分隔符 + 正文：「教育经历　华南理工大学…」/「Skills: Java, …」

    第二种是密集排版的常见写法（一页塞满，标题不单独占行）。
    原来只认第一种 + 20 字符上限，这类简历就完全识别不到章节。
    """
    stripped = text.strip()
    if not stripped:
        return False
    lowered = stripped.lower()

    # 形态一：整行就是标题（去掉末尾冒号/空格）
    core = lowered.rstrip("：: 　")
    if len(core) <= 24 and any(core == t for t in _SECTION_TITLES):
        return True

    # 形态二：标题在行首，后面跟分隔符 + 正文（密集排版：标题不单独占行）
    for sep in _TITLE_SEPARATORS:
        if sep not in lowered:
            continue
        head = lowered.split(sep, 1)[0].strip().rstrip("：:")
        # 内部小标题排除：见 _INLINE_AMBIGUOUS 的说明
        if not head or head in _INLINE_AMBIGUOUS:
            continue
        if any(head == t for t in _SECTION_TITLES):
            return True

    return False


def _is_continuation(text: str) -> bool:
    """这一行是不是上一行的续行（不能在这里切）。

    三条判据，任一命中就算续行：
      1. 以中英文标点开头（，。、；：）—— 上一句没说完
      2. 以「率/度/化/的/和」这类虚词或半截词开头
      3. 上一行以「：」结尾且本行是编号条目（项目介绍的常见形态：
         「个人职责：」→「1.MySQL 性能优化：……」）
    """
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[0] in "，。、；：！？,.;:!?)）】」』":
        return True
    if stripped[0] in _CONTINUATION_PREFIX:
        return True
    return False


@dataclass(slots=True)
class Chunk:
    index: int
    text: str
    # 记录来源块，抽取结果出问题时可回到具体版面位置核查
    source_block_ids: list[int] = field(default_factory=list)


def chunk_blocks(blocks: list[Block], max_chars: int = MAX_CHUNK_CHARS) -> list[Chunk]:
    """按**章节**切段，章节内部一律不切。

    blocks 需已按阅读顺序排好。

    为什么不用"接近 max_chars 就切"
        因为一个项目在原文里是四五行：名称行、技术栈、项目介绍、「个人职责：」
        加编号条目。任何按长度切的策略都会在某两行之间落下 —— 而这两行之间
        正是"项目内部"。实测把博客项目切成「名称+介绍」和「职责列表」两半后，
        模型抽出的项目只剩一句半截的介绍，4 条职责全丢。

        章节是最小安全单位：教育经历 / 工作经历 / 项目经历 / 技能 / 个人优势。
        在这些标题处切，永远切不到某个项目的内部。

    代价
        一段可能远超 max_chars（项目多的简历，项目经历章节能到 3000+ 字）。
        这个代价是可接受的：模型上下文 1M，超长的坏处只是输出字段略松散；
        而切碎的坏处是**静默丢数据**，两者不是一个量级。
        真到极端（单章节超过 3 倍上限）才退化到按行切，并优先在
        看起来是新条目开头的位置切。
    """
    texts = [b.text.strip() for b in blocks]

    # 1) 找出章节边界：这些位置之前允许切
    section_starts: list[int] = [
        i for i, t in enumerate(texts) if t and _looks_like_section_start(t)
    ]

    # 2) 按章节分段
    spans: list[tuple[int, int]] = []  # [start, end)
    if not section_starts:
        spans = [(0, len(blocks))]
    else:
        if section_starts[0] > 0:
            spans.append((0, section_starts[0]))  # 章节之前的抬头部分（姓名/联系方式）
        for idx, start in enumerate(section_starts):
            end = section_starts[idx + 1] if idx + 1 < len(section_starts) else len(blocks)
            spans.append((start, end))

    # 3) 章节超长时才退化切分：只在"看起来是新条目"的行之前切
    chunks: list[Chunk] = []
    for start, end in spans:
        span_text = sum(len(texts[i]) for i in range(start, end))
        if span_text <= max_chars:
            _emit(chunks, blocks, texts, start, end)
            continue

        # 超长章节：**先按项目边界拆**，拆不动才按行贪心。
        #
        # 为什么必须拆（2026-12-14 实测）
        #   项目经历章节常有 2000+ 字符（3-4 个项目，每个带 4-5 条职责）。
        #   整段塞给模型时，它只抽"最显眼的那一条"—— 实测博客项目有 4 条
        #   职责（MySQL/Redis/RabbitMQ/分布式锁），模型只回了 1 条摘要。
        #   不是输入缺内容，是单次输出预算被前一个项目吃掉了。
        #
        # 切法：找到每个项目的**标题行**，然后从标题行切到下一个标题行之前。
        # 注意标题行本身可能是"项目名 | 角色 | github链接"里的一行，
        # 与它紧邻的技术栈行、介绍行、职责列表都属于同一个项目 —— 这些
        # 都不允许作为切点（用 _is_continuation + 标题检测双重把关）。
        item_starts = _find_item_starts(texts, start, end)
        if item_starts:
            bounds = [start] + item_starts + [end]
            for a, b in zip(bounds, bounds[1:]):
                if b > a:
                    _emit(chunks, blocks, texts, a, b)
            continue

        # 找不到条目边界：按行贪心，但避开续行
        buf_start = start
        size = 0
        for i in range(start, end):
            if not texts[i]:
                continue
            if size + len(texts[i]) > max_chars and i > buf_start and not _is_continuation(texts[i]):
                _emit(chunks, blocks, texts, buf_start, i)
                buf_start = i
                size = 0
            size += len(texts[i])
        _emit(chunks, blocks, texts, buf_start, end)

    return chunks


# 项目/经历条目标题里常见的日期行：`2026-04 - 2026-11`、`2026.04—至今`、`2026/04`。
# 这类行**不是**项目边界 —— 它是「日期 + 名称 + 角色/链接」三行式标题的第一行，
# 在它上面切会把日期孤立成一段（实测 #44 因此把 3 个项目拆成 8 段）
_DATE_LINE_RE = re.compile(
    r"^\s*\d{4}[-./年]\s*\d{1,2}"
    r"(?:\s*[-–—~至]\s*(?:\d{4}[-./年]\s*\d{1,2}|\d{1,2}|至今|现在))?\s*$"
)

# 项目内部的小标题：这些行以「：」结尾，但**不是**项目边界。
# 把「个人职责：」当成新项目会让标题行和它的职责列表被切到两段，
# 模型在职责那段里拿不到项目名，整段丢掉（实测）
_ITEM_INNER_LABELS = (
    "个人职责", "职责", "项目介绍", "项目描述", "技术栈", "工作内容",
    "实践内容", "主要工作", "负责内容", "成果", "产出", "难点", "亮点",
)


def _find_item_starts(texts: list[str], start: int, end: int) -> list[int]:
    """在一个超长章节内找"新条目"的起始行下标。

    标题有两种形态，都要认（2026-12-14 实测）
        两行式： `heartbeatd｜高性能服务` / `·全栈工程师 github…`
        三行式： `2026-04 - 2026-11` / `heartbeatd｜高性能服务` / `·全栈工程师 github…`
        三行式在 #44 里出现，若只认名称行，日期行会被孤立成一段，
        3 个项目被拆成 8 段、还抽出重复项目。

    什么算新条目
        · 日期行且**下一行**看起来是标题（名称行 / 角色续行）→ 边界落在日期行
        · 含「｜」「|」「·」的标题行
        · 一行里出现 GitHub 链接
        · 「项目名：」这种带冒号的短标题行（排除「个人职责：」等内部小标题）

    为什么不用"编号 1. 2. 3."
        因为编号在**单个项目内部**表示职责条目（1.MySQL 2.Redis 3.RabbitMQ），
        在章节内不是项目边界。按编号切会把一个项目拆成四段，模型分别看到
        "只有一条职责"的四个项目，反而更糟。
    """
    starts: list[int] = []
    for i in range(start + 1, end):
        text = texts[i]
        if not text:
            continue
        t = text.strip()
        if len(t) > 60:  # 项目名不会太长
            continue
        if _NUMBERED_RE.match(t):
            continue
        # 超长正文行（职责描述）不是标题
        if len(t) > 40 and not any(sep in t for sep in ("｜", "|")):
            continue
        # 内部小标题（个人职责：/项目介绍：/技术栈：…）不是项目边界
        core = t.rstrip("：: ").strip()
        if any(core == lab or core.startswith(lab) for lab in _ITEM_INNER_LABELS):
            continue
        # 日期行：三行式标题的起点。
        # 关键：边界必须落在**日期行**，让日期和它的标题/职责进入同一段；
        # 若把边界落在日期行的下一行，日期会被孤立成一段 17 字符的碎片
        if _DATE_LINE_RE.match(t):
            starts.append(i)
            continue
        # 以 · / | 开头的行是上一行标题的**续行**（「·全栈工程师 github…」）。
        # 在这里切会把项目名和它的角色/链接拆开，模型在后者里看不到项目名。
        if t.startswith(("·", "|", "｜")):
            if i - 1 >= start and (i - 1) not in starts and len(texts[i - 1]) <= 60:
                starts.append(i - 1)
            continue
        # 带分隔符的标题行
        if any(sep in t for sep in ("｜", "|", "·")) and not t.endswith(("。", "；")):
            starts.append(i)
            continue
        # 带 GitHub / 仓库链接
        if "github.com" in t.lower():
            starts.append(i)
            continue
        # 「XXX：」形式且后面内容很短（项目名行）
        if t.endswith(("：", ":")) and len(t) <= 30:
            starts.append(i)
    # 去掉紧邻的重复边界：日期行已是边界时，它下一行的项目名不该再算一次。
    # 否则 [32(日期), 33(名称)] 会让区间变成 [31,32) [32,33) [33,47)...，
    # 日期被孤立成 17 字符的碎片（实测 #42/#43 都出现过）
    cleaned: list[int] = []
    for idx in sorted(set(starts)):
        if cleaned and idx - cleaned[-1] <= 1:
            # 紧邻上一个边界：说明这一行是同一标题的组成部分，跳过
            continue
        cleaned.append(idx)
    return cleaned


def _emit(chunks: list[Chunk], blocks: list[Block], texts: list[str], start: int, end: int) -> None:
    """把 [start, end) 这一段块收成一个 Chunk。空段直接跳过。"""
    parts: list[str] = []
    ids: list[int] = []
    for i in range(start, end):
        if not texts[i]:
            continue
        parts.append(texts[i])
        ids.append(blocks[i].block_index)
    if not parts:
        return
    chunks.append(Chunk(index=len(chunks), text="\n".join(parts).strip(), source_block_ids=ids))
