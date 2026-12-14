"""生成多种真实排版的测试简历（PDF），用来验证分段与抽取的鲁棒性。

为什么需要（用户实测提出）
    我一直在用自己那一份简历测——它是「教育经历/工作经历/项目经历」
    标准章节名。而真实世界的简历排版千差万别：
      · 有人写「实习经历」，有人写「Work Experience」
      · 有人完全没有章节标题，靠空行和缩进分区
      · 双栏、侧边栏、时间轴、图标列表
    只用一份简历测，等于只测了一种情况。

这篇脚本生成 10 种典型排版的 PDF，覆盖：
    1. 标准单栏（基线）
    2. 双栏（左窄右宽）
    3. 左标题右时间（时间轴样式）
    4. 英文简历（Work Experience / Projects）
    5. 无章节标题（纯空行分隔）
    6. 侧边栏（左侧深色栏放联系方式）
    7. 章节名变体（实习经历 / 项目经验 / 专业技能）
    8. 一页两栏但顶部通栏（姓名横跨）
    9. 表格型（用表格布局的经历）
    10. 密集小字号（信息密度极高一页塞满）

每个 PDF 都带一份「期望抽取到的东西」清单，供 test_resume_formats.py 断言。

用法：
    .venv/Scripts/python.exe scripts/make_resume_fixtures.py
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "fixtures" / "resumes"

# 统一的假数据（虚构人物，不涉及真实信息）
PERSON = {
    "name": "林晓阳",
    "phone": "13800001111",
    "email": "linxiaoyang@example.com",
    "school": "华南理工大学",
    "major": "软件工程",
    "edu": "本科",
    "grad_year": 2026,
    "city": "广州",
}

# 三个项目：每个都有「名称 + 技术栈 + 简介 + 3 条职责」的完整结构。
# 用这三个项目贯穿所有排版，好对比不同排版下抽取结果是否一致。
PROJECTS = [
    {
        "name": "分布式任务调度平台",
        "role": "后端负责人",
        "tech": "Java / Spring Boot / MySQL / Redis / ZooKeeper",
        "intro": "面向中小企业的任务调度平台，支持 cron 表达式、失败重试与分片执行。",
        "duties": [
            "基于 ZooKeeper 实现调度器选举，避免多实例重复触发，切换时延控制在 3 秒内",
            "设计分片执行机制，将百万级日任务拆分到多个 worker，单机吞吐提升 4 倍",
            "实现失败重试与死信补偿，任务最终成功率从 92% 提升到 99.7%",
        ],
    },
    {
        "name": "实时日志分析系统",
        "role": "全栈开发",
        "tech": "Python / Kafka / ClickHouse / FastAPI / Vue",
        "intro": "亿级日志的采集、清洗、检索与可视化平台。",
        "duties": [
            "使用 Kafka 解耦采集与消费，峰值写入 12 万条/秒不丢数据",
            "基于 ClickHouse 物化视图预聚合，常见查询从 8 秒降到 200 毫秒",
            "前端实现日志时间轴与关键字高亮，排障效率提升明显",
        ],
    },
    {
        "name": "在线考试系统",
        "role": "后端开发",
        "tech": "Go / Gin / PostgreSQL / Redis",
        "intro": "支持万人在线的考试系统，含防作弊与自动阅卷。",
        "duties": [
            "使用 Redis 实现答题进度实时保存，断线重连可恢复",
            "设计防切屏检测与题目乱序，考试作弊率下降 60%",
            "通过读写分离与连接池调优，支撑 1.2 万人同时在线",
        ],
    },
]

EXPERIENCE = {
    "company": "广州云启科技有限公司",
    "title": "后端开发实习生",
    "city": "广州",
    "start": "2024-07",
    "end": "2025-03",
    "duties": [
        "参与订单服务重构，将单体拆分为三个微服务，接口平均响应从 800ms 降至 180ms",
        "编写接口自动化测试，覆盖率从 35% 提升至 78%",
        "负责线上问题排查，独立定位并修复 20+ 生产缺陷",
    ],
}


def _import_reportlab():
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import (
        Frame, PageTemplate, Paragraph, SimpleDocTemplate, Spacer, Table,
        TableStyle,
    )
    from reportlab.pdfgen import canvas as rl_canvas

    # 中文字体：reportlab 自带 STSong-Light（CID 字体，不需要字体文件）
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return {
        "colors": colors, "A4": A4, "ParagraphStyle": ParagraphStyle,
        "getSampleStyleSheet": getSampleStyleSheet, "mm": mm,
        "Paragraph": Paragraph, "SimpleDocTemplate": SimpleDocTemplate,
        "Spacer": Spacer, "Table": Table, "TableStyle": TableStyle,
        "Frame": Frame, "PageTemplate": PageTemplate, "canvas": rl_canvas,
    }


def _styles(rl):
    ss = rl["getSampleStyleSheet"]()
    PS = rl["ParagraphStyle"]
    return {
        "name": PS("name", parent=ss["Title"], fontName="STSong-Light", fontSize=20, leading=24),
        "h": PS("h", parent=ss["Heading2"], fontName="STSong-Light", fontSize=12,
                leading=16, spaceBefore=8, spaceAfter=4,
                textColor=rl["colors"].HexColor("#1a1a1a")),
        "body": PS("body", parent=ss["BodyText"], fontName="STSong-Light",
                   fontSize=9, leading=13),
        "small": PS("small", parent=ss["BodyText"], fontName="STSong-Light",
                    fontSize=7.5, leading=10),
        "meta": PS("meta", parent=ss["BodyText"], fontName="STSong-Light",
                   fontSize=8.5, leading=11, textColor=rl["colors"].HexColor("#555555")),
    }


def _project_block(rl, st, p, *, compact=False):
    """一个项目的标准段落组：名称 / 角色+技术栈 / 简介 / 职责。"""
    out = []
    P = rl["Paragraph"]
    out.append(P(f"<b>{p['name']}</b>　{p['role']}", st["h"] if not compact else st["body"]))
    out.append(P(f"技术栈：{p['tech']}", st["meta"]))
    out.append(P(p["intro"], st["body"]))
    for i, d in enumerate(p["duties"], 1):
        out.append(P(f"{i}. {d}", st["body"]))
    out.append(rl["Spacer"](1, 6))
    return out


# ---------------------------------------------------------------------------
# 1. 标准单栏
# ---------------------------------------------------------------------------
def make_standard(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, S = rl["Paragraph"], rl["Spacer"]

    story = [
        P(PERSON["name"], st["name"]),
        P(f"{PERSON['phone']} · {PERSON['email']} · {PERSON['city']}", st["meta"]),
        S(1, 8),
        P("教育经历", st["h"]),
        P(f"{PERSON['school']} · {PERSON['major']} · {PERSON['edu']}", st["body"]),
        P(f"2022-09 - {PERSON['grad_year']}-06　GPA 3.7/4.0，专业排名前 10%", st["meta"]),
        P("工作经历", st["h"]),
        P(f"{EXPERIENCE['company']} · {EXPERIENCE['title']}", st["body"]),
        P(f"{EXPERIENCE['city']} · {EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"]),
    ]
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        story.append(P(f"{i}. {d}", st["body"]))
    story += [S(1, 4), P("项目经历", st["h"])]
    for p in PROJECTS:
        story += _project_block(rl, st, p)
    story += [
        P("专业技能", st["h"]),
        P("Java、Python、Go、Spring Boot、MySQL、Redis、Kafka、ClickHouse、"
          "PostgreSQL、ZooKeeper、Docker、Kubernetes、Git", st["body"]),
    ]
    rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"]).build(story)


# ---------------------------------------------------------------------------
# 2. 双栏（左窄右宽）：左栏技能/教育，右栏经历/项目
# ---------------------------------------------------------------------------
def make_two_column(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, S, T = rl["Paragraph"], rl["Spacer"], rl["Table"]
    mm = rl["mm"]

    left = [
        P("教育经历", st["h"]),
        P(PERSON["school"], st["body"]),
        P(f"{PERSON['major']} · {PERSON['edu']}", st["meta"]),
        P(f"2022-09 - {PERSON['grad_year']}-06", st["meta"]),
        S(1, 6),
        P("专业技能", st["h"]),
        P("Java / Python / Go", st["small"]),
        P("Spring Boot / Gin", st["small"]),
        P("MySQL / Redis / Kafka", st["small"]),
        P("ClickHouse / PostgreSQL", st["small"]),
        P("Docker / Kubernetes", st["small"]),
    ]
    right = [
        P("工作经历", st["h"]),
        P(f"{EXPERIENCE['company']} · {EXPERIENCE['title']}", st["body"]),
        P(f"{EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"]),
    ]
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        right.append(P(f"{i}. {d}", st["small"]))
    right += [S(1, 4), P("项目经历", st["h"])]
    for p in PROJECTS:
        right.append(P(f"<b>{p['name']}</b>　{p['role']}", st["body"]))
        right.append(P(f"技术栈：{p['tech']}", st["meta"]))
        right.append(P(p["intro"], st["small"]))
        for i, d in enumerate(p["duties"], 1):
            right.append(P(f"{i}. {d}", st["small"]))
        right.append(S(1, 4))

    page_w, page_h = rl["A4"]
    col_left = 58 * mm
    col_right = page_w - col_left - 28 * mm
    table = T(
        [[left, right]],
        colWidths=[col_left, col_right],
        style=rl["TableStyle"]([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]),
    )
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=14 * mm, rightMargin=14 * mm,
                                 topMargin=14 * mm, bottomMargin=14 * mm)
    doc.build([P(PERSON["name"], st["name"]),
               P(f"{PERSON['phone']} · {PERSON['email']}", st["meta"]),
               S(1, 8), table])


# ---------------------------------------------------------------------------
# 3. 左标题右时间（时间轴样式）
# ---------------------------------------------------------------------------
def make_timeline(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, T = rl["Paragraph"], rl["Table"]
    mm = rl["mm"]

    rows = [[P("教育经历", st["h"]), ""]]
    rows.append([P(f"{PERSON['school']} · {PERSON['major']}", st["body"]),
                 P(f"2022-09 - {PERSON['grad_year']}-06", st["meta"])])
    rows.append([P("工作经历", st["h"]), ""])
    rows.append([P(f"{EXPERIENCE['company']} · {EXPERIENCE['title']}", st["body"]),
                 P(f"{EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"])])
    rows.append([P("<br/>".join(f"· {d}" for d in EXPERIENCE["duties"]), st["small"]), ""])
    rows.append([P("项目经历", st["h"]), ""])
    for p in PROJECTS:
        rows.append([P(f"<b>{p['name']}</b>", st["body"]),
                     P(p["role"], st["meta"])])
        rows.append([P(f"技术栈：{p['tech']}<br/>{p['intro']}<br/>" +
                       "<br/>".join(f"{i}. {d}" for i, d in enumerate(p["duties"], 1)),
                       st["small"]), ""])

    table = T(rows, colWidths=[120 * mm, 45 * mm],
              style=rl["TableStyle"]([
                  ("VALIGN", (0, 0), (-1, -1), "TOP"),
                  ("LEFTPADDING", (0, 0), (-1, -1), 0),
                  ("TOPPADDING", (0, 0), (-1, -1), 2),
                  ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
              ]))
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=16 * mm, rightMargin=16 * mm,
                                 topMargin=14 * mm, bottomMargin=14 * mm)
    doc.build([P(PERSON["name"], st["name"]), table])


# ---------------------------------------------------------------------------
# 4. 英文简历
# ---------------------------------------------------------------------------
def make_english(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, S = rl["Paragraph"], rl["Spacer"]

    story = [
        P("Xiaoyang Lin", st["name"]),
        P("+86 138 0000 1111 · linxiaoyang@example.com · Guangzhou", st["meta"]),
        S(1, 8),
        P("EDUCATION", st["h"]),
        P("South China University of Technology — B.Eng in Software Engineering", st["body"]),
        P("Sep 2022 – Jun 2026 · GPA 3.7/4.0", st["meta"]),
        P("WORK EXPERIENCE", st["h"]),
        P("Guangzhou Yunqi Technology — Backend Intern", st["body"]),
        P("Jul 2024 – Mar 2025 · Guangzhou", st["meta"]),
    ]
    for d in EXPERIENCE["duties"]:
        story.append(P(f"• {d}", st["body"]))
    story += [S(1, 6), P("PROJECTS", st["h"])]
    for p in PROJECTS:
        story.append(P(f"<b>{p['name']}</b> — {p['role']}", st["body"]))
        story.append(P(f"Tech: {p['tech']}", st["meta"]))
        story.append(P(p["intro"], st["body"]))
        for d in p["duties"]:
            story.append(P(f"• {d}", st["body"]))
        story.append(S(1, 4))
    story += [
        P("SKILLS", st["h"]),
        P("Java, Python, Go, Spring Boot, MySQL, Redis, Kafka, ClickHouse, "
          "PostgreSQL, ZooKeeper, Docker, Kubernetes, Git", st["body"]),
    ]
    rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"]).build(story)


# ---------------------------------------------------------------------------
# 5. 无章节标题（只有空行与缩进分隔）
# ---------------------------------------------------------------------------
def make_no_headings(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, S = rl["Paragraph"], rl["Spacer"]

    story = [
        P(PERSON["name"], st["name"]),
        P(f"{PERSON['phone']} · {PERSON['email']}", st["meta"]),
        S(1, 10),
        P(f"<b>{PERSON['school']}</b>　{PERSON['major']}　{PERSON['edu']}　"
          f"2022-09 - {PERSON['grad_year']}-06", st["body"]),
        P("GPA 3.7/4.0，专业排名前 10%，获校级一等奖学金", st["meta"]),
        S(1, 10),
        P(f"<b>{EXPERIENCE['company']}</b>　{EXPERIENCE['title']}　"
          f"{EXPERIENCE['city']}　{EXPERIENCE['start']} - {EXPERIENCE['end']}", st["body"]),
    ]
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        story.append(P(f"{i}. {d}", st["body"]))
    for p in PROJECTS:
        story.append(S(1, 10))
        story.append(P(f"<b>{p['name']}</b>　{p['role']}", st["body"]))
        story.append(P(f"技术栈：{p['tech']}", st["meta"]))
        story.append(P(p["intro"], st["body"]))
        for i, d in enumerate(p["duties"], 1):
            story.append(P(f"{i}. {d}", st["body"]))
    story += [
        S(1, 10),
        P("Java、Python、Go、Spring Boot、MySQL、Redis、Kafka、ClickHouse、"
          "PostgreSQL、ZooKeeper、Docker、Kubernetes、Git", st["body"]),
    ]
    rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"]).build(story)


# ---------------------------------------------------------------------------
# 6. 侧边栏（左侧深色栏放技能与联系方式）
# ---------------------------------------------------------------------------
def make_sidebar(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, T = rl["Paragraph"], rl["Table"]
    mm = rl["mm"]
    colors = rl["colors"]

    left_style = rl["ParagraphStyle"](
        "leftbar", parent=st["small"], textColor=colors.white,
    )
    left_head = rl["ParagraphStyle"](
        "lefthead", parent=st["body"], textColor=colors.white,
        fontSize=11, leading=14,
    )
    left = [
        P("联系方式", left_head),
        P(PERSON["phone"], left_style),
        P(PERSON["email"], left_style),
        P(PERSON["city"], left_style),
        rl["Spacer"](1, 10),
        P("专业技能", left_head),
        P("Java / Python / Go", left_style),
        P("Spring Boot / Gin", left_style),
        P("MySQL / Redis / Kafka", left_style),
        P("ClickHouse / PostgreSQL", left_style),
        P("Docker / Kubernetes", left_style),
        P("ZooKeeper / Git", left_style),
        rl["Spacer"](1, 10),
        P("教育经历", left_head),
        P(PERSON["school"], left_style),
        P(f"{PERSON['major']} · {PERSON['edu']}", left_style),
        P(f"2022-09 - {PERSON['grad_year']}-06", left_style),
    ]
    right = [P(PERSON["name"], st["name"]), rl["Spacer"](1, 6)]
    right.append(P("工作经历", st["h"]))
    right.append(P(f"{EXPERIENCE['company']} · {EXPERIENCE['title']}", st["body"]))
    right.append(P(f"{EXPERIENCE['city']} · {EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"]))
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        right.append(P(f"{i}. {d}", st["small"]))
    right += [rl["Spacer"](1, 4), P("项目经历", st["h"])]
    for p in PROJECTS:
        right.append(P(f"<b>{p['name']}</b>　{p['role']}", st["body"]))
        right.append(P(f"技术栈：{p['tech']}", st["meta"]))
        right.append(P(p["intro"], st["small"]))
        for i, d in enumerate(p["duties"], 1):
            right.append(P(f"{i}. {d}", st["small"]))
        right.append(rl["Spacer"](1, 4))

    page_w, page_h = rl["A4"]
    bar_w = 52 * mm
    body_w = page_w - bar_w - 20 * mm

    table = T(
        [[left, right]],
        colWidths=[bar_w, body_w],
        style=rl["TableStyle"]([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#243447")),
            ("LEFTPADDING", (0, 0), (0, 0), 10),
            ("RIGHTPADDING", (0, 0), (0, 0), 10),
            ("TOPPADDING", (0, 0), (0, 0), 16),
            ("BOTTOMPADDING", (0, 0), (0, 0), 16),
            ("LEFTPADDING", (1, 0), (1, 0), 10),
            ("RIGHTPADDING", (1, 0), (1, 0), 0),
            ("TOPPADDING", (1, 0), (1, 0), 16),
        ]),
    )
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=0, rightMargin=0,
                                 topMargin=0, bottomMargin=14 * mm)
    doc.build([table])


# ---------------------------------------------------------------------------
# 7. 章节名变体
# ---------------------------------------------------------------------------
def make_variant_headings(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, S = rl["Paragraph"], rl["Spacer"]

    story = [
        P(PERSON["name"], st["name"]),
        P(f"{PERSON['phone']}　{PERSON['email']}", st["meta"]),
        S(1, 8),
        P("基本信息", st["h"]),
        # 学校/专业必须写全：早期版本的 fixture 只写了城市+学历+届别，
        # 抽取时 school 当然为空 —— 那是测试数据漏了，不是产品 bug。
        P(f"{PERSON['school']}　{PERSON['major']}　{PERSON['edu']}　"
          f"{PERSON['grad_year']} 届　{PERSON['city']}", st["body"]),
        P("实习经历", st["h"]),          # 不是「工作经历」
        P(f"{EXPERIENCE['company']} · {EXPERIENCE['title']}", st["body"]),
        P(f"{EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"]),
    ]
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        story.append(P(f"{i}. {d}", st["body"]))
    story += [S(1, 4), P("项目经验", st["h"])]   # 不是「项目经历」
    for p in PROJECTS:
        story += _project_block(rl, st, p)
    story += [
        P("技能特长", st["h"]),       # 不是「专业技能」
        P("Java、Python、Go、Spring Boot、MySQL、Redis、Kafka、"
          "ClickHouse、PostgreSQL、ZooKeeper、Docker、Git", st["body"]),
        P("荣誉奖项", st["h"]),
        P("校级一等奖学金、蓝桥杯省一等奖", st["body"]),
        P("自我评价", st["h"]),
        P("扎实的后端工程能力，熟悉高并发与分布式系统设计。", st["body"]),
    ]
    rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"]).build(story)


# ---------------------------------------------------------------------------
# 8. 一页两栏但顶部通栏（姓名横跨整页）
# ---------------------------------------------------------------------------
def make_fullheader_two_col(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, T = rl["Paragraph"], rl["Table"]
    mm = rl["mm"]
    colors = rl["colors"]

    header = T(
        [[P(PERSON["name"], st["name"])],
         [P(f"{PERSON['phone']} · {PERSON['email']} · {PERSON['city']} · "
            f"{PERSON['edu']} · {PERSON['grad_year']} 届", st["meta"])]],
        colWidths=[170 * mm],
        style=rl["TableStyle"]([
            ("LINEBELOW", (0, -1), (-1, -1), 1, colors.HexColor("#cccccc")),
            ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
        ]),
    )

    left = [
        P("教育经历", st["h"]),
        P(PERSON["school"], st["body"]),
        P(f"{PERSON['major']}", st["meta"]),
        P(f"{PERSON['edu']} · 2022-09 - {PERSON['grad_year']}-06", st["meta"]),
        rl["Spacer"](1, 8),
        P("专业技能", st["h"]),
        P("语言：Java、Python、Go", st["small"]),
        P("框架：Spring Boot、Gin", st["small"]),
        P("存储：MySQL、Redis、ClickHouse", st["small"]),
        P("中间件：Kafka、ZooKeeper", st["small"]),
        P("运维：Docker、Kubernetes", st["small"]),
    ]
    right = [
        P("工作经历", st["h"]),
        P(f"{EXPERIENCE['company']}", st["body"]),
        P(f"{EXPERIENCE['title']} · {EXPERIENCE['start']} - {EXPERIENCE['end']}", st["meta"]),
    ]
    for i, d in enumerate(EXPERIENCE["duties"], 1):
        right.append(P(f"{i}. {d}", st["small"]))
    right += [rl["Spacer"](1, 4), P("项目经历", st["h"])]
    for p in PROJECTS:
        right.append(P(f"<b>{p['name']}</b>　{p['role']}", st["body"]))
        right.append(P(f"{p['tech']}", st["meta"]))
        for i, d in enumerate(p["duties"], 1):
            right.append(P(f"{i}. {d}", st["small"]))
        right.append(rl["Spacer"](1, 4))

    body = T(
        [[left, right]],
        colWidths=[62 * mm, 108 * mm],
        style=rl["TableStyle"]([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (0, 0), 8),
            ("TOPPADDING", (0, 0), (0, 0), 8),
        ]),
    )
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=20 * mm, rightMargin=20 * mm,
                                 topMargin=14 * mm, bottomMargin=14 * mm)
    doc.build([header, body])


# ---------------------------------------------------------------------------
# 9. 表格型（经历用表格布局）
# ---------------------------------------------------------------------------
def make_table_layout(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    P, T, S = rl["Paragraph"], rl["Table"], rl["Spacer"]
    mm = rl["mm"]
    colors = rl["colors"]
    line = colors.HexColor("#dddddd")
    GRID = rl["TableStyle"]([
        ("GRID", (0, 0), (-1, -1), 0.4, line),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f2f4f7")),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ])

    edu = T(
        [[P("时间", st["small"]), P("学校", st["small"]), P("专业", st["small"]),
          P("学历", st["small"])],
         [P(f"2022-09 - {PERSON['grad_year']}-06", st["small"]),
          P(PERSON["school"], st["small"]), P(PERSON["major"], st["small"]),
          P(PERSON["edu"], st["small"])]],
        colWidths=[38 * mm, 55 * mm, 45 * mm, 32 * mm], style=GRID,
    )
    exp = T(
        [[P("时间", st["small"]), P("公司", st["small"]), P("职位", st["small"])],
         [P(f"{EXPERIENCE['start']} - {EXPERIENCE['end']}", st["small"]),
          P(EXPERIENCE["company"], st["small"]), P(EXPERIENCE["title"], st["small"])]],
        colWidths=[38 * mm, 70 * mm, 62 * mm], style=GRID,
    )
    exp_detail = T(
        [[P("<br/>".join(f"{i}. {d}" for i, d in enumerate(EXPERIENCE["duties"], 1)),
            st["small"])]],
        colWidths=[170 * mm], style=GRID,
    )

    proj_rows = [[P("项目", st["small"]), P("角色", st["small"]),
                  P("技术栈", st["small"]), P("职责", st["small"])]]
    for p in PROJECTS:
        proj_rows.append([
            P(p["name"], st["small"]), P(p["role"], st["small"]),
            P(p["tech"], st["small"]),
            P("<br/>".join(f"{i}. {d}" for i, d in enumerate(p["duties"], 1)), st["small"]),
        ])
    proj = T(proj_rows, colWidths=[34 * mm, 22 * mm, 44 * mm, 70 * mm], style=GRID)

    story = [
        P(PERSON["name"], st["name"]),
        P(f"{PERSON['phone']} · {PERSON['email']}", st["meta"]),
        S(1, 8), P("教育经历", st["h"]), edu, S(1, 6),
        P("工作经历", st["h"]), exp, exp_detail, S(1, 6),
        P("项目经历", st["h"]), proj, S(1, 6),
        P("专业技能", st["h"]),
        P("Java、Python、Go、Spring Boot、MySQL、Redis、Kafka、ClickHouse、"
          "PostgreSQL、ZooKeeper、Docker、Kubernetes、Git", st["body"]),
    ]
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=20 * mm, rightMargin=20 * mm)
    doc.build(story)


# ---------------------------------------------------------------------------
# 10. 密集小字号（一页塞满，没有空白分隔）
# ---------------------------------------------------------------------------
def make_dense(path: Path) -> None:
    rl = _import_reportlab()
    st = _styles(rl)
    tiny = rl["ParagraphStyle"]("tiny", parent=st["small"], fontSize=6.8, leading=8.6)
    P = rl["Paragraph"]
    mm = rl["mm"]

    story = [
        P(f"<b>{PERSON['name']}</b>　{PERSON['phone']}　{PERSON['email']}　"
          f"{PERSON['city']}　{PERSON['edu']}　{PERSON['grad_year']} 届", st["body"]),
        P(f"<b>教育经历</b>　{PERSON['school']}　{PERSON['major']}　"
          f"2022-09 - {PERSON['grad_year']}-06　GPA 3.7/4.0", tiny),
        P(f"<b>工作经历</b>　{EXPERIENCE['company']}　{EXPERIENCE['title']}　"
          f"{EXPERIENCE['start']} - {EXPERIENCE['end']}", tiny),
        P("；".join(EXPERIENCE["duties"]), tiny),
        P("<b>项目经历</b>", tiny),
    ]
    for p in PROJECTS:
        story.append(P(
            f"<b>{p['name']}</b>　{p['role']}　|　{p['tech']}　|　{p['intro']}　|　"
            + "；".join(p["duties"]), tiny))
    story.append(P("<b>专业技能</b>　Java、Python、Go、Spring Boot、MySQL、Redis、"
                   "Kafka、ClickHouse、PostgreSQL、ZooKeeper、Docker、Kubernetes、Git", tiny))
    doc = rl["SimpleDocTemplate"](str(path), pagesize=rl["A4"],
                                 leftMargin=15 * mm, rightMargin=15 * mm,
                                 topMargin=15 * mm, bottomMargin=15 * mm)
    doc.build(story)


MAKERS = {
    "standard": make_standard,
    "two_column": make_two_column,
    "timeline": make_timeline,
    "english": make_english,
    "no_headings": make_no_headings,
    "sidebar": make_sidebar,
    "variant_headings": make_variant_headings,
    "fullheader_two_col": make_fullheader_two_col,
    "table_layout": make_table_layout,
    "dense": make_dense,
}


def main() -> int:
    try:
        _import_reportlab()
    except ImportError:
        print("需要 reportlab：.venv/Scripts/pip install reportlab")
        return 1

    OUT.mkdir(parents=True, exist_ok=True)
    made = []
    for name, fn in MAKERS.items():
        path = OUT / f"{name}.pdf"
        try:
            fn(path)
            size = path.stat().st_size
            made.append((name, size))
            print(f"✓ {name:<22} {size:>6} bytes")
        except Exception as exc:  # noqa: BLE001
            print(f"✗ {name:<22} {type(exc).__name__}: {exc}")

    print(f"\n共生成 {len(made)} 份，输出目录：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
