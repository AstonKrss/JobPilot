# 简历输出模式对照（2026-12-17）

目标：保留原有「原版式定制」链路，同时新增一套稳定的「结构化重排」链路，让用户都能跑一遍后决定选哪种。

## 模式 A：原有改简历（保留不动）

- 入口：`POST /api/resumes/{resume_id}/tailor/{job_id}`
- 流程：原 DOCX → run/段落级改字；PDF → `pdf2docx` 转 DOCX 后改字
- 产物：`data/tailored/resume{id}-job{job_id}.docx`
- 特点：尽量保留原版式；但 PDF→DOCX 逆向还原 + 二次改写仍可能出现重排/表格/分页变化
- 前端：工作台/匹配/建议页原有按钮不变

## 模式 B：结构化重排（新增）

- 入口：`POST /api/resumes/{resume_id}/structured/{job_id}`
  - body: `{"use_llm": true, "hints": []}`
- 数据流：
  ```
  简历档案 + 联系人 → 结构化 JSON 模型
    → 可选的 LLM 定向改写（只改 experience/project highlights，逐条事实核查）
    → HTML 预览（A4 CSS）
    → PDF 打印（Edge/Chrome headless，失败自动 reportlab 兜底）
    → DOCX 模板（python-docx 单栏，同一模型）
  ```
- 产物：
  - `data/structured/resume{id}-job{job_id}-structured.html`
  - `data/structured/resume{id}-job{job_id}-structured.pdf`
  - `data/structured/resume{id}-job{job_id}-structured.docx`
- 下载/预览：
  - `GET /api/resumes/{resume_id}/structured/{job_id}/file/html`
  - `GET /api/resumes/{resume_id}/structured/{job_id}/file/pdf`
  - `GET /api/resumes/{resume_id}/structured/{job_id}/file/docx`
- 模型返回：`model`、`changes`（采纳改动）、`rejected`（未通过事实核查/无效 id）、`summary`、`pdf_via`、`files`
- 特点：**明确是模板重排版，不冒充原版式**；同一份 JSON 三端一致；更适合 ATS 和跨设备打印
- 前端入口：工作台「投递前确认卡」→「生成结构化版（HTML/PDF/Word）」

## 实测（QA 8010，岗位 #301）

- `use_llm=false`：200，HTML 6.6KB、PDF 237KB、DOCX 39.7KB；联系人/姓名正常；PDF `browser:msedge.exe`；HTML 含姓名与项目经历
- `use_llm=true`：74.1s 返回 200；采纳 1 条改动、拒绝 0 条；summary「仅对项目中偏高的架构设计表述做合规降级修正…」
- 原模式 A 接口/文件逻辑未改动

## 用户在界面怎么对比

1. 打开工作台 → 选择岗位
2. 投递前确认卡里可点「生成定制简历」（模式 A）
3. 同一卡片点「生成结构化版（HTML/PDF/Word）」（模式 B）
4. 对比后决定使用哪种；目前两套产物互不覆盖，原文件永远不变
