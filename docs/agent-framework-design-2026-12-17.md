# JobPilot Agent 框架设计（2026-12-17）

## 0. 设计目标

把「对话理解」「岗位发现/匹配」「简历与面试」「浏览器执行」「记忆」「人工审批」「审计与评测」收敛成一套可解释、可回退、可扩展的 Agent 框架，而不是在页面/接口里散落特例。

三条原则：

1. **模型负责理解，代码负责裁决**：模型输出结构化意图/建议，是否执行、执行顺序、权限边界由确定性代码和策略层决定。
2. **事实与推断分离**：简历/画像/记忆都带 evidence；模型推断不直接写画像，不能编造经历。
3. **默认安全，按风险分级授权**：初始打招呼可自动；HR 回复/索要个人信息/修改平台材料必须人工确认；验证码和风控不绕过。

## 1. 分层架构

```
用户消息 / 页面操作 / 定时任务 / 扩展心跳
                │
        ┌───────▼────────┐
        │  Intent/Planner │  一次规划：意图、槽位、动作清单、是否需要确认
        └───────┬────────┘
                │ Plan（步骤 + 权限 + 预算）
        ┌───────▼────────┐
        │  Policy/Guard   │  needs_user / risk / 白名单 / 额度 / 冷却 / 幂等
        └───────┬────────┘
                │ 已授权步骤
        ┌───────▼────────┐
        │  Tool Registry  │  backend 工具 + browser actions（boss_search/greet/reply/sync）
        └───────┬────────┘
     ┌──────────┼────────────┬─────────────┐
     ▼          ▼            ▼             ▼
  Job/Match   Resume/Tailor  Memory      Browser queue
  Radar       Interview      Blackboard  (extension 执行 + 回执)
     └──────────┴────────────┴─────────────┘
                │
        ┌───────▼────────┐
        │  Audit / Trace  │  agent_run/event、greet_queue、hr_action、任务日志
        └───────┬────────┘
        ┌───────▼────────┐
        │   Evaluation    │  规则集 / 场景 / 记忆评测 / 测试回归 / judge
        └────────────────┘
```

## 2. 六个核心对象

### 2.1 Profile & Memory（用户事实）

- 简历解析出的 `profile`：仅放原文可追溯到的事实（技能/经历/项目/届别）。
- `user_profile` + `user_profile_history`：用户长期偏好（城市、外包、工作性质、薪资等），每次修改带 evidence 和时间线。
- `agent_memory` 黑板：对话里提取的约束（不投外包、只看某城市、排除公司等），带 `scope=always|today`、`valid_date`、`source_text`。
- 规则：模型抽取 -> 类型校验 -> 写画像/黑板 -> 回执；推断内容不得无证据写回。

### 2.2 Intent & Planner（意图规划）

- 输入：用户原话 + 最近对话 + 画像/偏好 + 当前页面上下文。
- 输出 JSON：`route`（search / chat / clarify / settings / mission / discover / tailor / reply / multi_intent）、`slots`（城市/方向/数量）、`steps`、`need_confirm`。
- 规划失败/超时：降级到规则/澄清，不假装执行。
- 多步任务只在明确长指令时启用，并限制预算（岗位数、定制次数、超时）。

### 2.3 Tool Registry（能力工具）

每个工具声明：`name`、`kind=backend|browser`、`risk=read|write|irreversible`、`needs_user`、`doc`、输入 schema。

现有工具分三类：
- 读/写后端：`search_jobs`、`why_job`、`resume_matches`、`tailor_resume`、`reply_hr`、`run_autopilot`、`discover_official` 等；
- 浏览器动作队列：`boss_search`、`boss_job_detail`、`boss_greet`、`boss_sync_chats`、`boss_reply_hr`、`close_tabs`；
- 扩展只执行后端已授权的动作，不自行编排流程。

### 2.4 Policy & Approval（权限与确认）

| 动作 | 默认策略 | 说明 |
|---|---|---|
| 初始打招呼 | 自动（`require_approval=false`） | 每日额度/风控冷却/幂等由后端控制；可在设置打开“打招呼前确认” |
| HR 后续非拒绝回复 | 进入 `hr_action.status=review` -> 通知 -> 用户确认 -> approved -> 扩展发送 | 普通回复默认安全草稿，可编辑或 AI 生成候选 |
| HR 要简历/电话/微信/约面试 | 同上（`kind=resume/phone/wechat/interview`） | 绝不自动答应或交个人信息 |
| 拒绝/不匹配/已招满消息 | 跳过，不打扰 | 关键词分类 + 未来可接模型分类 |
| 定制简历 | 只生成本地 Word，不自动上传平台 | 需用户确认后本人操作 |
| 验证码/风控/登录墙 | 立即停止并上报 | 不绕过、不模拟登录 |

