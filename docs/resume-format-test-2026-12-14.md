# 多格式简历兼容性测试报告

- **时间**：2026-12-14
- **触发**：用户实测提出「这个按照章节切，如果遇到其他简历怎么办？你得制作不同简历去测试呀，我只是用我的，我的是按照章节的呀」
- **结论**：**10 种真实排版，版面分段 77/77、真实抽取 90/90 全通过。测试过程抓到 2 个真 bug + 2 个测试数据缺陷。**

---

## 一、为什么必须做这件事

之前所有测试都只用用户本人的一份简历。它的章节标题是标准写法（「教育经历 / 工作经历 / 项目经历」），所以：

- 章节词表只有 18 个中文词，从没暴露过覆盖不足
- 双栏、侧边栏、英文、无标题这些排版从没跑过
- 「按章节切」这个设计**从未被验证过在别人的简历上是否成立**

一句话：**用一份简历测出来的「通过」，只证明那一份能过。**

---

## 二、测试集：10 种真实排版

用 `scripts/make_resume_fixtures.py` 程序化生成，全部虚构人物（林晓阳），内容一致便于横向对比：

| # | fixture | 排版特征 | 测什么 |
|---|---|---|---|
| 1 | `standard` | 标准单栏 | 基线 |
| 2 | `two_column` | 左窄右宽双栏（左技能/教育，右经历/项目） | 分栏会不会读串 |
| 3 | `timeline` | 左标题右时间（表格布局） | 时间轴样式 |
| 4 | `english` | 全英文：EDUCATION / WORK EXPERIENCE / PROJECTS | 英文章节识别 |
| 5 | `no_headings` | **完全没有章节标题**，靠空行分隔 | 段落边界的下限 |
| 6 | `sidebar` | 左侧深色侧边栏（联系方式+技能），右侧正文 | 侧栏与正文的顺序 |
| 7 | `variant_headings` | 实习经历 / 项目经验 / 技能特长 / 荣誉奖项 | 章节名变体 |
| 8 | `fullheader_two_col` | 顶部通栏（姓名横跨）+ 下方两栏 | 通栏块不能塞进某一栏 |
| 9 | `table_layout` | 经历用真正的表格（时间/公司/职位分列） | 表格单元格拼接 |
| 10 | `dense` | 6.8pt 小字号，标题与正文同行（「教育经历　华南理工…」） | 密集排版 |

每份 fixture 都固定含：
- 三个项目，每个有「名称 + 角色 + 技术栈 + 简介 + 3 条职责」
- 一段工作经历，3 条职责
- 13 个技能词
- 固定基本信息（华南理工大学 / 软件工程 / 本科 / 2026 届）

## 三、两层测试

### 第一层：版面 + 分段（零成本，毫秒级）

`scripts/test_resume_formats.py` — 只跑不需要模型的环节：

```
PDF → extract_blocks → restore_reading_order → chunk_blocks
```

断言：
- 三个项目名都出现在某个 chunk 里
- 每个项目的职责关键词与项目名**同段**（没被切碎）
- 13 个技能词都在
- 章节标题至少识别出 2 个
- 章节顺序正确（教育 → 工作 → 项目）

**这是后面所有环节的前提**：切错了，抽取再强也没用。

### 第二层：真实抽取（调模型，约 ¥0.15）

`scripts/test_resume_extract.py` — 端到端跑完整链路：

```
PDF → 版面还原 → 脱敏 → 分段 → LLM 抽取 → 断言
```

断言：
- 三个项目全抽到
- 每个项目职责 ≥ 2 条
- 技能 ≥ 8 个
- 学历 / 学校 / 毕业年份正确
- 工作经历抽到，公司名正确，职责 ≥ 2 条

---

## 四、抓到的 2 个真 bug

### 4.1 【高】章节词表只有 18 个，英文与密集排版完全识别不到

**现象**：

```
english  → 只认出 0 个章节标题
dense    → 只认出 1 个章节标题（「项目经历」）
```

两份简历都被当成**一个大块**直接送模型。

**根因**：

```python
_SECTION_TITLES = ("教育经历", "教育背景", ...)  # 18 个中文词
```

1. **没有英文章节词** —— EDUCATION / WORK EXPERIENCE / PROJECTS / SKILLS 一个都不认
2. **长度上限 20 字符 + 必须是整行** —— 密集排版写成「教育经历　华南理工大学…」，整行超长，判为「不是标题」

**后果**：段落越大，单次输出越容易漏字段（同一份简历从 5 段变 1 段，模型要一次输出全部内容）。

**修法**：

1. 词表 18 → **60+**，补齐中文变体（学历背景/实习经验/项目作品/技能清单/获奖情况/在校经历…）和英文（education / work experience / projects / skills / awards / certifications…）
2. 新增**形态二**：标题在行首 + 分隔符 + 正文，也认作章节起点

```python
# 形态一：整行就是标题
core = lowered.rstrip("：: 　")
if len(core) <= 24 and any(core == t for t in _SECTION_TITLES):
    return True

# 形态二：技术栈：Java / Spring Boot ...（密集排版）
for sep in _TITLE_SEPARATORS:
    head = lowered.split(sep, 1)[0].strip()
    if head and any(head == t for t in _SECTION_TITLES):
        return True
```

**效果**：`english` 0 → 5 个章节，`dense` 1 → 5 个章节。

### 4.2 【高】「技术栈：」被误判为章节标题，项目被切碎（修 bug 时引入的新 bug）

**现象**：加完形态二之后，**本来全绿的 8 份 fixture 全部变红**：

