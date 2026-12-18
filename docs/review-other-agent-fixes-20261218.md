# 另一 Agent 修复复核报告

- 复核时间：2026-12-18 09:40–09:55（Asia/Shanghai）
- 代码版本：本地 `main` = `ae73e6b`；`origin/main` = `2f02164`（本地领先 1 个提交）
- 复核范围：`36c7c6d..ae73e6b`，重点为 `chat_logs.py`、`autopilot/store.py`、`agent/runtime.py`、`extension/chat.js`

## 结论摘要

上一轮修复确实解决了已经观测到的假 HR 回复、区块标题污染、`hr_action` 卡死和登录误冷却问题，生产库清理也能验证干净；但实现方式主要是**围绕具体文案增加黑名单/包含匹配**，有几处已实测会误杀正常 HR 消息，通用性不足，不建议作为长期方案。此外复测发现生产定时任务因模型网关超时卡了约 50 分钟，并把 25 个候选岗位记成了 `failed`。

## 一、已确认有效的修复

1. **HR 分类无限递归已修**
   - `_classify_hr_reply` 现在先调用同步规则 `ap_store.classify_hr_reply`。
   - 实测：要简历 → `resume`；拒绝话术 → `None`；约面试 → `interview`。
2. **平台系统提示过滤对已观测样例有效**
   - `scripts/check_cleanliness.py` 31/31 通过。
   - 生产库核对：`chat_log` 中 `job_title LIKE '%竞争者%'`、`content LIKE '%护航%'`、`job_id=224` 均为 0；`job#224` 已删除；`hr_action` 只剩 id=1 且已转 `failed`（error=标题被污染…已解绑待人工核对）；`platform_health` 的 `cooldown_until=null`，`risk_note=login 误判已撤销（2026-12-17）`。
3. **claimed 超时回收函数本身可用**
   - 在 QA 库插入一条 `status=claimed, claimed_at=now()-31min` 的记录：
     - `list_hr_actions()` 后仍为 `claimed`（未被列表路径回收）；
     - 调用 `claim_hr_actions()` 后变为 `failed`，error=`扩展领取后超时未回报（可能已被关闭）`。
4. **真实 BOSS E2E 文档记录**
   - 报告记录 `boss_job_detail` job#925 full、深圳搜索 15 条、完整一轮搜索 20 岗 + greet_queue#42 sent。该结果只证明扩展动作返回成功，不能证明自定义话术正文已发送（见 P1-6）。

## 二、必须修的问题（按严重度）

### P0-1 `is_platform_notice` 把所有 `【...】` 开头的 HR 消息都当系统通知
- 位置：`backend/app/autopilot/store.py:459`
- 代码：`if t.startswith("【") and t.find("】") <= 16: return True`
- 实测：
  - `is_platform_notice("【面试邀请】明天下午3点方便视频面试吗？")` → `True`，`classify_hr_reply(...)` → `None`
  - `is_platform_notice("【简历】已收到，谢谢")` → `True`
  - `is_platform_notice("【急招】Java开发，欢迎沟通")` → `True`
  - 另外 `find("】")` 找不到时返回 `-1`，`-1 <= 16` 为真，没有闭合 `】` 的 `【...` 也会被误杀。
- `sync_chat_logs` 集成实测（QA 库）中 `【面试邀请】明天下午3点方便视频面试吗？` 被整条丢弃，`added_hr=0`，HR 面试邀请不会进入待确认队列。
- **普遍性**：这是覆盖面过宽的规则，不是只针对平台通知；任何 HR 使用方括号模板都会丢消息。应限制为已知平台提示前缀/标记，或由扩展传 `source/kind=system`，不要按“任意方括号”判断。

### P0-2 `is_platform_auto_greeting` 会把正常 HR 礼貌用语判成自己发出的默认招呼语
- 位置：`backend/app/autopilot/store.py:536-546`、`extension/chat.js:79-86`
- 代码：markers 中包含过于宽泛的 `"可以占用您一点时间"`。
- 实测：
  - `is_platform_auto_greeting("可以占用您一点时间，先了解一下您的项目经历吗？")` → `True`
  - `is_platform_auto_greeting("您好，可以占用您一点时间吗？")` → `True`
  - `sync_chat_logs` 集成实测：HR 说 `"您好，可以占用您一点时间吗？"` 被改判成 `role=我`，`added_hr=0`。
  - 扩展 `readBySelectors`/`readByLayout` 也用该函数作为 `self` 的 OR 条件，所以这种 HR 气泡在页面读取阶段就会被当成“我”，后端无法补救。
