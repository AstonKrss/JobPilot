"""语义归并：把「同一件事的不同写法」压成一条。

为什么需要（用户实测提出）
    同一个人的多份简历，对同一段经历会用不同措辞重复描述。合并后：
        法雷奥 · 12 条 highlights，实际只有 3 件事
          · PRD 拆解 + 需求澄清        → 第 1、7、10 条
          · Agent Skill workflow 沉淀  → 第 5、8、11 条
          · 熟悉业务流程               → 第 9、12 条
    机械去重（字符串相等）完全抓不到这种重复 —— 每一版的措辞都略有不同。

为什么用 LLM 而不是继续加规则
    第 1 条和第 7 条：
        「负责需求文档拆解与任务分配,对接研发团队完成需求澄清与模块边界确认」
        「参与 PRD(产品需求文档)的梳理与拆解,将业务需求细化为可执行任务,
          对接研发团队完成需求澄清与模块边界确认,协助完成任务分配与进度跟进」
    主语、动词、术语（需求文档 vs PRD）全都不同，但指的是同一条。
    任何基于词重叠、编辑距离、bigram 的规则都会判成"不同"——
    要么阈值放宽到误杀，要么收紧到抓不到。这是语义判断，必须用模型。

为什么是「选一条」而不是「合并成一条」
    用户说过：「这个 LLM 只需要选一个写的比较好的呀」。
    拼接会把两种措辞缝在一起，读起来像两个人写的。选最好的那条
    既保留信息量，又是流畅的人话。
"""

from __future__ import annotations

import logging

from ..llm.deepseek import chat_json, parse_json_object

logger = logging.getLogger(__name__)

DEDUPE_SYSTEM = """你是简历要点归并器。给定一批描述同一段经历的要点，它们来自同一个人不同版本的简历。

任务：识别哪些要点在说**同一件事**，每件事只保留**写得最好的那一条**。

判定「同一件事」的标准：
- 描述的是同一个工作内容/产出，即使措辞、术语、主语完全不同
- 例：「需求文档拆解与任务分配」和「PRD 梳理拆解、需求澄清」是同一件事
- 例：「整理 Agent Skill 工作流程」和「沉淀 agent skill workflow」是同一件事
- 反例：「PRD 拆解」和「测试用例编写」是不同的事（一个是需求侧，一个是测试侧）

「写得最好」的标准（按优先级）：
1. 信息量更大（有具体方法、工具、成果、数字）
2. 表述更专业（用正式术语而非口语）
3. 更简洁（同等信息量下不啰嗦）

**不要拼接**：不要把两条合写成一条新的句子。必须原样返回某一条的原文。
也不要为了凑数而保留重复项 —— 三条同一件事就只返回一条。

只输出 JSON：
{"keep": [{"ids": [1,7,10], "chosen": 10, "reason": "为何选这条"}]}

规则：
- keep 里每一项代表一件事，ids 是它包含的输入编号（含 chosen）
- chosen 必须出现在 ids 里，且必须是输入的某个编号
- 没有重复的条目也要单独出现在 keep 里（ids 只有它自己）
- reason 控制 20 字以内

额外的取舍规则：
- **纯链接/纯地址类条目**（如「项目地址:https://...」）不算要点，直接丢弃
- **项目概述类**（「基于 XX 构建的 YY 平台，围绕...」）与具体技术条目
  重复时，保留概述（它更适合做简历首句），但如果具体条目各有独立信息
  就都保留 —— 判断依据是「删掉后是否丢失信息」
- 宁可**多保留**一条可疑的，也不要误删有价值的内容"""


async def dedupe_highlights(highlights: list[str], *, context: str = "") -> list[str]:
    """语义归并一批要点，返回保留的条目（原样，不重写）。

    context 说明这批要点属于哪段经历，帮助模型判断"同一件事"。
    模型失败时**返回原列表** —— 宁可留重复，不能因归并失败丢掉内容。
    """
    if len(highlights) <= 1:
        return highlights

    numbered = "\n".join(f"{i}. {h}" for i, h in enumerate(highlights, start=1))
    user = (
        (f"这段经历是：{context}\n\n" if context else "")
        + f"要点列表（编号从 1 开始）：\n{numbered}\n\n请归并。"
    )

    try:
        result = await chat_json(
            DEDUPE_SYSTEM,
            user,
            what="要点语义归并",
            max_tokens=1500,
            cache_tag="highlight_dedupe",
        )
        data = parse_json_object(result.text, what="要点语义归并")
    except Exception as exc:  # noqa: BLE001 - 归并失败不该阻断整条合并链路
        logger.warning("要点语义归并失败，保留原样：%s", exc)
        return highlights

    keep = data.get("keep") or []
    chosen_indices: list[int] = []
    for item in keep:
        if not isinstance(item, dict):
            continue
        idx = item.get("chosen")
        if isinstance(idx, int) and 1 <= idx <= len(highlights):
            chosen_indices.append(idx - 1)

    if not chosen_indices:
        logger.warning("语义归并没有返回有效条目，保留原样")
        return highlights

    # 按原始顺序输出，而不是按模型给的顺序 ——
    # 简历要点的顺序通常有讲究（先核心后次要），模型不该打乱它
    kept = [highlights[i] for i in sorted(set(chosen_indices))]
    if len(kept) < len(highlights):
        logger.info(
            "要点归并：%d 条 → %d 条（%s）",
            len(highlights), len(kept), context or "未命名经历",
        )
    return kept
