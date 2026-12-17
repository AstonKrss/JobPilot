"""PDF 原文短文本补丁（保守模式）：只替换能放入原文本区域的短文本，不重排页面。"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import fitz

from ..db import repo
from ..db.pool import get_pool

logger = logging.getLogger(__name__)
PATCH_DIR = Path(__file__).resolve().parents[3] / "data" / "pdf_patch"
PATCH_DIR.mkdir(parents=True, exist_ok=True)


def patch_resume_pdf(resume_id: int, job_id: int, replacements: list[dict]) -> dict:
    if not replacements or len(replacements) > 20:
        raise ValueError("replacements 需要 1–20 条")
    with get_pool().connection() as conn:
        path = repo.get_resume_file_path(conn, resume_id)
    if not path:
        raise ValueError("简历原始文件不存在")
    src = Path(path)
    if src.suffix.lower() != ".pdf":
        raise ValueError("PDF 短文本补丁只适用于原始上传为 PDF 的简历")
    doc = fitz.open(str(src))
    applied, skipped = [], []
    try:
        for i, item in enumerate(replacements):
            old = str((item or {}).get("old") or "").strip()
            new = str((item or {}).get("new") or "").strip()
            if not old or not new or old == new or len(old) > 120 or len(new) > 120 or "\n" in new:
                skipped.append({"index": i, "old": old, "reason": "参数无效（非空、长度≤120、单行，old≠new）"})
                continue
            found_any = False
            for page_no, page in enumerate(doc, start=1):
                rects = page.search_for(old)
                if not rects:
                    continue
                for rect in rects:
                    found_any = True
                    size = max(6.0, min(28.0, float(rect.height) * 0.78))
                    try:
                        d = page.get_text("dict", clip=rect)
                        spans = [sp for b in d.get("blocks", []) for ln in b.get("lines", []) for sp in ln.get("spans", [])]
                        if spans and spans[0].get("size"):
                            size = max(6.0, min(28.0, float(spans[0]["size"])))
                    except Exception:
                        pass
                    fontname = "china-s" if any(ord(ch) > 127 for ch in new) else "helv"
                    try:
                        w = fitz.get_text_length(new, fontname=fontname, fontsize=size)
                    except Exception:
                        w = size * len(new)
                    if w > rect.width + 1.5:
                        skipped.append({"index": i, "old": old, "new": new, "page": page_no,
                                        "reason": "新文本比原区域宽，拒绝替换（避免压字/溢出）"})
                        continue
                    page.add_redact_annot(rect, text=new, fontname=fontname, fontsize=size,
                                          text_color=(0, 0, 0), fill=False, align=0)
                    applied.append({"index": i, "old": old, "new": new, "page": page_no})
            if not found_any:
                skipped.append({"index": i, "old": old, "reason": "原文未在 PDF 文本层找到"})
        if applied:
            for page in doc:
                page.apply_redactions(
                    images=getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0),
                    graphics=getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0),
                )
        out = PATCH_DIR / f"resume{resume_id}-job{job_id}-patched.pdf"
        if applied:
            doc.save(str(out))
        else:
            if out.exists():
                out.unlink()
    finally:
        doc.close()
    return {
        "resume_id": resume_id, "job_id": job_id, "mode": "pdf_patch",
        "applied": applied, "skipped": skipped,
        "pdf_url": f"/api/resumes/{resume_id}/pdf-patch/{job_id}/file" if applied else None,
        "note": "只在原 PDF 文本层上局部替换短文本；不做自动重排，超宽会拒绝。请下载后人工核对。",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
