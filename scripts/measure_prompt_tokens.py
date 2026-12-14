"""精确测量 prompt 各段的 token 成本，并验证 _compact 的 3000 字符截断。

为什么需要
    「提示词是不是太短了」这个问题，靠猜答不了。要能给出：
        system 段 X token、画像段 Y token、召回段 Z token、历史段 W token
    以及"再加内容会付出什么代价"。

怎么量得准
    不引 tokenizer（和 DeepSeek 实际用的分词器对不上），
    而是**向真实端点发一次请求，读 usage.prompt_tokens** —— 这是唯一权威。
    每段单独测一次，因为是加法关系（同一 system 前缀不变）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.chat.agent import (  # noqa: E402
    PLAN_SYSTEM_PROMPT,
    REPLY_SYSTEM_PROMPT,
    _profile_block,
    _render_plan_prompt,
)
from app.llm.deepseek import chat_json  # noqa: E402


async def measure(label: str, system: str, user: str) -> int:
    r = await chat_json(system, user, what=f"测量-{label}", max_tokens=8, session_id="measure")
    return r.tokens_in


async def main() -> int:
    from app.db.pool import get_pool
    import psycopg

    get_pool()
    conn = psycopg.connect("postgresql://postgres@127.0.0.1:5433/ragjob")
    prof = {}
    for k, v in conn.execute("SELECT key, value FROM user_profile"):
        prof[k] = v
    conn.close()

    profile_block = _profile_block(prof)

    # 造一段真实的召回背景（和 episode.build_recall_block 同格式）
    recall_block = (
        "【过往结论，按相关度从上到下】\n"
        "1. [10-23] 评估深圳AI Agent后端岗位匹配\n"
        "   结论：用户目标为深圳AI Agent方向后端，但两轮筛选均无严格对口岗位；"
        "最高分80的「软件开发工程师」「资深后端工程师」城市与方向细节缺失，需点开核实。"
        "建议优先投递这两个岗位，并将简历中Agent项目经验前置、量化成果。\n"
        "   要点：深圳AI Agent后端严格对口岗位稀缺，高分岗位城市/方向信息缺失需人工核实；"
        "80分岗位（软件开发工程师、资深后端工程师）为当前最优投递选项；"
        "简历优化方向：Agent项目经验前置并量化成果\n"
        "2. [10-29] 求职助手模型身份询问\n"
        "   结论：用户询问助手底层模型，助手未透露具体模型名称，仅说明自身为求职助手的规划模块。\n"
        "注意：以上为历史记忆，可能已过时。与当前对话或画像冲突时，一律以用户最新说法为准。"
    )

    rows: list[tuple[str, int]] = []

    # 基线：只有 system
    n_sys_plan = await measure("plan-system", PLAN_SYSTEM_PROMPT, "a")
    rows.append(("意图规划 system（PLAN_SYSTEM_PROMPT）", n_sys_plan))
    n_sys_reply = await measure("reply-system", REPLY_SYSTEM_PROMPT, "a")
    rows.append(("对话回复 system（REPLY_SYSTEM_PROMPT）", n_sys_reply))

    # 画像段
    dummy = "（占位）"
    n_with_prof = await measure("plan-prof", PLAN_SYSTEM_PROMPT, dummy + profile_block)
    rows.append(("  其中：画像块", n_with_prof - n_sys_plan))
    n_with_recall = await measure("plan-recall", PLAN_SYSTEM_PROMPT, dummy + recall_block)
    rows.append(("  其中：召回背景（top-2 情况）", n_with_recall - n_sys_plan))

    # 历史段：模拟 6 轮历史
    hist = [{"role": "user" if i % 2 == 0 else "assistant",
             "content": "帮我找广州的后端岗位，最好是能转正的实习" + "。" * (i % 3)}
            for i in range(6)]
    hist_json = json.dumps({"最近对话": hist}, ensure_ascii=False)
    n_hist = await measure("plan-hist", PLAN_SYSTEM_PROMPT, dummy + hist_json)
    rows.append((f"  其中：6 轮历史（{len(hist_json)} 字符）", n_hist - n_sys_plan))

    # 预算裁剪：验证超预算时丢最老整轮、末尾永远完整
    print("\n" + "=" * 78)
    print("plan user 段装配验证（预算裁剪：丢最老整轮，不截半句）")
    print("=" * 78)
    long_hist = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "很长的历史内容。" * 40}
        for i in range(24)
    ]
    for budget in (12000, 3000, 1200):
        out = _render_plan_prompt(
            profile_block=profile_block,
            recall_block=recall_block,
            slots={"intent": "后端方向", "cities": ["广州"]},
            history=long_hist,
            user_text="帮我找广州的后端岗位",
            budget_chars=budget,
        )
        kept = out.count("用户：") if "【最近对话】" in out else 0
        ok_tail = out.rstrip().endswith("帮我找广州的后端岗位")
        print(
            f"  预算 {budget:>5} 字符 → 实长 {len(out):>5}，"
            f"保留历史 {kept:>2} 条，末尾完整={ok_tail}"
        )
        if kept == 0 and "【本轮消息】" not in out:
            print("    ❌ 本轮消息被裁掉了")

    print("\n" + "=" * 78)
    print("各段 token 实测（River AI 端点的 usage 为准）")
    print("=" * 78)
    total = 0
    for label, n in rows:
        print(f"  {label:<40} {n:>5} tokens")
        if not label.startswith("  "):
            total += n
    print(f"\n  意图规划单轮实测总量（system + 上下文 + 消息）约 {total} tokens 量级")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
