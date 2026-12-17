"""复杂 PDF 可选抽取器：Docling 布局分析 → Markdown → 结构化简历模型。

默认主链路仍用 PyMuPDF 坐标抽取；Docling 未安装时接口明确返回不可用，
不自动下载权重、不阻塞主流程。
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging

from ..llm.deepseek import chat_json, parse_json_object

logger = logging.getLogger(__name__)


def status() -> dict:
    available = importlib.util.find_spec("docling") is not None
    return {
        "engine": "docling",
        "available": bool(available),
        "install_hint": "pip install docling（本地布局模型，首次运行可能下载模型；不安装则继续用 PyMuPDF 坐标抽取）" if not available else "",
    }


def extract_markdown(pdf_path: str) -> str:
    from docling.document_converter import DocumentConverter

    result = DocumentConverter().convert(str(pdf_path))
    doc = getattr(result, "document", None) or result
    if hasattr(doc, "export_to_markdown"):
        return str(doc.export_to_markdown())
    return str(doc)


EXTRACT_PROMPT = """把简历 Markdown 抽取为 JSON，只输出对象：
{"contact":{"name":"","phone":"","email":""},"education":[{"school":"","major":"","degree":"","end":""}],"experiences":[{"company":"","title":"","start":"","end":"","city":"","highlights":["..."]}],"projects":[{"name":"","role":"","tech":["..."],"highlights":["..."]}],"skills":["..."]}
要求：保持原意与原文事实，不编造；没有的字段留空数组/空字符串；Markdown 里的联系方式原样保留。"""


async def extract_model_from_pdf(pdf_path: str) -> dict:
    st = status()
    if not st["available"]:
        raise RuntimeError("Docling 未安装：pip install docling；或继续使用默认 PyMuPDF 抽取")
    md = await asyncio.to_thread(extract_markdown, pdf_path)
    res = await chat_json(EXTRACT_PROMPT, md[:12000], what="Docling简历抽取", max_tokens=2200)
    data = parse_json_object(res.text, what="Docling简历抽取")
    if not isinstance(data, dict) or not (data.get("experiences") or data.get("projects") or data.get("education")):
        raise ValueError("Docling 抽取结果缺少教育/经历/项目")
    return data
