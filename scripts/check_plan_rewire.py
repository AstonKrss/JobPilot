"""多步任务的 plan 清洗与条件分支回归。

覆盖两个 2026-12-14 白盒审计实测出来的 P1：
  1. 非法步骤被丢弃后 depends_on 错位 → 条件步骤指向自己 → 改简历静默跳过
  2. discover 抓到新岗后重检索，结果没写回 search step → has_results 读到旧结果

用法： python scripts/check_plan_rewire.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

results: list[bool] = []


def ok(cond: bool, name: str) -> None:
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


def main() -> int:
    from app.chat.planner import _clean_steps, should_run

    # ---- 1 非法步骤被丢弃后，depends_on 要跟着重排 ----
    raw = [
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "bogus_step", "args": {}},
        {"type": "tailor", "args": {"job_id": 1}, "run_if": "has_results", "depends_on": 1},
        {"type": "reply", "args": {}},
    ]
    steps = _clean_steps(raw)
    ok([s.type for s in steps] == ["search", "tailor", "reply"],
       f"非法步骤被丢弃（得到 {[s.type for s in steps]}）")

    tailor = next(s for s in steps if s.type == "tailor")
    ok(tailor.depends_on == 1,
       f"tailor.depends_on 重排到 1（实际 {tailor.depends_on}）")

    # 依赖指向自己/后面时必须置空，否则 should_run 永远判 pending
    raw2 = [
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "tailor", "args": {}, "run_if": "has_results", "depends_on": 5},
    ]
    steps2 = _clean_steps(raw2)
    ok(steps2[1].depends_on is None, "无法映射的依赖置空（不指向自己）")

    # ---- 2 has_results 读的是 step.result，不是 last_search ----
    # 构造一个"首轮 0 命中、重检索后有 1 个命中"的场景
    steps3 = _clean_steps([
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "tailor", "args": {}, "run_if": "has_results", "depends_on": 1},
    ])
    search_step, tailor_step = steps3[0], steps3[1]

    # 首轮：没有方向命中
    search_step.result = {"direction_hits": 0, "jobs": []}
    search_step.status = "done"
    from app.chat.planner import Plan
    plan = Plan(steps=steps3, goal='test')
    run, detail = should_run(tailor_step, plan)
    ok(run is False, f"首轮 0 命中 → 跳过改简历（{detail[:24]}）")

    # 重检索后：有方向命中（模拟 executor 写回 step.result）
    search_step.result = {"direction_hits": 2, "jobs": [{"id": 1}, {"id": 2}]}
    run2, detail2 = should_run(tailor_step, plan)
    ok(run2 is True, f"重检索有命中 → 应执行改简历（{detail2[:24]}）")

    # ---- 3 多步路径的返回体不能引用未定义变量 ----
    # 2026-12-15 独立验收抓到的 P0：加进度功能时在 _handle_multi_goal 的
    # 返回体里写了 "timings": timings，但签名里没有这个参数 ——
    # 多步任务跑完全部步骤后在组装返回值时抛 NameError，被 handle_message
    # 的兜底 except 吞掉并回退单目标；用户看到"想找什么方向？"，
    # 而实际所有步骤都做完了、结果全丢。
    # 这条用 AST 静态检查：函数体里 Load 的名字必须来自参数/局部变量/内置。
    import ast
    import builtins
    import inspect

    from app.chat import agent as agent_mod

    tree = ast.parse(inspect.getsource(agent_mod._handle_multi_goal))
    fn = tree.body[0]
    known = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            known.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            known.add(node.name)
            known |= {a.arg for a in node.args.args}
        elif isinstance(node, (ast.For, ast.comprehension)):
            if isinstance(getattr(node, "target", None), ast.Name):
                known.add(node.target.id)
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            known.add(node.optional_vars.id)
        elif isinstance(node, ast.Import):
            for a in node.names:
                known.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                known.add(a.asname or a.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            known.add(node.name)
    known |= set(dir(builtins))
    # 模块级名字（_compose_multi_reply / conversation_repo 等）也是合法的：
    # 这个检查只想抓"函数内引用了既非参数、又非局部、又不在模块作用域的变量"
    known |= {n for n in dir(agent_mod) if not n.startswith("__")}
    known |= set(vars(agent_mod))

    unresolved = sorted({
        n.id for n in ast.walk(fn)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in known
    })
    ok(not unresolved,
       "_handle_multi_goal 无未定义变量" + (f" — 发现 {unresolved[:3]}" if unresolved else ""))

    passed = sum(results)
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
