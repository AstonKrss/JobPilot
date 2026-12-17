"""简历定制接口：按岗位生成可下载的 DOCX。"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..db.pool import get_pool
from ..db import repo
from ..ingest.docx_text import extract_docx_blocks
from ..rewrite.ats_check import check_docx
from ..rewrite.tailor import TAILOR_DIR, tailor_for_job

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/resumes", tags=["tailor"])


class TailorRequest(BaseModel):
    # 建议面板生成的问题清单。带上它，改的东西才和用户看到的建议对得上
    hints: list[str] = Field(default_factory=list)


@router.post("/{resume_id}/tailor/{job_id}")
async def tailor(resume_id: int, job_id: int, payload: TailorRequest | None = None) -> dict:
    """针对某个岗位定制简历。

    耗时 20-40 秒（一次模型调用 + 逐条事实核查），同步返回。
    生成的文件落在 data/tailored/，原简历不做任何修改。

    即使一处改动都没被采纳，也会输出一份文件（内容等同原文）：
    用户等了 40 秒却拿不到东西，是很糟的体验。
    """
    try:
        result = await tailor_for_job(
            resume_id, job_id, hints=(payload.hints if payload else None)
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("简历定制失败")
        raise HTTPException(status_code=500, detail=f"简历定制失败：{exc}") from exc

    if result.get("error"):
        raise HTTPException(status_code=409, detail=result["error"])
    return result


@router.get("/{resume_id}/tailored/{job_id}/file")
async def download_tailored(resume_id: int, job_id: int) -> FileResponse:
    path = TAILOR_DIR / f"resume{resume_id}-job{job_id}.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="还没有生成过这份定制简历")
    with get_pool().connection() as conn:
        detail = repo.get_resume_detail(conn, resume_id)
    base = (detail or {}).get("file_name") or f"resume{resume_id}"
    stem = Path(base).stem
    return FileResponse(
        path,
        filename=f"{stem}-定制版.docx",
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@router.get("/{resume_id}/tailored/{job_id}/check")
async def check_tailored(resume_id: int, job_id: int) -> dict:
    """单独复查一份已生成的定制简历。

    生成时会顺带跑一次，这个接口的价值在"之后又查一次"：
    用户可能在 Word 里又改过再重新上传同名文件，或者想知道
    "指标现在怎么样了"。所以不读库里的旧结论，直接读磁盘上的文件重算。
    """
    path = TAILOR_DIR / f"resume{resume_id}-job{job_id}.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="还没有生成过这份定制简历")
    with get_pool().connection() as conn:
        detail = repo.get_resume_detail(conn, resume_id)
        job = repo.get_job_profile(conn, job_id) or {}
    basic = ((detail or {}).get("profile") or {}).get("basic") or {}
    blocks, _ = extract_docx_blocks(path)
    ctx = {
        **job,
        "_name": basic.get("name"),
        "_school": basic.get("school"),
        "_email": basic.get("email"),
        "_phone": basic.get("phone"),
    }
    return check_docx(path, blocks, job=ctx, basic=basic)


class StructuredTailorRequest(BaseModel):
    use_llm: bool = True
    hints: list[str] = Field(default_factory=list)


@router.post("/{resume_id}/structured/{job_id}")
async def structured_tailor(resume_id: int, job_id: int, payload: StructuredTailorRequest | None = None) -> dict:
    """结构化简历模式：模型 → HTML 预览 / PDF 打印 / DOCX 模板三端输出。"""
    from ..rewrite.structured_resume import generate_structured
    try:
        return await generate_structured(
            resume_id, job_id,
            use_llm=True if payload is None else payload.use_llm,
            hints=(payload.hints if payload else None),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("结构化简历生成失败")
        raise HTTPException(status_code=500, detail=f"结构化简历生成失败：{exc}") from exc


@router.get("/{resume_id}/structured/{job_id}/file/{kind}")
async def structured_file(resume_id: int, job_id: int, kind: str) -> FileResponse:
    from ..rewrite.structured_resume import STRUCT_DIR
    if kind not in ("html", "pdf", "docx"):
        raise HTTPException(status_code=404, detail="不支持的文件类型")
    path = STRUCT_DIR / f"resume{resume_id}-job{job_id}-structured.{kind}"
    if not path.exists():
        raise HTTPException(status_code=404, detail="还没有生成结构化简历")
    media = {"html": "text/html; charset=utf-8",
             "pdf": "application/pdf",
             "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}[kind]
    return FileResponse(path, media_type=media, filename=f"resume{resume_id}-job{job_id}-structured.{kind}")


@router.get("/{resume_id}/structured-model")
def get_structured_model(resume_id: int) -> dict:
    from ..rewrite.structured_resume import get_model
    try:
        return get_model(resume_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/{resume_id}/structured-model")
async def put_structured_model(resume_id: int, payload: dict) -> dict:
    from ..rewrite.structured_resume import save_model
    model = payload.get("model") if isinstance(payload, dict) and isinstance(payload.get("model"), dict) else payload
    try:
        saved = save_model(resume_id, model)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "resume_id": resume_id, "custom": True, "model": saved}


@router.delete("/{resume_id}/structured-model")
def reset_structured_model(resume_id: int) -> dict:
    from ..rewrite.structured_resume import reset_model
    reset_model(resume_id)
    return {"ok": True, "resume_id": resume_id, "custom": False}


@router.get("/{resume_id}/structured-model/docling-status")
def docling_status(resume_id: int) -> dict:
    from ..ingest import docling_extract
    return docling_extract.status()


@router.post("/{resume_id}/structured-model/extract-docling")
async def extract_docling_model(resume_id: int) -> dict:
    from ..ingest import docling_extract
    from ..rewrite.structured_resume import save_model
    with get_pool().connection() as conn:
        path = repo.get_resume_file_path(conn, resume_id)
    if not path or Path(path).suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Docling 抽取仅用于 PDF 原件")
    try:
        data = await docling_extract.extract_model_from_pdf(path)
        saved = save_model(resume_id, data)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "resume_id": resume_id, "custom": True, "engine": "docling", "model": saved}


class PdfPatchReq(BaseModel):
    replacements: list[dict] = Field(default_factory=list)


@router.post("/{resume_id}/pdf-patch/{job_id}")
async def pdf_patch(resume_id: int, job_id: int, payload: PdfPatchReq) -> dict:
    from ..rewrite.pdf_patch import patch_resume_pdf
    try:
        return patch_resume_pdf(resume_id, job_id, payload.replacements)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("PDF 短文本补丁失败")
        raise HTTPException(status_code=500, detail=f"PDF 短文本补丁失败：{exc}") from exc


@router.get("/{resume_id}/pdf-patch/{job_id}/file")
async def pdf_patch_file(resume_id: int, job_id: int) -> FileResponse:
    from ..rewrite.pdf_patch import PATCH_DIR
    path = PATCH_DIR / f"resume{resume_id}-job{job_id}-patched.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="还没有生成 PDF 补丁文件")
    return FileResponse(path, media_type="application/pdf", filename=f"resume{resume_id}-job{job_id}-patched.pdf")