- 同时这里把用户 BOSS 账号的默认招呼语写死成 3 段中文；用户改默认模板、换平台或 BOSS 改文案都会失效。
- **普遍性**：不具备普遍性，是典型的针对一次实测文案的特例补丁。应按消息来源/DOM 方向/已知已发送话术 ID 判定，不要用“任意包含某句礼貌用语”。

### P0-3 标题过滤仍是黑名单，且会接受常见页面区块标题
- 位置：`backend/app/autopilot/store.py:475-495`、`extension/chat.js:93-104,377`
- 实测以下字符串 `is_valid_chat_title` 均返回 `True`：
  - `职位详情`、`任职要求`、`沟通记录`、`工作地点`、`举报该职位`、`聊天记录`、`查看详细分析`、`BOSS直聘`
- 其中 `查看详细分析` 正是之前污染面板里的内容之一（见 `qa-audit-20261216/evidence/cleanup_backup_20261217.json` 的 chat_log 内容），说明把已知区块词封掉后，同面板里的其他 UI 文案仍可能被当成岗位名。
- `extension/chat.js` 的 `readJobTitle()` 对每个选择器（最后一个是所有 `h3`）遍历取第一个“通过长度/黑名单”的文本，没有与当前会话/职位卡绑定；推荐岗位、页面小节标题都可能被选中。
- 后端 `sync_chat_logs` 在标题不合法时直接返回 HTTP 200 + `saved=0, total=0, skipped="invalid_title"`（`backend/app/api/chat_logs.py:159`），扩展完全不提示，用户只会看到“没有同步到记录”，属于静默数据丢失。
- 另外当 `job_title` 为空时 `if payload.job_title and ...` 不拦截，仍会写 `job_title=NULL, job_id=NULL` 的孤儿聊天记录（生产库目前有 12 条这种记录）。
- **普遍性**：黑名单只能覆盖已知文案，不具备普遍性；且同一份名单在 Python 和 JS 各维护一份，已经存在细微差异。

### P1-4 自己的话术前缀匹配会把真实 HR 回复改判成“我”
- 位置：`backend/app/api/chat_logs.py:84-102`（`head=t[:12]`、`own[:12]` 前缀匹配）
- 实测：
  - `_looks_like_our_message("您好，我看到贵司在招AI工程师，请问还在招吗", {"您好，我看到贵司在招AI工程师，方便发简历给您吗"}, st)` → `True`
  - `own_messages` 查询的是该岗位 `greet_queue` 的所有历史 message（不分状态，包含未发送/失败/跳过），不要求精确匹配，也不记录实际发送回执。
- 建议：只匹配规范化后的完整正文，或用 `greet_queue.id`/发送回执与消息建立关联；至少不要把任意“前 12 字相同”当自己。

### P1-5 `reap_stale_hr_actions` 只在 `claim_hr_actions` 里调用，扩展不离线才会回收
- 位置：`backend/app/autopilot/store.py:607-632`
- 实际路径只有 `claim_hr_actions` 调用它；`list_hr_actions`（看板展示）、`GET /api/autopilot/...` 状态查询、定时任务都没有调用。
- 实测：31 分钟前的 claimed 记录，调用 `list_hr_actions` 仍是 `claimed`；只有再调用 `claim_hr_actions` 才变成 `failed`。
- 结果：扩展被关闭/没有新 approved 动作时，旧的 claimed 仍会永久卡住；且 `check_cleanliness.py` 文档声称覆盖第 3 个问题，但脚本里没有 `reap_stale_hr_actions` 的断言（只有 4 个纯函数分组）。

