"""对话链路回归（2026-12-16 阶段 3）：半句理解、薪资、事实问答。

覆盖长对话实测暴露的四个问题
  1. 「那外包的就别投了，还有今天打招呼帮我多打 10 个」
       → 两件事都要办；约束的作用域不能被另一个半句的「今天」污染
  2. 「广州深圳佛山都行，日薪最好 150 以上」
       → 薪资条件要认出来（原来被静默忽略）
  3. 「第二个那个，我的简历还差什么？要不要改简历」
       → 「第 N 个」要按最近一条带岗位卡片的回复里的顺序解析
  4. 「总结一下：我现在的求职设置、今天进度、接下来你打算怎么做」
       → 用真实数据答（查库），不是凭感觉编

跑法：
    .venv/Scripts/python.exe scripts/check_dialogue.py
"""

from __future__ import annotations

import re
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


# ---------- 1 半句切分 ----------
def part_split() -> None:
    from app.agent.understand import split_halves

    h = split_halves("那外包的就别投了，还有今天打招呼帮我多打 10 个")
    ok(len(h) == 2, "一句话两件事切成两半", str(h))
    ok("外包" in h[0] and "多打" in h[1], "两半内容对", str(h))

    h2 = split_halves("广州深圳佛山都行，日薪最好 150 以上")
    ok(len(h2) == 2, "城市 + 薪资切成两半", str(h2))

    # 列举里的顿号不能切开
    h3 = split_halves("帮我投十个广州 agent、十个深圳测开")
    ok(len(h3) == 1, "顿号列举不切碎", str(h3))


# ---------- 2 一句话多件事 + 作用域不被污染 ----------
def part_multi_intent() -> None:
    from app.agent.understand import classify

    items = classify("那外包的就别投了，还有今天打招呼帮我多打 10 个")
    kinds = [i["kind"] for i in items]
    ok(kinds == ["constraint", "setting"], "约束和设置都识别出来（不丢第二件）", str(kinds))

    c = next(i for i in items if i["kind"] == "constraint")["constraint"]
    ok(c["kind"] == "exclude_outsourcing", "约束类型对", str(c))
    # 关键：整句里有「今天」，但那属于后半句 —— 约束必须是长期
    ok(c["scope"] == "always", "约束作用域不被另一个半句的「今天」污染", str(c.get("scope")))

    s = next(i for i in items if i["kind"] == "setting")["setting"]
    ok(s.get("scope") == "today", "设置在「今天」半句里 → today", str(s))
    ok((s.get("changes") or {}).get("daily_greet_add") == 10, "设置是「多打 10 个」", str(s))


# ---------- 3 普通对话不被误拦 ----------
def part_no_false_positive() -> None:
    from app.agent.understand import classify

    for t in ["帮我看看深圳的后端实习", "库里现在有哪些适合我的？", "推荐里有没有资深岗",
              "我现在的设置是什么", "广州深圳佛山都行，日薪 150 以上"]:
        ok(classify(t) == [], f"普通对话不被拦：{t[:20]}")


# ---------- 4 薪资下限解析 ----------
def part_salary() -> None:
    from app.agent.understand import parse_salary_min

    cases = [
        ("广州深圳佛山都行，日薪最好 150 以上", 150),
        ("日薪 150 以上", 150),
        ("工资要一天 200 以上", 200),
        ("150元/天", 150),
        ("广州深圳都行", None),
    ]
    for text, want in cases:
        got = parse_salary_min(text)
        ok(got == want, f"薪资解析「{text[:18]}」→ {want}", f"实际 {got}")


# ---------- 5 事实问答的识别 ----------
def part_answer_routing() -> None:
    """不连库也能验的：问句能不能被认成「事实类」以及工资/序号解析。"""
    from app.agent import answer as A

    ok(A._ordinal_of("第二个那个，我的简历还差什么") == 2, "「第二个」→ 2")
    ok(A._ordinal_of("前三个呢") == 3, "「前三个」→ 3")
    ok(A._ordinal_of("有没有资深岗") is None, "没序号返回 None")

    jobs = [
        {"job_id": 1, "title": "AI应用开发实习生（Agent 方向）"},
        {"job_id": 2, "title": "Devops实习生"},
        {"job_id": 3, "title": "Agent实习生"},
    ]
    text = "推荐 Devops实习生，其次是 Agent实习生"
    got = A._ordinal_job(jobs, text, 1)
    ok(got and got["job_id"] == 2, "按回复正文出现顺序取第 1 个（Devops）", str(got))
    got2 = A._ordinal_job(jobs, text, 2)
    ok(got2 and got2["job_id"] == 3, "第 2 个是 Agent实习生", str(got2))


# ---------- 6 事实问答（需要数据库；不可用时跳过） ----------
def part_answer_db() -> None:
    try:
        from app.db.pool import get_pool

        with get_pool().connection() as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001
        print(f"\n（跳过数据库相关断言：{exc}）")
        return

    from app.db.pool import get_pool
    from app.agent import answer as A

    with get_pool().connection() as conn:
        cid = conn.execute(
            "SELECT conversation_id FROM conversation_message WHERE meta ? 'jobs' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not cid:
        print("\n（库里没有带岗位卡片的对话，跳过）")
        return

    r = A.try_answer("总结一下：我现在的求职设置、今天进度、接下来你打算怎么做",
                     conversation_id=None, slots={})
    ok(r is not None and "设置" in r["reply"] and "进度" in r["reply"],
       "「总结」用真实数据答（含设置/进度小节）", r["reply"][:60] if r else "None")
    if r:
        ok(re.search(r"已发 \d+/\d+", r["reply"]) is not None,
           "总结里有真实的「已发 x/y」", r["reply"][:200])


def main() -> int:
    for fn in (part_split, part_multi_intent, part_no_false_positive,
               part_salary, part_answer_routing, part_answer_db):
        fn()
    total = passed + len(failures)
    print(f"\n{passed}/{total} 通过")
    if failures:
        for f in failures:
            print("  -", f)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
