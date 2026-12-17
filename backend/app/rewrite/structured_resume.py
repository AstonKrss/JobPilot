"""结构化简历输出：同一份简历 JSON 模型 → HTML 预览 / PDF 打印 / DOCX 模板。

为什么新增这一条链路：
- 原版式 PDF→DOCX→改字依赖 pdf2docx 逆向还原，二次改写容易重排；
- 结构化链路不伪装"原版"，而是从可核验的画像重建一份稳定单栏版，
  HTML 预排 A4、PDF 用浏览器打印、DOCX 用同一模型生成，三端一致。
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

from ..db import repo
from ..db.pool import get_pool
from ..llm.deepseek import chat_json, parse_json_object

logger = logging.getLogger(__name__)
STRUCT_DIR = Path(__file__).resolve().parents[3] / "data" / "structured"
STRUCT_DIR.mkdir(parents=True, exist_ok=True)


def _esc(v) -> str:
    return _html.escape(str(v or ""))


def _clean(v) -> str:
    return str(v or "").strip()




_OVERRIDE_SCHEMA = """
CREATE TABLE IF NOT EXISTS resume_model_override (
    resume_id BIGINT PRIMARY KEY REFERENCES resume(id) ON DELETE CASCADE,
    model JSONB NOT NULL,
    source TEXT NOT NULL DEFAULT 'custom',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _ensure_override(conn) -> None:
    try:
        conn.execute("SET lock_timeout = '3s'"); conn.execute(_OVERRIDE_SCHEMA)
        conn.execute("SET lock_timeout = 0"); conn.commit()
    except Exception:
        conn.rollback(); logger.warning("resume_model_override 建表跳过", exc_info=True)


def validate_model(model: dict) -> dict:
    if not isinstance(model, dict): raise ValueError("model 必须是 JSON 对象")
    def s(v, n=500): return str(v or "").strip()[:n]
    def sl(v, n=60, m=2000):
        if not isinstance(v, list): return []
        return [s(x, m) for x in v[:n] if s(x, m)]
    contact = model.get("contact") if isinstance(model.get("contact"), dict) else {}
    education = []
    for e in (model.get("education") or [])[:10] if isinstance(model.get("education"), list) else []:
        if isinstance(e, dict):
            education.append({"school": s(e.get("school"), 200), "major": s(e.get("major"), 200),
                              "degree": s(e.get("degree"), 100), "end": s(e.get("end"), 100)})
    experiences = []
    for e in (model.get("experiences") or [])[:30] if isinstance(model.get("experiences"), list) else []:
        if isinstance(e, dict):
            experiences.append({"company": s(e.get("company"), 200), "title": s(e.get("title"), 200),
                                "start": s(e.get("start"), 50), "end": s(e.get("end"), 50),
                                "city": s(e.get("city"), 100), "highlights": sl(e.get("highlights"), 50)})
    projects = []
    for p0 in (model.get("projects") or [])[:30] if isinstance(model.get("projects"), list) else []:
        if isinstance(p0, dict):
            projects.append({"name": s(p0.get("name"), 200), "role": s(p0.get("role"), 200),
                             "tech": sl(p0.get("tech"), 50, 100), "highlights": sl(p0.get("highlights"), 50)})
    skills = sl(model.get("skills"), 120, 120)
    if not education and not experiences and not projects:
        raise ValueError("结构化模型至少需要教育、经历或项目之一")
    meta = model.get("meta") if isinstance(model.get("meta"), dict) else {}
    meta = {k: meta[k] for k in ("resume_id", "source", "generated_at") if k in meta}
    meta["source"] = "custom"
    return {"contact": {"name": s(contact.get("name"), 100), "phone": s(contact.get("phone"), 100),
                        "email": s(contact.get("email"), 200)},
            "education": education, "experiences": experiences, "projects": projects,
            "skills": skills, "meta": meta}


def save_model(resume_id: int, model: dict) -> dict:
    clean = validate_model(model)
    import json as _json
    with get_pool().connection() as conn:
        if not conn.execute("SELECT 1 FROM resume WHERE id=%s", (resume_id,)).fetchone():
            raise ValueError("简历不存在")
        _ensure_override(conn)
        conn.execute(
            """INSERT INTO resume_model_override (resume_id, model, source, updated_at)
               VALUES (%s, %s, 'custom', now())
               ON CONFLICT (resume_id) DO UPDATE SET model=EXCLUDED.model, source='custom', updated_at=now()""",
            (resume_id, _json.dumps(clean, ensure_ascii=False)),
        ); conn.commit()
    return clean


def reset_model(resume_id: int) -> None:
    with get_pool().connection() as conn:
        _ensure_override(conn)
        conn.execute("DELETE FROM resume_model_override WHERE resume_id=%s", (resume_id,)); conn.commit()


def get_model(resume_id: int) -> dict:
    model, _, _ = load_model(resume_id)
    return {"resume_id": resume_id, "custom": (model.get("meta") or {}).get("source") == "custom",
            "model": model}


def load_model(resume_id: int) -> tuple[dict, dict, dict]:
    """返回 (model, profile, job_placeholder={})。"""
    with get_pool().connection() as conn:
        _ensure_override(conn)
        override = conn.execute("SELECT model FROM resume_model_override WHERE resume_id=%s", (resume_id,)).fetchone()
        detail = repo.get_resume_detail(conn, resume_id)
        contact = detail.get("contact") if detail else None
        if not contact:
            row = conn.execute(
                "SELECT name, phone, email FROM resume_contact WHERE resume_id=%s", (resume_id,)
            ).fetchone() if detail else None
            contact = {"name": row[0], "phone": row[1], "email": row[2]} if row else {}
    if not detail:
        raise ValueError("简历不存在")
    profile = detail.get("profile") or {}
    if not profile:
        raise ValueError("这份简历还没有画像，先等解析完成")
    if override and isinstance(override[0], dict):
        model = override[0]; model.setdefault("meta", {})["source"] = "custom"
        return model, profile, {}
    contact = contact or detail.get("contact") or {}
    basic = profile.get("basic") or {}
    skills = []
    for s in profile.get("skills") or []:
        name = s if isinstance(s, str) else (s.get("name") if isinstance(s, dict) else "")
        if _clean(name) and _clean(name) not in skills:
            skills.append(_clean(name))
    experiences = []
    for e in profile.get("experiences") or []:
        if not isinstance(e, dict):
            continue
        experiences.append({
            "company": _clean(e.get("company")), "title": _clean(e.get("title")),
            "start": _clean(e.get("start")), "end": _clean(e.get("end")),
            "city": _clean(e.get("city")),
            "highlights": [_clean(x) for x in (e.get("highlights") or []) if _clean(x)],
        })
    projects = []
    for p in profile.get("projects") or []:
        if not isinstance(p, dict):
            continue
        projects.append({
            "name": _clean(p.get("name")), "role": _clean(p.get("role")),
            "tech": [_clean(x) for x in (p.get("tech") or []) if _clean(x)],
            "highlights": [_clean(x) for x in (p.get("highlights") or []) if _clean(x)],
        })
    education = []
    if basic.get("school") or basic.get("edu_level"):
        education.append({
            "school": _clean(basic.get("school")), "major": _clean(basic.get("major")),
            "degree": _clean(basic.get("edu_level")),
            "end": f"{basic.get('graduation_year')}届" if basic.get("graduation_year") else "",
        })
    model = {
        "contact": {"name": _clean(contact.get("name")), "phone": _clean(contact.get("phone")),
                    "email": _clean(contact.get("email"))},
        "education": education,
        "experiences": experiences,
        "projects": projects,
        "skills": skills,
        "meta": {"resume_id": resume_id, "source": "profile",
                 "generated_at": datetime.now().isoformat(timespec="seconds")},
    }
    return model, profile, {}


def _entries(model: dict):
    out = []
    for ei, exp in enumerate(model.get("experiences") or []):
        for hi, _ in enumerate(exp.get("highlights") or []):
            out.append((f"exp:{ei}:{hi}", exp["highlights"], hi))
    for pi, proj in enumerate(model.get("projects") or []):
        for hi, _ in enumerate(proj.get("highlights") or []):
            out.append((f"proj:{pi}:{hi}", proj["highlights"], hi))
    return out


async def tailor_model(model: dict, job: dict, profile: dict, *, use_llm: bool = True,
                       hints: list[str] | None = None) -> tuple[dict, list[dict], list[dict], str]:
    """对结构化模型的可编辑条目做事实核查后的改写（只改 highlights，不动联系方式）。"""
    if not use_llm:
        return model, [], [], "未调用模型（仅生成结构化模板）"
    entries = _entries(model)
    if not entries:
        return model, [], [], "没有可改写的经历/项目要点"
    from ..match.engine import match_one
    from .tailor import MAX_OPS, TAILOR_SYSTEM_PROMPT, _is_empty_padding
    from .factcheck import check_example

    match = match_one(profile, job)
    gaps = list(match.missed_skills or [])
    outline = [{"id": eid, "text": lst[idx]} for eid, lst, idx in entries]
    hint_block = ""
    if hints:
        hint_block = "\n诊断参考（不得改事实，只改表达）：\n" + "\n".join(f"- {h}" for h in hints[:8])
    user = (
        f"岗位：{job.get('title') or ''}（{job.get('company') or ''}）\n"
        f"必备要求：{'、'.join(job.get('must_have_skills') or []) or '未列出'}\n"
        f"简历未覆盖技能：{'、'.join(gaps) or '（无）'}{hint_block}\n\n"
        f"可编辑段落清单（JSON，只能使用这些 id）：\n{json.dumps(outline, ensure_ascii=False)}\n\n"
        "只输出 JSON：{\"summary\":\"一句话\",\"ops\":[{\"op\":\"replace|insert\",\"id\":\"...\",\"text\":\"...\",\"reason\":\"...\",\"evidence\":\"原文依据\"}]}"
    )
    try:
        result = await chat_json(TAILOR_SYSTEM_PROMPT, user, what="结构化简历定制", max_tokens=2400)
        payload = parse_json_object(result.text, what="结构化简历定制")
        ops = payload.get("ops") or []
        summary = _clean(payload.get("summary"))
    except Exception as exc:  # noqa: BLE001
        logger.info("结构化简历改写失败，返回原文模型：%s", exc)
        return model, [], [{"why": f"模型改写失败，保留原模型：{exc}", "text": ""}], ""

    full_text = json.dumps(model, ensure_ascii=False)
    accepted, rejected = [], []
    for op in ops[:MAX_OPS]:
        if not isinstance(op, dict):
            continue
        kind, pid = _clean(op.get("op")), _clean(op.get("id"))
        text, evidence = _clean(op.get("text")), _clean(op.get("evidence"))
        reason = _clean(op.get("reason"))
        match_entry = next((x for x in _entries(model) if x[0] == pid), None)
        if not match_entry:
            rejected.append({"id": pid, "why": "id 不存在", "text": text})
            continue
        if kind not in ("replace", "insert") or not text or not evidence:
            rejected.append({"id": pid, "why": "缺少证据或操作类型不支持", "text": text})
            continue
        lst, idx = match_entry[1], match_entry[2]
        old = lst[idx]
        padding = _is_empty_padding(old, text)
        if padding:
            rejected.append({"id": pid, "why": padding, "text": text})
            continue
        check = check_example(text, full_text)
        if not check.passed:
            rejected.append({"id": pid, "why": "事实核查未通过：" + check.summary, "text": text})
            continue
        if kind == "replace":
            lst[idx] = text
            accepted.append({"id": pid, "op": kind, "from": old, "to": text, "reason": reason, "evidence": evidence})
        else:
            lst.insert(idx + 1, text)
            accepted.append({"id": pid, "op": kind, "to": text, "reason": reason, "evidence": evidence})
    return model, accepted, rejected, summary


def render_html(model: dict, title: str = "") -> str:
    c = model.get("contact") or {}
    contact_bits = [x for x in [c.get("phone"), c.get("email")] if x]
    sections = []
    if model.get("education"):
        items = "".join(
            f"<div class='row'><b>{_esc(e.get('school'))}</b><span>{_esc(e.get('major'))} · {_esc(e.get('degree'))}</span><span>{_esc(e.get('end'))}</span></div>"
            for e in model["education"]
        )
        sections.append(f"<section><h2>教育背景</h2>{items}</section>")
    if model.get("experiences"):
        blocks = []
        for e in model["experiences"]:
            date = " – ".join([x for x in [e.get("start"), e.get("end")] if x])
            head = f"<b>{_esc(e.get('company'))}</b><span>{_esc(e.get('title'))}</span><span>{_esc(date)}</span>"
            bullets = "".join(f"<li>{_esc(x)}</li>" for x in e.get("highlights") or [])
            blocks.append(f"<div class='item'><div class='row'>{head}</div><ul>{bullets}</ul></div>")
        sections.append(f"<section><h2>实习/工作经历</h2>{''.join(blocks)}</section>")
    if model.get("projects"):
        blocks = []
        for p in model["projects"]:
            tech = " · ".join(p.get("tech") or [])
            head = f"<b>{_esc(p.get('name'))}</b><span>{_esc(p.get('role'))}</span><span>{_esc(tech)}</span>"
            bullets = "".join(f"<li>{_esc(x)}</li>" for x in p.get("highlights") or [])
            blocks.append(f"<div class='item'><div class='row'>{head}</div><ul>{bullets}</ul></div>")
        sections.append(f"<section><h2>项目经历</h2>{''.join(blocks)}</section>")
    if model.get("skills"):
        sections.append("<section><h2>专业技能</h2><div class='skills'>" + " · ".join(_esc(s) for s in model["skills"]) + "</div></section>")
    page_title = _esc(title or f"{c.get('name') or '简历'}-结构化版")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{page_title}</title>
<style>
@page {{ size: A4; margin: 14mm 16mm; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; background:#f3f4f7; color:#1f2430; font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif; font-size:10.5pt; line-height:1.55; }}
.page {{ width:210mm; min-height:297mm; margin:16px auto; padding:14mm 16mm; background:#fff; box-shadow:0 2px 16px rgba(0,0,0,.08); }}
h1 {{ font-size:22pt; margin:0 0 4px; letter-spacing:1px; }}
.contact {{ color:#555; font-size:9.5pt; margin-bottom:10px; }}
section {{ margin-top:12px; }}
h2 {{ font-size:12pt; margin:0 0 5px; padding-bottom:3px; border-bottom:1.5px solid #333; }}
.item {{ margin:7px 0; }}
.row {{ display:flex; justify-content:space-between; gap:12px; align-items:baseline; }}
.row span {{ color:#444; font-size:9.5pt; }}
ul {{ margin:3px 0 0; padding-left:18px; }}
li {{ margin:2px 0; }}
.skills {{ line-height:1.7; }}
@media print {{ body {{ background:#fff; }} .page {{ width:auto; min-height:0; margin:0; padding:0; box-shadow:none; }} }}
</style></head><body><div class="page">
<h1>{_esc(c.get('name') or '')}</h1>
<div class="contact">{' · '.join(_esc(x) for x in contact_bits)}</div>
{''.join(sections)}
</div></body></html>"""


def _set_run_font(run, name="Microsoft YaHei", size=10.5, bold=False):
    run.font.name = name
    run.font.size = Pt(size)
    run.bold = bold
    r = run._element
    rPr = r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = rPr.makeelement(qn("w:rFonts"), {})
        rPr.append(rFonts)
    rFonts.set(qn("w:eastAsia"), name)


def render_docx(model: dict, path: Path) -> None:
    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = Cm(1.4); sec.bottom_margin = Cm(1.4)
    sec.left_margin = Cm(1.6); sec.right_margin = Cm(1.6)
    style = doc.styles["Normal"]
    style.font.name = "Microsoft YaHei"; style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    c = model.get("contact") or {}
    p = doc.add_paragraph(); p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _set_run_font(p.add_run(c.get("name") or "简历"), "Microsoft YaHei", 18, True)
    bits = [x for x in [c.get("phone"), c.get("email")] if x]
    if bits:
        p = doc.add_paragraph(); p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _set_run_font(p.add_run(" · ".join(bits)), "Microsoft YaHei", 9.5)

    def heading(text):
        p = doc.add_paragraph(); p.paragraph_format.space_before = Pt(9); p.paragraph_format.space_after = Pt(3)
        _set_run_font(p.add_run(text), "Microsoft YaHei", 12, True)

    def bullet(text):
        p = doc.add_paragraph(); p.paragraph_format.left_indent = Cm(0.45); p.paragraph_format.first_line_indent = Cm(-0.45)
        p.paragraph_format.space_after = Pt(2)
        _set_run_font(p.add_run("• " + text), "Microsoft YaHei", 10)

    if model.get("education"):
        heading("教育背景")
        for e in model["education"]:
            p = doc.add_paragraph(); _set_run_font(p.add_run(f"{e.get('school') or ''}  {e.get('major') or ''}  {e.get('degree') or ''}  {e.get('end') or ''}".strip()), "Microsoft YaHei", 10.5)
    if model.get("experiences"):
        heading("实习/工作经历")
        for e in model["experiences"]:
            date = " – ".join([x for x in [e.get("start"), e.get("end")] if x])
            p = doc.add_paragraph(); _set_run_font(p.add_run(f"{e.get('company') or ''}  {e.get('title') or ''}  {date}".strip()), "Microsoft YaHei", 10.5, True)
            for h in e.get("highlights") or []: bullet(h)
    if model.get("projects"):
        heading("项目经历")
        for p0 in model["projects"]:
            tech = " / ".join(p0.get("tech") or [])
            p = doc.add_paragraph(); _set_run_font(p.add_run(f"{p0.get('name') or ''}  {p0.get('role') or ''}  {tech}".strip()), "Microsoft YaHei", 10.5, True)
            for h in p0.get("highlights") or []: bullet(h)
    if model.get("skills"):
        heading("专业技能")
        p = doc.add_paragraph(); _set_run_font(p.add_run(" · ".join(model["skills"])), "Microsoft YaHei", 10)
    doc.save(path)


def _pdf_fallback(model: dict, path: Path) -> bool:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        base = ParagraphStyle("base", fontName="STSong-Light", fontSize=9.8, leading=15, textColor=colors.HexColor("#1f2430"))
        h1 = ParagraphStyle("h1", parent=base, fontSize=20, leading=26, spaceAfter=4)
        sub = ParagraphStyle("sub", parent=base, fontSize=9, leading=13, textColor=colors.HexColor("#555555"), spaceAfter=6)
        h2 = ParagraphStyle("h2", parent=base, fontSize=11.5, leading=17, spaceBefore=6, spaceAfter=4)
        item = ParagraphStyle("item", parent=base, spaceBefore=4)
        li = ParagraphStyle("li", parent=base, leftIndent=10, bulletIndent=0, spaceAfter=1)
        esc = _esc
        story = []
        c = model.get("contact") or {}
        story.append(Paragraph(esc(c.get("name") or "简历"), h1))
        bits = " · ".join(esc(x) for x in [c.get("phone"), c.get("email")] if x)
        if bits: story.append(Paragraph(bits, sub))
        def section(title):
            story.append(Paragraph(f"<b>{esc(title)}</b>", h2))
            story.append(HRFlowable(width="100%", thickness=0.8, color=colors.HexColor("#333333"), spaceBefore=0, spaceAfter=4))
        if model.get("education"):
            section("教育背景")
            for e in model["education"]:
                story.append(Paragraph(" ".join(esc(x) for x in [e.get("school"), e.get("major"), e.get("degree"), e.get("end")] if x), base))
        if model.get("experiences"):
            section("实习/工作经历")
            for e in model["experiences"]:
                date = " – ".join(x for x in [e.get("start"), e.get("end")] if x)
                story.append(Paragraph(f"<b>{esc(e.get('company'))}</b>  {esc(e.get('title'))}  {esc(date)}", item))
                for h in e.get("highlights") or []:
                    story.append(Paragraph("• " + esc(h), li))
        if model.get("projects"):
            section("项目经历")
            for p0 in model["projects"]:
                tech = " / ".join(p0.get("tech") or [])
                story.append(Paragraph(f"<b>{esc(p0.get('name'))}</b>  {esc(p0.get('role'))}  {esc(tech)}", item))
                for h in p0.get("highlights") or []:
                    story.append(Paragraph("• " + esc(h), li))
        if model.get("skills"):
            section("专业技能")
            story.append(Paragraph(" · ".join(esc(x) for x in model["skills"]), base))
        doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=16*mm, rightMargin=16*mm, topMargin=14*mm, bottomMargin=14*mm)
        doc.build(story)
        return path.exists() and path.stat().st_size > 500
    except Exception:
        logger.warning("PDF 兜底渲染失败", exc_info=True)
        return False


def html_to_pdf(html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    candidates = [os.environ.get("BROWSER_PDF_EXE"),
                  r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  shutil.which("msedge"), shutil.which("google-chrome"), shutil.which("chromium")]
    seen = set()
    for exe in candidates:
        if not exe or exe in seen or not Path(exe).exists():
            continue
        seen.add(exe)
        tmp = tempfile.mkdtemp(prefix="resume-pdf-")
        try:
            cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer",
                   f"--user-data-dir={tmp}", f"--print-to-pdf={pdf_path}", html_path.resolve().as_uri()]
            subprocess.run(cmd, capture_output=True, timeout=40)
            if pdf_path.exists() and pdf_path.stat().st_size > 1000:
                return True, f"browser:{Path(exe).name}"
        except Exception:
            logger.debug("浏览器打印 PDF 失败：%s", exe, exc_info=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return False, "browser_failed"


async def generate_structured(resume_id: int, job_id: int, *, use_llm: bool = True,
                              hints: list[str] | None = None) -> dict:
    """生成结构化版 HTML/PDF/DOCX；返回模型、改动与文件 URL。"""
    model, profile, _ = load_model(resume_id)
    with get_pool().connection() as conn:
        job = repo.get_job_profile(conn, job_id) or {}
    if not job:
        raise ValueError("岗位不存在或还没有抽取结果")
    if use_llm:
        model, accepted, rejected, summary = await tailor_model(
            model, job, profile, use_llm=True, hints=hints
        )
    else:
        accepted, rejected, summary = [], [], "未调用模型（仅生成结构化模板）"
    title = f"{((model.get('contact') or {}).get('name') or '简历')}-{job.get('title') or ('岗位' + str(job_id))}-结构化版"
    html_path = STRUCT_DIR / f"resume{resume_id}-job{job_id}-structured.html"
    pdf_path = STRUCT_DIR / f"resume{resume_id}-job{job_id}-structured.pdf"
    docx_path = STRUCT_DIR / f"resume{resume_id}-job{job_id}-structured.docx"
    html_path.write_text(render_html(model, title=title), encoding="utf-8")
    render_docx(model, docx_path)
    ok, pdf_via = html_to_pdf(html_path, pdf_path)
    if not ok:
        ok = _pdf_fallback(model, pdf_path); pdf_via = "fallback" if ok else "failed"
    return {
        "resume_id": resume_id, "job_id": job_id, "mode": "structured",
        "model": model, "changes": accepted, "rejected": rejected, "summary": summary,
        "pdf_via": pdf_via,
        "files": {
            "html_url": f"/api/resumes/{resume_id}/structured/{job_id}/file/html",
            "pdf_url": f"/api/resumes/{resume_id}/structured/{job_id}/file/pdf" if pdf_path.exists() else None,
            "docx_url": f"/api/resumes/{resume_id}/structured/{job_id}/file/docx",
        },
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