### P1-6 打招呼部分成功被报成成功，用户以为自定义话术已发送
- 位置：`extension/background.js:818,1070`
- 当平台自动发出默认招呼语、随后追加我们的话术失败（`no_input`/超时）时，扩展返回：
  `{ ok: true, note: "已发平台默认招呼语，追加话术失败：..." }`
- 后端 `_greet` 把它当 `status=sent` 并计入 `greeted`，`report_greet` 还会写 `application`。生产 job#954 可核对：`greet_queue#42` 为 `sent`，但 `chat_log` 只有平台默认招呼语，没有 `greet_queue.message` 中的自定义话术。
- **产品问题**：用户/报告看到“已个性化打招呼”，实际只发了平台默认模板；日志中的 `note` 不足以纠正状态机。应由扩展返回 `partial`/`default_only`，后端单列状态或在 UI 提示，并允许重试自定义话术。

### P1-7 登录失败会永久消耗本轮领到的整批打招呼任务
- 位置：`backend/app/agent/runtime.py:284-300`
- `_greet` 一次 `claim_greets` 领最多 10 条；第一条遇到 `login`/`captcha`/`quota` 后，`stop` 被设置，循环对剩余条目执行 `report_greet(status='failed', error='本轮停止：login')`。
- 这些条目状态变为终态 `failed`，`claim_greets` 只选 `pending`；`enqueue_greet` 又是 `ON CONFLICT DO NOTHING`，不会重新入队。重新登录后这批岗位不会自动继续，用户也不会看到“还剩 N 个被标失败”。
- 应改为把未执行的 claimed 条目恢复为 `pending`（不计失败/不增加 attempts），并在 UI 说明本轮因登录中止。

### P1-8 生产 09:00 定时任务卡 49 分 44 秒；无总超时/心跳，25 个岗位被记 failed
- 这是复测时在真实生产库观察到的现存问题（不一定由本次提交引入，但影响本次修复的可用性）：
  - `task_queue#326`（`agent_run`，trigger=schedule）09:00:36 启动，09:51:06 才完成；
  - `autopilot_run#40` `elapsed_s=2984.4`，`judged=0`，`candidates=140`，`to_enrich=35`；
  - 当天 `llm_call` 记录为 0；8000 进程到 4000 端口的 TCP 连接处于 ESTABLISHED，疑似模型网关请求超时后持续重试；
  - `agent_lock` TTL 40 分钟在 09:40:36 失效，但任务继续跑了约 9 分 44 秒；
  - 最终 `cycle.py:280-281` 把模型没有返回的 25 个岗位写入 `job_decision(verdict='failed', reason='模型这一批没返回结果')`（`TTL['failed']=6h`），未来 6 小时这些岗位会被 `settled` 跳过；
  - 运行期间 `/api/autopilot/extension-health` 仍显示“扩展在线，最近一轮未见失败”，`task_queue.progress` 为空。
- 架构问题：`_cycle` 的 `judge_batch` 没有全局 deadline/熔断；单批最多 5 个、最多 25 个候选，按每请求 120s × 6 次重试可拖到小时级；`agent_lock` 40 分钟后过期，API 手动触发可能和旧任务重叠；调度器用 `task_queue.status='running'` 判忙，旧任务不结束就一直不排下一轮。
- 至少应：给一轮 `agent_run` 设硬超时、心跳/卡死回收；模型全批失败不要写 `failed` 决策（应保持未决策或缩短 TTL）；前端/扩展诊断显示“运行超时”。

### P2-9 规则/词表散落且不可移植
- `_PLATFORM_NOTICE_MARKERS`、`_TITLE_BLOCKLIST`、`_PLATFORM_AUTO_GREETING_MARKERS` 在 `store.py` 与 `extension/chat.js` 重复维护；`_AMBIGUOUS_TOKENS`、`HR_REJECTION_WORDS` 也只覆盖少量中文词。
- 仅针对 BOSS 当前中文文案生效，猎聘/智联的系统提示、推荐区、默认招呼语变化未覆盖。
- 建议单一来源（后端下发或共享配置），扩展传消息类型/DOM 语义，后端只做校验兜底；规则要配反例测试集，而不是只测现有正例。

