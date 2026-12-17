"""聊天记录与 HR 动作的数据洁净度回归（2026-12-17）。

覆盖 2026-12-16/17 真实数据暴露的三个污染问题：
  1. 平台系统提示被当成 HR 消息 → 建了 hr_action
     （「【求职护航提示】您正在沟通工程师、技术开发类岗位…付费培训…」）
  2. 聊天页区块标题被当成岗位标题
     （「你与该职位竞争者PK情况」→ 30 条 chat_log、2 条 hr_action 挂错岗位）
  3. hr_action 一直 claimed 不回执（id=1 从 12-16 卡到 12-17）

全部是纯函数/无副作用断言，不依赖数据库也可跑。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

passed = 0
failures: list[str] = []


def ok(cond: bool, name: str, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"PASS  {name}")
    else:
        failures.append(name + (f" — {detail}" if detail else ""))
        print(f"FAIL  {name}" + (f" — {detail}" if detail else ""))


def part_platform_notice() -> None:
    from app.autopilot import store as st

    notices = [
        "【求职护航提示】您正在沟通工程师、技术开发类岗位，无相关技能者寻找此类岗位需要注意：若企业方提供培训，可能会出现无薪学习或付费学习的情况",
        "【系统提示】您与对方沟通中请勿转账",
        "温馨提示：求职过程中请注意保护个人及财产安全",
        "平台提示：请勿相信任何付费培训",
    ]
    for t in notices:
        ok(st.is_platform_notice(t), f"平台提示被识别：{t[:22]}")
        ok(st.classify_hr_reply(t) is None, f"平台提示不进 hr_action 队列：{t[:22]}")

    hrm = [
        "你好呀~方便发一份你的简历过来吗？",
        "明天下午方便面试吗？",
    ]
    for t in hrm:
        ok(not st.is_platform_notice(t), f"正常 HR 消息不被误判：{t[:22]}")
        ok(st.classify_hr_reply(t) is not None, f"正常 HR 消息仍会入队列：{t[:22]}")


def part_platform_auto_greeting() -> None:
    """BOSS 自动替我们发出的默认招呼语不是 HR 回复（2026-12-18 实测）。"""
    from app.autopilot import store as st

    template = "您好，可以占用您一点时间，我想进一步了解一下这个职位[愉快]"
    ok(st.is_platform_auto_greeting(template), "默认招呼语被识别为平台自动发出的")
    ok(not st.is_platform_auto_greeting("你好呀~方便发一份你的简历过来吗？"),
       "真正的 HR 消息不被误判为默认招呼语")
    ok(not st.is_platform_auto_greeting("明天下午方便面试吗？"), "真 HR 面试邀约不被误判")


def part_title_filter() -> None:
    from app.autopilot import store as st

    bad = ["你与该职位竞争者PK情况", "猜你喜欢", "相关推荐", "竞争力分析", "",
           "为你推荐", "热门职位"]
    for t in bad:
        ok(not st.is_valid_chat_title(t), f"区块标题被拒：{t!r}")

    good = ["AI Agent 工程师实习生", "Java后端开发实习生", "电控软件测试员", "AI应用开发（后端/数据方向）"]
    for t in good:
        ok(st.is_valid_chat_title(t), f"正常岗位标题通过：{t!r}")


def part_hr_reply_classification() -> None:
    from app.autopilot import store as st

    ok(st.classify_hr_reply("你好呀~方便发一份你的简历过来吗？") == "resume", "要简历 → resume")
    ok(st.classify_hr_reply("明天下午方便面试吗？") == "interview", "面试 → interview")
    ok(st.classify_hr_reply("加个微信聊吧") == "wechat", "微信 → wechat")
    ok(st.classify_hr_reply("很抱歉，您的经历与我们岗位匹配度有限") is None, "拒绝不算 HR 待办")
    ok(st.classify_hr_reply("这个岗位是什么情况？") == "reply", "普通沟通 → reply")


def main() -> int:
    part_platform_notice()
    part_platform_auto_greeting()
    part_title_filter()
    part_hr_reply_classification()
    total = passed + len(failures)
    print(f"\n{passed}/{total} 通过")
    if failures:
        for f in failures:
            print("  -", f)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
