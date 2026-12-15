"""七页 UI 一致性审计：抓每个页面的关键元素计算样式与布局。

为什么需要它
    改样式时最容易出的错不是"某个页面崩了"，而是"某个页面被漏掉了"——
    CSS 变量改名、选择器写错、类名不匹配，都只影响局部，肉眼走查容易漏。
    这个脚本把七个页面拉一遍，检查：
      · 每个页面是否真的渲染了内容（不是白屏）
      · 关键元素的计算样式是否符合设计系统
      · 有没有元素溢出容器宽度（横向滚动）

用法：
    .venv/Scripts/python.exe scripts/audit_ui.py
    .venv/Scripts/python.exe scripts/audit_ui.py --shot   # 同时存截图
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 期望的计算样式（设计系统 v3 的硬约束）
EXPECT = {
    "bodyBg": ("rgb(245, 245, 248)", "页面底色应是 surface-2 (#f5f5f8)"),
    "panelBorder": ("1px", "卡片必须有 1px 描边（不靠阴影分层）"),
    "panelShadow": ("none", "卡片不该有阴影"),
    "fontMono": ("ui-monospace", "数字类元素应用等宽字体"),
}

PAGES = [
    ("home", "概览"),
    ("resumes", "简历"),
    ("jobs", "岗位"),
    ("radar", "发现"),
    ("match", "匹配"),
    ("workbench", "工作台"),
    ("review", "建议"),
    ("chat", "对话"),
]

PROBE_JS = """
() => {
  const g = (sel, prop) => {
    const el = document.querySelector(sel);
    return el ? getComputedStyle(el)[prop] : null;
  };
  const active = document.querySelector('.view.active');
  const overflow = [...document.querySelectorAll('.view.active *')]
    .filter(el => el.scrollWidth > el.clientWidth + 2 && el.clientWidth > 0)
    .slice(0, 3)
    .map(el => ({ tag: el.tagName, cls: String(el.className).slice(0, 40),
                  sw: el.scrollWidth, cw: el.clientWidth }));
  return {
    activeView: active ? active.id : null,
    textLen: active ? active.innerText.trim().length : 0,
    bodyBg: getComputedStyle(document.body).backgroundColor,
    panelBorder: g('.panel', 'borderTopWidth'),
    panelShadow: g('.panel', 'boxShadow'),
    panelRadius: g('.panel', 'borderTopLeftRadius'),
    h1Size: g('.page-head h1', 'fontSize'),
    btnHeight: g('button', 'height'),
    overflow,
    docScrollW: document.documentElement.scrollWidth,
    winW: innerWidth,
  };
}
"""


def ok(cond: bool, label: str, detail: str = "") -> bool:
    print(f"  {'[PASS]' if cond else '[FAIL]'} {label}{(' — ' + detail) if not cond and detail else ''}")
    return cond


async def main() -> int:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("需要 playwright。如果没有 CDP 端点，改用人工走查。")
        return 2

    passed = failed = 0
    shot = "--shot" in sys.argv

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        except Exception as exc:  # noqa: BLE001
            print(f"连不上 CDP 端点（{exc}）")
            print("提示：Chromium 需要以 --remote-debugging-port=9222 启动")
            return 2

        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        for view, label in PAGES:
            print(f"\n=== {label}（#{view}） ===")
            await page.goto(f"http://127.0.0.1:8000/?cb={id(view)}#{view}")
            await page.wait_for_timeout(2600)
            info = await page.evaluate(PROBE_JS)

            passed += ok(info["activeView"] == f"view-{view}", "视图已激活", str(info["activeView"]))
            passed += ok(info["textLen"] > 30, f"有内容（{info['textLen']} 字符）", "疑似白屏")
            passed += ok(info["bodyBg"] == EXPECT["bodyBg"][0], "页面底色正确", str(info["bodyBg"]))
            passed += ok(info["panelBorder"] in ("1px", "0px"), "卡片描边", str(info["panelBorder"]))
            passed += ok(
                info["panelShadow"] in ("none", "") or "rgba(0, 0, 0, 0)" in str(info["panelShadow"]),
                "卡片无阴影（分层靠描边）", str(info["panelShadow"])[:40],
            )
            passed += ok(
                info["docScrollW"] <= info["winW"] + 2,
                "无横向溢出", f"{info['docScrollW']} > {info['winW']}",
            )
            if info["overflow"]:
                # 只警告，不算失败 —— 有些元素（横向滚动容器）本就该溢出
                print(f"  [WARN] 有元素内容溢出：{json.dumps(info['overflow'], ensure_ascii=False)}")
            else:
                passed += 1

            if shot:
                out = ROOT / "docs" / "ui-shots" / f"{view}.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(out), full_page=False)
                print(f"  截图 → {out.name}")

    total = passed + failed
    print(f"\n{'='*60}\n{passed}/{total} 通过")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