### P2-10 测试与报告存在漂移
- `check_cleanliness.py` 31/31 通过，但报告第 11 节写“30 条”；文档声称覆盖了 `claimed` 回收，实际没有数据库/回收测试。
- 新增测试没有覆盖：正常 HR 的 `【...】` 模板、HR 说“可以占用您一点时间”、常见页面标题、`_looks_like_our_message` 前缀碰撞、`_is_login_only`、扩展 `readJobTitle`、`sync_chat_logs` 端到端。
- 本次重跑 33 套回归：**31/33 通过，已统计断言 2712/2712 通过（两个超时套件未计入）**；`check_fuzz`（240s 超时，卡在 `/api/chat` 控制字符用例）和 `check_api`（180s 超时，卡在 `/api/resumes/42/matches`）超时，与模型网关挂起同时发生。因此“33/33 全绿”目前不可复现（至少依赖模型网关健康/匹配缓存预热）。
- `regression_summary.json` 已被本次重跑覆盖为 31/33 结果（工作区有该文件修改）。

### P2-11 生产清理不可复现且备份含真实聊天记录
- 清理只留下 `qa-audit-20261216/evidence/cleanup_backup_20261217.json`，仓库内没有清理脚本/migration；无法审计“17 条还原、12 条解绑”的精确规则。
- 备份 JSON 被提交并已推到 `origin/main`，包含真实 HR 对话与岗位信息（无手机号/邮箱，但仍属用户数据）；建议脱敏或移出仓库/历史，不要把生产聊天原文当作测试证据提交。
- 生产 `chat_log` 仍有 12 条 `job_title=NULL, job_id=NULL` 的孤儿记录、以及 `hr_action#1` 的 `job_title=NULL`（手工解绑结果）；看板无法按岗位展示，应补“未关联会话”归类或重新映射。

### P2-12 扩展改动未 bump 版本
- `extension/manifest.json` 仍是 `0.26.0`，`extension/chat.js` `VERSION` 仍是 `0.7.0`，但行为已改动；unpacked 扩展不会自动更新，诊断里也看不出用户是否已加载新代码。需要 bump 版本并在 UI/诊断显示。

### P2-13 同步接口在数据库事务内逐条等待模型分类
- `backend/app/api/chat_logs.py` 在 `with get_pool().connection() as conn` 循环中对模糊 HR 消息 `await _classify_hr_reply`（每个最多 6s）；同步请求最多阻塞数秒并占用连接池连接。建议先分类再落库，或异步队列/批量分类；至少给整个 sync 设总预算。

## 三、建议的修复顺序

1. 修掉 P0-1/P0-2/P0-3：收窄/替换文本匹配，补反例测试；否则新修复本身会漏掉面试邀请和正常 HR 回复。
2. 修 P1-4/P1-5/P1-6/P1-7：精确匹配自身消息、回收 claimed 的调用点、区分“仅平台默认招呼语”部分成功、登录失败返还 pending。
3. 修 P1-8：给 agent run 加总超时/心跳/卡死任务回收，模型异常不写 `failed` 决策；检查模型网关 09:00 长时间占用的连接。
4. 补测试（覆盖上述反例与端到端）、更新测试报告/回归结果；再把 extension 版本号 bump 并让用户刷新扩展。

## 附：本次实际执行过的验证

- `PYTHONUTF8=1 .venv/Scripts/python.exe scripts/check_cleanliness.py` → 31/31
- `node --check extension/chat.js`、`node scripts/check_extension_chat.js` → 12/12
- 生产只读 SQL：`chat_log` 54 条，无 fake title/job224/护航提示；`hr_action` 仅 id=1 `failed`；`platform_health` cooling=null
- QA 库 `reap_stale_hr_actions` 验证：list 仍 claimed → claim 后 failed
- QA 库 `sync_chat_logs` 实测：`【面试邀请】...` 被丢弃、`您好，可以占用您一点时间吗？` 被改判为“我”（均已清理测试数据）
- 全量回归：`qa-audit-20261216/data/regression_rerun_20261218.log`（31/33 passed, check_fuzz/check_api timeout）
- 生产任务证据：`task_queue#326`、`autopilot_run#40`、`job_decision` 今日 25 条 `failed`、`llm_call` 今日 0 条
