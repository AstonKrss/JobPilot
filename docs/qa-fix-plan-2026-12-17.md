# JobPilot QA 修复计划（2026-12-17）

接手基线：`90c26fa`，标签 `handover-2026-12-17`（本地已创建；GitHub 推送需有效凭据，当前环境 GITHUB_TOKEN 401）。
修复原则：小步、可验证；先核心数据正确性，再界面/可访问性，再文档与回归基线；每个阶段复跑对应测试。

## 阶段 1：数据可达性与口径（P1）
1. 岗位库：前端 `loadJobs` 拉全量（≤1000），页面计数不再 200 vs 710 矛盾；工作台岗位下拉包含旧岗位。
2. 雷达：`include_blocked=true` 时为 blocked/offtopic 预留展示名额（默认 limit=200 也能看到排除原因）。
3. 对话召回：`_recall_candidates` 按片段完整度/精确方向排序后再截断，提高硬上限覆盖当前 706 岗（目标：check_recall 26/26）。
4. 放宽探索：`list_relaxations` 复用同一语义对齐；学历/年限放宽不抹字段导致完整度下降（目标 base=matches，所有 variant pass≥base）。
5. 记忆召回：重配 recency/freq 权重与阈值，削弱命中自刷新；目标受控评测 recall@1 提升、recall@3 不降、无关注入显著下降；复跑 check_episode_recall。

## 阶段 2：接口健壮性与安全（P2/P3）
6. `/api/profile?history_limit` 加 Query 约束；`PUT /api/profile/{key}` 按槽位校验类型（cities 等必须 list[str]）。
7. mission 不存在返回 404（`set_status` 返回 rowcount）。
8. 安全响应头（nosniff / X-Frame-Options / CSP frame-ancestors）。
9. JD 清洗补同行按钮词清理（立即沟通/完善在线简历/新增附件简历）；修 check_jd_text bullet 比较误报。
10. `llm-chat-check` 增大 max_tokens 并校验正文非空。

## 阶段 3：界面/交互/可访问性（P1/P2）
11. 移动端：≤820px 将 `.ws-l` 折叠为顶部横向导航、`.ws` 单栏、隐藏/折叠右栏；375/390 不裂。
12. 设置抽屉：关闭时 visibility hidden/inert，打开同步 aria-hidden=false，焦点返回；修隐藏 modal 可聚焦。
13. 对比度/字号/点击区：加深 `--ws-mut` 等新 token；最小字号提到 11–12px；扩大可点区域。
14. 岗位库空引导：补回“不装扩展也能用”的说明文案。
15. Autopilot 聊天：渲染 `/api/chat` 返回的岗位卡片并可跳工作台；增加会话历史选择与真正的新任务；修正 route 读取。
16. 延迟文案：按当前模型实测更新 UI/README 预计耗时；README 自动招呼边界与代码对齐（自动发送 + 可选确认；HR 请求必须人工批准）。

## 阶段 4：回归基线与文档
17. 更新旧测试期望/隔离：`eval/cases*.jsonl`、check_fuzz、check_discover、check_monitor、check_memory_wired/check_recall DSN 改 settings.database_url。
18. 更新 README 指标与新增 `docs/agent-opportunities-2026-12-17.md`（可融入 Agent 的机会与探讨）。
19. 新增回归验证：本报告 4 个 QA 脚本 + 32 套既有回归（目标全绿，或仅保留已说明的 intentional 项）+ 浏览器 1440/390 验收。

## 验收门禁
- `bb_api_contract` ≥ 204/206（仅性能计时类容忍，真实缺陷清零）
- `bb_functional` 220/220
- `check_recall` 26/26、`check_radar` 57/57、`check_jd_text` 全过、`check_memory_wired` 65/65、`eval/run_eval.py` 全过
- 移动端 390 无溢出且主区 ≥340px；抽屉 Tab 不落入隐藏控件；报告固定问题均有测试或截图证据

## 执行结果（2026-12-17）
全部阶段完成并复测通过：API 契约 208/208、功能 220/220、既有回归 32/32 套（2704/2704 断言）、真实模型链路 50/50、模型管线 37/37、记忆受控评测 recall@1/@3 100%/100% 且误注入 0/6、`check_recall` 26/26、`check_jd_text` 2020/2020、`eval` 42/42 + 19/19 + 21/21；浏览器 390 移动端 7 视图无横向溢出，抽屉焦点与对比度复测通过。详见 `qa-audit-20261216/测试报告.md` 第 9–10 节与 `qa-audit-20261216/data/postfix_summary.json`。真实 BOSS 登录态端到端待用户登录内置浏览器后补测。
