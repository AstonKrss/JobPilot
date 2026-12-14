"""生成三份"画像明确"的测试简历，用于端到端求职链路验证。

为什么单独写一份而不是复用 make_resume_fixtures
    那个脚本测的是「排版鲁棒性」——10 种排版同一份内容。
    这里测的是「匹配判断是否合理」——需要三个**能力差异极大**的人，
    这样每个岗位的"该不该投"才有明确的正确答案，而不是全都能投。

三个人刻意设计成互斥：
    A. 后端实习（Java/Spring，0.5 年）      → Java 实习岗该 pass，算法岗该 reject
    B. 前端校招（React/TS，0 经验）          → 前端岗该 pass，后端岗该 reject
    C. 数据/AI 实习（Python/RAG，1 年）      → AI 应用岗该 pass，Java 岗该 reject

三份都带**故意埋的点**，解析正确才能抽出来：
    · A 的技能里写「Spring Boot」（带空格）—— 验证空格不被吃掉
    · B 的工作经历标题带「·」（前端工程师·增长组）—— 验证分隔符处理
    · C 的项目描述里有中文数字「日均三十万条」—— 验证中文数字识别
    · A 的教育写「统招」、B 不写、C 写「非全日制」—— 验证统招三态
    · 三人的期望城市故意不同（深圳 / 广州 / 不限）

用法：
    .venv/Scripts/python.exe scripts/make_persona_resumes.py
产物：
    data/persona_resumes/A_*.pdf / B_*.pdf / C_*.pdf
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "persona_resumes"

# 三个人：能力互斥，期望城市不同，统招三态各占一个
PERSONAS = [
    {
        "key": "A",
        "name": "陈子昂",
        "phone": "13900002222",
        "email": "chenziang@example.com",
        "city": "深圳",
        "expect_city": "深圳",
        "edu": "本科",
        "fulltime": True,          # 明确写「统招」
        "school": "深圳大学",
        "major": "计算机科学与技术",
        "grad_year": 2027,
        "work_years": 0.5,
        "target": "后端开发实习",
        "skills": [
            "Java", "Spring Boot", "MySQL", "Redis", "MyBatis",
            "Linux", "Git", "Docker", "Maven", "JUnit",
        ],
        "summary": "计算机专业在读，0.5 年后端实习经验。熟悉 Java 生态，"
                   "能独立完成后端接口开发与调试，写单元测试。",
        "work": [
            {
                "company": "深圳市云端网络科技有限公司",
                "title": "后端开发实习生",
                "start": "2026-03", "end": "2026-08",
                "bullets": [
                    "参与订单服务接口开发，使用 Spring Boot 实现 12 个 REST 接口。",
                    "为订单查询接口加 Redis 缓存，列表页平均响应从 480ms 降到 90ms。",
                    "补充 JUnit 单元测试 40 余个，把订单模块行覆盖率从 31% 提到 68%。",
                ],
            }
        ],
        "projects": [
            {
                "name": "校园二手交易平台后端",
                "role": "后端开发",
                "tech": "Java、Spring Boot、MySQL、Redis、JWT",
                "bullets": [
                    "独立设计并实现用户、商品、订单三张核心表与对应接口。",
                    "用 Redis 存登录态，JWT 做无状态鉴权，避免每次查库。",
                    "压测 200 并发下单，用 MySQL 行锁 + 乐观锁解决超卖。",
                ],
            }
        ],
    },
    {
        "key": "B",
        "name": "林书瑶",
        "phone": "13800003333",
        "email": "linshuyao@example.com",
        "city": "广州",
        "expect_city": "广州",
        "edu": "本科",
        "fulltime": None,           # 不写统招 —— 三态里的 null
        "school": "华南师范大学",
        "major": "数字媒体技术",
        "grad_year": 2026,
        "work_years": 0.0,
        "target": "前端开发校招",
        "skills": [
            "JavaScript", "TypeScript", "React", "Vue", "HTML", "CSS",
            "Webpack", "Vite", "Git", "Figma",
        ],
        "summary": "应届本科生，主攻前端。做过三个上线可访问的 Web 项目，"
                   "熟悉 React 与工程化配置。",
        "work": [
            {
                # 标题带「·」——验证分隔符不把标题切断
                "company": "广州某文化传播有限公司",
                "title": "前端工程师·增长组",
                "start": "2025-07", "end": "2025-09",
                "bullets": [
                    "负责活动落地页开发，用 React + Vite 完成 6 个页面。",
                    "把首屏加载从 2.8s 优化到 1.1s，手段是路由懒加载与图片压缩。",
                ],
            }
        ],
        "projects": [
            {
                "name": "可视化数据看板",
                "role": "前端开发",
                "tech": "React、TypeScript、ECharts、Vite",
                "bullets": [
                    "实现 8 类图表联动的数据看板，支持时间范围筛选。",
                    "用虚拟滚动把 5000 行表格的滚动帧率从 22fps 提到 58fps。",
                    "封装通用图表组件，被同组另外两个项目复用。",
                ],
            },
            {
                "name": "在线协作文档编辑器",
                "role": "前端开发",
                "tech": "Vue3、TypeScript、WebSocket",
                "bullets": [
                    "基于 WebSocket 实现多人同时编辑的光标同步。",
                    "用防抖与增量 diff 把同步消息量减少约 70%。",
                ],
            },
        ],
    },
    {
        "key": "C",
        "name": "周砚清",
        "phone": "13700004444",
        "email": "zhouyanqing@example.com",
        "city": "广州",
        "expect_city": "不限",
        "edu": "硕士",
        "fulltime": False,          # 明确写「非全日制」—— 三态里的 false
        "school": "中山大学",
        "major": "数据科学与大数据技术",
        "grad_year": 2027,
        "work_years": 1.0,
        "target": "AI 应用 / 数据方向实习",
        "skills": [
            "Python", "PyTorch", "RAG", "LangChain", "FAISS",
            "Embedding", "Prompt Engineering", "Pandas", "SQL", "FastAPI",
        ],
        "summary": "数据方向硕士在读（非全日制），1 年 AI 应用开发经验。"
                   "做过检索增强问答系统，熟悉向量检索与提示词调优。",
        "work": [
            {
                "company": "广州智言科技有限公司",
                "title": "算法实习生",
                "start": "2026-01", "end": "2026-11",
                "bullets": [
                    # 中文数字 —— 验证抽取时不被吃掉
                    "搭建企业知识库问答系统，日均处理三十万条检索请求。",
                    "用 FAISS 建 120 万条文档向量索引，召回率从 61% 提到 84%。",
                    "调优提示词模板，把回答的事实错误率从 18% 降到 6%。",
                ],
            }
        ],
        "projects": [
            {
                "name": "简历智能解析与岗位匹配",
                "role": "算法开发",
                "tech": "Python、FastAPI、RAG、Embedding、PostgreSQL",
                "bullets": [
                    "实现 PDF 版面还原与章节分段，处理双栏与无标题简历。",
                    "设计四层匹配规则，把硬约束与技能缺口分开判定。",
                    "用本地 bge-small-zh 模型做向量召回，避免调用外部 embedding 接口。",
                ],
            }
        ],
    },
]


def build_pdf(persona: dict, out_path: Path) -> None:
    """用 reportlab 排一份干净的单栏简历。"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))

    # 行距与段间距刻意按"真实简历"调：
    #   leading = size * 1.6（正文 9.5pt → 15.2pt）
    #   space_after = 4（条目之间留足空隙）
    # 为什么：第一版用 1.5 倍行距 + 2pt 间距，pdf2docx 把整段职责
    # 合并成一行（实测：「…2026-08 参与订单服务接口开发」粘在一起）。
    # 真实简历的条目间距比这大得多，测试集应该跟着真实世界调，
    # 而不是让产品去迁就一个不真实的测试文件。
    def st(name, size, leading=None, space_before=0, space_after=4, bold=False):
        return ParagraphStyle(
            name, fontName="STSong-Light", fontSize=size,
            leading=leading or size * 1.6,
            spaceBefore=space_before, spaceAfter=space_after,
        )

    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
    )
    flow = []
    h_name = st("name", 20, 26, 0, 4)
    h_contact = st("contact", 9.5, 14, 0, 10)
    h_sec = st("sec", 12.5, 19, 14, 7)
    body = st("body", 9.5, 15.5, 0, 4)
    bullet = st("bul", 9.5, 15.5, 0, 3)

    flow.append(Paragraph(persona["name"], h_name))
    flow.append(Paragraph(
        f"{persona['city']} ｜ {persona['phone']} ｜ {persona['email']}", h_contact))

    # 教育经历 —— 统招三态在这里体现
    flow.append(Paragraph("教育经历", h_sec))
    fulltime_txt = {True: "· 统招", False: "· 非全日制", None: ""}[persona["fulltime"]]
    flow.append(Paragraph(
        f"{persona['school']} ｜ {persona['major']} ｜ {persona['edu']}{fulltime_txt}"
        f" ｜ {persona['grad_year']} 年毕业", body))

    # 专业技能
    flow.append(Paragraph("专业技能", h_sec))
    flow.append(Paragraph("、".join(persona["skills"]), body))

    # 工作 / 实习经历
    flow.append(Paragraph("实习经历", h_sec))
    for w in persona["work"]:
        flow.append(Paragraph(
            f"{w['company']} ｜ {w['title']} ｜ {w['start']} - {w['end']}", body))
        for b in w["bullets"]:
            flow.append(Paragraph(f"· {b}", bullet))

    # 项目经历
    flow.append(Paragraph("项目经历", h_sec))
    for p in persona["projects"]:
        flow.append(Paragraph(f"{p['name']} ｜ {p['role']}", body))
        flow.append(Paragraph(f"技术栈：{p['tech']}", bullet))
        for b in p["bullets"]:
            flow.append(Paragraph(f"· {b}", bullet))

    flow.append(Spacer(1, 6))
    flow.append(Paragraph(f"个人简介：{persona['summary']}", body))

    doc.build(flow)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for p in PERSONAS:
        path = OUT / f"{p['key']}_{p['name']}_{p['target']}.pdf".replace("/", "-")
        build_pdf(p, path)
        print(f"OK  {path.name}  ({path.stat().st_size // 1024} KB)")
    print(f"\n生成 {len(PERSONAS)} 份 → {OUT}")


if __name__ == "__main__":
    main()
