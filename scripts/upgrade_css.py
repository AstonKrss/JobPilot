"""把 style.css 的头部（变量 + 骨架 + 页面标题）替换成 v2 视觉方案。

保留「卡片」段之后的所有规则不动 —— 那些是针对具体组件的，
改版只重做设计变量与骨架，组件规则通过变量继承自动生效。

用法：python scripts/upgrade_css.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "backend" / "static" / "style.css"

NEW_HEAD = r'''/* 求职助手 · 界面样式
   单用户本地工具：信息密度优先，但层次必须清楚 ——
   输入区弱化、结果区强化、状态用颜色编码，扫一眼就知道看哪里。

   v2 视觉改版（2026-12-14）
     原版是「纯白卡片 + 几乎无阴影」的扁平风，问题不是丑，是**没有层次**：
       · --shadow 是 0 2px 8px rgba(0,0,0,.04) —— 4% 透明度，肉眼等于没有
       · 侧栏图标是 ▤ ☰ ◎ ✎ ✦ 这类字符，字号不一、基线不齐，像调试输出
       · 动效只有 hover 变色，切换视图只是淡入 3px
     改版原则（不是堆特效，是补层次）：
       1. 三层深度：背景 / 卡片 / 浮层，各有明确阴影等级
       2. 图标统一矢量：24×24 网格、1.7 描边、currentColor
       3. 动效服务于反馈：hover 抬起、点击回弹、视图滑入
       4. 保留原有信息密度 —— 不加无意义的装饰留白 */

:root {
  /* 底色改成极浅的紫灰，让白卡片自己浮起来。
     原来的 #f2f2f7 是中性灰，白卡在上面的对比度只有 3%，看不出边界 */
  --bg: #f4f3f9;
  --card: #ffffff;
  --line: rgba(60, 60, 67, .09);
  --line-strong: rgba(60, 60, 67, .16);
  --text: #17161d;
  --text-2: #3d3b47;
  --muted: #6b6878;
  --faint: #a5a2b3;

  /* 品牌主色：靛蓝 → 亮紫 */
  --primary: #4f46e5;
  --primary-dark: #4338ca;
  --primary-light: #7c6cf6;
  --primary-weak: rgba(79, 70, 229, .085);
  --primary-weak-2: rgba(79, 70, 229, .16);
  --primary-grad: linear-gradient(135deg, #6f63ff 0%, #4f46e5 55%, #4338ca 100%);

  --ok: #16a34a;
  --ok-weak: rgba(22, 163, 74, .10);
  --warn: #ea8a04;
  --warn-weak: rgba(234, 138, 4, .11);
  --danger: #e5484d;
  --danger-weak: rgba(229, 72, 77, .09);

  /* 三层深度：小（列表行）/ 中（卡片）/ 大（浮层）。
     阴影用两层叠加：一层紧贴轮廓定边界，一层扩散做柔和感。
     单层阴影要么太硬（像描边），要么太散（看不出边界） */
  --radius: 16px;
  --radius-s: 11px;
  --radius-xs: 8px;
  --shadow-xs: 0 1px 2px rgba(24, 22, 38, .04);
  --shadow-s: 0 1px 2px rgba(24, 22, 38, .05), 0 2px 6px -2px rgba(24, 22, 38, .06);
  --shadow: 0 1px 2px rgba(24, 22, 38, .04), 0 6px 18px -6px rgba(24, 22, 38, .10);
  --shadow-hover: 0 2px 4px rgba(24, 22, 38, .05), 0 12px 28px -8px rgba(24, 22, 38, .16);
  --shadow-pop: 0 8px 20px -6px rgba(24, 22, 38, .14), 0 24px 56px -16px rgba(24, 22, 38, .26);

  /* 动效时长统一：快（反馈）/ 中（位移）/ 慢（入场） */
  --t-fast: 120ms;
  --t-mid: 220ms;
  --t-slow: 380ms;
  --ease: cubic-bezier(.32, .72, 0, 1);
  --ease-out: cubic-bezier(.16, 1, .3, 1);
}

* { box-sizing: border-box; }

html, body { height: 100%; }

body {
  margin: 0;
  /* 极淡的双色光斑：让大片背景不死板，但透明度控制在 9% 以内，
     不会干扰文字可读性 */
  background:
    radial-gradient(1100px 520px at 12% -8%, rgba(111, 99, 255, .09), transparent 62%),
    radial-gradient(900px 480px at 92% 2%, rgba(140, 122, 255, .07), transparent 58%),
    var(--bg);
  background-attachment: fixed;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui,
    "PingFang SC", "Microsoft YaHei", sans-serif;
  font-size: 14px;
  line-height: 1.65;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}

::selection { background: rgba(111, 99, 255, .20); }

/* 细滚动条：内容区常滚动，粗滚动条很占视觉 */
::-webkit-scrollbar { width: 9px; height: 9px; }
::-webkit-scrollbar-thumb {
  background: #cfcedb;
  border-radius: 8px;
  border: 2px solid transparent;
  background-clip: content-box;
  transition: background var(--t-fast);
}
::-webkit-scrollbar-thumb:hover { background: #b4b2c4; border: 2px solid transparent; background-clip: content-box; }
::-webkit-scrollbar-track { background: transparent; }

/* 键盘导航可见焦点：鼠标点击不出现，键盘 Tab 必须有 */
:focus-visible {
  outline: 2.5px solid var(--primary);
  outline-offset: 2px;
  border-radius: 6px;
}

/* 尊重系统的减弱动效设置 —— 这不是可选项，是无障碍要求 */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: .01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: .01ms !important;
  }
}

/* ---------- 骨架：左侧导航 + 右侧内容 ---------- */

.app {
  display: flex;
  min-height: 100%;
  max-width: 1720px;
  margin: 0 auto;
}

.sidebar {
  width: 216px;
  flex-shrink: 0;
  padding: 22px 13px 18px;
  /* 侧栏比卡片更「实」：半透明 + 模糊，但叠一层很淡的渐变，
     让它在紫灰背景上有分量感，而不是一片发白的塑料 */
  background: linear-gradient(180deg, rgba(255, 255, 255, .92), rgba(250, 249, 255, .84));
  backdrop-filter: saturate(180%) blur(22px);
  -webkit-backdrop-filter: saturate(180%) blur(22px);
  border-right: 1px solid rgba(60, 60, 67, .08);
  box-shadow: 1px 0 0 rgba(255, 255, 255, .7) inset;
  display: flex;
  flex-direction: column;
  position: sticky;
  top: 0;
  height: 100vh;
}

.brand { display: flex; align-items: center; gap: 10px; padding: 0 9px 4px; }

/* 品牌图标是脚本画的 PNG（scripts/make_brand.py），不是字体图标：
   小尺寸下 4 倍超采样导出的边缘比任何 icon font 都干净，
   而且换配色只改脚本里的两个常量 */
.brand-logo {
  width: 36px; height: 36px;
  border-radius: 11px;
  flex-shrink: 0;
  box-shadow: 0 3px 10px -2px rgba(80, 70, 200, .34);
  transition: transform var(--t-mid) var(--ease-out);
}
.brand:hover .brand-logo { transform: rotate(-4deg) scale(1.04); }

.brand-name { display: flex; flex-direction: column; line-height: 1.25; }
.brand-text {
  font-weight: 700;
  font-size: 16.5px;
  letter-spacing: .035em;
  color: var(--text);
}
.brand-sub {
  font-size: 10.5px;
  color: var(--faint);
  letter-spacing: .09em;
}

.tabs { display: flex; flex-direction: column; gap: 2px; margin-top: 20px; }

/* 导航项：矢量图标 + 文字。选中态用「浅底 + 主色字 + 左侧指示条」三重信号，
   只改颜色不够 —— 余光扫过时形状变化比颜色更容易被注意到 */
.tab {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  border: 0;
  background: transparent;
  color: var(--muted);
  padding: 9px 11px;
  border-radius: 10px;
  font-size: 13.5px;
  font-family: inherit;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  transition: background var(--t-fast) var(--ease),
              color var(--t-fast) var(--ease),
              transform var(--t-fast) var(--ease);
}
.tab-ico {
  width: 17px; height: 17px;
  flex-shrink: 0;
  opacity: .78;
  transition: opacity var(--t-fast), transform var(--t-mid) var(--ease-out);
}
.tab:hover {
  background: rgba(79, 70, 229, .055);
  color: var(--text-2);
  transform: translateX(1.5px);
}
.tab:hover .tab-ico { opacity: 1; }
.tab:active { transform: translateX(1.5px) scale(.985); }

.tab.active {
  background: linear-gradient(135deg, rgba(111, 99, 255, .14), rgba(79, 70, 229, .09));
  color: var(--primary-dark);
  font-weight: 620;
  box-shadow: 0 1px 2px rgba(79, 70, 229, .10);
}
.tab.active .tab-ico { opacity: 1; transform: scale(1.06); }

/* 左侧细指示条：当前视图在余光里也能认出来 */
.tab.active::after {
  content: "";
  position: absolute;
  left: -13px; top: 50%;
  transform: translateY(-50%);
  width: 3px; height: 20px;
  border-radius: 0 3px 3px 0;
  background: var(--primary-grad);
  box-shadow: 0 0 8px rgba(79, 70, 229, .5);
  animation: tabbar-in var(--t-mid) var(--ease-out);
}
@keyframes tabbar-in {
  from { transform: translateY(-50%) scaleY(.3); opacity: 0; }
  to   { transform: translateY(-50%) scaleY(1); opacity: 1; }
}

.sidebar-foot { margin-top: auto; padding: 0 8px; }
/* 状态 pill：原来是一行裸文字 + 一个点，和上面的导航比显得没做完 */
.health {
  display: inline-flex; align-items: center; gap: 7px;
  font-size: 11.5px;
  color: var(--muted);
  padding: 5px 11px 5px 9px;
  border-radius: 999px;
  background: rgba(120, 120, 128, .085);
  cursor: default;
  transition: background var(--t-mid), color var(--t-mid);
}
.health::before {
  content: "";
  width: 7px; height: 7px; border-radius: 50%;
  background: var(--faint);
  flex-shrink: 0;
  transition: background var(--t-mid), box-shadow var(--t-mid);
}
.health.ok { color: #14743a; background: rgba(22, 163, 74, .11); }
.health.ok::before {
  background: var(--ok);
  box-shadow: 0 0 0 3px rgba(22, 163, 74, .14);
  /* 呼吸感的绿点：告诉用户「这是活的」，比静态圆点信息量高 */
  animation: pulse-dot 2.6s var(--ease) infinite;
}
@keyframes pulse-dot {
  0%, 100% { box-shadow: 0 0 0 3px rgba(22, 163, 74, .14); }
  50%      { box-shadow: 0 0 0 5.5px rgba(22, 163, 74, .05); }
}
.health.bad { color: #b3261e; background: var(--danger-weak); }
.health.bad::before { background: var(--danger); box-shadow: 0 0 0 3px rgba(229, 72, 77, .14); }

/* 版本号只留 "v0.10.0 · 本地"，完整构建标记放进 title */
.ver { color: var(--faint); font-size: 10.5px; margin-top: 8px; padding-left: 2px; letter-spacing: .02em; }

main {
  flex: 1;
  min-width: 0;
  padding: 32px 38px 76px;
}

/* ---------- 页面标题 ---------- */

.page-head { margin-bottom: 24px; }
.page-head h1 {
  /* 大标题：大、粗、紧字距；下面加一道渐变短条作为视觉锚点 */
  position: relative;
  margin: 0 0 8px;
  font-size: 29px;
  font-weight: 720;
  letter-spacing: -.025em;
  color: var(--text);
  padding-bottom: 12px;
}
.page-head h1::after {
  content: "";
  position: absolute;
  left: 0; bottom: 0;
  width: 34px; height: 3.5px;
  border-radius: 2px;
  background: var(--primary-grad);
  box-shadow: 0 2px 8px -1px rgba(79, 70, 229, .45);
}
.page-head p {
  margin: 0;
  color: var(--muted);
  font-size: 13px;
  max-width: 66ch;
  line-height: 1.7;
}

.view { display: none; }
.view.active { display: block; animation: view-in var(--t-slow) var(--ease-out); }
@keyframes view-in {
  from { opacity: 0; transform: translateY(10px) scale(.995); }
  to   { opacity: 1; transform: none; }
}

'''

ANCHOR = "/* ---------- 卡片 ---------- */"


def main() -> None:
    s = P.read_text(encoding="utf-8")
    if "v2 视觉改版" in s:
        print("已是 v2，跳过")
        return
    idx = s.index(ANCHOR)
    P.write_text(NEW_HEAD + s[idx:], encoding="utf-8")
    print(f"头部已替换：{idx} → {len(NEW_HEAD)} 字符")


if __name__ == "__main__":
    main()