### 2.5 Runtime & Execution（执行与幂等）

- 后台 worker：处理解析/匹配/发现等慢任务；任务有重试上限和终态。
- Autopilot loop：计划 -> 候选过滤 -> 模型判断 -> 事实校验 -> 入队 -> 扩展执行 -> 回执 -> 下一轮。
- `agent_lock` 防止并发重复跑；`greet_queue` 状态机 `review/pending/claimed/sent/failed/skipped` 幂等。
- 浏览器动作队列 `agent_action`：pending/claimed/done/failed/expired；扩展心跳领取，执行后回报。

### 2.6 Observability & Evaluation（可观测与评测）

- `autopilot_run` 每轮摘要与错误；`live` 事件流；`hr_action` 决策记录；`chat_log` 同步记录。
- 新 `/api/autopilot/extension-health` 汇总扩展在线、最近失败、待执行动作与排查建议。
- 新 `/api/brief/today` 提供每日简报聚合。
- 评测：规则集（`eval/`）、场景/并发/judge、记忆受控评测、`check_*` 回归、QA 契约/功能测试。

## 3. 推荐引擎（画像/历史/额度驱动）

`GET /api/autopilot/suggestions`（`backend/app/autopilot/suggest.py`）：

- 城市：`goal.cities` -> 偏好城市 -> 活跃任务城市 -> 简历当前城市
- 方向：`profile_directions(profile)` 对技能/项目文本打分（技能精确匹配优先），无命中退回技能名本身
- 数量：今日额度 - 已发送（剩余额度），无额度时给通用最小值
- 返回 `text/placeholder/chips/source`，前端动态渲染，不在 UI 写死例子
- 解析任务（`mission.py`）的默认城市/数量由调用方传入，不再有“广州/10/30/后端”固定逻辑
- `mission.DIRECTIONS` 保留为统一领域同义词典（用于解析别名），不是特例逻辑

## 4. Agent 新功能落点

| 能力 | 后端 | 前端 | 状态 |
|---|---|---|---|
| 面试准备/复盘 | `api/interview.py` | 面试页 `interview.js` + 侧栏/标签入口 | 已完成（模型 + 规则兜底，同岗位×简历缓存） |
| 每日简报 | `api/brief.py` | Autopilot「今日简报」按钮 | 已完成 |
| HR 回复 AI 建议 | `/api/reply/suggest` | HR 待确认卡片「AI 建议」按钮 | 已完成（循环填入 3 条候选，用户确认才发） |
| 投递前确认卡 | `GET /api/workbench/prep-card` | 工作台自动追加确认卡 | 已完成（只读汇总 + 生成定制简历，不自动上传） |
| 扩展/采集自诊断 | `GET /api/autopilot/extension-health` | Autopilot「扩展诊断」按钮 | 已完成 |
| 画像/历史/额度建议 | `suggest.py` + `suggestions` API | Autopilot 动态 chip/placeholder | 已完成 |
| 推荐解释 | `agent/why/{job_id}` + 工作台解释 | 工作台已有 | 已有（后续可补更细 UI） |
| 多步 Planner | `api/agent_plans.py`：预览 → confirm → 队列执行 → 状态查询（幂等键、审计、队列重试/取消） | 计划预览与执行 API；前端计划卡待接入 | 已完成核心链路（preview/approve/queue） |

## 5. 后续演进顺序

1. 多步任务计划卡 UI：把 `/api/agent/plans` 接入对话/工作台，展示步骤、风险与确认按钮（后端预览/确认/队列执行已完成）
2. 把 HR 回复分类/意图识别升级为“规则 + 少量模型判别”，减少关键词误判；
3. 面试复盘与 Gap 学习任务联动（复盘生成 next_actions 写回学习清单）；
4. 扩展版本/心跳协议补充 version 字段，诊断页展示版本与升级建议；
5. 把 `suggestions` 的历史学习从“活跃任务”扩展为近 N 天采用/拒绝反馈（bandit/排序），真正基于用户行为自适应。

## 6. 真实 BOSS 登录后的验证清单

- [ ] 扩展连接与心跳/版本
- [ ] 真实 BOSS 会话同步 -> 非拒绝 HR 回复创建 `hr_action(reply)`；拒绝类不创建
- [ ] 待确认卡片 AI 建议 -> 用户同意 -> 扩展发送 -> 回执 done
- [ ] 初始打招呼自动发送与每日额度/风控冷却
- [ ] 验证码/登录墙/页面隐藏时的诊断与错误上报
- [ ] 真实页面抓取岗位 -> 入库 -> 画像/历史建议 -> 任务解析闭环
