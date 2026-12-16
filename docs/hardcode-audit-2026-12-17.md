# 硬编码与特例审计（2026-12-17）

## 发现的问题

- `backend/static/studio.js` 输入框占位与 `backend/static/index.html` 示例按钮写死“广州深圳找 agent 实习，打 30 个招呼”“十个广州 agent、十个深圳测开”“佛山 Java 5 个”等具体城市/方向/数量。
- `backend/app/autopilot/suggest.py` 不存在：首页没有基于用户画像、历史任务和剩余额度的建议入口。
- `backend/app/autopilot/cycle.py` 的 `plan_keywords` 在画像推不出方向时回退到写死的“后端开发”，并追加写死的 `extra = ["后端开发", "软件开发", "大模型应用", "Agent开发", ...]`；`build_search_tasks` 在没有城市时回退“广州”。
- `backend/app/autopilot/mission.py` 解析任务时数量默认写死 10；`api/autopilot/api.py` 下任务时默认城市写死 `["广州"]`，错误提示也以“广州 agent/深圳测开”为例子。
- `backend/app/agent/answer.py`、`chat/agent.py`、`agent/state.py`、`memory/extract.py` 中存在写死的示例/城市列表/澄清示例。

## 通用解法（本次修改）

1. **统一建议来源**：新增 `GET /api/autopilot/suggestions`（`backend/app/autopilot/suggest.py`）：
   - 城市：`goal.cities` → 偏好城市 → 活跃任务城市 → 简历当前城市，不再默认广州；
   - 方向：由 `mission.profile_directions()` 根据简历技能/项目文本打分推导（技能精确匹配权重更高），无命中时退回技能名本身，不预设“后端”；
   - 数量：今日额度减已发送（recent remaining），没额度信息时用最小通用值 1–5，不再写死 10/30；
   - 同时返回 `placeholder`、`chips` 与 `source`，前端输入框占位和推荐按钮全部动态渲染。
2. **任务解析去特例**：`mission.parse_rule/parse/expand_multi` 的数量默认改为参数 `default_count`，由 `api/autopilot/api.py` 根据额度传入；`default_city` 取 `plan_cities` 首选值，为空时不再强塞广州；提示词示例改为通用说明。
3. **搜索词去特例**：`cycle.plan_keywords` 改为完全由 `profile_directions()` 驱动（每个方向使用方向表里的同义搜索词；不再追加固定 extra 列表、不再回退“后端开发”）；`build_search_tasks` 无城市时返回空任务而不是默认广州。
4. **前端去硬编码**：`studio.js` 用 `/api/autopilot/suggestions` 更新输入框占位和首个推荐 chip；`index.html` 移除具体城市/方向/数量的示例按钮与聊天示例，改为通用引导。
5. **城市词表单一来源**：`agent/state.py` 与 `memory/extract.py` 的城市枚举改为复用 `discover.platform_urls.BOSS_CITY`。
6. **保留的领域词表**：`mission.DIRECTIONS`（方向同义词典）保留为可维护的领域词典（仅用于解析同义叫法和兜底，不再决定默认城市/方向/数量）；如需新增方向只需扩展词典或让模型解析，不再改多处逻辑。

## 验证

- `scripts/check_autopilot.py` 全部通过（含按简历推 AI 方向、学生自动加实习、用户关键词优先等）。
- 纯函数断言：有画像时输出包含 `AI应用开发 实习` 等方向词；空画像返回空搜索词（不伪造“后端开发”）；`parse_rule(..., default_count=5)` 数量为 5。
- HTTP：`GET http://127.0.0.1:8000/api/autopilot/suggestions` 与 8010 返回 200，动态返回画像推导的方向、剩余额度数量、城市与 source；`studio.js` 已加载 `loadSuggestion`，旧硬编码示例已移除。
- 服务已重启（8000 生产 / 8010 QA）健康检查 200。