```
standard   3 个项目全被切碎
two_column 3 个项目全被切碎
...
59/77（从 75/77 掉下来）
```

**根因**：`技术栈` 被我加进了 `_SECTION_TITLES`，于是

```
技术栈:Java / Spring Boot / MySQL / Redis / ZooKeeper
```

命中「形态二」→ 被判为章节起点 → 切在这里 → 项目被切成：

```
chunk3 (20 字符):  项目经历 | 分布式任务调度平台 后端负责人   ← 只有名字
chunk4 (229 字符): 技术栈:Java / ... 职责...              ← 没有项目名！
```

**这正是最开始要修的那个 bug 的复发** —— 只是从另一个入口进来的。

**修法**：把这类「项目内部小标题」单独列出，在形态二里排除：

```python
_INLINE_AMBIGUOUS = frozenset({
    "技术栈", "个人职责", "职责", "项目介绍", "项目描述", "工作内容",
    "实践内容", "主要工作", "负责内容", "成果", "产出", "难点", "亮点",
})
```

`技术栈` 只在**整行就是它**时才算章节（形态一覆盖），「技术栈：xxx」是项目内部内容。

**效果**：59/77 → **77/77**。

### 4.3 修复前后对比（standard fixture）

**修复前**（4 段，项目被切碎）：

```
chunk3 (20 字符)   项目经历 | 分布式任务调度平台 后端负责人
chunk4 (229 字符)  技术栈:Java / ... 职责...      ← 无项目名
chunk5 (189 字符)  技术栈:Python / ...           ← 无项目名
chunk6 (145 字符)  技术栈:Go / ...               ← 无项目名
```

**修复后**（5 段，项目完整）：

```
chunk3 (586 字符)  项目经历 | 分布式任务调度平台 后端负责人 |
                   技术栈:Java / ... | 简介 | 3 条职责 |
                   实时日志分析系统 | ... | 在线考试系统 | ...
```

---

## 五、抓到的 2 个测试数据缺陷

这两个不是产品 bug，但值得记录：**测试自己也会错**。

### 5.1 英文简历断言用了中文关键词

```
[FAIL] 学校=华南理工大学 — 实际 South China University of Technology
[FAIL] 公司名正确        — 实际 Guangzhou Yunqi Technology
```

模型抽英文简历给英文名，这是**正确行为**（原文就是英文）。

修法：断言改成中英双语候选集匹配：

```python
any(k in school for k in ("华南理工大学", "South China University"))
any(k in company for k in ("云启", "Yunqi"))
```

### 5.2 fixture 自己漏了学校名

`variant_headings` 的「基本信息」章节只写了：

```
广州　本科　2026 届
```

**没有学校、没有专业**。所以抽取时 `school` 为空——那是 fixture 漏了，不是产品 bug。

修法：补全为 `华南理工大学　软件工程　本科　2026 届　广州`。

> 教训：断言失败时先确认「测试数据是否真的包含期望值」，不要直接怀疑产品。

---

## 六、最终结果

| 测试 | 断言数 | 结果 |
|---|---|---|
| 版面 + 分段（零成本） | 77 | **77/77** |
| 真实抽取（¥0.15） | 90 | **90/90** |

各排版的实际分段数（真实抽取时观察到的）：

| fixture | 段数 | 章节识别 |
|---|---|---|
| standard | 5 | 教育/工作/项目/技能 |
| two_column | 5 | 同上（分栏未读串） |
| timeline | 4 | 同上 |
| english | 5 | EDUCATION/WORK EXPERIENCE/PROJECTS/SKILLS |
| no_headings | **1** | 无章节 → 整份一段（预期行为） |
| sidebar | 5 | 同上（侧栏顺序正确） |
| variant_headings | 7 | 基本信息/实习经历/项目经验/技能特长/荣誉/自我评价 |
| fullheader_two_col | 5 | 通栏姓名单独一段 |
| table_layout | 5 | 表格单元格正确拼接 |
| dense | 5 | 密集排版也识别出 5 个章节 |

---

## 七、复现方式

```bash
# 1. 生成 10 份测试简历（一次性）
.venv/Scripts/python.exe scripts/make_resume_fixtures.py

# 2. 版面 + 分段测试（零成本，秒级）
.venv/Scripts/python.exe scripts/test_resume_formats.py
.venv/Scripts/python.exe scripts/test_resume_formats.py -v   # 看每个 chunk 的结构

# 3. 真实抽取测试（约 ¥0.15）
.venv/Scripts/python.exe scripts/test_resume_extract.py
.venv/Scripts/python.exe scripts/test_resume_extract.py --only english,two_column
.venv/Scripts/python.exe scripts/test_resume_extract.py -v   # 看抽取结果明细
```

**注意**：`resume_extract` 阶段有快照缓存（`stage_snapshot`）。改了分段逻辑后要清缓存才是真实重跑：

```sql
DELETE FROM stage_snapshot WHERE stage = 'resume_extract';
```

---

## 八、已知限制（如实记录）

| 限制 | 影响 | 后续 |
|---|---|---|
| fixture 是程序生成的，不是真实收集的简历 | 覆盖了排版结构，但不覆盖真实简历的脏数据（错别字、乱码、图片混排） | 可以再收 5-10 份真实公开简历模板 |
| 未测多页简历（跨页的项目） | 跨页项目可能被切成两段 | 可以加一份 2-3 页的 fixture |
| 未测扫描件（OCR 路径） | OCR 的坐标噪声比文本层大 | `sidebar`/`two_column` 走 OCR 后可能更差，值得单测 |
| 未测极窄栏（<40mm） | reportlab 生成不出真实极窄栏 | 需要真实模板 |
